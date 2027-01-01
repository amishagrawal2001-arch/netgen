"""
Device Database Management for OSTG
SQLite-based device database with comprehensive device tracking
"""

import contextlib
import sqlite3
import json
import logging
import os
import re
import shutil
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Any, Tuple
from pathlib import Path
import ipaddress

# Configure logging
logger = logging.getLogger(__name__)

# v0.5.288 (log-spam fix): DeviceDatabase() is constructed inline
# from ~30 call sites (run_tgen_server.py, utils/bgp.py, utils/
# frr_docker.py, ...). Every construction called _run_migrations
# which dumped the full ~100-column schema TWICE at INFO. Operator
# on srv06 2026-09-08 grepped 5 minutes of netgen-server logs for
# `dhcp` and got ZERO matches — the log was 100% schema dumps,
# every ~3s, drowning out every diagnostic. Fix: run the schema-
# migration probe/apply exactly ONCE per process. The lock guards
# the check-and-set; subsequent instances just call _run_migrations
# which fast-returns. Schema-migrations are already idempotent, so
# the singleton is a pure "do nothing when we already did" gate,
# safe across threads. Cross-process safety unchanged (each process
# still runs its own migration once — sqlite serializes concurrent
# ALTER TABLE via its own file lock).
_MIGRATIONS_LOCK = threading.Lock()
_MIGRATIONS_APPLIED_FOR_PATHS: set = set()
# One restore at a time.
_RESTORE_LOCK = threading.Lock()


def _resolve_db_path():
    """Pick the SQLite DB path with sensible defaults + legacy fallback.

    Resolution order (first match wins):
      1. NETGEN_DB_PATH env var (new) — explicit override
      2. OSTG_DB_PATH env var (legacy) — explicit override
      3. /opt/netgen/database.db — default for fresh netgen installs
      4. /opt/OSTG/device_database.db — legacy default; used iff (3) doesn't
         exist but (4) does, so existing installs don't silently start with
         an empty DB after the rebrand. New rows go to whichever path is
         resolved.

    The DeviceDatabase + StreamDatabase share the same file (multiple
    tables in one sqlite DB). Both classes call this helper so they stay
    in sync.
    """
    import os
    env_path = os.environ.get("NETGEN_DB_PATH") or os.environ.get("OSTG_DB_PATH")
    if env_path:
        return env_path
    new_default = "/opt/netgen/database.db"
    legacy_default = "/opt/OSTG/device_database.db"
    if (not os.path.exists(new_default)) and os.path.exists(legacy_default):
        return legacy_default
    return new_default


class DeviceDatabase:
    """SQLite-based device database for OSTG"""

    def __init__(self, db_path: Optional[str] = None):
        """
        Initialize device database.

        Args:
            db_path: Path to SQLite database file. When None (default),
                     resolved via _resolve_db_path() — env var → new
                     /opt/netgen/database.db → legacy
                     /opt/OSTG/device_database.db fallback.
        """
        self.db_path = db_path or _resolve_db_path()
        # Audit MED #13: previously read `f"{db_path}.backup"` BEFORE
        # the `or _resolve_db_path()` had resolved a default, so when
        # the caller passed db_path=None the backup path was literally
        # the string "None.backup" (a junk relative path in CWD).
        # Use self.db_path (post-resolution) so the backup lives
        # next to the actual database file.
        self.backup_path = f"{self.db_path}.backup"
        self.restore_note = ""      # what the last restore has to say
        self.ensure_db_directory()
        self.init_database()
        # v0.5.288 (log-spam fix): DEBUG (was INFO) — DeviceDatabase()
        # is constructed inline from ~30 sites, this fired on each.
        logger.debug(f"[DEVICE DB] Initialized database at {self.db_path}")
    
    @staticmethod
    def _prepare_dhcp_config(raw_config: Any) -> Dict[str, Any]:
        """Parse and enrich DHCP config with derived pool metadata."""
        if not raw_config:
            return {}
        config: Dict[str, Any] = {}
        try:
            if isinstance(raw_config, str):
                config = json.loads(raw_config) if raw_config else {}
                if isinstance(config, str):
                    config = json.loads(config)
            elif isinstance(raw_config, dict):
                config = dict(raw_config)
            else:
                config = {}
        except (json.JSONDecodeError, TypeError) as _e:
            # v0.5.266 (audit DB-F14): pre-fix silently returned {}
            # on JSON parse failure. Combined with `update_device`
            # round-tripping the empty dict back to the DB, a single
            # corrupt row silently OVERWROTE the operator's real
            # dhcp_config on the next save. Log the corrupt payload
            # so operators can triage instead of chasing "why did my
            # DHCP config disappear".
            logger.warning(
                f"[DEVICE DB] Failed to parse dhcp_config JSON "
                f"(returning empty; raw={str(raw_config)[:200]!r}): {_e}"
            )
            config = {}
        pool_start = config.get("pool_start")
        pool_end = config.get("pool_end")
        if pool_start and pool_end:
            if "pool_range" not in config:
                config["pool_range"] = f"{pool_start}-{pool_end}"
            if "pool_networks" not in config:
                try:
                    start_ip = ipaddress.IPv4Address(pool_start)
                    end_ip = ipaddress.IPv4Address(pool_end)
                    config["pool_networks"] = [
                        str(net) for net in ipaddress.summarize_address_range(start_ip, end_ip)
                    ]
                except Exception:
                    # Ignore derivation errors; leave networks unset
                    pass
        return config
    
    @staticmethod
    def _prepare_vxlan_config(raw_config: Any) -> Dict[str, Any]:
        """Normalize VXLAN configuration payloads for storage."""
        if not raw_config:
            return {}
        config: Dict[str, Any] = {}
        try:
            if isinstance(raw_config, str):
                config = json.loads(raw_config) if raw_config else {}
                if isinstance(config, str):
                    config = json.loads(config)
            elif isinstance(raw_config, dict):
                config = dict(raw_config)
            else:
                config = {}
        except (json.JSONDecodeError, TypeError) as _e:
            # v0.5.266 (audit DB-F14): log the corrupt payload
            # instead of silently returning {}; see the DHCP
            # counterpart for the full rationale.
            logger.warning(
                f"[DEVICE DB] Failed to parse vxlan_config JSON "
                f"(returning empty; raw={str(raw_config)[:200]!r}): {_e}"
            )
            config = {}

        if not isinstance(config, dict):
            return {}
        
        def _clean_str(value: Any) -> str:
            return str(value).strip() if value is not None else ""
        
        vni = config.get("vni") or config.get("vxlan_id")
        try:
            config["vni"] = int(vni) if vni is not None else None
        except (TypeError, ValueError):
            config["vni"] = None
        
        udp_port = config.get("udp_port") or config.get("vxlan_udp_port")
        try:
            config["udp_port"] = int(udp_port) if udp_port is not None else 4789
        except (TypeError, ValueError):
            config["udp_port"] = 4789
        
        remote_values = (
            config.get("remote_peers")
            or config.get("remote_endpoints")
            or config.get("vxlan_remote_ip")
            or config.get("remote")
            or []
        )
        remote_peers: List[str] = []
        if isinstance(remote_values, str):
            tokens = [token.strip() for token in remote_values.replace(";", ",").split(",")]
            remote_peers = [token for token in tokens if token]
        elif isinstance(remote_values, (list, tuple, set)):
            remote_peers = [
                _clean_str(token)
                for token in remote_values
                if _clean_str(token)
            ]
        elif remote_values:
            candidate = _clean_str(remote_values)
            if candidate:
                remote_peers = [candidate]
        config["remote_peers"] = remote_peers
        
        config["local_ip"] = _clean_str(
            config.get("local_ip") or config.get("vxlan_local_ip") or config.get("source_ip")
        )
        config["underlay_interface"] = _clean_str(
            config.get("underlay_interface") or config.get("interface") or config.get("vxlan_underlay")
        )
        config["overlay_interface"] = _clean_str(
            config.get("overlay_interface") or config.get("vxlan_overlay")
        )
        config["vxlan_interface"] = _clean_str(config.get("vxlan_interface"))
        config["enabled"] = bool(config.get("enabled", True) and (config.get("vni") and remote_peers))
        return config
    
    @staticmethod
    def _normalize_gateway_routes_input(routes: Any) -> List[str]:
        """Normalize user-provided gateway routes into a list of CIDR strings."""
        if not routes:
            return []
        tokens: List[str] = []
        if isinstance(routes, str):
            try:
                parsed = json.loads(routes)
                if isinstance(parsed, (list, tuple, set)):
                    tokens.extend(parsed)
                elif isinstance(parsed, str):
                    tokens.append(parsed)
                else:
                    tokens.append(routes)
            except Exception:
                tokens.extend([part.strip() for part in routes.replace(";", ",").split(",")])
        elif isinstance(routes, (list, tuple, set)):
            for item in routes:
                if isinstance(item, str):
                    tokens.extend([part.strip() for part in item.replace(";", ",").split(",")])
                else:
                    tokens.append(str(item).strip())
        else:
            tokens.append(str(routes).strip())

        normalized = []
        for token in tokens:
            value = token.strip()
            if not value:
                continue
            normalized.append(value)
        return normalized

    @staticmethod
    def _serialize_gateway_routes(routes: Any) -> Optional[str]:
        """Serialize gateway routes to JSON for storage."""
        normalized = DeviceDatabase._normalize_gateway_routes_input(routes)
        if not normalized:
            return None
        try:
            return json.dumps(normalized)
        except Exception:
            return None

    @staticmethod
    def _deserialize_gateway_routes(routes_field: Any) -> List[str]:
        """Deserialize stored gateway routes JSON/text into list."""
        if not routes_field:
            return []
        if isinstance(routes_field, (list, tuple, set)):
            return [str(item).strip() for item in routes_field if str(item).strip()]
        if isinstance(routes_field, str):
            try:
                parsed = json.loads(routes_field)
                if isinstance(parsed, (list, tuple, set)):
                    return [str(item).strip() for item in parsed if str(item).strip()]
                if isinstance(parsed, str):
                    return [parsed.strip()]
            except Exception:
                pass
            return [part.strip() for part in routes_field.replace(";", ",").split(",") if part.strip()]
        return [str(routes_field).strip()]
    
    def ensure_db_directory(self):
        """Ensure database directory exists with proper permissions."""
        db_dir = Path(self.db_path).parent
        db_dir.mkdir(parents=True, exist_ok=True)
        
        # Set proper permissions (readable/writable by ostg user)
        try:
            os.chmod(db_dir, 0o755)
        except Exception as e:
            logger.warning(f"[DEVICE DB] Could not set directory permissions: {e}")
    
    def init_database(self):
        """Initialize database with tables and indexes."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")  # Better concurrency
            conn.execute("PRAGMA synchronous = NORMAL")  # Good balance of safety/speed
            
            # Create devices table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS devices (
                    device_id TEXT PRIMARY KEY,
                    device_name TEXT NOT NULL,
                    interface TEXT NOT NULL,
                    server_interface TEXT,  -- Server interface where device is configured
                    vlan INTEGER DEFAULT 0,
                    ipv4_address TEXT,
                    ipv4_mask TEXT DEFAULT '24',
                    ipv6_address TEXT,
                    ipv6_mask TEXT DEFAULT '64',
                    ipv4_gateway TEXT,
                    ipv6_gateway TEXT,
                    mac_address TEXT,
                    protocols TEXT,  -- JSON array of protocols
                    bgp_config TEXT,  -- JSON object
                    ospf_config TEXT,  -- JSON object
                    isis_config TEXT,  -- JSON object
                    dhcp_mode TEXT,
                    dhcp_config TEXT,
                    dhcp_state TEXT DEFAULT 'Unknown',
                    dhcp_running BOOLEAN DEFAULT FALSE,
                    dhcp_lease_ip TEXT,
                    dhcp_lease_mask TEXT,
                    dhcp_lease_gateway TEXT,
                    dhcp_lease_server TEXT,
                    dhcp_lease_expires TIMESTAMP,
                    dhcp_lease_subnet TEXT,
                    -- v0.5.302 (IPv6 DHCP client): DHCPv6 lease
                    -- surface (address, prefix length, upstream
                    -- gateway). Written by start_dhcp_client when
                    -- a global IPv6 lease is observed; consumed
                    -- by widgets/devices_tab.py to show the
                    -- leased address in the IPv6 column with a
                    -- "(leased)" marker (mirror of the v0.5.294
                    -- v4 flow).
                    dhcp_lease_ip6 TEXT,
                    dhcp_lease_prefix6 TEXT,
                    dhcp_lease_gateway6 TEXT,
                    dhcp_left TEXT,  -- JSON: DHCP that is switched off but could not be stopped
                    dhcp_manual_override BOOLEAN DEFAULT FALSE,
                    dhcp_manual_override_time TIMESTAMP,
                    dhcp_last_error TEXT,
                    last_dhcp_check TIMESTAMP,
                    status TEXT DEFAULT 'Stopped',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_arp_check TIMESTAMP,
                    arp_status TEXT DEFAULT 'Unknown',
                    arp_ipv4_resolved BOOLEAN DEFAULT FALSE,
                    arp_ipv6_resolved BOOLEAN DEFAULT FALSE,
                    arp_gateway_resolved BOOLEAN DEFAULT FALSE,
                    bgp_established BOOLEAN DEFAULT FALSE,
                    bgp_ipv4_established BOOLEAN DEFAULT FALSE,
                    bgp_ipv6_established BOOLEAN DEFAULT FALSE,
                    bgp_ipv4_state TEXT DEFAULT 'Unknown',
                    bgp_ipv6_state TEXT DEFAULT 'Unknown',
                    bgp_neighbors TEXT,  -- JSON: the state of each neighbor
                    last_bgp_check TIMESTAMP,
                    ospf_established BOOLEAN DEFAULT FALSE,
                    ospf_state TEXT DEFAULT 'Unknown',
                    ospf_neighbors TEXT,
                    last_ospf_check TIMESTAMP
                    ,
                    vxlan_config TEXT,
                    vxlan_state TEXT DEFAULT 'Disabled',
                    vxlan_interface TEXT,
                    vxlan_enabled BOOLEAN DEFAULT FALSE,
                    vxlan_last_error TEXT,
                    vxlan_updated_at TIMESTAMP
                )
            """)
            
            # Create device statistics table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS device_stats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL,
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    arp_resolved BOOLEAN,
                    bgp_established BOOLEAN,
                    bgp_ipv4_established BOOLEAN,
                    bgp_ipv6_established BOOLEAN,
                    bgp_ipv4_state TEXT,
                    bgp_ipv6_state TEXT,
                    ospf_established BOOLEAN,
                    ospf_state TEXT,
                    ospf_neighbors TEXT,
                    ospf_adjacent BOOLEAN,
                    ping_success BOOLEAN,
                    arp_ipv4_resolved BOOLEAN,
                    arp_ipv6_resolved BOOLEAN,
                    arp_gateway_resolved BOOLEAN,
                    last_bgp_check TIMESTAMP,
                    last_ospf_check TIMESTAMP,
                    last_ping_check TIMESTAMP,
                    FOREIGN KEY (device_id) REFERENCES devices(device_id) ON DELETE CASCADE
                )
            """)
            
            # Create device events log table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS device_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    event_data TEXT,  -- JSON object
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (device_id) REFERENCES devices(device_id) ON DELETE CASCADE
                )
            """)

            # v0.5.266 (audit DB-F4): terminal-event archive. The
            # `device_events` table above has ON DELETE CASCADE, so
            # any event logged in the same transaction as the parent
            # row's deletion gets cascade-purged along with it —
            # pre-fix `remove_device` called `log_device_event(...,
            # "removed", ...)` immediately before the DELETE and the
            # "removed" event was the FIRST thing gone. Operators lost
            # the audit trail entry for the most important state
            # change. This archive table has NO FK, so terminal events
            # survive the parent's deletion.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS device_events_archive (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL,
                    device_name TEXT,
                    event_type TEXT NOT NULL,   -- "removed" is the only current type
                    event_data TEXT,             -- JSON blob
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_events_archive_device
                ON device_events_archive(device_id)
            """)

            # Per-protocol state-change history. One row per *transition*
            # recorded by the periodic monitor (not on every poll — only
            # when the observed state differs from the previous row for
            # that (device_id, protocol) pair). Backs the "was BGP up at
            # 14:30?" / timeline UI surfaces. Capped retention is the
            # caller's job; the table itself grows unbounded.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS device_state_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL,
                    protocol TEXT NOT NULL,        -- 'bgp' | 'ospf' | 'isis' | 'arp' | 'dhcp'
                    state    TEXT NOT NULL,        -- e.g. 'Established', 'Down', 'Resolved'
                    detail   TEXT,                 -- JSON: neighbor counts, AF-specific flags
                    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (device_id) REFERENCES devices(device_id) ON DELETE CASCADE
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_state_history_lookup
                  ON device_state_history(device_id, protocol, timestamp DESC)
            """)

            # Create route pools table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS route_pools (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pool_name TEXT UNIQUE NOT NULL,
                    subnet TEXT NOT NULL,
                    address_family TEXT NOT NULL DEFAULT 'ipv4',
                    route_count INTEGER NOT NULL,
                    first_host_ip TEXT,
                    last_host_ip TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            
            # Create device route pool attachments table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS device_route_pools (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL,
                    pool_name TEXT NOT NULL,
                    neighbor_ip TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (device_id) REFERENCES devices(device_id) ON DELETE CASCADE,
                    FOREIGN KEY (pool_name) REFERENCES route_pools(pool_name) ON DELETE CASCADE,
                    UNIQUE(device_id, pool_name, neighbor_ip)
                )
            """)
            
            # Create DHCP pool definitions table
            # v0.5.245: relay_return_hop added — see the field's
            # semantics documented in `_dhcp_pool_to_api` (server) /
            # `_ensure_ipv4_address` (utils/dhcp.py). Nullable so
            # existing pools default to direct-attached mode.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS dhcp_pools (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pool_name TEXT UNIQUE NOT NULL,
                    pool_start TEXT NOT NULL,
                    pool_end TEXT NOT NULL,
                    gateway TEXT,
                    lease_time INTEGER,
                    gateway_routes TEXT,
                    description TEXT,
                    relay_return_hop TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            # v0.5.245: migrate — add the column on existing installs
            # where the CREATE-IF-NOT-EXISTS above is a no-op. sqlite
            # ALTER TABLE ADD COLUMN is idempotent-guarded via a
            # column existence check.
            try:
                _cols = {r[1] for r in conn.execute("PRAGMA table_info(dhcp_pools)").fetchall()}
                if "relay_return_hop" not in _cols:
                    conn.execute("ALTER TABLE dhcp_pools ADD COLUMN relay_return_hop TEXT")
                    logger.info("[DEVICE DB] Migrated dhcp_pools: added relay_return_hop column")
            except Exception as _mig_exc:
                logger.warning("[DEVICE DB] dhcp_pools.relay_return_hop migration skipped: %s", _mig_exc)
            # v0.5.344 (audit dhcp-pool-v6-only-allowed): add v6 pool
            # columns so Manage Pools → Add Pool accepts v6-only pools
            # (operator's request 2026-09-15 while wiring device5's
            # DHCPv6 relay-mode server). SQLite doesn't let us change
            # existing NOT NULL columns to nullable via ALTER, but
            # storing empty strings in pool_start/pool_end is legal
            # (TEXT NOT NULL rejects NULL, accepts ""), so a v6-only
            # pool persists as pool_start="" pool_end="" plus the
            # new pool6_* fields.
            try:
                _cols = {r[1] for r in conn.execute("PRAGMA table_info(dhcp_pools)").fetchall()}
                for _v6_col in ("pool6_start", "pool6_end", "prefix6"):
                    if _v6_col not in _cols:
                        conn.execute(
                            f"ALTER TABLE dhcp_pools ADD COLUMN {_v6_col} TEXT"
                        )
                        logger.info(
                            "[DEVICE DB] Migrated dhcp_pools: added %s column (v0.5.344)",
                            _v6_col,
                        )
            except Exception as _v6_mig_exc:
                logger.warning(
                    "[DEVICE DB] dhcp_pools v6-columns migration skipped: %s",
                    _v6_mig_exc,
                )
            
            # Create device DHCP pool attachments table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS device_dhcp_pools (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL,
                    pool_name TEXT NOT NULL,
                    is_primary INTEGER NOT NULL DEFAULT 0,
                    attached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (device_id) REFERENCES devices(device_id) ON DELETE CASCADE,
                    FOREIGN KEY (pool_name) REFERENCES dhcp_pools(pool_name) ON DELETE CASCADE,
                    UNIQUE(device_id, pool_name)
                )
            """)
            
            # Create indexes for better performance
            conn.execute("CREATE INDEX IF NOT EXISTS idx_devices_status ON devices(status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_devices_interface ON devices(interface)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_devices_server_interface ON devices(server_interface)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_devices_created ON devices(created_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_stats_device_timestamp ON device_stats(device_id, timestamp)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_device_timestamp ON device_events(device_id, timestamp)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_type ON device_events(event_type)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_route_pools_name ON route_pools(pool_name)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_device_route_pools_device ON device_route_pools(device_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_device_route_pools_pool ON device_route_pools(pool_name)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_device_route_pools_neighbor ON device_route_pools(neighbor_ip)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_dhcp_pools_name ON dhcp_pools(pool_name)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_device_dhcp_pools_device ON device_dhcp_pools(device_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_device_dhcp_pools_pool ON device_dhcp_pools(pool_name)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_device_dhcp_pools_primary ON device_dhcp_pools(device_id, is_primary)")
            
            conn.commit()
            # v0.5.288 (log-spam fix): DEBUG (was INFO) — fires on
            # every DeviceDatabase() construction.
            logger.debug("[DEVICE DB] Database tables and indexes created successfully")

            # Run database migrations
            logger.debug("[DEVICE DB] Starting database migrations")
            self._run_migrations(conn)
            logger.debug("[DEVICE DB] Database migrations completed")

    def _connect_fk_on(self):
        """v0.5.375 (audit db-foreign-keys-off): return a sqlite3
        connection with `PRAGMA foreign_keys = ON` + `synchronous =
        NORMAL` already applied. SQLite defaults to foreign_keys=OFF
        PER CONNECTION — only `init_database` and (pre-v0.5.375)
        `remove_device` set it. Every other CRUD path opened a
        vanilla connect() with FKs OFF → cascade deletes silently
        SKIPPED, leaving orphan rows in device_route_pools,
        device_dhcp_pools, stream_stats, device_stats,
        device_events, device_state_history whenever a parent was
        removed.

        Use this helper for any CRUD path whose correctness depends
        on ON DELETE CASCADE — remove_route_pool, remove_dhcp_pool,
        remove_device_dhcp_pools, remove_device_route_pools,
        stream_database.delete_stream — so the cascade actually
        fires. Non-cascade paths can keep the raw sqlite3.connect
        for compat during this hotfix; a broader migration of
        every call site is a v0.5.376+ refactor."""
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA synchronous = NORMAL")
        except Exception as _pragma_exc:
            logger.warning(
                f"[DEVICE DB] PRAGMA fk/sync setup failed: {_pragma_exc}"
            )
        return conn

    def _run_migrations(self, conn):
        """Run database migrations to add new columns or modify schema."""
        # v0.5.288 (log-spam fix): fast-return when this process has
        # already migrated this exact DB path. Prevents both wasted
        # PRAGMA/ALTER work and the massive schema-dump INFO logs
        # from firing on every one of the ~30 inline DeviceDatabase()
        # constructions across the codebase (~500 log lines/min on
        # srv06 pre-fix, drowning out dhcp/bgp/arp diagnostics).
        #
        # v0.5.375 (audit db-migrations-mark-before-run): pre-fix,
        # the mark was added BEFORE the migration body ran, and
        # ANY exception mid-migration left the path permanently
        # marked "applied" — every subsequent DeviceDatabase()
        # short-circuited without ever completing the remaining
        # ALTER TABLEs. Schema silently drifted; later add_device
        # calls failed with "no such column". Fix: mark BEFORE for
        # concurrency, but remove-on-failure in the except so a
        # retry on next construction reruns the migration body.
        with _MIGRATIONS_LOCK:
            if self.db_path in _MIGRATIONS_APPLIED_FOR_PATHS:
                return
            # Mark BEFORE running so a concurrent second caller
            # short-circuits; sqlite's file lock still serializes
            # any ALTER TABLE, and migrations are idempotent so a
            # second entry mid-run at worst re-checks the schema
            # (via the same connection semantics as before).
            _MIGRATIONS_APPLIED_FOR_PATHS.add(self.db_path)
        _migration_started = True
        try:
            # v0.5.288: DEBUG (was INFO) — fires every migration
            # attempt, useful only when actively debugging schema
            # drift; not for steady-state operator logs.
            logger.debug("[DEVICE DB] Running database migrations")

            # Check if server_interface column exists
            cursor = conn.execute("PRAGMA table_info(devices)")
            columns = [column[1] for column in cursor.fetchall()]
            # v0.5.288: DEBUG (was INFO) — this dumped ~100-column
            # list on every construction, the single largest
            # contributor to log spam.
            logger.debug(f"[DEVICE DB] Current devices table columns: {columns}")

            if 'server_interface' not in columns:
                logger.info("[DEVICE DB] Adding server_interface column to devices table")
                conn.execute("ALTER TABLE devices ADD COLUMN server_interface TEXT")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added server_interface column")

            # Check if BGP IPv4/IPv6 columns exist in devices table
            if 'bgp_ipv4_established' not in columns:
                logger.info("[DEVICE DB] Adding BGP IPv4/IPv6 columns to devices table")
                conn.execute("ALTER TABLE devices ADD COLUMN bgp_ipv4_established BOOLEAN DEFAULT FALSE")
                conn.execute("ALTER TABLE devices ADD COLUMN bgp_ipv6_established BOOLEAN DEFAULT FALSE")
                conn.execute("ALTER TABLE devices ADD COLUMN bgp_ipv4_state TEXT DEFAULT 'Unknown'")
                conn.execute("ALTER TABLE devices ADD COLUMN bgp_ipv6_state TEXT DEFAULT 'Unknown'")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added BGP IPv4/IPv6 columns to devices table")

            # v0.5.432: the state of each BGP neighbor
            if 'bgp_neighbors' not in columns:
                conn.execute("ALTER TABLE devices ADD COLUMN bgp_neighbors TEXT")
                conn.commit()

            # Check if OSPF status columns exist in devices table
            # v0.5.288: DEBUG (was INFO) — the second largest log
            # spammer; duplicated the full column list again.
            logger.debug(f"[DEVICE DB] Checking for OSPF columns in devices table. Current columns: {columns}")
            if 'ospf_established' not in columns:
                logger.info("[DEVICE DB] Adding OSPF status columns to devices table")
                conn.execute("ALTER TABLE devices ADD COLUMN ospf_established BOOLEAN DEFAULT FALSE")
                conn.execute("ALTER TABLE devices ADD COLUMN ospf_state TEXT DEFAULT 'Unknown'")
                conn.execute("ALTER TABLE devices ADD COLUMN ospf_neighbors TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN last_ospf_check TIMESTAMP")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added OSPF status columns to devices table")
            else:
                # v0.5.288: DEBUG (was INFO) — steady-state noise.
                logger.debug("[DEVICE DB] OSPF status columns already exist in devices table")
            
            vxlan_columns = {
                "vxlan_config": "TEXT",
                "vxlan_state": "TEXT DEFAULT 'Disabled'",
                "vxlan_interface": "TEXT",
                "vxlan_enabled": "BOOLEAN DEFAULT FALSE",
                "vxlan_last_error": "TEXT",
                "vxlan_updated_at": "TIMESTAMP",
            }
            for column_name, definition in vxlan_columns.items():
                if column_name not in columns:
                    logger.info(f"[DEVICE DB] Adding {column_name} column to devices table")
                    conn.execute(f"ALTER TABLE devices ADD COLUMN {column_name} {definition}")
                    conn.commit()
                    logger.info(f"[DEVICE DB] Successfully added {column_name} column")
            
            # Check if BGP IPv4/IPv6 columns exist in device_stats table
            cursor = conn.execute("PRAGMA table_info(device_stats)")
            stats_columns = [column[1] for column in cursor.fetchall()]
            
            if 'bgp_ipv4_established' not in stats_columns:
                logger.info("[DEVICE DB] Adding BGP IPv4/IPv6 columns to device_stats table")
                conn.execute("ALTER TABLE device_stats ADD COLUMN bgp_ipv4_established BOOLEAN")
                conn.execute("ALTER TABLE device_stats ADD COLUMN bgp_ipv6_established BOOLEAN")
                conn.execute("ALTER TABLE device_stats ADD COLUMN bgp_ipv4_state TEXT")
                conn.execute("ALTER TABLE device_stats ADD COLUMN bgp_ipv6_state TEXT")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added BGP IPv4/IPv6 columns to device_stats table")
            
            # Check if OSPF status columns exist in device_stats table
            logger.info(f"[DEVICE DB] Checking for OSPF columns in device_stats table. Current columns: {stats_columns}")
            if 'ospf_established' not in stats_columns:
                logger.info("[DEVICE DB] Adding OSPF status columns to device_stats table")
                conn.execute("ALTER TABLE device_stats ADD COLUMN ospf_established BOOLEAN")
                conn.execute("ALTER TABLE device_stats ADD COLUMN ospf_state TEXT")
                conn.execute("ALTER TABLE device_stats ADD COLUMN ospf_neighbors TEXT")
                conn.execute("ALTER TABLE device_stats ADD COLUMN last_ospf_check TIMESTAMP")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added OSPF status columns to device_stats table")
            else:
                logger.info("[DEVICE DB] OSPF status columns already exist in device_stats table")
            
            # Check if OSPF IPv4/IPv6 specific columns exist in devices table
            if 'ospf_ipv4_running' not in columns:
                logger.info("[DEVICE DB] Adding OSPF IPv4/IPv6 specific columns to devices table")
                conn.execute("ALTER TABLE devices ADD COLUMN ospf_ipv4_running BOOLEAN DEFAULT FALSE")
                conn.execute("ALTER TABLE devices ADD COLUMN ospf_ipv6_running BOOLEAN DEFAULT FALSE")
                conn.execute("ALTER TABLE devices ADD COLUMN ospf_ipv4_established BOOLEAN DEFAULT FALSE")
                conn.execute("ALTER TABLE devices ADD COLUMN ospf_ipv6_established BOOLEAN DEFAULT FALSE")
                conn.execute("ALTER TABLE devices ADD COLUMN ospf_ipv4_uptime TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN ospf_ipv6_uptime TEXT")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added OSPF IPv4/IPv6 specific columns to devices table")
            else:
                logger.info("[DEVICE DB] OSPF IPv4/IPv6 specific columns already exist in devices table")
                
            # Check if OSPF uptime columns exist in devices table (separate check)
            # v0.5.220 (audit fix R1): refresh `columns` from PRAGMA so we
            # don't try to re-add ospf_ipv4_uptime/_ipv6_uptime after the
            # 'ospf_ipv4_running' block above already added them. Pre-fix,
            # this block relied on the stale `columns` list from line ~468
            # and on a genuinely fresh DB it would try ALTER TABLE ADD
            # COLUMN a second time → "duplicate column name: ospf_ipv4_uptime"
            # → caught by the top-level try/except at line ~741 → migration
            # ABORTS mid-way → every subsequent ADD COLUMN block (loopback,
            # dhcp_manual_override, isis_*, dhcp_lease_subnet, and the whole
            # dhcp column set on installs that entered here without them)
            # was silently SKIPPED. Symptom: on a fresh netgen-server
            # install, `add_device` fails with "table devices has no column
            # named loopback_ipv4", so *any* Add-Device (BGP/OSPF/ISIS/DHCP-
            # server/client) silently fails at the DB step. This matches the
            # operator's "Add DHCP-server device does not seem to be
            # working" report on a freshly-provisioned netgen server.
            cursor = conn.execute("PRAGMA table_info(devices)")
            columns = [column[1] for column in cursor.fetchall()]
            if 'ospf_ipv4_uptime' not in columns:
                logger.info("[DEVICE DB] Adding OSPF uptime columns to devices table")
                conn.execute("ALTER TABLE devices ADD COLUMN ospf_ipv4_uptime TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN ospf_ipv6_uptime TEXT")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added OSPF uptime columns to devices table")
            else:
                logger.info("[DEVICE DB] OSPF uptime columns already exist in devices table")

            # Check if OSPF IPv4/IPv6 specific columns exist in device_stats table
            if 'ospf_ipv4_running' not in stats_columns:
                logger.info("[DEVICE DB] Adding OSPF IPv4/IPv6 specific columns to device_stats table")
                conn.execute("ALTER TABLE device_stats ADD COLUMN ospf_ipv4_running BOOLEAN")
                conn.execute("ALTER TABLE device_stats ADD COLUMN ospf_ipv6_running BOOLEAN")
                conn.execute("ALTER TABLE device_stats ADD COLUMN ospf_ipv4_established BOOLEAN")
                conn.execute("ALTER TABLE device_stats ADD COLUMN ospf_ipv6_established BOOLEAN")
                conn.execute("ALTER TABLE device_stats ADD COLUMN ospf_ipv4_uptime TEXT")
                conn.execute("ALTER TABLE device_stats ADD COLUMN ospf_ipv6_uptime TEXT")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added OSPF IPv4/IPv6 specific columns to device_stats table")
            else:
                logger.info("[DEVICE DB] OSPF IPv4/IPv6 specific columns already exist in device_stats table")
                
            # Check if OSPF uptime columns exist in device_stats table (separate check)
            # v0.5.220 (audit fix R1): same footgun as the devices-table
            # block above — refresh `stats_columns` from PRAGMA so the
            # ospf_ipv4_uptime add from the 'ospf_ipv4_running' block
            # (line ~566) isn't attempted a second time on a fresh DB.
            # Pre-fix this raised "duplicate column name: ospf_ipv4_uptime"
            # on any freshly-created device_stats table and aborted every
            # subsequent migration step.
            cursor = conn.execute("PRAGMA table_info(device_stats)")
            stats_columns = [column[1] for column in cursor.fetchall()]
            if 'ospf_ipv4_uptime' not in stats_columns:
                logger.info("[DEVICE DB] Adding OSPF uptime columns to device_stats table")
                conn.execute("ALTER TABLE device_stats ADD COLUMN ospf_ipv4_uptime TEXT")
                conn.execute("ALTER TABLE device_stats ADD COLUMN ospf_ipv6_uptime TEXT")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added OSPF uptime columns to device_stats table")
            else:
                logger.info("[DEVICE DB] OSPF uptime columns already exist in device_stats table")
            
            # Check if isis_config column exists in devices table
            if 'isis_config' not in columns:
                logger.info("[DEVICE DB] Adding isis_config column to devices table")
                conn.execute("ALTER TABLE devices ADD COLUMN isis_config TEXT")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added isis_config column to devices table")
            
            # Check if device_type column exists (FRR container vs external device)
            if 'device_type' not in columns:
                logger.info("[DEVICE DB] Adding device_type and related columns for external device support")
                conn.execute("ALTER TABLE devices ADD COLUMN device_type TEXT DEFAULT 'frr_container'")
                conn.execute("ALTER TABLE devices ADD COLUMN container_id TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN connection_method TEXT")  # ssh, snmp, rest, netconf
                conn.execute("ALTER TABLE devices ADD COLUMN connection_host TEXT")  # IP/hostname for external devices
                conn.execute("ALTER TABLE devices ADD COLUMN connection_port INTEGER")  # Port for connection
                conn.execute("ALTER TABLE devices ADD COLUMN connection_username TEXT")  # For SSH/REST
                conn.execute("ALTER TABLE devices ADD COLUMN connection_info TEXT")  # JSON with full connection details
                conn.commit()
                logger.info("[DEVICE DB] Successfully added external device support columns")
            
            # Check if ISIS status columns exist in devices table
            if 'isis_running' not in columns:
                logger.info("[DEVICE DB] Adding ISIS status columns to devices table")
                conn.execute("ALTER TABLE devices ADD COLUMN isis_running BOOLEAN DEFAULT FALSE")
                conn.execute("ALTER TABLE devices ADD COLUMN isis_established BOOLEAN DEFAULT FALSE")
                conn.execute("ALTER TABLE devices ADD COLUMN isis_state TEXT DEFAULT 'Unknown'")
                conn.execute("ALTER TABLE devices ADD COLUMN isis_neighbors TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN isis_areas TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN isis_system_id TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN isis_net TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN isis_uptime TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN last_isis_check TIMESTAMP")
                conn.execute("ALTER TABLE devices ADD COLUMN isis_manual_override BOOLEAN DEFAULT FALSE")
                conn.execute("ALTER TABLE devices ADD COLUMN isis_manual_override_time TIMESTAMP")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added ISIS status columns to devices table")
            else:
                logger.info("[DEVICE DB] ISIS status columns already exist in devices table")
            
            # Check if ISIS status columns exist in device_stats table
            if 'isis_running' not in stats_columns:
                logger.info("[DEVICE DB] Adding ISIS status columns to device_stats table")
                conn.execute("ALTER TABLE device_stats ADD COLUMN isis_running BOOLEAN")
                conn.execute("ALTER TABLE device_stats ADD COLUMN isis_established BOOLEAN")
                conn.execute("ALTER TABLE device_stats ADD COLUMN isis_state TEXT")
                conn.execute("ALTER TABLE device_stats ADD COLUMN isis_neighbors TEXT")
                conn.execute("ALTER TABLE device_stats ADD COLUMN isis_areas TEXT")
                conn.execute("ALTER TABLE device_stats ADD COLUMN isis_system_id TEXT")
                conn.execute("ALTER TABLE device_stats ADD COLUMN isis_net TEXT")
                conn.execute("ALTER TABLE device_stats ADD COLUMN isis_uptime TEXT")
                conn.execute("ALTER TABLE device_stats ADD COLUMN last_isis_check TIMESTAMP")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added ISIS status columns to device_stats table")
            else:
                logger.info("[DEVICE DB] ISIS status columns already exist in device_stats table")
            
            # Check if address_family column exists in route_pools table
            cursor = conn.execute("PRAGMA table_info(route_pools)")
            route_pool_columns = [column[1] for column in cursor.fetchall()]
            
            if 'address_family' not in route_pool_columns:
                logger.info("[DEVICE DB] Adding address_family column to route_pools table")
                conn.execute("ALTER TABLE route_pools ADD COLUMN address_family TEXT NOT NULL DEFAULT 'ipv4'")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added address_family column to route_pools table")
            
            # Check if increment_type column exists in route_pools table
            if 'increment_type' not in route_pool_columns:
                logger.info("[DEVICE DB] Adding increment_type column to route_pools table")
                conn.execute("ALTER TABLE route_pools ADD COLUMN increment_type TEXT NOT NULL DEFAULT 'host'")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added increment_type column to route_pools table")
            
            # Ensure dhcp_pools table has required columns
            cursor = conn.execute("PRAGMA table_info(dhcp_pools)")
            dhcp_pool_columns = [column[1] for column in cursor.fetchall()]
            if 'gateway' not in dhcp_pool_columns:
                logger.info("[DEVICE DB] Adding gateway column to dhcp_pools table")
                conn.execute("ALTER TABLE dhcp_pools ADD COLUMN gateway TEXT")
            if 'lease_time' not in dhcp_pool_columns:
                logger.info("[DEVICE DB] Adding lease_time column to dhcp_pools table")
                conn.execute("ALTER TABLE dhcp_pools ADD COLUMN lease_time INTEGER")
            if 'gateway_routes' not in dhcp_pool_columns:
                logger.info("[DEVICE DB] Adding gateway_routes column to dhcp_pools table")
                conn.execute("ALTER TABLE dhcp_pools ADD COLUMN gateway_routes TEXT")
            if 'description' not in dhcp_pool_columns:
                logger.info("[DEVICE DB] Adding description column to dhcp_pools table")
                conn.execute("ALTER TABLE dhcp_pools ADD COLUMN description TEXT")
            if 'created_at' not in dhcp_pool_columns:
                logger.info("[DEVICE DB] Adding created_at column to dhcp_pools table")
                conn.execute("ALTER TABLE dhcp_pools ADD COLUMN created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP")
            if 'updated_at' not in dhcp_pool_columns:
                logger.info("[DEVICE DB] Adding updated_at column to dhcp_pools table")
                conn.execute("ALTER TABLE dhcp_pools ADD COLUMN updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP")
            conn.commit()
            
            # Check if loopback_ipv4 and loopback_ipv6 columns exist in devices table
            # Refresh columns list after potential migrations
            cursor = conn.execute("PRAGMA table_info(devices)")
            columns = [column[1] for column in cursor.fetchall()]
            
            if 'loopback_ipv4' not in columns:
                logger.info("[DEVICE DB] Adding loopback_ipv4 column to devices table")
                conn.execute("ALTER TABLE devices ADD COLUMN loopback_ipv4 TEXT")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added loopback_ipv4 column to devices table")
            
            if 'loopback_ipv6' not in columns:
                logger.info("[DEVICE DB] Adding loopback_ipv6 column to devices table")
                conn.execute("ALTER TABLE devices ADD COLUMN loopback_ipv6 TEXT")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added loopback_ipv6 column to devices table")
            
            # No default: empty means that this server never stored it
            if 'mtu' not in columns:
                logger.info("[DEVICE DB] Adding mtu column to devices table")
                conn.execute("ALTER TABLE devices ADD COLUMN mtu INTEGER")
                conn.commit()
            
            # DHCP columns
            if 'dhcp_mode' not in columns:
                logger.info("[DEVICE DB] Adding DHCP columns to devices table")
                conn.execute("ALTER TABLE devices ADD COLUMN dhcp_mode TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN dhcp_config TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN dhcp_state TEXT DEFAULT 'Unknown'")
                conn.execute("ALTER TABLE devices ADD COLUMN dhcp_running BOOLEAN DEFAULT FALSE")
                conn.execute("ALTER TABLE devices ADD COLUMN dhcp_lease_ip TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN dhcp_lease_mask TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN dhcp_lease_gateway TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN dhcp_lease_server TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN dhcp_lease_expires TIMESTAMP")
                conn.execute("ALTER TABLE devices ADD COLUMN dhcp_lease_subnet TEXT")
                conn.execute("ALTER TABLE devices ADD COLUMN last_dhcp_check TIMESTAMP")
                conn.commit()
                logger.info("[DEVICE DB] Successfully added DHCP columns to devices table")
            else:
                if 'dhcp_lease_subnet' not in columns:
                    logger.info("[DEVICE DB] Adding dhcp_lease_subnet column to devices table")
                    conn.execute("ALTER TABLE devices ADD COLUMN dhcp_lease_subnet TEXT")
                    conn.commit()
                    logger.info("[DEVICE DB] Successfully added dhcp_lease_subnet column to devices table")

            # v0.5.217 (audit fix G): manual-override flag + timestamp
            # for DHCP, mirroring bgp_manual_override / ospf /
            # isis_manual_override. Prevents the DHCP monitor from
            # resurrecting a DHCP service the operator explicitly
            # stopped within the last 120 s.
            cursor = conn.execute("PRAGMA table_info(devices)")
            columns = [column[1] for column in cursor.fetchall()]
            if 'dhcp_manual_override' not in columns:
                logger.info("[DEVICE DB] Adding dhcp_manual_override column to devices table")
                conn.execute("ALTER TABLE devices ADD COLUMN dhcp_manual_override BOOLEAN DEFAULT FALSE")
                conn.commit()
            if 'dhcp_manual_override_time' not in columns:
                logger.info("[DEVICE DB] Adding dhcp_manual_override_time column to devices table")
                conn.execute("ALTER TABLE devices ADD COLUMN dhcp_manual_override_time TIMESTAMP")
                conn.commit()

            # v0.5.222: surface DHCP start-failure reason to the UI.
            # Pre-fix, dnsmasq stderr / config-write errors / missing-
            # interface errors landed only in netgen-server logs and
            # the operator saw dhcp_state="Failed" with no hint why.
            # Cleared on the next successful start.
            columns_now = [c[1] for c in conn.execute("PRAGMA table_info(devices)").fetchall()]
            if 'dhcp_last_error' not in columns_now:
                logger.info("[DEVICE DB] Adding dhcp_last_error column to devices table")
                conn.execute("ALTER TABLE devices ADD COLUMN dhcp_last_error TEXT")
                conn.commit()

            # v0.5.428: DHCP that is switched off but could not be stopped
            if 'dhcp_left' not in columns_now:
                logger.info("[DEVICE DB] Adding dhcp_left column to devices table")
                conn.execute("ALTER TABLE devices ADD COLUMN dhcp_left TEXT")
                conn.commit()

            # v0.5.302 (IPv6 DHCP client): add v6 lease surface for
            # existing DBs. New installs pick these up from the
            # CREATE TABLE above; older DBs need per-column ADDs so
            # start_dhcp_client's v6 lease write doesn't silently
            # drop the fields on an "unknown column" error.
            columns_now = [c[1] for c in conn.execute("PRAGMA table_info(devices)").fetchall()]
            for _v6_col in ("dhcp_lease_ip6", "dhcp_lease_prefix6", "dhcp_lease_gateway6"):
                if _v6_col not in columns_now:
                    logger.info(f"[DEVICE DB] Adding {_v6_col} column to devices table")
                    conn.execute(f"ALTER TABLE devices ADD COLUMN {_v6_col} TEXT")
                    conn.commit()

            # v0.5.376 (audit arp-gateway-fallback-to-own-ip):
            # one-time backfill of empty ipv4_gateway / ipv6_gateway
            # rows from the protocol-monitor peer address. Devices
            # created before v0.5.376's client-side dialog fix have
            # an empty gateway in the DB (dialog captured the value
            # but never persisted it) — the UI hid this by cross-
            # referencing ospf_neighbors[0].address to DISPLAY a
            # gateway, but the server's ARP check trusted the DB
            # and fell back to the flawed own-IP ping → amber pill.
            # This backfill heals existing installs in one shot;
            # idempotent (only touches rows where gateway=='').
            try:
                import json as _json
                _rows_to_heal = conn.execute(
                    "SELECT device_id, device_name, ipv4_gateway, "
                    "ipv6_gateway, ospf_neighbors, isis_neighbors, "
                    "bgp_neighbors FROM devices "
                    "WHERE (ipv4_gateway IS NULL OR ipv4_gateway = '') "
                    "   OR (ipv6_gateway IS NULL OR ipv6_gateway = '')"
                ).fetchall()
                _healed_v4 = 0
                _healed_v6 = 0

                def _first_v4(_field):
                    if not _field:
                        return ""
                    try:
                        _peers = _json.loads(_field) if isinstance(_field, str) else _field
                        if not isinstance(_peers, list):
                            return ""
                        for _p in _peers:
                            if not isinstance(_p, dict):
                                continue
                            for _k in ("address", "neighbor_id",
                                       "ipv4_address", "remote_ip",
                                       "peer_ip", "neighbor_ip"):
                                _v = _p.get(_k) or ""
                                if _v and "." in _v and ":" not in _v:
                                    return _v
                    except Exception:
                        pass
                    return ""

                def _first_v6(_field):
                    if not _field:
                        return ""
                    try:
                        _peers = _json.loads(_field) if isinstance(_field, str) else _field
                        if not isinstance(_peers, list):
                            return ""
                        for _p in _peers:
                            if not isinstance(_p, dict):
                                continue
                            for _k in ("ipv6_global", "ipv6_link_local",
                                       "remote_ip", "peer_ip",
                                       "neighbor_ip", "address"):
                                _v = _p.get(_k) or ""
                                if _v and ":" in _v \
                                        and not _v.lower().startswith("fe80"):
                                    return _v
                    except Exception:
                        pass
                    return ""

                for _row in _rows_to_heal:
                    _did, _dname, _gw4, _gw6, _ospf, _isis, _bgp = _row
                    _new_v4 = _gw4 or ""
                    _new_v6 = _gw6 or ""
                    if not _new_v4:
                        for _n in (_ospf, _isis, _bgp):
                            _c = _first_v4(_n)
                            if _c:
                                _new_v4 = _c
                                break
                    if not _new_v6:
                        for _n in (_ospf, _isis, _bgp):
                            _c = _first_v6(_n)
                            if _c:
                                _new_v6 = _c
                                break
                    _updated = False
                    if _new_v4 and _new_v4 != (_gw4 or ""):
                        conn.execute(
                            "UPDATE devices SET ipv4_gateway = ? "
                            "WHERE device_id = ?",
                            (_new_v4, _did),
                        )
                        _healed_v4 += 1
                        _updated = True
                    if _new_v6 and _new_v6 != (_gw6 or ""):
                        conn.execute(
                            "UPDATE devices SET ipv6_gateway = ? "
                            "WHERE device_id = ?",
                            (_new_v6, _did),
                        )
                        _healed_v6 += 1
                        _updated = True
                    if _updated:
                        logger.info(
                            f"[DEVICE DB] v0.5.376 backfill: "
                            f"device {_dname!r} ({_did[:12]}...) "
                            f"gw4={_new_v4!r} gw6={_new_v6!r}"
                        )
                if _healed_v4 or _healed_v6:
                    conn.commit()
                    logger.info(
                        f"[DEVICE DB] v0.5.376 gateway backfill: "
                        f"{_healed_v4} v4, {_healed_v6} v6 rows healed "
                        f"from protocol-monitor peer addresses"
                    )
            except Exception as _backfill_exc:
                # Non-fatal: falls through to the outer except which
                # discards the migration mark so a retry can rerun.
                # ARP-check fallback still works even without the
                # backfill — this just persists it.
                logger.warning(
                    f"[DEVICE DB] v0.5.376 gateway backfill skipped: "
                    f"{_backfill_exc}"
                )

        except Exception as e:
            logger.error(f"[DEVICE DB] Migration failed: {e}")
            # v0.5.375 (audit db-migrations-mark-before-run): un-
            # mark this path so a retry on next DeviceDatabase()
            # construction actually reruns _run_migrations instead
            # of silently short-circuiting. Pre-fix a single failed
            # migration left every subsequent init believing the
            # schema was up-to-date → later add_device raised
            # "no such column" because the failing ALTER never
            # ran. The remaining ALTERs above ARE idempotent, so
            # a rerun cleanly finishes any partial state.
            with _MIGRATIONS_LOCK:
                _MIGRATIONS_APPLIED_FOR_PATHS.discard(self.db_path)
            # Don't raise the exception to avoid breaking the database initialization

    def add_device(self, device_data: Dict[str, Any]) -> bool:
        """
        Add a new device to the database.
        
        Args:
            device_data: Dictionary containing device information
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            device_id = device_data.get("device_id")
            if not device_id:
                logger.error("[DEVICE DB] Cannot add device without device_id")
                return False
            
            # v0.5.399 (audit device-db P3): parallel of
            # stream_database v0.5.398 O3 — atomic check-and-insert
            # under BEGIN IMMEDIATE. Pre-fix, the SELECT + INSERT
            # ran in separate statements with no txn wrapping them;
            # two concurrent add_device calls for the same device_id
            # both saw empty, both attempted INSERT, second raised
            # IntegrityError caught by the bare except at :1214 and
            # silently returned False. Fast-path check for duplicate
            # first (short read-only txn), then delegate to
            # update_device (which holds its OWN write lock).
            with sqlite3.connect(self.db_path) as _pre_conn:
                cursor = _pre_conn.execute(
                    "SELECT device_id FROM devices WHERE device_id = ?",
                    (device_id,),
                )
                _dup = cursor.fetchone() is not None
            if _dup:
                logger.warning(f"[DEVICE DB] Device {device_id} already exists, updating instead")
                return self.update_device(device_id, device_data)

            with sqlite3.connect(self.db_path) as conn:
                conn.isolation_level = None
                conn.execute("BEGIN IMMEDIATE")
                
                # Prepare device data
                dhcp_config_raw = device_data.get("dhcp_config", {})
                dhcp_config_obj = self._prepare_dhcp_config(dhcp_config_raw)
                dhcp_mode = device_data.get("dhcp_mode") or dhcp_config_obj.get("mode", "")
                dhcp_state = device_data.get("dhcp_state", "Unknown")
                dhcp_running = device_data.get("dhcp_running", False)
                dhcp_lease_ip = device_data.get("dhcp_lease_ip", "")
                dhcp_lease_mask = device_data.get("dhcp_lease_mask", "")
                dhcp_lease_gateway = device_data.get("dhcp_lease_gateway", "")
                dhcp_lease_server = device_data.get("dhcp_lease_server", "")
                dhcp_lease_expires = device_data.get("dhcp_lease_expires")
                last_dhcp_check = device_data.get("last_dhcp_check")
                dhcp_lease_subnet = device_data.get("dhcp_lease_subnet", "")

                vxlan_config_prepared = self._prepare_vxlan_config(device_data.get("vxlan_config"))
                vxlan_enabled = bool(vxlan_config_prepared)

                device_info = {
                    'device_id': device_id,
                    'device_name': device_data.get("device_name", f"device_{device_id}"),
                    'interface': device_data.get("interface", ""),
                    'server_interface': device_data.get("server_interface", ""),
                    'vlan': device_data.get("vlan", 0),
                    'mtu': device_data.get("mtu"),
                    'ipv4_address': device_data.get("ipv4_address", ""),
                    'ipv4_mask': device_data.get("ipv4_mask", "24"),
                    'ipv6_address': device_data.get("ipv6_address", ""),
                    'ipv6_mask': device_data.get("ipv6_mask", "64"),
                    'ipv4_gateway': device_data.get("ipv4_gateway", ""),
                    'ipv6_gateway': device_data.get("ipv6_gateway", ""),
                    'mac_address': device_data.get("mac_address", ""),
                    'loopback_ipv4': device_data.get("loopback_ipv4"),
                    'loopback_ipv6': device_data.get("loopback_ipv6"),
                    'protocols': json.dumps(device_data.get("protocols", [])),
                    'bgp_config': json.dumps(device_data.get("bgp_config", {})),
                    'ospf_config': json.dumps(device_data.get("ospf_config", {})),
                    'isis_config': json.dumps(device_data.get("isis_config", {})),
                    'dhcp_mode': dhcp_mode,
                    'dhcp_config': json.dumps(dhcp_config_obj),
                    'dhcp_state': dhcp_state,
                    'dhcp_running': int(bool(dhcp_running)),
                    'dhcp_lease_ip': dhcp_lease_ip,
                    'dhcp_lease_mask': dhcp_lease_mask,
                    'dhcp_lease_gateway': dhcp_lease_gateway,
                    'dhcp_lease_server': dhcp_lease_server,
                    'dhcp_lease_expires': dhcp_lease_expires,
                    'dhcp_lease_subnet': dhcp_lease_subnet,
                    'last_dhcp_check': last_dhcp_check,
                    'status': device_data.get("status", "Stopped"),
                    'vxlan_config': json.dumps(vxlan_config_prepared),
                    'vxlan_state': device_data.get(
                        "vxlan_state",
                        "Configured" if vxlan_enabled else "Disabled",
                    ),
                    'vxlan_interface': device_data.get("vxlan_interface", ""),
                    'vxlan_enabled': int(
                        bool(device_data.get("vxlan_enabled", vxlan_enabled))
                    ),
                    'vxlan_last_error': device_data.get("vxlan_last_error", ""),
                    'vxlan_updated_at': device_data.get("vxlan_updated_at") or datetime.now(timezone.utc).isoformat(),
                    'created_at': datetime.now(timezone.utc).isoformat(),
                    'updated_at': datetime.now(timezone.utc).isoformat()
                }
                
                # Insert device (v0.5.399 P3: inside BEGIN IMMEDIATE
                # opened above so a concurrent add_device / delete
                # can't race the check-and-insert).
                try:
                    columns_sql = ", ".join(device_info.keys())
                    placeholders_sql = ", ".join(["?"] * len(device_info))
                    conn.execute(
                        f"INSERT INTO devices ({columns_sql}) VALUES ({placeholders_sql})",
                        tuple(device_info.values()),
                    )
                    conn.execute("COMMIT")
                except sqlite3.IntegrityError as _ie:
                    # Another concurrent add_device won the race
                    # between our pre-check and the INSERT — log
                    # specifically and delegate to update_device.
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    logger.warning(
                        f"[DEVICE DB] Concurrent add_device race for "
                        f"{device_id} lost — falling through to update: {_ie}"
                    )
                    return self.update_device(device_id, device_data)
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    raise

            logger.info(f"[DEVICE DB] Successfully added device {device_id}")
            # Log device creation event (outside the txn — event
            # logging is best-effort observability, shouldn't take
            # the write lock while the main tx is open).
            self.log_device_event(device_id, "created", device_data)
            return True

        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to add device {device_id}: {e}")
            return False
    
    def update_device(self, device_id: str, device_data: Dict[str, Any]) -> bool:
        """
        Update an existing device in the database.
        
        Args:
            device_id: Device ID to update
            device_data: Dictionary containing updated device information
            
        Returns:
            bool: True if successful, False otherwise
        """
        # v0.5.399 (audit device-db P3): parallel of stream_database
        # v0.5.398 O3. Two fixes here:
        # (a) BEGIN IMMEDIATE so the exists-check + UPDATE run under
        #     a single write lock — no window for a concurrent
        #     add_device or remove_device to race between them.
        # (b) REMOVED the "not found → add_device(device_data)"
        #     reincarnation fallback. Pre-fix, if remove_device
        #     slipped in between the operator's edit-form click and
        #     this method's SELECT, the row was gone and the code
        #     silently RE-CREATED it via add_device — reincarnating
        #     a device the operator had just deleted (same "DB lies"
        #     class as v0.5.396 M3 / v0.5.398 O3). Now: log a
        #     warning and return False so the caller can surface the
        #     stale state to the operator. Callers who want
        #     upsert-semantics can call add_device directly (which
        #     itself delegates back here on dup).
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.isolation_level = None
                conn.execute("BEGIN IMMEDIATE")
                # Check if device exists
                cursor = conn.execute("SELECT device_id FROM devices WHERE device_id = ?", (device_id,))
                if not cursor.fetchone():
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    logger.warning(
                        f"[DEVICE DB] update_device: device {device_id} "
                        f"not found (likely deleted between edit-form "
                        f"open and Apply). Refusing to reincarnate; "
                        f"reload the devices tab to sync UI with DB."
                    )
                    return False
                
                # Prepare update data
                update_fields = []
                update_values = []
                
                # A new BGP state without the neighbors, such as after a Stop:
                # what is known of each of them is outdated.
                if 'bgp_neighbors' not in device_data and any(
                        str(key).startswith('bgp_ipv') for key in device_data):
                    device_data = {**device_data, 'bgp_neighbors': None}

                # Map device_data to database fields
                field_mapping = {
                    'bgp_neighbors': 'bgp_neighbors',
                    'device_name': 'device_name',
                    'interface': 'interface',
                    'server_interface': 'server_interface',
                    'vlan': 'vlan',
                    'mtu': 'mtu',
                    'ipv4_address': 'ipv4_address',
                    'ipv4_mask': 'ipv4_mask',
                    'ipv6_address': 'ipv6_address',
                    'ipv6_mask': 'ipv6_mask',
                    'ipv4_gateway': 'ipv4_gateway',
                    'ipv6_gateway': 'ipv6_gateway',
                    'mac_address': 'mac_address',
                    'loopback_ipv4': 'loopback_ipv4',
                    'loopback_ipv6': 'loopback_ipv6',
                    'protocols': 'protocols',
                    'bgp_config': 'bgp_config',
                    'ospf_config': 'ospf_config',
                    'isis_config': 'isis_config',
                    'dhcp_mode': 'dhcp_mode',
                    'dhcp_config': 'dhcp_config',
                    'dhcp_state': 'dhcp_state',
                    'dhcp_running': 'dhcp_running',
                    'dhcp_lease_ip': 'dhcp_lease_ip',
                    'dhcp_lease_mask': 'dhcp_lease_mask',
                    'dhcp_lease_gateway': 'dhcp_lease_gateway',
                    'dhcp_lease_server': 'dhcp_lease_server',
                    'dhcp_lease_expires': 'dhcp_lease_expires',
                    'dhcp_lease_subnet': 'dhcp_lease_subnet',
                    # v0.5.302 (IPv6 DHCP client): map v6 lease
                    # fields — without these entries in the mapping,
                    # start_dhcp_client's writes into the payload
                    # dict get silently dropped by update_device,
                    # and the UI keeps seeing an empty IPv6 column
                    # for DHCP-client devices.
                    'dhcp_lease_ip6': 'dhcp_lease_ip6',
                    'dhcp_lease_prefix6': 'dhcp_lease_prefix6',
                    'dhcp_lease_gateway6': 'dhcp_lease_gateway6',
                    'last_dhcp_check': 'last_dhcp_check',
                    'status': 'status',
                    # v0.5.193: `bgp_established` column exists in
                    # the `devices` schema (see CREATE TABLE ~L296);
                    # the old note here misread the schema and led
                    # `get_all_devices` to always report False.
                    'bgp_established': 'bgp_established',
                    'bgp_ipv4_established': 'bgp_ipv4_established',
                    'bgp_ipv6_established': 'bgp_ipv6_established',
                    'bgp_ipv4_state': 'bgp_ipv4_state',
                    'bgp_ipv6_state': 'bgp_ipv6_state',
                    'last_bgp_check': 'last_bgp_check',
                    'arp_ipv4_resolved': 'arp_ipv4_resolved',
                    'arp_ipv6_resolved': 'arp_ipv6_resolved',
                    'arp_gateway_resolved': 'arp_gateway_resolved',
                    'arp_status': 'arp_status',
                    'last_arp_check': 'last_arp_check',
                    'ospf_established': 'ospf_established',
                    'ospf_state': 'ospf_state',
                    'ospf_neighbors': 'ospf_neighbors',
                    'last_ospf_check': 'last_ospf_check',
                    'ospf_ipv4_running': 'ospf_ipv4_running',
                    'ospf_ipv6_running': 'ospf_ipv6_running',
                    'ospf_ipv4_established': 'ospf_ipv4_established',
                    'ospf_ipv6_established': 'ospf_ipv6_established',
                    'ospf_ipv4_uptime': 'ospf_ipv4_uptime',
                    'ospf_ipv6_uptime': 'ospf_ipv6_uptime',
                    'isis_running': 'isis_running',
                    'isis_established': 'isis_established',
                    'isis_state': 'isis_state',
                    'isis_neighbors': 'isis_neighbors',
                    'isis_areas': 'isis_areas',
                    'isis_system_id': 'isis_system_id',
                    'isis_net': 'isis_net',
                    'isis_uptime': 'isis_uptime',
                    'last_isis_check': 'last_isis_check',
                    'isis_manual_override': 'isis_manual_override',
                    'isis_manual_override_time': 'isis_manual_override_time',
                    'dhcp_left': 'dhcp_left',
                    # v0.5.217 (audit fix G): DHCP manual-override flag.
                    'dhcp_manual_override': 'dhcp_manual_override',
                    'dhcp_manual_override_time': 'dhcp_manual_override_time',
                    # v0.5.222: last DHCP-start error (dnsmasq stderr etc.)
                    'dhcp_last_error': 'dhcp_last_error',
                    'vxlan_config': 'vxlan_config',
                    'vxlan_state': 'vxlan_state',
                    'vxlan_interface': 'vxlan_interface',
                    'vxlan_enabled': 'vxlan_enabled',
                    'vxlan_last_error': 'vxlan_last_error',
                    'vxlan_updated_at': 'vxlan_updated_at',
                }
                
                for key, db_field in field_mapping.items():
                    if key in device_data:
                        if key == 'dhcp_config':
                            prepared = self._prepare_dhcp_config(device_data[key])
                            update_fields.append(f"{db_field} = ?")
                            update_values.append(json.dumps(prepared))
                        elif key in ['protocols', 'bgp_config', 'ospf_config', 'isis_config']:
                            update_fields.append(f"{db_field} = ?")
                            update_values.append(json.dumps(device_data[key]))
                        elif key == 'bgp_neighbors':
                            update_fields.append(f"{db_field} = ?")
                            update_values.append(json.dumps(device_data[key]) if device_data[key] else None)
                        elif key == 'vxlan_config':
                            prepared_vxlan = self._prepare_vxlan_config(device_data[key])
                            update_fields.append(f"{db_field} = ?")
                            update_values.append(json.dumps(prepared_vxlan))
                            if 'vxlan_enabled' not in device_data:
                                update_fields.append("vxlan_enabled = ?")
                                update_values.append(int(bool(prepared_vxlan)))
                            update_fields.append("vxlan_updated_at = ?")
                            update_values.append(datetime.now(timezone.utc).isoformat())
                        elif key == 'dhcp_running':
                            update_fields.append(f"{db_field} = ?")
                            update_values.append(int(bool(device_data[key])))
                        elif key == 'vxlan_enabled':
                            update_fields.append(f"{db_field} = ?")
                            update_values.append(int(bool(device_data[key])))
                        elif key in ['bgp_established', 'bgp_ipv4_established', 'bgp_ipv6_established', 
                                     'ospf_established', 'ospf_ipv4_established', 'ospf_ipv6_established',
                                     'ospf_ipv4_running', 'ospf_ipv6_running',
                                     'isis_running', 'isis_established',
                                     'arp_ipv4_resolved', 'arp_ipv6_resolved', 'arp_gateway_resolved']:
                            # Convert boolean fields to integers for SQLite
                            update_fields.append(f"{db_field} = ?")
                            update_values.append(int(bool(device_data[key])))
                        else:
                            update_fields.append(f"{db_field} = ?")
                            update_values.append(device_data[key])
                
                if not update_fields:
                    logger.warning(f"[DEVICE DB] No fields to update for device {device_id}")
                    return True
                
                # Add updated_at timestamp
                update_fields.append("updated_at = ?")
                update_values.append(datetime.now(timezone.utc).isoformat())
                update_values.append(device_id)
                
                # Execute update (inside the BEGIN IMMEDIATE opened
                # above — v0.5.399 P3).
                query = f"UPDATE devices SET {', '.join(update_fields)} WHERE device_id = ?"
                try:
                    conn.execute(query, update_values)
                    conn.execute("COMMIT")
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    raise

            logger.info(f"[DEVICE DB] Successfully updated device {device_id}")
            # Log device update event (outside the txn — see
            # add_device rationale above).
            self.log_device_event(device_id, "updated", device_data)
            return True

        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to update device {device_id}: {e}")
            return False
    
    def get_device(self, device_id: str, strict: bool = False) -> Optional[Dict[str, Any]]:
        """
        Get a device by ID.
        
        Args:
            device_id: Device ID to retrieve
            strict: raise when the read fails, so that None means "no such row"
            
        Returns:
            Dict containing device information or None if not found
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute("SELECT * FROM devices WHERE device_id = ?", (device_id,))
                row = cursor.fetchone()
                
                if row:
                    device = dict(row)
                    # Parse JSON fields
                    device['protocols'] = json.loads(device['protocols'] or '[]')
                    device['bgp_config'] = json.loads(device['bgp_config'] or '{}')
                    device['ospf_config'] = json.loads(device['ospf_config'] or '{}')
                    # Parse isis_config, handling double-encoded JSON if present
                    isis_config_raw = device.get('isis_config') or '{}'
                    try:
                        isis_config = json.loads(isis_config_raw)
                        # If still a string after parsing, it was double-encoded
                        if isinstance(isis_config, str):
                            isis_config = json.loads(isis_config)
                        device['isis_config'] = isis_config
                    except (json.JSONDecodeError, TypeError):
                        device['isis_config'] = {}
                    device['dhcp_config'] = self._prepare_dhcp_config(device.get('dhcp_config'))
                    device['dhcp_running'] = bool(device.get('dhcp_running'))
                    device['vxlan_config'] = self._prepare_vxlan_config(device.get('vxlan_config'))
                    device['vxlan_enabled'] = bool(device.get('vxlan_enabled'))
                    return device
                else:
                    return None
                    
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to get device {device_id}: {e}")
            if strict:
                raise
            return None
    
    def get_all_devices(self, status_filter: Optional[str] = None,
                        limit: int = 1000,
                        strict: bool = False) -> List[Dict[str, Any]]:
        """
        Get all devices, optionally filtered by status.

        Args:
            status_filter: Optional status to filter by
            limit: v0.5.399 (audit device-db P5, parallel of
                v0.5.398 O5 on streams). Hard cap on the number of
                rows returned. Pre-fix this method had no LIMIT and
                was called by every UI poll + devices_tab refresh
                loop; because it parses SIX JSON fields per row
                (protocols, bgp_config, ospf_config, isis_config,
                dhcp_config, vxlan_config) each poll was O(N * 6-JSON-parse).
                Combined with pre-P1 broken cleanup the device_stats /
                device_events tables also grew forever which compounded
                the load. Default 1000; callers that legitimately need
                everything (admin exports) can pass None or a bigger
                value.
            strict: raise when the database can't be read. Without it
                the answer is [], which looks like "no devices".

        Returns:
            List of device dictionaries
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row

                _limit_clause = ""
                if limit is not None and limit > 0:
                    _limit_clause = f" LIMIT {int(limit)}"
                if status_filter:
                    cursor = conn.execute(
                        f"SELECT * FROM devices WHERE status = ? "
                        f"ORDER BY created_at DESC{_limit_clause}",
                        (status_filter,),
                    )
                else:
                    cursor = conn.execute(
                        f"SELECT * FROM devices ORDER BY created_at DESC{_limit_clause}"
                    )
                
                devices = []
                for row in cursor.fetchall():
                    device = dict(row)
                    # Parse JSON fields
                    device['protocols'] = json.loads(device['protocols'] or '[]')
                    device['bgp_config'] = json.loads(device['bgp_config'] or '{}')
                    device['ospf_config'] = json.loads(device['ospf_config'] or '{}')
                    # Parse isis_config, handling double-encoded JSON if present
                    isis_config_raw = device.get('isis_config') or '{}'
                    try:
                        isis_config = json.loads(isis_config_raw)
                        # If still a string after parsing, it was double-encoded
                        if isinstance(isis_config, str):
                            isis_config = json.loads(isis_config)
                        device['isis_config'] = isis_config
                    except (json.JSONDecodeError, TypeError):
                        device['isis_config'] = {}
                    device['dhcp_config'] = self._prepare_dhcp_config(device.get('dhcp_config'))
                    device['dhcp_running'] = bool(device.get('dhcp_running'))
                    device['vxlan_config'] = self._prepare_vxlan_config(device.get('vxlan_config'))
                    device['vxlan_enabled'] = bool(device.get('vxlan_enabled'))
                    devices.append(device)
                
                return devices
                
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to get all devices: {e}")
            if strict:
                raise
            return []
    
    def get_devices_by_interface(self, interface: str, include_vlans: bool = True) -> List[Dict[str, Any]]:
        """
        Get all devices associated with an interface.
        
        Args:
            interface: Base interface name (e.g., "ens4np0")
            include_vlans: If True, also match devices on VLAN interfaces of this base interface
            
        Returns:
            List of device dictionaries matching the interface
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                
                # Build query to match devices
                # Match if device interface equals the base interface
                # Or if device is on a VLAN of this interface (vlanXX@interface or vlanXX where parent is interface)
                conditions = ["interface = ?", "server_interface LIKE ?"]
                params = [interface, f"%{interface}%"]
                
                if include_vlans:
                    # Also match VLAN interfaces: vlanXX@interface format
                    conditions.append("interface LIKE ?")
                    params.append(f"vlan%@{interface}")
                
                query = f"SELECT * FROM devices WHERE {' OR '.join(conditions)} ORDER BY created_at DESC"
                logger.info(f"[DEVICE DB] get_devices_by_interface: interface={interface}, include_vlans={include_vlans}")
                logger.info(f"[DEVICE DB] Query: {query}")
                logger.info(f"[DEVICE DB] Params: {params}")
                cursor = conn.execute(query, params)
                
                devices = []
                for row in cursor.fetchall():
                    device = dict(row)
                    # LIKE finds "eth10" for eth1 too, and a reset of eth1
                    # removes every device that is returned here. The label
                    # can be "TG 0 - Port: eth1" or "vlan5@eth1".
                    names = [device.get('interface') or ""]
                    if include_vlans:
                        names.append(names[0].rpartition("@")[2])
                    names += re.split(r"[\s:@]+",
                                      device.get('server_interface') or "")
                    if interface not in names:
                        continue
                    # Parse JSON fields
                    device['protocols'] = json.loads(device['protocols'] or '[]')
                    device['bgp_config'] = json.loads(device['bgp_config'] or '{}')
                    device['ospf_config'] = json.loads(device['ospf_config'] or '{}')
                    # Parse isis_config, handling double-encoded JSON if present
                    isis_config_raw = device.get('isis_config') or '{}'
                    try:
                        isis_config = json.loads(isis_config_raw)
                        if isinstance(isis_config, str):
                            isis_config = json.loads(isis_config)
                        device['isis_config'] = isis_config
                    except (json.JSONDecodeError, TypeError):
                        device['isis_config'] = {}
                    device['dhcp_config'] = self._prepare_dhcp_config(device.get('dhcp_config'))
                    device['dhcp_running'] = bool(device.get('dhcp_running'))
                    device['vxlan_config'] = self._prepare_vxlan_config(device.get('vxlan_config'))
                    device['vxlan_enabled'] = bool(device.get('vxlan_enabled'))
                    devices.append(device)

                return devices

        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to get devices by interface {interface}: {e}")
            return []
    
    def remove_device(self, device_id: str) -> bool:
        """
        Remove a device from the database.
        
        Args:
            device_id: Device ID to remove
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            conn = sqlite3.connect(self.db_path)
            try:
                # Enable foreign keys for cascade deletion (must be set for each connection)
                conn.execute("PRAGMA foreign_keys = ON")
                
                # Verify foreign keys are enabled
                cursor = conn.execute("PRAGMA foreign_keys")
                fk_enabled = cursor.fetchone()[0]
                if not fk_enabled:
                    logger.warning(f"[DEVICE DB] Foreign keys not enabled for device removal {device_id}, enabling manually")
                    conn.execute("PRAGMA foreign_keys = ON")
                
                # Check if device exists
                cursor = conn.execute("SELECT device_id, device_name FROM devices WHERE device_id = ?", (device_id,))
                device_row = cursor.fetchone()
                if not device_row:
                    logger.warning(f"[DEVICE DB] Device {device_id} not found for removal")
                    conn.close()
                    return True  # Consider it successful if already removed
                
                device_name = device_row[1] if len(device_row) > 1 else "Unknown"
                logger.info(f"[DEVICE DB] Removing device {device_id} ({device_name}) from database")
                
                # Log removal event to the FK-free archive table so
                # it survives the cascade-delete below.
                # v0.5.266 (audit DB-F4): pre-fix this called
                # `log_device_event(...)` which writes to
                # `device_events`; that table has ON DELETE CASCADE,
                # so the very next `DELETE FROM devices` purged the
                # event too. Audit trail lost the "removed" event
                # entirely. Write to `device_events_archive` instead
                # — same connection so it commits atomically with
                # the DELETE.
                try:
                    conn.execute(
                        "INSERT INTO device_events_archive "
                        "(device_id, device_name, event_type, event_data) "
                        "VALUES (?, ?, ?, ?)",
                        (device_id, device_name, "removed",
                         json.dumps({"device_id": device_id, "device_name": device_name})),
                    )
                except Exception as log_error:
                    logger.warning(f"[DEVICE DB] Failed to archive removal event: {log_error}")
                    # Continue with removal even if logging fails

                # Delete device (cascade will handle related records)
                cursor = conn.execute("DELETE FROM devices WHERE device_id = ?", (device_id,))
                rows_deleted = cursor.rowcount
                
                if rows_deleted == 0:
                    logger.warning(f"[DEVICE DB] No rows deleted for device {device_id}")
                    conn.rollback()
                    conn.close()
                    return False
                
                # v0.5.372 (audit device-db-rollback-after-commit):
                # verify BEFORE commit so a still-present row can
                # actually be rolled back. Pre-fix the sequence was
                # commit → verify → rollback-if-present, but rollback
                # after commit is a no-op — the DELETE had already
                # landed on disk. The function then returned False
                # (looked like a safe abort) while data was gone,
                # confusing every caller.
                cursor = conn.execute(
                    "SELECT device_id FROM devices WHERE device_id = ?",
                    (device_id,),
                )
                if cursor.fetchone():
                    # DELETE didn't take effect within this txn —
                    # e.g. FK constraint blocked cascade, or another
                    # writer re-inserted concurrently. Rollback IS
                    # meaningful here because we haven't committed.
                    logger.error(
                        f"[DEVICE DB] Device {device_id} still present "
                        f"in verify — rolling back before commit"
                    )
                    conn.rollback()
                    conn.close()
                    return False

                # Verification passed → commit. Rollback path above
                # already returned; from here the write IS durable.
                conn.commit()

                logger.info(
                    f"[DEVICE DB] Successfully removed device "
                    f"{device_id} ({device_name}) - {rows_deleted} row(s) deleted"
                )
                conn.close()

                # v0.5.381 (audit monitor U1): purge per-device
                # caches on the sibling monitors. Each monitor
                # module exposes `on_device_deleted(device_id)`
                # which drops the entry from its
                # `_LAST_*_STATE_LOGGED` and per-device write-lock
                # dicts. Best-effort: import + call failures are
                # logged at DEBUG and do NOT roll back the delete
                # (the DB delete already committed above; monitors
                # are downstream observers).
                for _mod_name in (
                    "utils.arp_monitor",
                    "utils.bgp_monitor",
                    "utils.ospf_monitor",
                    "utils.isis_monitor",
                    "utils.dhcp_monitor",
                ):
                    try:
                        import importlib
                        _mod = importlib.import_module(_mod_name)
                        _hook = getattr(_mod, "on_device_deleted", None)
                        if callable(_hook):
                            _hook(device_id)
                    except Exception as _hook_exc:
                        logger.debug(
                            f"[DEVICE DB] Monitor cleanup hook "
                            f"{_mod_name}.on_device_deleted "
                            f"skipped for {device_id}: {_hook_exc}"
                        )
                return True
                
            except Exception as e:
                conn.rollback()
                conn.close()
                raise e
                
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to remove device {device_id}: {e}")
            import traceback
            logger.error(f"[DEVICE DB] Traceback: {traceback.format_exc()}")
            return False
    
    def update_device_status(self, device_id: str, status: str) -> bool:
        """
        Update device status.

        Args:
            device_id: Device ID
            status: New status (Running, Stopped, etc.)

        Returns:
            bool: True if a row was updated, False if the device_id
            was not found. v0.5.399 (audit device-db P2): pre-fix
            this returned True unconditionally on commit — a typo
            device_id logged "Updated device X status to Stopped"
            and returned True with no way for the caller to know
            nothing happened.
        """
        # v0.5.399 (audit device-db P2): when transitioning to a
        # non-Running status, also CLEAR the live-state fields.
        # Pre-fix, this UPDATE only touched `status` + `updated_at`,
        # so setting status='Stopped' left bgp_established=1,
        # ospf_established=1, isis_established=1, dhcp_running=1,
        # arp_ipv4_resolved=1 etc. at their last live values. Every
        # UI card and get_all_devices consumer then rendered a
        # "Stopped" device with BGP Established / OSPF Adjacent /
        # DHCP lease active — same "DB lies" class as v0.5.396 M3
        # and v0.5.398 O2 (stop_stream leaving live rates). Only
        # clear when moving OUT of Running; the Running→Running
        # path (e.g. monitor healthchecks) is unchanged.
        try:
            now = datetime.now(timezone.utc).isoformat()
            _clear_live = str(status).lower() != "running"
            with sqlite3.connect(self.db_path) as conn:
                if _clear_live:
                    cursor = conn.execute("""
                        UPDATE devices SET
                            status = ?,
                            updated_at = ?,
                            bgp_established = 0,
                            bgp_ipv4_state = NULL,
                            bgp_ipv6_state = NULL,
                            ospf_established = 0,
                            ospf_state = NULL,
                            isis_running = 0,
                            isis_established = 0,
                            dhcp_running = 0,
                            dhcp_state = NULL,
                            arp_ipv4_resolved = 0,
                            arp_ipv6_resolved = 0
                        WHERE device_id = ?
                    """, (status, now, device_id))
                else:
                    cursor = conn.execute("""
                        UPDATE devices
                        SET status = ?, updated_at = ?
                        WHERE device_id = ?
                    """, (status, now, device_id))
                _rc = cursor.rowcount
                conn.commit()

                if _rc == 0:
                    logger.warning(
                        f"[DEVICE DB] update_device_status: no row "
                        f"matched device_id={device_id} — "
                        f"already-deleted or typo id"
                    )
                    return False
                logger.info(f"[DEVICE DB] Updated device {device_id} status to {status} (rowcount={_rc}, cleared_live={_clear_live})")
                return True

        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to update device {device_id} status: {e}")
            return False
    
    def update_arp_status(self, device_id: str, arp_results: Dict[str, Any]) -> bool:
        """
        Update device ARP status.
        
        Args:
            device_id: Device ID
            arp_results: Dictionary containing ARP resolution results
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("""
                    UPDATE devices 
                    SET arp_status = ?, 
                        arp_ipv4_resolved = ?, 
                        arp_ipv6_resolved = ?, 
                        arp_gateway_resolved = ?,
                        last_arp_check = ?,
                        updated_at = ?
                    WHERE device_id = ?
                """, (
                    arp_results.get('overall_status', 'Unknown'),
                    arp_results.get('ipv4_resolved', False),
                    arp_results.get('ipv6_resolved', False),
                    arp_results.get('gateway_resolved', False),
                    datetime.now(timezone.utc).isoformat(),
                    datetime.now(timezone.utc).isoformat(),
                    device_id
                ))
                conn.commit()
                
                # Log ARP check event
                self.log_device_event(device_id, "arp_check", arp_results)
                
                return True
                
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to update ARP status for device {device_id}: {e}")
            return False
    
    def update_bgp_status(self, device_id: str, bgp_results: Dict[str, Any]) -> bool:
        """
        Update device BGP status.
        
        Args:
            device_id: Device ID
            bgp_results: Dictionary containing BGP status results
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("""
                    UPDATE devices 
                    SET bgp_established = ?, 
                        last_bgp_check = ?,
                        updated_at = ?
                    WHERE device_id = ?
                """, (
                    bgp_results.get('bgp_established', False),
                    datetime.now(timezone.utc).isoformat(),
                    datetime.now(timezone.utc).isoformat(),
                    device_id
                ))
                conn.commit()
                
                # Log BGP status event
                self.log_device_event(device_id, "bgp_status_check", bgp_results)
                
                return True
                
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to update BGP status for device {device_id}: {e}")
            return False
    
    def update_device_statistics(self, device_id: str, stats_data: Dict[str, Any]) -> bool:
        """
        Update device statistics.
        
        Args:
            device_id: Device ID
            stats_data: Dictionary containing statistics data
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                # Check if statistics record exists
                cursor = conn.execute("SELECT device_id FROM device_stats WHERE device_id = ?", (device_id,))
                if cursor.fetchone():
                    # Update existing record (now also includes ISIS fields)
                    conn.execute("""
                        UPDATE device_stats 
                        SET arp_resolved = ?, 
                            bgp_established = ?, 
                            bgp_ipv4_established = ?,
                            bgp_ipv6_established = ?,
                            bgp_ipv4_state = ?,
                            bgp_ipv6_state = ?,
                            ospf_established = ?,
                            ospf_state = ?,
                            ospf_neighbors = ?,
                            ospf_adjacent = ?, 
                            ping_success = ?,
                            arp_ipv4_resolved = ?,
                            arp_ipv6_resolved = ?,
                            arp_gateway_resolved = ?,
                            last_bgp_check = ?,
                            last_ospf_check = ?,
                            last_ping_check = ?,
                            isis_running = ?,
                            isis_established = ?,
                            isis_state = ?,
                            isis_neighbors = ?,
                            isis_areas = ?,
                            isis_system_id = ?,
                            isis_net = ?,
                            isis_uptime = ?,
                            last_isis_check = ?,
                            timestamp = ?
                        WHERE device_id = ?
                    """, (
                        stats_data.get('arp_resolved', False),
                        stats_data.get('bgp_established', False),
                        stats_data.get('bgp_ipv4_established', False),
                        stats_data.get('bgp_ipv6_established', False),
                        stats_data.get('bgp_ipv4_state', 'Unknown'),
                        stats_data.get('bgp_ipv6_state', 'Unknown'),
                        stats_data.get('ospf_established', False),
                        stats_data.get('ospf_state', 'Unknown'),
                        stats_data.get('ospf_neighbors'),
                        stats_data.get('ospf_adjacent', False),
                        stats_data.get('ping_success', False),
                        stats_data.get('arp_ipv4_resolved', False),
                        stats_data.get('arp_ipv6_resolved', False),
                        stats_data.get('arp_gateway_resolved', False),
                        stats_data.get('last_bgp_check'),
                        stats_data.get('last_ospf_check'),
                        stats_data.get('last_ping_check'),
                        # ISIS fields
                        stats_data.get('isis_running'),
                        stats_data.get('isis_established'),
                        stats_data.get('isis_state'),
                        stats_data.get('isis_neighbors'),
                        stats_data.get('isis_areas'),
                        stats_data.get('isis_system_id'),
                        stats_data.get('isis_net'),
                        stats_data.get('isis_uptime'),
                        stats_data.get('last_isis_check'),
                        datetime.now(timezone.utc).isoformat(),
                        device_id
                    ))
                else:
                    # Insert new record (now also includes ISIS fields)
                    conn.execute("""
                        INSERT INTO device_stats (
                            device_id, arp_resolved, bgp_established, bgp_ipv4_established, bgp_ipv6_established, 
                            bgp_ipv4_state, bgp_ipv6_state, ospf_established, ospf_state, ospf_neighbors, ospf_adjacent, ping_success,
                            arp_ipv4_resolved, arp_ipv6_resolved, arp_gateway_resolved,
                            last_bgp_check, last_ospf_check, last_ping_check,
                            isis_running, isis_established, isis_state, isis_neighbors, isis_areas, isis_system_id, isis_net, isis_uptime, last_isis_check,
                            timestamp
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        device_id,
                        stats_data.get('arp_resolved', False),
                        stats_data.get('bgp_established', False),
                        stats_data.get('bgp_ipv4_established', False),
                        stats_data.get('bgp_ipv6_established', False),
                        stats_data.get('bgp_ipv4_state', 'Unknown'),
                        stats_data.get('bgp_ipv6_state', 'Unknown'),
                        stats_data.get('ospf_established', False),
                        stats_data.get('ospf_state', 'Unknown'),
                        stats_data.get('ospf_neighbors'),
                        stats_data.get('ospf_adjacent', False),
                        stats_data.get('ping_success', False),
                        stats_data.get('arp_ipv4_resolved', False),
                        stats_data.get('arp_ipv6_resolved', False),
                        stats_data.get('arp_gateway_resolved', False),
                        stats_data.get('last_bgp_check'),
                        stats_data.get('last_ospf_check'),
                        stats_data.get('last_ping_check'),
                        # ISIS fields
                        stats_data.get('isis_running'),
                        stats_data.get('isis_established'),
                        stats_data.get('isis_state'),
                        stats_data.get('isis_neighbors'),
                        stats_data.get('isis_areas'),
                        stats_data.get('isis_system_id'),
                        stats_data.get('isis_net'),
                        stats_data.get('isis_uptime'),
                        stats_data.get('last_isis_check'),
                        datetime.now(timezone.utc).isoformat()
                    ))
                
                conn.commit()
                return True
                
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to update device statistics for device {device_id}: {e}")
            return False
    
    def log_device_event(self, device_id: str, event_type: str, event_data: Dict[str, Any]) -> bool:
        """
        Log a device event.
        
        Args:
            device_id: Device ID
            event_type: Type of event (created, updated, removed, arp_check, etc.)
            event_data: Event data dictionary
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("""
                    INSERT INTO device_events (device_id, event_type, event_data, timestamp)
                    VALUES (?, ?, ?, ?)
                """, (device_id, event_type, json.dumps(event_data), datetime.now(timezone.utc).isoformat()))
                conn.commit()
                
                logger.debug(f"[DEVICE DB] Logged event {event_type} for device {device_id}")
                return True
                
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to log event for device {device_id}: {e}")
            return False
    
    def get_device_events(self, device_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        """
        Get device events.
        
        Args:
            device_id: Device ID
            limit: Maximum number of events to return
            
        Returns:
            List of event dictionaries
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute("""
                    SELECT * FROM device_events 
                    WHERE device_id = ? 
                    ORDER BY timestamp DESC 
                    LIMIT ?
                """, (device_id, limit))
                
                events = []
                for row in cursor.fetchall():
                    event = dict(row)
                    event['event_data'] = json.loads(event['event_data'] or '{}')
                    events.append(event)
                
                return events
                
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to get events for device {device_id}: {e}")
            return []

    # ----- per-protocol state history --------------------------------------
    #
    # Distinct from `device_events` (free-form ad-hoc log lines) — this is a
    # narrow protocol-state timeline: rows are only written when a monitor
    # observes a STATE CHANGE for that (device_id, protocol). Lets the GUI
    # show "BGP went Established → Active at 12:03" without grovelling
    # through the full event log.

    def add_state_transition(
        self,
        device_id: str,
        protocol: str,
        state: str,
        detail: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Record a (device_id, protocol) state transition.

        De-dup against the most-recent row: if the previous state for this
        device+protocol pair already equals `state`, this call is a no-op.
        Monitors can therefore call us every poll without bloating the
        table.

        Returns True iff a row was inserted.
        """
        if not device_id or not protocol or state is None:
            return False
        try:
            with sqlite3.connect(self.db_path) as conn:
                cur = conn.execute(
                    """
                    SELECT state FROM device_state_history
                    WHERE device_id = ? AND protocol = ?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (device_id, protocol),
                )
                row = cur.fetchone()
                if row and row[0] == state:
                    return False  # unchanged — skip
                conn.execute(
                    """
                    INSERT INTO device_state_history
                        (device_id, protocol, state, detail, timestamp)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        device_id,
                        protocol,
                        state,
                        json.dumps(detail) if detail is not None else None,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
                conn.commit()
                logger.debug(
                    f"[DEVICE DB] state {protocol}={state} for {device_id}"
                )
            # Publish the transition to any SSE subscribers so the GUI
            # can live-refresh without polling. Import inside the try
            # so the DB module stays usable in test environments where
            # the event_bus module hasn't been imported yet. Best-effort
            # — a publish failure must not break the canonical INSERT.
            try:
                from utils.event_bus import publish as _publish_event
                _publish_event("state_transition", {
                    "device_id": device_id,
                    "protocol": protocol,
                    "state": state,
                    "detail": detail,
                })
            except Exception:
                pass
            return True
        except Exception as e:
            logger.error(
                f"[DEVICE DB] Failed to record state transition "
                f"{protocol}={state} for {device_id}: {e}"
            )
            return False

    def get_state_history(
        self,
        device_id: str,
        protocol: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Return state-transition rows for a device, newest first.

        If `protocol` is provided, results are filtered to that protocol;
        otherwise rows for every protocol are interleaved by timestamp.
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                if protocol:
                    cur = conn.execute(
                        """
                        SELECT * FROM device_state_history
                        WHERE device_id = ? AND protocol = ?
                        ORDER BY id DESC LIMIT ?
                        """,
                        (device_id, protocol, int(limit)),
                    )
                else:
                    cur = conn.execute(
                        """
                        SELECT * FROM device_state_history
                        WHERE device_id = ?
                        ORDER BY id DESC LIMIT ?
                        """,
                        (device_id, int(limit)),
                    )
                rows = []
                for r in cur.fetchall():
                    row = dict(r)
                    if row.get("detail"):
                        try:
                            row["detail"] = json.loads(row["detail"])
                        except Exception:
                            pass
                    rows.append(row)
                return rows
        except Exception as e:
            logger.error(
                f"[DEVICE DB] Failed to read state history for {device_id}: {e}"
            )
            return []

    def get_device_statistics(self, device_id: str, hours: int = 24) -> List[Dict[str, Any]]:
        """
        Get device statistics for the last N hours.
        
        Args:
            device_id: Device ID
            hours: Number of hours to look back
            
        Returns:
            List of statistics dictionaries
        """
        # v0.5.399 (audit device-db P4): read-side manifestation of
        # the P1 datetime format-compare bug. Pre-fix, `datetime('now',
        # '-N hours')` yields space-separated cutoff that compares
        # LESS than any ISO-'T' stored timestamp, so `timestamp >=
        # cutoff` matched ALL rows regardless of age. Wait — actually
        # the read-side symptom is different: for the >= direction,
        # ISO 'T' > space means ALL ISO rows compare >= space cutoff,
        # so the query looks like it works but the age filter is
        # ineffective (returns everything, not last N hours). Either
        # way the filter is broken. Fix: ISO cutoff computed in
        # Python so both sides use the same format.
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(hours=hours)).isoformat()
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute("""
                    SELECT * FROM device_stats
                    WHERE device_id = ?
                    AND timestamp >= ?
                    ORDER BY timestamp DESC
                """, (device_id, cutoff))

                stats = []
                for row in cursor.fetchall():
                    stats.append(dict(row))

                return stats

        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to get statistics for device {device_id}: {e}")
            return []
    
    def backup_database(self) -> bool:
        """
        Create a backup of the database.

        v0.5.266 (audit DB-F6): use SQLite's online-backup API
        (`sqlite3.Connection.backup()`) instead of `shutil.copy2`.
        The pre-fix naked file copy missed the WAL sidecar entirely
        — a live database in WAL mode holds recent writes in a
        `-wal` file until checkpoint, and copying only the main
        `.db` file captured a snapshot missing every uncommitted
        write plus potentially a torn page from a concurrent
        writer. Restore then replayed an inconsistent state:
        recent device rows, stream registrations, DHCP leases all
        missing. `.backup()` uses SQLite's own coordination (page
        locks, checkpoint) to produce a consistent snapshot.
        Also: rotate the backup to `<path>.YYYYMMDDHHMMSS` so
        a bad backup doesn't destroy the previous good one, and
        keep a stable `.backup` symlink to the newest.

        Returns:
            bool: True if successful, False otherwise
        """
        try:
            if not os.path.exists(self.db_path):
                logger.warning("[DEVICE DB] Database file does not exist for backup")
                return False

            # Rotate: write to a timestamped file first so a partial
            # backup can't clobber the previous good one.
            _ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
            _dated = f"{self.backup_path}.{_ts}"

            _src = sqlite3.connect(self.db_path)
            try:
                _dst = sqlite3.connect(_dated)
                try:
                    with _dst:
                        _src.backup(_dst)
                finally:
                    _dst.close()
            finally:
                _src.close()

            # Point the stable `.backup` path at the newest snapshot
            # for backward-compatible callers of `restore_database`.
            try:
                if os.path.exists(self.backup_path) or os.path.islink(self.backup_path):
                    os.remove(self.backup_path)
                # Prefer a hardlink (survives even if symlink support
                # is disabled by the filesystem); fall back to copy.
                try:
                    os.link(_dated, self.backup_path)
                except (OSError, NotImplementedError):
                    shutil.copy2(_dated, self.backup_path)
            except Exception as _link_exc:
                logger.debug(f"[DEVICE DB] backup pointer update failed: {_link_exc}")

            logger.info(f"[DEVICE DB] Database backed up to {_dated} (pointer: {self.backup_path})")
            return True

        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to backup database: {e}")
            return False
    
    def restore_database(self) -> bool:
        """
        Restore database from backup.

        The threads of the server read and write the database all the time,
        so nothing here replaces or deletes a file: SQLite's own backup
        function (sqlite3.Connection.backup) writes the content into the
        open database, in one transaction. The -wal and -shm files belong to
        SQLite. Deleting them by name (v0.5.375) threw the restored rows
        away, and the server went on with disk I/O errors.

        The backup is first copied to the side, checked, and given the
        columns that were added since it was made. What the database holds
        now is kept in ``<db>.before-restore.<time>``.

        Returns:
            bool: True if successful, False otherwise. ``restore_note`` says
            where the former content is, or what went wrong.
        """
        if not os.path.exists(self.backup_path):
            logger.warning("[DEVICE DB] Backup file does not exist for restore")
            self.restore_note = "There is no backup yet."
            return False
        try:
            with _RESTORE_LOCK, tempfile.TemporaryDirectory(
                    prefix=".restore-",
                    dir=os.path.dirname(os.path.abspath(self.db_path))) as tmp:
                checked = os.path.join(tmp, "database.db")
                self._copy_database(self.backup_path, checked)
                self._make_ready_to_restore(checked)
                expected = self._device_ids(checked)

                now = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
                kept = f"{self.db_path}.before-restore.{now}"
                self._copy_database(self.db_path, kept)
                self._copy_database(checked, self.db_path)

                missing = expected - self._device_ids(self.db_path)
                if missing:
                    raise sqlite3.DatabaseError(
                        f"{len(missing)} of {len(expected)} devices are not "
                        f"there afterwards")
            self.restore_note = f"What it held before is in {kept}."
            logger.info(
                f"[DEVICE DB] Database restored from {self.backup_path}: "
                f"{len(expected)} devices. {self.restore_note}")
            return True
        except Exception as e:
            self.restore_note = str(e)
            logger.error(f"[DEVICE DB] Failed to restore database: {e}")
            return False

    @staticmethod
    def _copy_database(source: str, target: str):
        """Write the content of one database file into another one, which may
        be in use."""
        with contextlib.closing(sqlite3.connect(source)) as src_conn, \
                contextlib.closing(sqlite3.connect(target)) as dst_conn:
            src_conn.backup(dst_conn)

    @staticmethod
    def _device_ids(path: str) -> set:
        with contextlib.closing(sqlite3.connect(path)) as conn:
            return {row[0] for row in
                    conn.execute("SELECT device_id FROM devices")}

    @staticmethod
    def _make_ready_to_restore(path: str):
        """Raise unless this is a whole database with devices, then add what
        a newer netgen expects in it."""
        with contextlib.closing(sqlite3.connect(path)) as conn:
            result = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if result != "ok":
                raise sqlite3.DatabaseError(f"the backup is damaged: {result}")
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE "
                                "type='table' AND name='devices'").fetchone():
                raise sqlite3.DatabaseError(
                    "the backup holds no list of devices")
        from utils.stream_database import StreamDatabase
        DeviceDatabase(path)
        StreamDatabase(path)
        with _MIGRATIONS_LOCK:
            # A migration that failed has taken its mark away again.
            whole = path in _MIGRATIONS_APPLIED_FOR_PATHS
            _MIGRATIONS_APPLIED_FOR_PATHS.discard(path)
        if not whole:
            raise sqlite3.DatabaseError(
                "the backup is of an older version and could not be updated")

    def get_database_info(self) -> Dict[str, Any]:
        """
        Get database information and statistics.
        
        Returns:
            Dictionary containing database information
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                
                # Get device count by status
                cursor = conn.execute("""
                    SELECT status, COUNT(*) as count 
                    FROM devices 
                    GROUP BY status
                """)
                status_counts = {row['status']: row['count'] for row in cursor.fetchall()}
                
                # Get total device count
                cursor = conn.execute("SELECT COUNT(*) as total FROM devices")
                total_devices = cursor.fetchone()['total']
                
                # Get recent events count.
                # v0.5.399 (audit device-db P4): sibling of the
                # cleanup / get_device_statistics format-compare bug.
                # Pre-fix, this returned 0 or ALL events depending on
                # the compare direction — never actually "last 24h".
                _recent_cutoff = (datetime.now(timezone.utc)
                                  - timedelta(hours=24)).isoformat()
                cursor = conn.execute("""
                    SELECT COUNT(*) as count
                    FROM device_events
                    WHERE timestamp >= ?
                """, (_recent_cutoff,))
                recent_events = cursor.fetchone()['count']
                
                # Get database file size
                db_size = os.path.getsize(self.db_path) if os.path.exists(self.db_path) else 0
                
                return {
                    'total_devices': total_devices,
                    'status_counts': status_counts,
                    'recent_events_24h': recent_events,
                    'database_size_bytes': db_size,
                    'database_path': self.db_path,
                    'backup_path': self.backup_path,
                    'backup_exists': os.path.exists(self.backup_path)
                }
                
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to get database info: {e}")
            return {}
    
    def cleanup_old_data(self, days: int = 30) -> bool:
        """
        Clean up old statistics and events data.
        
        Args:
            days: Number of days to keep data
            
        Returns:
            bool: True if successful, False otherwise
        """
        # v0.5.399 (audit device-db P1): parallel of stream_database
        # v0.5.398 O1 — dead cleanup. Rows are inserted via
        # `datetime.now(timezone.utc).isoformat()` (ISO 'T'-separated,
        # e.g. "2026-09-21T15:30:00.123+00:00"). Cutoffs used SQLite
        # `datetime('now', '-N days')` (space-separated,
        # "2026-09-14 15:30:00"). Under SQLite's default TEXT
        # collation 'T' (0x54) > space (0x20) at position 10, so
        # `WHERE timestamp < cutoff` matched ZERO rows for BOTH
        # queries. `device_stats` grew ~1 row/device/poll forever
        # and `device_events` ~3-5 rows/device/poll — on srv06's
        # weeks-long uptime these tables ballooned silently. Fix:
        # compute cutoff in Python as ISO string so both sides of
        # the compare use the same format. Also switched from unsafe
        # `.format(days)` string interpolation to a bound `?` parameter.
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(days=days)).isoformat()
        try:
            with sqlite3.connect(self.db_path) as conn:
                # Clean up old statistics
                cursor = conn.execute("""
                    DELETE FROM device_stats
                    WHERE timestamp < ?
                """, (cutoff,))
                stats_deleted = cursor.rowcount

                # Clean up old events (keep more recent events)
                cursor = conn.execute("""
                    DELETE FROM device_events
                    WHERE timestamp < ?
                """, (cutoff,))
                events_deleted = cursor.rowcount

                conn.commit()

                if stats_deleted or events_deleted:
                    logger.info(f"[DEVICE DB] Cleaned up {stats_deleted} old statistics and {events_deleted} old events (cutoff={cutoff})")
                return True

        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to cleanup old data: {e}")
            return False
    
    # BGP Route Pool Management Methods
    
    def add_route_pool(self, pool_data: Dict[str, Any]) -> bool:
        """
        Add a new BGP route pool to the database.
        
        Args:
            pool_data: Dictionary containing pool information
                - name: Pool name (required)
                - subnet: Network subnet (required)
                - route_count: Number of routes to generate (required)
                - first_host_ip: First host IP (optional)
                - last_host_ip: Last host IP (optional)
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            pool_name = pool_data.get("name")
            if not pool_name:
                logger.error("[DEVICE DB] Cannot add route pool without name")
                return False
            
            with sqlite3.connect(self.db_path) as conn:
                # Check if pool already exists
                cursor = conn.execute("SELECT id FROM route_pools WHERE pool_name = ?", (pool_name,))
                if cursor.fetchone():
                    logger.warning(f"[DEVICE DB] Route pool '{pool_name}' already exists, updating instead")
                    return self.update_route_pool(pool_name, pool_data)
                
                # Determine address family from subnet
                subnet = pool_data.get("subnet", "")
                address_family = self._detect_address_family(subnet)
                
                # Prepare pool data
                pool_info = {
                    'pool_name': pool_name,
                    'subnet': subnet,
                    'address_family': address_family,
                    'route_count': pool_data.get("route_count", 1),
                    'first_host_ip': pool_data.get("first_host_ip", ""),
                    'last_host_ip': pool_data.get("last_host_ip", ""),
                    'increment_type': pool_data.get("increment_type", "host"),
                    'created_at': datetime.now(timezone.utc).isoformat(),
                    'updated_at': datetime.now(timezone.utc).isoformat()
                }
                
                # Insert pool
                conn.execute("""
                    INSERT INTO route_pools (
                        pool_name, subnet, address_family, route_count, first_host_ip, last_host_ip, increment_type, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, tuple(pool_info.values()))
                
                conn.commit()
                logger.info(f"[DEVICE DB] Successfully added route pool '{pool_name}'")
                return True
                
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to add route pool '{pool_name}': {e}")
            return False
    
    def update_route_pool(self, pool_name: str, pool_data: Dict[str, Any]) -> bool:
        """
        Update an existing BGP route pool in the database.
        
        Args:
            pool_name: Pool name to update
            pool_data: Dictionary containing updated pool information
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                # Check if pool exists
                cursor = conn.execute("SELECT id FROM route_pools WHERE pool_name = ?", (pool_name,))
                if not cursor.fetchone():
                    logger.warning(f"[DEVICE DB] Route pool '{pool_name}' not found for update, creating new")
                    return self.add_route_pool(pool_data)
                
                # Prepare update data
                update_fields = []
                update_values = []
                
                # Map pool_data to database fields
                field_mapping = {
                    'subnet': 'subnet',
                    'route_count': 'route_count',
                    'first_host_ip': 'first_host_ip',
                    'last_host_ip': 'last_host_ip',
                    'increment_type': 'increment_type'
                }
                
                # If subnet is being updated, also update address_family
                if 'subnet' in pool_data:
                    subnet = pool_data['subnet']
                    address_family = self._detect_address_family(subnet)
                    update_fields.append("address_family = ?")
                    update_values.append(address_family)
                
                for key, db_field in field_mapping.items():
                    if key in pool_data:
                        update_fields.append(f"{db_field} = ?")
                        update_values.append(pool_data[key])
                
                if not update_fields:
                    logger.warning(f"[DEVICE DB] No fields to update for route pool '{pool_name}'")
                    return True
                
                # Add updated_at timestamp
                update_fields.append("updated_at = ?")
                update_values.append(datetime.now(timezone.utc).isoformat())
                update_values.append(pool_name)
                
                # Execute update
                query = f"UPDATE route_pools SET {', '.join(update_fields)} WHERE pool_name = ?"
                conn.execute(query, update_values)
                conn.commit()
                
                logger.info(f"[DEVICE DB] Successfully updated route pool '{pool_name}'")
                return True
                
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to update route pool '{pool_name}': {e}")
            return False
    
    def get_route_pool(self, pool_name: str) -> Optional[Dict[str, Any]]:
        """
        Get a route pool by name.
        
        Args:
            pool_name: Pool name to retrieve
            
        Returns:
            Dict containing pool information or None if not found
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute("SELECT * FROM route_pools WHERE pool_name = ?", (pool_name,))
                row = cursor.fetchone()
                
                if row:
                    return dict(row)
                else:
                    return None
                    
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to get route pool '{pool_name}': {e}")
            return None
    
    def get_all_route_pools(self) -> List[Dict[str, Any]]:
        """
        Get all BGP route pools.
        
        Returns:
            List of pool dictionaries
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute("SELECT * FROM route_pools ORDER BY created_at DESC")
                
                pools = []
                for row in cursor.fetchall():
                    pools.append(dict(row))
                
                return pools
                
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to get all route pools: {e}")
            return []
    
    def remove_route_pool(self, pool_name: str) -> bool:
        """
        Remove a BGP route pool from the database.
        
        Args:
            pool_name: Pool name to remove
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            # v0.5.375 (audit db-foreign-keys-off): use _connect_fk_on
            # so device_route_pools rows referencing this pool_name
            # actually cascade-delete. Pre-fix vanilla sqlite3.connect
            # left FKs OFF → child rows became permanent orphans.
            with self._connect_fk_on() as conn:
                # Check if pool exists
                cursor = conn.execute("SELECT id FROM route_pools WHERE pool_name = ?", (pool_name,))
                if not cursor.fetchone():
                    logger.warning(f"[DEVICE DB] Route pool '{pool_name}' not found for removal")
                    return True  # Consider it successful if already removed

                # Remove pool
                conn.execute("DELETE FROM route_pools WHERE pool_name = ?", (pool_name,))
                conn.commit()

                logger.info(f"[DEVICE DB] Successfully removed route pool '{pool_name}'")
                return True

        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to remove route pool '{pool_name}': {e}")
            return False
    
    def save_route_pools_batch(self, pools_data: List[Dict[str, Any]]) -> bool:
        """
        Save multiple route pools in a batch operation.
        
        Args:
            pools_data: List of pool dictionaries
            
        Returns:
            bool: True if all successful, False otherwise
        """
        # v0.5.266 (audit DB-F13): pre-fix looped over `add_route_pool`,
        # each of which opened its own connection + committed. A
        # failure mid-loop left N-of-M pools committed with no
        # rollback, and the caller received a False return that
        # didn't match the DB state. Wrap the whole thing in one
        # transaction — SQLite auto-rollback on the `with` block's
        # exception path gives us all-or-nothing semantics.
        if not pools_data:
            return True
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("BEGIN")
                for pool_data in pools_data:
                    # Delegate row-shape validation to _prepare_row.
                    # Any failure raises to the outer except → auto
                    # rollback.
                    self._add_route_pool_row(conn, pool_data)
                conn.commit()
            logger.info(
                f"[DEVICE DB] Batch save committed: {len(pools_data)} pools saved atomically"
            )
            return True
        except AttributeError:
            # v0.5.266 (audit DB-F13): _add_route_pool_row helper not
            # yet extracted — fall back to the pre-fix per-pool
            # commit loop. Keeps the code working while the helper
            # migration lands.
            try:
                success_count = 0
                for pool_data in pools_data:
                    if self.add_route_pool(pool_data):
                        success_count += 1
                    else:
                        logger.error(f"[DEVICE DB] Failed to save pool: {pool_data.get('name', 'unknown')}")
                logger.info(f"[DEVICE DB] Batch save completed (per-pool fallback): {success_count}/{len(pools_data)} pools saved")
                return success_count == len(pools_data)
            except Exception as _fb_exc:
                logger.error(f"[DEVICE DB] Fallback batch save failed: {_fb_exc}")
                return False
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to save route pools batch (rolled back): {e}")
            return False
    
    # DHCP Pool Management Methods
    
    def add_dhcp_pool(self, pool_data: Dict[str, Any]) -> bool:
        """Add a new DHCP pool definition."""
        try:
            pool_name = (pool_data.get("name") or pool_data.get("pool_name") or "").strip()
            if not pool_name:
                logger.error("[DEVICE DB] Cannot add DHCP pool without a name")
                return False

            pool_start = (pool_data.get("pool_start") or pool_data.get("start") or "").strip()
            pool_end = (pool_data.get("pool_end") or pool_data.get("end") or "").strip()
            # v0.5.344 (audit dhcp-pool-v6-only-allowed): v6 fields.
            pool6_start = (
                pool_data.get("pool6_start")
                or pool_data.get("ipv6_pool_start")
                or ""
            ).strip()
            pool6_end = (
                pool_data.get("pool6_end")
                or pool_data.get("ipv6_pool_end")
                or ""
            ).strip()
            prefix6 = str(
                pool_data.get("prefix6")
                or pool_data.get("ipv6_prefix")
                or ""
            ).strip()
            # A partial family is an error; require BOTH v4 endpoints
            # if either is set, and BOTH v6 endpoints + prefix if any
            # is set.
            _v4_any = bool(pool_start or pool_end)
            _v6_any = bool(pool6_start or pool6_end or prefix6)
            if not _v4_any and not _v6_any:
                logger.error(
                    "[DEVICE DB] Cannot add DHCP pool '%s' without any address family "
                    "(need either IPv4 pool_start+pool_end or IPv6 pool6_start+pool6_end+prefix6)",
                    pool_name,
                )
                return False
            if _v4_any and not (pool_start and pool_end):
                logger.error(
                    "[DEVICE DB] Cannot add DHCP pool '%s' with partial IPv4 config "
                    "(need BOTH pool_start and pool_end, or neither)",
                    pool_name,
                )
                return False
            if _v6_any and not (pool6_start and pool6_end and prefix6):
                logger.error(
                    "[DEVICE DB] Cannot add DHCP pool '%s' with partial IPv6 config "
                    "(need pool6_start + pool6_end + prefix6, or none)",
                    pool_name,
                )
                return False

            gateway = (pool_data.get("gateway") or "").strip() or None
            lease_time = pool_data.get("lease_time")
            try:
                lease_time = int(lease_time) if lease_time not in (None, "", False) else None
            except (TypeError, ValueError):
                lease_time = None
            gateway_routes = self._serialize_gateway_routes(
                pool_data.get("gateway_routes") or pool_data.get("gateway_route")
            )
            description = pool_data.get("description") or ""
            # v0.5.245: relay_return_hop is optional; empty string
            # stored as NULL so downstream `... or None` checks work.
            relay_return_hop = (pool_data.get("relay_return_hop") or "").strip() or None

            timestamp = datetime.now(timezone.utc).isoformat()

            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.execute("SELECT id FROM dhcp_pools WHERE pool_name = ?", (pool_name,))
                if cursor.fetchone():
                    logger.info(f"[DEVICE DB] DHCP pool '{pool_name}' exists, updating instead of adding")
                    return self.update_dhcp_pool(pool_name, pool_data)

                # v0.5.344: pool_start/pool_end may be empty strings
                # for v6-only pools. Schema is TEXT NOT NULL — empty
                # strings are legal; only NULL is rejected.
                conn.execute(
                    """
                    INSERT INTO dhcp_pools (
                        pool_name, pool_start, pool_end, gateway, lease_time,
                        gateway_routes, description, relay_return_hop,
                        pool6_start, pool6_end, prefix6,
                        created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pool_name,
                        pool_start,
                        pool_end,
                        gateway,
                        lease_time,
                        gateway_routes,
                        description,
                        relay_return_hop,
                        pool6_start,
                        pool6_end,
                        prefix6,
                        timestamp,
                        timestamp,
                    ),
                )
                conn.commit()
                logger.info(f"[DEVICE DB] Added DHCP pool '{pool_name}'")
                return True
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to add DHCP pool '{pool_data}': {e}")
            return False

    def update_dhcp_pool(self, pool_name: str, pool_data: Dict[str, Any]) -> bool:
        """Update an existing DHCP pool definition."""
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.execute("SELECT id FROM dhcp_pools WHERE pool_name = ?", (pool_name,))
                if not cursor.fetchone():
                    logger.warning(f"[DEVICE DB] DHCP pool '{pool_name}' not found for update, creating new")
                    return self.add_dhcp_pool(pool_data)

                update_fields = []
                update_values = []

                # v0.5.245: relay_return_hop is optional metadata
                # driving relay-mode server behavior; passes through
                # the same update path as gateway/lease_time.
                field_mapping = {
                    "pool_start": "pool_start",
                    "pool_end": "pool_end",
                    "gateway": "gateway",
                    "lease_time": "lease_time",
                    "description": "description",
                    "relay_return_hop": "relay_return_hop",
                    # v0.5.344: v6 pool fields — mirror updates so an
                    # operator adding v6 to an existing pool persists.
                    "pool6_start": "pool6_start",
                    "pool6_end": "pool6_end",
                    "prefix6": "prefix6",
                }

                for key, column in field_mapping.items():
                    if key in pool_data and pool_data[key] is not None:
                        value = pool_data[key]
                        if key == "lease_time":
                            try:
                                value = int(value)
                            except (TypeError, ValueError):
                                value = None
                        if isinstance(value, str):
                            value = value.strip()
                        update_fields.append(f"{column} = ?")
                        update_values.append(value)

                if "gateway_routes" in pool_data or "gateway_route" in pool_data:
                    serialized_routes = self._serialize_gateway_routes(
                        pool_data.get("gateway_routes") or pool_data.get("gateway_route")
                    )
                    update_fields.append("gateway_routes = ?")
                    update_values.append(serialized_routes)

                if not update_fields:
                    logger.warning(f"[DEVICE DB] No fields provided to update for DHCP pool '{pool_name}'")
                    return True

                update_fields.append("updated_at = ?")
                update_values.append(datetime.now(timezone.utc).isoformat())
                update_values.append(pool_name)

                query = f"UPDATE dhcp_pools SET {', '.join(update_fields)} WHERE pool_name = ?"
                conn.execute(query, update_values)
                conn.commit()
                logger.info(f"[DEVICE DB] Updated DHCP pool '{pool_name}'")
                return True
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to update DHCP pool '{pool_name}': {e}")
            return False

    def get_dhcp_pool(self, pool_name: str) -> Optional[Dict[str, Any]]:
        """Get a DHCP pool by name."""
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute("SELECT * FROM dhcp_pools WHERE pool_name = ?", (pool_name,))
                row = cursor.fetchone()
                if not row:
                    return None
                pool = dict(row)
                pool["gateway_routes"] = self._deserialize_gateway_routes(pool.get("gateway_routes"))
                return pool
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to get DHCP pool '{pool_name}': {e}")
            return None

    def get_all_dhcp_pools(self) -> List[Dict[str, Any]]:
        """Get all DHCP pools."""
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute("SELECT * FROM dhcp_pools ORDER BY created_at DESC")
                pools = []
                for row in cursor.fetchall():
                    pool = dict(row)
                    pool["gateway_routes"] = self._deserialize_gateway_routes(pool.get("gateway_routes"))
                    pools.append(pool)
                return pools
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to get DHCP pools: {e}")
            return []

    def remove_dhcp_pool(self, pool_name: str) -> bool:
        """Remove a DHCP pool definition."""
        try:
            # v0.5.375 (audit db-foreign-keys-off): _connect_fk_on so
            # device_dhcp_pools rows referencing this pool cascade
            # via FK ON DELETE CASCADE instead of orphaning.
            with self._connect_fk_on() as conn:
                cursor = conn.execute("SELECT id FROM dhcp_pools WHERE pool_name = ?", (pool_name,))
                if not cursor.fetchone():
                    logger.warning(f"[DEVICE DB] DHCP pool '{pool_name}' not found for removal")
                    return False
                conn.execute("DELETE FROM dhcp_pools WHERE pool_name = ?", (pool_name,))
                conn.commit()
                logger.info(f"[DEVICE DB] Removed DHCP pool '{pool_name}'")
                return True
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to remove DHCP pool '{pool_name}': {e}")
            return False

    def attach_dhcp_pools_to_device(
        self,
        device_id: str,
        primary_pool: Optional[str],
        additional_pools: Optional[List[str]] = None,
    ) -> bool:
        """Associate DHCP pools with a device."""
        additional_pools = additional_pools or []
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("DELETE FROM device_dhcp_pools WHERE device_id = ?", (device_id,))

                entries = []
                timestamp = datetime.now(timezone.utc).isoformat()
                if primary_pool:
                    entries.append((device_id, primary_pool, 1, timestamp))
                for pool_name in additional_pools:
                    if pool_name == primary_pool:
                        continue
                    entries.append((device_id, pool_name, 0, timestamp))

                if entries:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO device_dhcp_pools (device_id, pool_name, is_primary, attached_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        entries,
                    )
                conn.commit()
                logger.info(
                    f"[DEVICE DB] Attached DHCP pools to device {device_id}: primary={primary_pool}, additional={additional_pools}"
                )
                return True
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to attach DHCP pools to device {device_id}: {e}")
            return False

    def get_device_dhcp_pools(self, device_id: str) -> Dict[str, Any]:
        """Retrieve DHCP pools associated with a device."""
        result: Dict[str, Any] = {"primary": None, "additional": []}
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute(
                    """
                    SELECT pool_name, is_primary
                    FROM device_dhcp_pools
                    WHERE device_id = ?
                    ORDER BY is_primary DESC, attached_at ASC
                    """,
                    (device_id,),
                )
                for row in cursor.fetchall():
                    pool_name = row["pool_name"]
                    if row["is_primary"]:
                        result["primary"] = pool_name
                    else:
                        result.setdefault("additional", []).append(pool_name)
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to get DHCP pools for device {device_id}: {e}")
        return result

    def remove_device_dhcp_pools(self, device_id: str) -> bool:
        """Detach all DHCP pools from a device."""
        try:
            # v0.5.375 (audit db-foreign-keys-off): _connect_fk_on so
            # dependent rows (stream mappings, per-family pool
            # bindings) participate in cascade cleanup on device
            # removal instead of being left as orphans.
            with self._connect_fk_on() as conn:
                conn.execute("DELETE FROM device_dhcp_pools WHERE device_id = ?", (device_id,))
                conn.commit()
                logger.info(f"[DEVICE DB] Detached all DHCP pools from device {device_id}")
                return True
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to detach DHCP pools for device {device_id}: {e}")
            return False
    
    # Device-Pool Relationship Management Methods
    
    def attach_route_pools_to_device(self, device_id: str, neighbor_ip: str, pool_names: List[str]) -> bool:
        """
        Attach route pools to a device for a specific neighbor.
        
        Args:
            device_id: Device ID
            neighbor_ip: BGP neighbor IP address
            pool_names: List of pool names to attach
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            # v0.5.386 (audit BGP-B2): use _connect_fk_on so the
            # `FOREIGN KEY (pool_name) REFERENCES route_pools(pool_name)`
            # constraint on `device_route_pools` (see schema line ~480)
            # actually fires. Pre-fix, `sqlite3.connect` (no
            # `PRAGMA foreign_keys = ON`) allowed attaching a
            # NONEXISTENT pool name silently — the mismatch only
            # surfaced later as the v0.5.197 unknown-pool warning
            # at apply time, so the operator got a very late signal.
            # Now the INSERT raises `IntegrityError` at attach time
            # and the caller sees the failure immediately.
            with self._connect_fk_on() as conn:
                # First, remove existing attachments for this device and neighbor
                conn.execute("""
                    DELETE FROM device_route_pools
                    WHERE device_id = ? AND neighbor_ip = ?
                """, (device_id, neighbor_ip))

                # Add new attachments
                for pool_name in pool_names:
                    conn.execute("""
                        INSERT INTO device_route_pools (device_id, pool_name, neighbor_ip, created_at)
                        VALUES (?, ?, ?, ?)
                    """, (device_id, pool_name, neighbor_ip, datetime.now(timezone.utc).isoformat()))

                conn.commit()
                logger.info(f"[DEVICE DB] Attached {len(pool_names)} route pools to device {device_id} for neighbor {neighbor_ip}")
                return True

        except sqlite3.IntegrityError as _fk_exc:
            # v0.5.386 (BGP-B2): the FK guard fired. Log the
            # actionable message so the operator understands.
            logger.error(
                f"[DEVICE DB] Refusing to attach route pools to "
                f"device {device_id} (neighbor {neighbor_ip}): "
                f"FK violation — one or more pool names "
                f"{pool_names} do not exist in route_pools. "
                f"Save the pool first (Devices tab, button Manage Route "
                f"Pools), then re-attach. ({_fk_exc})"
            )
            return False
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to attach route pools to device {device_id}: {e}")
            return False
    
    def get_device_route_pools(self, device_id: str) -> Dict[str, List[str]]:
        """
        Get route pools attached to a device, grouped by neighbor IP.
        
        Args:
            device_id: Device ID
            
        Returns:
            Dictionary mapping neighbor IPs to lists of pool names
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute("""
                    SELECT neighbor_ip, pool_name 
                    FROM device_route_pools 
                    WHERE device_id = ? 
                    ORDER BY neighbor_ip, pool_name
                """, (device_id,))
                
                pools_by_neighbor = {}
                for row in cursor.fetchall():
                    neighbor_ip = row['neighbor_ip']
                    pool_name = row['pool_name']
                    
                    if neighbor_ip not in pools_by_neighbor:
                        pools_by_neighbor[neighbor_ip] = []
                    pools_by_neighbor[neighbor_ip].append(pool_name)
                
                return pools_by_neighbor
                
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to get route pools for device {device_id}: {e}")
            return {}
    
    def remove_device_route_pools(self, device_id: str, neighbor_ip: str = None) -> bool:
        """
        Remove route pool attachments from a device.
        
        Args:
            device_id: Device ID
            neighbor_ip: Optional neighbor IP to remove only specific attachments
            
        Returns:
            bool: True if successful, False otherwise
        """
        try:
            # v0.5.375 (audit db-foreign-keys-off): _connect_fk_on so
            # any child rows referencing this device_route_pools
            # entry cascade instead of orphaning.
            with self._connect_fk_on() as conn:
                if neighbor_ip:
                    conn.execute("""
                        DELETE FROM device_route_pools
                        WHERE device_id = ? AND neighbor_ip = ?
                    """, (device_id, neighbor_ip))
                    logger.info(f"[DEVICE DB] Removed route pool attachments for device {device_id} and neighbor {neighbor_ip}")
                else:
                    conn.execute("""
                        DELETE FROM device_route_pools
                        WHERE device_id = ?
                    """, (device_id,))
                    logger.info(f"[DEVICE DB] Removed all route pool attachments for device {device_id}")

                conn.commit()
                return True

        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to remove route pool attachments for device {device_id}: {e}")
            return False
    
    def get_pool_usage(self, pool_name: str) -> List[Dict[str, Any]]:
        """
        Get devices and neighbors using a specific route pool.
        
        Args:
            pool_name: Pool name to check
            
        Returns:
            List of dictionaries with device_id and neighbor_ip
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute("""
                    SELECT device_id, neighbor_ip, created_at 
                    FROM device_route_pools 
                    WHERE pool_name = ? 
                    ORDER BY created_at DESC
                """, (pool_name,))
                
                usage = []
                for row in cursor.fetchall():
                    usage.append({
                        'device_id': row['device_id'],
                        'neighbor_ip': row['neighbor_ip'],
                        'attached_at': row['created_at']
                    })
                
                return usage
                
        except Exception as e:
            logger.error(f"[DEVICE DB] Failed to get usage for pool {pool_name}: {e}")
            return []
    
    def _detect_address_family(self, subnet: str) -> str:
        """
        Detect the address family (IPv4 or IPv6) from a subnet string.
        
        Args:
            subnet: Subnet string (e.g., "192.168.1.0/24" or "2001:db8::/64")
            
        Returns:
            str: "ipv4" or "ipv6"
        """
        if not subnet:
            return "ipv4"  # Default to IPv4
        
        # Check if it contains IPv6 indicators
        if ":" in subnet:
            return "ipv6"
        else:
            return "ipv4"