# OSTG / Netgen Traffic Generator — API Guide

This document describes the REST API provided by the OSTG / Netgen Traffic Generator server. The server runs by default on **port 5051**.

**Base URL:** `http://<server-host>:5051`  
*(If the server was started with `PORT=5050` or `--port 5050`, use port 5050 instead. See [SERVER_STARTUP_MESSAGES.md](SERVER_STARTUP_MESSAGES.md) for startup logs and port details.)*

All API responses are JSON unless noted. Use `Content-Type: application/json` for POST/PUT requests.

## Live event stream (Server-Sent Events)

Long-lived HTTP stream pushing operator-visible events as they happen — no polling.

```bash
curl -N -H "Authorization: Bearer $NETGEN_AUTH_TOKEN" \
     http://<server>:5050/api/events/stream
```

Wire format (one event per blank-line-terminated block):

```
event: state_transition
data: {"event_type":"state_transition","ts":1747044723.4,
       "device_id":"47dce96a-...","protocol":"bgp","state":"Established",
       "detail":{"ipv4":"Established","ipv6":"Established","neighbors":2}}

event: heartbeat
data: {"event_type":"heartbeat","ts":1747044738.4,"subscriber_count":1}
```

Heartbeats fire every 15 s during idle windows so proxies don't time the connection out. The browser-side `EventSource` API and the GUI's `utils.sse_client.SSEWorker` both reconnect automatically on drop.

### Event types emitted today

| Type | Trigger | Payload keys |
|---|---|---|
| `state_transition` | Any protocol monitor sees a state change | `device_id`, `protocol` (bgp/ospf/isis/arp/dhcp), `state`, `detail` |
| `device_applied`   | `POST /api/device/apply` success | `device_id`, `device_name`, `interface` |
| `device_apply_failed` | `POST /api/device/apply` exception | `device_id`, `device_name`, `error` |
| `device_started`   | `POST /api/device/start` success | `device_id` |
| `device_stopped`   | `POST /api/device/stop` success  | `device_id` |
| `device_removed`   | `POST /api/device/remove` success | `device_id`, `device_name`, `db_removed` |
| `stream_started`   | `POST /api/traffic/start` success | `count`, `streams` |
| `stream_stopped`   | `POST /api/traffic/stop` success  | `count`, `stream_ids` |
| `stream_restarted` | `POST /api/traffic/restart` success | `interface`, `count` |
| `heartbeat`        | Every ~15 s during idle windows  | `subscriber_count` |

All envelopes also carry `event_type` and `ts` (unix-epoch float).

| Method | Path | Description |
|---|---|---|
| GET | `/api/events/stream` | Subscribe to the live event feed. Viewer-only. Stays open until the client disconnects. |
| GET | `/api/events/status` | `{"subscribers": N}` — current connection count. |

### Adding a new event type

Producer code anywhere in the server calls:

```python
from utils.event_bus import publish
publish("my_event_type", {"key": "value"})
```

The envelope automatically gains `event_type` and `ts` keys before delivery. The publish is non-blocking and a no-op when nobody is subscribed, so it's safe to drop into hot paths.

---

## Authentication

Two ways to enable auth, both opt-in via env vars:

### Single token (back-compat)

```bash
NETGEN_AUTH_TOKEN=<secret>
```

Every endpoint except `/api/health` requires `Authorization: Bearer <secret>`. The token resolves to **admin** role — full access everywhere.

### Per-role tokens (0.2.1+)

```bash
NETGEN_AUTH_TOKENS_JSON='{"abc...":"admin","def...":"operator","ghi...":"viewer"}'
```

Multiple tokens, each mapped to a role. Three roles in a hierarchy:

| Role | Can do |
|---|---|
| **viewer**   | Read-only: `/api/devices/export`, `/api/...status`, `/api/...history`, `/api/stateful_tcp/sessions`, `/api/stateful_tcp/stats/<id>` |
| **operator** | Everything `viewer` can, plus: mutating endpoints — `/api/devices/import`, `/api/device/apply`, `/api/stateful_tcp/start|stop`, `/api/*/monitor/force-check` |
| **admin**    | Everything (reserved for destructive / global ops) |

The GUI client and `netgen-cli` auto-inject the bearer header when `NETGEN_AUTH_TOKEN` is set client-side. For ad-hoc `curl` calls, pass `-H "Authorization: Bearer $NETGEN_AUTH_TOKEN"`. Health checks (`/api/health`) are deliberately exempt.

**Insufficient role** returns HTTP 403 (not 401 — distinguishes "wrong identity" from "right identity, wrong permission"):

```json
{"ok": false, "code": "insufficient_role", "error": "Your login may not do this. It needs the role 'operator'."}
```

Every endpoint that changes something has a role. Reading needs any valid token. These need **admin**, because they remove things or act on the whole server: removing or cleaning up devices, resetting an interface, turning a card on or off, binding cards to DPDK, hugepages, installs and upgrades, restart, reboot, and restoring or cleaning the device database.

**A setting with a mistake** (unreadable JSON, an unknown role, an empty token, or `$(...)` that nobody ran) does not open the server. If no usable token is left, every call except `/api/health` returns HTTP 503 with `"code": "LOGIN_SETTINGS"` until the setting is corrected and the server is restarted.

### Names of the server (`NETGEN_ALLOWED_HOSTS`)

Without a login, a **browser** that opens the server under a full name the server does not know gets HTTP 403 with `"code": "UNKNOWN_NAME"`, because another website could be behind that name. Addresses, short names and the server's own full name always work, and so do `curl`, scripts and the client. For another name, such as a DNS alias, set `NETGEN_ALLOWED_HOSTS=tgen.example.com` (more names with a comma) for the `netgen-server` service and restart it.

---

## Table of Contents

1. [Health & Status](#1-health--status)
2. [Monitor Health](#2-monitor-health)
3. [Traffic & Streams](#3-traffic--streams)
4. [Device Lifecycle](#4-device-lifecycle)
5. [Device Configuration](#5-device-configuration)
6. [Device Export / Import](#6-device-export--import)
7. [State History](#7-state-history)
8. [Stateful TCP](#8-stateful-tcp)
9. [BGP](#9-bgp)
10. [OSPF](#10-ospf)
11. [ISIS](#11-isis)
12. [FRR](#12-frr)
13. [DHCP](#13-dhcp)
14. [ARP & Ping](#14-arp--ping)
15. [Capture & PCAP](#15-capture--pcap)
16. [Interfaces](#16-interfaces)
17. [Device Database](#17-device-database)
18. [Pools (BGP / OSPF / DHCP)](#18-pools-bgp--ospf--dhcp)
19. [DPDK](#19-dpdk)
20. [AI & Assistant](#20-ai--assistant)
21. [L2 frame generators & multicast](#21-l2-frame-generators--multicast)
22. [Debug & Utilities](#22-debug--utilities)

---

## 1. Health & Status

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/ping` | Simple liveness check. |
| GET | `/health` | Returns `"Online"` (text). |
| GET | `/healthz` | Returns `{"status": "ok"}` (JSON). |
| GET | `/api/health` | **Auth-exempt** structured health probe. Returns server version + uptime; works without a bearer token so k8s/HAProxy probes don't need credentials. |

**Example:**
```bash
curl http://localhost:5051/api/ping
# {"status": "ok"}

curl http://localhost:5051/api/health
# {"status":"ok","version":"0.2.0","uptime_s":143}
```

---

## 2. Monitor Health

Aggregated status of every background monitor (ARP / BGP / OSPF / ISIS / DHCP). Useful for "is anything still reading state?" dashboards.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/monitors/health` | One-shot snapshot of all monitor threads. |

**Response:**
```json
{
  "ok": true,
  "monitors": {
    "arp":  {"running": true, "stale_secs": 12, "stale": false},
    "bgp":  {"running": true, "stale_secs": 3,  "stale": false},
    "ospf": {"running": true, "stale_secs": 8,  "stale": false},
    "isis": {"running": true, "stale_secs": 9,  "stale": false},
    "dhcp": {"running": true}
  },
  "checked_at": "2026-05-11T22:13:04Z"
}
```

`ok=false` when any monitor isn't running or its DB heartbeat is >90 s stale.

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/bgp/monitor/force-check` | Force an immediate BGP poll. |
| POST | `/api/ospf/monitor/force-check` | Force an immediate OSPF poll. |
| POST | `/api/isis/monitor/force-check` | Force an immediate IS-IS poll. |
| POST | `/api/dhcp/monitor/force-check` | Force an immediate DHCP poll. |

---

## 3. Traffic & Streams

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/traffic/start` | Start traffic streams. |
| POST | `/api/traffic/stop` | Stop traffic streams. |
| POST | `/api/traffic/restart` | Restart traffic. |
| POST | `/api/traffic/rx_monitor` | Start/control RX monitoring. |
| POST | `/api/streams/save` | Save stream session to file. |
| POST | `/api/streams/load` | Load stream session from file. |
| GET | `/api/streams/stats` | Get stream statistics. Query: `tg_id`, `status`. |
| POST | `/api/streams/register` | Register streams. |
| POST | `/api/streams/update` | Update stream configuration. |

**Start traffic (POST `/api/traffic/start`):**
- **Body:** `{ "streams": { "<interface_label>": [ { "name": "...", "enabled": true, ... } ] } }`
- Stream list can include protocol options, RX port, flow tracking, etc.

**Stop traffic (POST `/api/traffic/stop`):**
- **Body:** `{ "streams": { "<interface_label>": [ { "name": "..." } ] } }` or similar structure used by the client.

---

## 4. Device Lifecycle

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/device/start` | Start a device (create container, apply basic config). |
| POST | `/api/device/stop` | Stop a device. |
| POST | `/api/device/apply` | Apply full device configuration (interfaces, protocols). |
| POST | `/api/device/remove` | Remove a device. |
| POST | `/api/device/cleanup` | Clean up device resources. |
| POST | `/api/device/check` | Check device connectivity/status. |
| POST | `/api/device/add-external` | Add an external device. |
| GET | `/api/device/external/status/<device_id>` | Get external device status. |
| POST | `/api/device/external/execute` | Execute command on external device. |
| GET | `/api/device/external/config/<device_id>` | Get external device config. |

**Start device (POST `/api/device/start`):**
- **Body:** `device_id`, `device_name`, `interface`, `ipv4`, `ipv6`, `ipv4_mask`, `ipv6_mask`, `vlan`, etc.

**Apply device (POST `/api/device/apply`):**
- **Body:** `device_id`, `device_name`, `interface`, `vlan`, `mtu`, `ipv4`, `ipv6`, `ipv4_mask`, `ipv6_mask`, `ipv4_gateway`, `ipv6_gateway`, `loopback_ipv4`, `loopback_ipv6`, `protocols` (e.g. BGP, OSPF, ISIS, DHCP, VXLAN), `bgp_config`, `dhcp_config`, `vxlan_config`, etc.
- **Optional:** `force: true` (or `force_apply: true`) — v0.5.242. Skips the duplicate-(iface, VLAN) and duplicate-loopback/IP gates by PURGING the conflicting peer row from the DB and continuing. See §5 "Force Apply" for the full recovery-from-stale-peer workflow and the 409 response shape when `force` is absent.

**Start and Apply refuse the management card.** A device without a VLAN takes the whole card, and a device on `vlanN` takes that VLAN. If the server itself is reached over it, both answer HTTP 409 and change nothing:

```json
{"ok": false, "success": false, "code": "MANAGEMENT_CARD", "interface": "eno1",
 "error": "eno1 is the management card: …", "can_force": true, "type_to_confirm": "eno1"}
```

Use another card, or a VLAN on this one. With the **admin** role (`can_force` is true) you can send the request again with `"force": true` and `"confirm": "<type_to_confirm>"`. This can cut you off from the server. The device then gets no routing table of its own on that card, so OSPF and IS-IS do not run there. In an Apply, `force` also has the effect described above.

---

## 5. Device Configuration

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/device/bgp/configure` | Configure BGP for a device. |
| POST | `/api/device/bgp/start` | Start BGP on device. |
| POST | `/api/device/bgp/stop` | Stop BGP on device. |
| POST | `/api/device/ospf/configure` | Configure OSPF for a device. |
| POST | `/api/device/ospf/start` | Start OSPF on device. |
| POST | `/api/device/ospf/stop` | Stop OSPF on device. |
| POST | `/api/device/isis/configure` | Configure ISIS for a device. |
| POST | `/api/device/isis/start` | Start ISIS on device. |
| POST | `/api/device/isis/stop` | Stop ISIS on device. |
| POST | `/api/device/frr/start` | Start FRR container for device. |
| POST | `/api/device/frr/stop` | Stop FRR container. |
| POST | `/api/device/vxlan/remove` | Remove VXLAN configuration. |
| GET | `/api/device/frr/status/<device_id>` | FRR status for device. |
| GET | `/api/device/frr/neighbors/<device_id>` | FRR neighbors. |
| GET | `/api/device/frr/routes/<device_id>` | FRR routes. |
| GET | `/api/device/dhcp/status` | DHCP status for every device (client + server rows). |
| POST | `/api/device/dhcp/server/pool` | Update the inline DHCP pool on an existing DHCP-server device. |
| POST | `/api/device/dhcp/server/attach_pools` | Attach one or more named DHCP pools (from `/api/dhcp/pools`) to a DHCP-server device. |
| POST | `/api/device/dhcp/restart` | v0.5.231: force-restart dnsmasq (server-mode) or dhclient (client-mode) on a stuck device. |

### DHCP endpoint contracts

All four endpoints return JSON. Errors come back as `{"error": "..."}` with the appropriate HTTP status.

**`GET /api/device/dhcp/status`**

Response shape (per row):
```json
{
  "devices": [{
    "device_id": "...",
    "device_name": "device3",
    "interface": "ens2f0np0",
    "vlan": "10",
    "mode": "server",
    "state": "Server Running",
    "running": true,
    "lease_ip": "",
    "lease_mask": "",
    "lease_gateway": "",
    "lease_server": "",
    "lease_expires": null,
    "last_check": "2026-08-31T...",
    "last_error": "",
    "pool_names": {"primary": "p1", "additional": []},
    "default_pool": {
      "pool_start": "172.16.30.10",
      "pool_end":   "172.16.30.200",
      "pool_range": "172.16.30.10-172.16.30.200",
      "pool6_start": null, "pool6_end": null, "pool6_range": null
    },
    "dhcp_config":         { /* full stored DHCP config */ },
    "server_interface_ip": "172.16.30.1"
  }]
}
```
`dhcp_config` + `server_interface_ip` were added in v0.5.229 so the client can render per-mode columns (server rows show the device's own interface IPv4 in the Lease IP column and the served gateway in the Gateway column). `default_pool.pool6_*` fields were added in v0.5.230 for IPv6-only server rows.

**`POST /api/device/dhcp/server/pool`** — inline pool config
```json
{
  "device_id":      "<uuid>",
  "pool_start":     "172.16.30.10",
  "pool_end":       "172.16.30.200",
  "gateway":        "172.16.30.1",    // optional; must be inside pool subnet
  "gateway_route":  ["172.16.30.0/24"],
  "replace_existing": true
}
```
Validation (v0.5.229 + v0.5.236): rejects with `400` if pool addresses are malformed, `pool_start > pool_end`, gateway is not a legal IPv4, gateway is outside the pool subnet, or any gateway route CIDR is malformed. Returns `404` if `device_id` isn't found. Returns `200` with the freshly-updated device state on success.

**`POST /api/device/dhcp/server/attach_pools`** — named pool attach
```json
{
  "device_id":         "<uuid>",
  "primary_pool":      "p1",
  "additional_pools":  ["p2", "p3"],
  "replace_existing":  true,
  "gateway":           "",             // optional gateway override; blank = clear
  "detach_all":        false
}
```
- `primary_pool` and each `additional_pools` entry must exist in `/api/dhcp/pools`.
- v0.5.236: `primary_pool` is dropped from `additional_pools` if the same name appears in both (no duplicate `dhcp-range` lines).
- v0.5.235: `replace_existing=true` preserves ALL IPv6 config (`ipv6_pool_start/end/prefix/gateway/server_ip/lease_time`) — attaching an IPv4 pool no longer disables IPv6 DHCP on a dual-stack device.
- v0.5.236: named-pool join table is cleared ONLY after `ensure_dhcp_services` succeeds, so a launch failure doesn't leave the device in a half-detached state.
- Set `detach_all: true` (all other fields optional) to remove every named pool from the device.

**`POST /api/device/dhcp/restart`** — rescue path (v0.5.231, refined
in v0.5.244)

```json
{ "device_id": "<uuid>" }
```

Force-restarts the DHCP daemon via
`ensure_dhcp_services(force_client_restart=True)`. Use this instead of
a full `/api/device/apply` when the operator just needs to kick a
stuck daemon.

Three response shapes:

**A. Success (HTTP 200, `status: "restarted"`)** — daemon restarted
and the DB state is fresh:
```json
{
  "status":           "restarted",
  "dhcp_state":       "Server Running",
  "dhcp_running":     true,
  "dhcp_last_error":  ""
}
```

**B. Soft success (HTTP 200, `status: "restarted_pending_lease"`)** —
v0.5.244. Client-mode dhclient DID restart cleanly, but no
DHCPOFFER arrived within the timeout window (usually because the
DHCP server is unreachable or slow). The DHCP monitor will keep
polling; a late lease still lands automatically:
```json
{
  "status":         "restarted_pending_lease",
  "dhcp_state":     "Requesting",
  "dhcp_running":   false,
  "warning":        "dhclient restarted successfully but no lease
                     arrived within the timeout window. The DHCP
                     monitor will keep polling; if the DHCP server
                     is reachable, a lease should appear within 60s.
                     If not, check the server / VLAN reachability.",
  "family_errors":  ["ipv4: Lease timeout"]
}
```
Clients should treat this as "kicked, waiting" — a friendly
information dialog, not an error. The GUI's Restart button uses this
distinction to avoid scaring the operator with an HTTP-500 red pill
every time the upstream DHCP server takes a moment.

**C. Hard failure (HTTP 500)** — daemon failed to launch, container
missing, or a real config error. `error` now contains the ACTUAL
reason (not the pre-v0.5.244 opaque `"Restart failed"` fallback).
`family_errors` is a list of per-address-family strings extracted
from `ensure_dhcp_services`'s nested `ipv4` / `ipv6` sub-results plus
the server-mode `failures[]` aggregator:
```json
{
  "error":         "dnsmasq launch failed: no interface with matching address",
  "family_errors": ["ipv4: dnsmasq launch failed: no interface with matching address"]
}
```

Returns `400` when the device has no DHCP mode configured or no
interface, `404` when the device_id doesn't exist.

### Related concurrency guards

`POST /api/device/apply` acquires a **per-device** lock (module-level
`threading.Lock` in `_APPLY_LOCKS`, keyed by `device_id`, v0.5.231).
Two rapid Apply POSTs for the same device return `HTTP 409` with
`"Another Apply for device '...' is still in flight."` instead of
racing through DHCP config-write + pidfile-kill + dnsmasq-relaunch.

v0.5.243 added a SECOND per-device lock inside
`utils/dhcp.py:ensure_dhcp_services` itself (module-level
`_ENSURE_LOCKS`). This one covers the case where the DHCP monitor's
background tick and an API-driven Restart both invoke
`ensure_dhcp_services` at the same time. Pre-fix, both callers ran
stop → sweep → start independently and ended up with two dhclients
bound to the same interface's raw AF_PACKET socket, neither
transmitting. Second concurrent caller now blocks up to 45s for the
first; on timeout returns `{"success": False, "error": "...still in
flight..."}` instead of piling on a duplicate daemon.

The two locks stack: an `/api/device/apply` for a DHCP device holds
`_APPLY_LOCKS[device_id]` (from the endpoint) AND, when it reaches
its DHCP step, `_ENSURE_LOCKS[device_id]`. Both `finally:` blocks
always release even on 4xx / 5xx failures.

### Force Apply — recover from stale-peer collisions (v0.5.242)

`POST /api/device/apply` accepts an optional `force` (or
`force_apply`) boolean in the payload. When true, both v0.5.224
validation gates behave differently:

1. **Duplicate (interface, VLAN) gate.** Normally rejects with 409
   when another device already claims the same
   `(interface, vlan)` tuple. On `force=true`, the peer row is
   **purged** from the DB via `device_db.remove_device(<peer_id>)`
   before the Apply continues. Loud warning log so the destructive
   step leaves an audit trail.
2. **Duplicate loopback / interface-IP gate.** Normally rejects
   with 409 when another device already claims the same
   loopback_ipv4 / ipv6 / interface IP. On `force=true`, the
   duplicate check is skipped (logged as warning).

The 409 response now includes machine-readable fields so the client
can render a "Force Apply" prompt without string-matching:
```json
{
  "error":                     "Interface 'ens2f1np1' with VLAN '30' is already in use by device 'device4'. …",
  "code":                      "duplicate_iface_vlan",
  "conflicting_device_id":     "<uuid>",
  "conflicting_device_name":   "device4",
  "force_supported":           true
}
```
`code` values: `duplicate_iface_vlan`, `duplicate_loopback_ipv4`,
`duplicate_loopback_ipv6`, `duplicate_ipv4_address`,
`duplicate_ipv6_address`. Client behavior: when `force_supported: true`,
the operator sees a "Force Apply — purge stale peers?" dialog after
the batch results and can retry with `force=true` in one click.
Recommended use is recovering from a botched Remove that left a
stale DB row behind — a common class pre-v0.5.241 when
`/api/device/remove` could hang forever mid-stop.

### `Remove` timeout guidance

`POST /api/device/remove` in v0.5.240 and earlier could hang
indefinitely inside `stop_dhcp_client` when `dhclient -r` waited for
a DHCPRELEASE ack from an unreachable server. v0.5.241 fixed the
root cause: `utils/dhcp.py:_run_command`'s container path now
enforces its `timeout=` parameter via `threading.Thread` +
`join(timeout=...)` around `container.exec_run()`. Pre-v0.5.241, the
timeout parameter was silently only honored on the `subprocess.run`
branch.

Client callers should still use a **60 s HTTP timeout** on
`/api/device/remove` and `/api/device/cleanup` (v0.5.241 client fix)
because even a healthy remove can take 15–20 s (stop_dhcp_services +
FRR container stop + VXLAN cleanup + DB delete).

### Orphan-container reaper (v0.5.247)

On every server startup, `run_tgen_server.py:main()` calls
`utils/dhcp.py:reap_orphan_dhcp_containers(device_db)` which:

1. Enumerates every container whose name starts with
   `dhcp-client-`, `dhcp-server-`, or `dhcp-frr-`.
2. Extracts the `<device_id>` suffix.
3. Force-removes any container whose device_id isn't in the current
   DB snapshot.

This catches leftovers from pre-v0.5.241 failed Removes (Remove
hung → `device_db.remove_device` never ran, but the DB row eventually
got scrubbed by another path). The reap is best-effort with a warning
log; a docker-daemon hiccup won't block server startup. Result shape:
```json
{
  "scanned":         5,
  "orphans_reaped":  1,
  "orphan_names":    ["dhcp-client-7f539da4-..."],
  "errors":          []
}
```
The reap is not exposed as an HTTP endpoint today — it's a startup
hook. If you need to force one mid-flight, restart `netgen-server`.

### Related endpoints — named pool catalog

The named pools that `attach_pools` references live in the shared catalog:

| Method | Path | Description |
|--------|------|-------------|
| GET    | `/api/dhcp/pools` | List every named pool. |
| POST   | `/api/dhcp/pools` | Create a new named pool. |
| GET    | `/api/dhcp/pools/<pool_name>` | Fetch a specific pool. |
| PUT    | `/api/dhcp/pools/<pool_name>` | Update a pool in place. |
| DELETE | `/api/dhcp/pools/<pool_name>` | Delete a pool from the catalog. |

Pool payload (v0.5.231 added IPv6 fields; v0.5.245 added
`relay_return_hop`):
```json
{
  "name":              "p1",
  "pool_start":        "192.168.30.10",
  "pool_end":          "192.168.30.250",
  "gateway":           "192.168.30.1",
  "gateway_routes":    ["192.168.30.0/24"],
  "lease_time":        3600,
  "description":       "Lab pool #1",
  "pool6_start":       "2001:db8:50::100",   // optional; all-or-none with the two below
  "pool6_end":         "2001:db8:50::1ff",
  "prefix6":           "64",
  "relay_return_hop":  "172.16.30.10"        // optional; DHCP relay mode
}
```

**`relay_return_hop`** (optional, v0.5.245) — populate when the pool
is served to clients **behind a DHCP relay** (i.e. the pool subnet
is L3-remote from the DHCP server's interface). The value is the
**relay's IP on the SERVER's segment** — e.g. `172.16.30.10` (the
Juniper switch's irb.10 SVI) when clients live on the switch's
irb.30 (`192.168.30.1`) and the netgen DHCP server sits on
`172.16.30.1`.

When present, `start_dhcp_server`:
1. **Skips** the interface anchor — `_ensure_ipv4_address` does NOT
   assign the pool's `.1` on the server's interface. (Anchoring
   `192.168.30.1` on the server's vlan10 would collide with the
   relay's own irb.30 IP and cause dnsmasq's DHCPOFFER to
   short-circuit locally.)
2. Installs pool subnet routes as
   `<pool> via <relay_return_hop> dev <iface>` (the SERVER's return
   path via the L2-reachable relay) instead of via the pool's
   client-side gateway.
3. dnsmasq's `dhcp-option=3` (client-advertised gateway) still
   comes from the pool's `gateway` field — that's what CLIENTS need
   for their default route.

Additionally, dnsmasq's `dhcp-range` line now always carries an
explicit netmask (v0.5.246) so relay-mode pools whose subnet isn't
on any local interface still get served — dnsmasq requires the
netmask when it can't infer from a local interface.

Leave `relay_return_hop` empty (or omit) for direct-attached pools
where the DHCP server serves clients on its own L2 segment
(historical default). Backward-compatible: existing pools without
the field continue to work unchanged.

**`POST /api/device/dhcp/server/attach_pools`** also accepts a
`relay_return_hop` override in its payload (v0.5.245) — supersedes
the pool's own value for the target device. Useful when the same
named pool needs to serve two devices behind different relays.
Additional pools in the payload can each carry their own
`relay_return_hop` too, for mixed direct/relay setups on one server.

---

## 6. Device Export / Import

Round-trip the entire device topology as JSON. Pairs with `netgen-cli export` and `netgen-cli import` for a quick "snapshot this lab, restore on another box" workflow.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/devices/export` | Export every device's configuration (no runtime state) as JSON. |
| POST | `/api/devices/import` | Apply a previously-exported topology. Body matches the `/export` shape: `{"devices": [...]}`. |

**Export response:**
```json
{
  "count": 3,
  "exported_at": "2026-05-11T22:14:00Z",
  "devices": [ { "device_id": "...", "device_name": "...", ... }, ... ]
}
```

**Import response:**
```json
{ "imported": 3, "failed": 0, "total": 3, "errors": [] }
```

---

## 7. State History

Per-protocol state-transition timeline. Each row is a **state change** — the background monitors de-dup against the previous row so repeated polls in steady-state don't bloat the table. Powers the **Ctrl+H** dialog in the GUI.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/device/database/devices/<device_id>/history` | All-protocol interleaved timeline, newest first. |
| GET | `/api/device/database/devices/<device_id>/history/<protocol>` | Filter by `bgp` / `ospf` / `isis` / `arp` / `dhcp`. Typos return 400. |

Query params: `limit` (default 50).

**Response:**
```json
{
  "device_id": "47dce96a-...",
  "protocol": "bgp",
  "count": 4,
  "history": [
    { "id": 412, "timestamp": "2026-05-11T22:13:04Z",
      "protocol": "bgp", "state": "Established",
      "detail": {"ipv4": "Established", "ipv6": "Established", "neighbors": 2} },
    { "id": 387, "timestamp": "2026-05-11T22:11:48Z",
      "protocol": "bgp", "state": "Active",
      "detail": {"ipv4": "Active", "ipv6": null, "neighbors": 1} },
    ...
  ]
}
```

---

## 8. Stateful TCP

Real-socket TCP traffic generator. Parallel to the scapy-based stateless streams (§3) — sessions here complete an actual 3-way handshake so middleboxes / NAT / proxies see real connections. Workers live in `utils/stateful_tcp.py`.

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/stateful_tcp/start` | Start a client OR server session. Returns `session_id`. |
| POST | `/api/stateful_tcp/stop` | Stop one session by ID, or all if no `session_id`. |
| GET | `/api/stateful_tcp/sessions` | List every known session (running + finished). |
| GET | `/api/stateful_tcp/stats/<session_id>` | Live counters for one session. |

**Start body — client:**
```json
{
  "role": "client",
  "dst_ip": "10.0.0.5",
  "dst_port": 5001,
  "src_ip": "10.0.0.10",          // optional bind
  "vrf": "vrf-abc12345",          // Linux SO_BINDTODEVICE; no-op on macOS
  "duration_s": 30,
  "payload_bytes": 1024,
  "concurrency": 4,
  "interval_s": 0,
  "expect_echo": true,
  "protocol": "raw",              // "raw" | "http" | "dns" | "sip"
  "dns_qname": "netgen.test",     // only when protocol="dns"
  "sip_host": null,               // only when protocol="sip"; defaults to dst_ip
  "sip_user": "netgen",           // only when protocol="sip"
  "tls": false,
  "tls_verify": false,
  "tls_server_hostname": null
}
```

**Start body — server:**
```json
{
  "role": "server",
  "listen_ip": "0.0.0.0",
  "listen_port": 5001,
  "vrf": null,
  "mode": "echo",                 // "echo" | "discard"
  "protocol": "raw",              // "raw" | "http" | "dns" | "sip"
  "response_bytes": 1024,
  "dns_response_rcode": 3,         // only when protocol="dns" (3=NXDOMAIN, 0=NOERROR, ...)
  "sip_response_status": 200,      // only when protocol="sip" (200/401/503/...)
  "sip_response_reason": "OK",     // SIP reason-phrase paired with the status above
  "tls": false,
  "tls_cert": "/path/cert.pem",   // required when tls=true
  "tls_key":  "/path/key.pem"
}
```

**Stats response (snapshot):**
```json
{
  "session_id": "9286ba6e-...",
  "role": "client",
  "running": true,
  "config": { ... },
  "counters": {
    "uptime_s": 12.3,
    "conns_attempted": 412, "conns_established": 410, "conns_failed": 2,
    "bytes_tx": 419840, "bytes_rx": 419840,
    "avg_handshake_ms": 0.92, "avg_rtt_ms": 1.43, "rtt_samples": 410,
    "avg_kernel_rtt_us": 920.4, "kernel_rtt_samples": 410,
    "retransmits_total": 0,
    "http_status_2xx": 410, "http_status_other": 0,
    "dns_noerror": 0, "dns_nxdomain": 0, "dns_servfail": 0, "dns_other": 0,
    "sip_2xx": 0, "sip_3xx": 0, "sip_4xx": 0, "sip_5xx": 0, "sip_other": 0,
    "last_error": null
  }
}
```

`avg_kernel_rtt_us` and `retransmits_total` come from `TCP_INFO` (Linux only — both are 0 elsewhere). DNS counters bin per-RCODE for `protocol=dns` sessions: `0=NOERROR`, `3=NXDOMAIN`, `2=SERVFAIL`, everything else lumped as `dns_other` with the raw rcode written to `last_error`. Counters are deltas-since-start.

### VRF binding semantics (`vrf=...`)

`vrf` calls `setsockopt(SOL_SOCKET, SO_BINDTODEVICE, "...")` so connections (and listeners) egress via the named Linux VRF / master interface. Three runtime behaviours; all three are non-fatal — the session is created either way and `last_error` carries the explanation:

| Platform | Result | `last_error` |
|---|---|---|
| Linux as root (or `CAP_NET_RAW`) | Bind applied — packets actually leave via `vrf` | `null` |
| Linux non-root | Bind silently fails; session falls back to default routing table | `vrf=X requires CAP_NET_RAW / root` |
| macOS / Windows | Skipped at the helper level; default routing table used | `vrf=X ignored (SO_BINDTODEVICE only on Linux)` |

The macOS/Windows fall-through is what makes the test/dev loop usable on a laptop — VRF-pinned configs still spin up sessions, you just don't get true VRF isolation. See `_bind_to_vrf()` in `utils/stateful_tcp.py`.

### Loopback testing caveat (`interval_s` and TIME_WAIT)

When `dst_ip=127.0.0.1`, set `interval_s >= 0.02`. The default `interval_s=0` lets a single sender burn through ~5000 `connect()`s/sec; every completed handshake leaves a TIME_WAIT for 30–60 s on macOS / Linux, and the kernel ephemeral-port pool runs dry inside the same session. Symptom: `conns_established` plateaus at 0, every attempt counts as `conns_failed`, and `last_error` reads:

```
OSError: [Errno 49] Can't assign requested address      # macOS
OSError: [Errno 99] Cannot assign requested address     # Linux
```

Real cross-host traffic isn't usually affected — round-trip alone throttles the issue rate.

### CLI coverage gap

`netgen-cli tcp start-client / start-server` (see [netgen-cli](README.md#netgen-cli-headless-cli)) exposes `--protocol raw|http` only. To drive `dns` or `sip`, POST directly to `/api/stateful_tcp/start` with the JSON bodies above.

### DNS-over-TCP (RFC 7766)

The `protocol="dns"` mode builds 2-byte-length-prefixed DNS messages — a standard `A` query for `dns_qname` (default `netgen.test`) over TCP. The server answers with the configured `dns_response_rcode` (default 3 = NXDOMAIN). Useful for testing DNS proxies, recursive resolvers handling TCP fallback (queries >512 B), and DNS-aware load balancers.

```bash
# Server returning NOERROR for every query
curl -X POST -H "Authorization: Bearer $NETGEN_AUTH_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"role":"server","listen_port":5353,"protocol":"dns","dns_response_rcode":0}' \
     http://<server>:5050/api/stateful_tcp/start

# Hammer it from the same box (or wherever)
curl -X POST -H "Authorization: Bearer $NETGEN_AUTH_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"role":"client","dst_ip":"127.0.0.1","dst_port":5353,
          "protocol":"dns","duration_s":10,"concurrency":4}' \
     http://<server>:5050/api/stateful_tcp/start
```

### SIP-over-TCP (RFC 3261)

The `protocol="sip"` mode sends well-formed SIP REGISTER messages over TCP and bins the response status by class. Useful for testing SBCs, SIP registrars, and reverse proxies that gate on SIP transactions. The server-side simulator mirrors Via/From/To/Call-ID/CSeq from each request per RFC 3261 §8.2.6.2 so real SIP clients accept the response.

```bash
# Registrar simulator returning 401 Unauthorized (drives auth-retry tests)
curl -X POST -H "Authorization: Bearer $NETGEN_AUTH_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"role":"server","listen_port":5060,"protocol":"sip",
          "sip_response_status":401,"sip_response_reason":"Unauthorized"}' \
     http://<server>:5050/api/stateful_tcp/start

# Run REGISTER traffic at it
curl -X POST -H "Authorization: Bearer $NETGEN_AUTH_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"role":"client","dst_ip":"127.0.0.1","dst_port":5060,
          "protocol":"sip","sip_host":"registrar.example.com",
          "duration_s":10,"concurrency":2,"interval_s":0.01}' \
     http://<server>:5050/api/stateful_tcp/start
```

`sip_2xx` / `sip_3xx` / `sip_4xx` / `sip_5xx` / `sip_other` counters bin by response-class. `last_error` carries the status code on 4xx/5xx so the operator can spot "every request hit 503" patterns at a glance.

---

## 9. BGP

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/bgp/status` | Overall BGP status. |
| GET | `/api/bgp/status/<device_id>` | BGP status for a device. |
| POST | `/api/bgp/status/batch` | BGP status for multiple devices. |
| GET | `/api/bgp/neighbors` | BGP neighbors. |
| GET | `/api/bgp/routes` | BGP routes. |
| POST | `/api/bgp/routes/advertise` | Advertise BGP routes. |
| POST | `/api/bgp/routes/withdraw` | Withdraw BGP routes. |
| POST | `/api/bgp/routes/generate` | Generate BGP routes. |
| GET | `/api/bgp/statistics` | BGP statistics. |
| POST | `/api/bgp/cleanup` | Clean up BGP. |
| POST | `/api/bgp/monitor/start` | Start BGP monitor. |
| POST | `/api/bgp/monitor/stop` | Stop BGP monitor. |
| GET | `/api/bgp/monitor/status` | BGP monitor status. |
| POST | `/api/bgp/monitor/force-check` | Force BGP monitor check. |
| POST | `/api/bgp/monitor/config` | Configure BGP monitor. |
| GET | `/api/bgp/pools` | List BGP route pools. |
| POST | `/api/bgp/pools` | Create BGP pool. |
| GET | `/api/bgp/pools/<pool_name>` | Get BGP pool. |
| PUT | `/api/bgp/pools/<pool_name>` | Update BGP pool. |
| DELETE | `/api/bgp/pools/<pool_name>` | Delete BGP pool. |
| POST | `/api/bgp/pools/batch` | Batch create/update BGP pools. |
| GET | `/api/bgp/pools/<pool_name>/usage` | Pool usage. |
| GET | `/api/device/<device_id>/route-pools` | Route pools for device. |
| POST | `/api/device/<device_id>/route-pools` | Assign route pools to device. |
| DELETE | `/api/device/<device_id>/route-pools` | Remove route pools from device. |

**BGP configure (POST `/api/device/bgp/configure`):**
- **Body:** `device_id`, `device_name`, `interface`, `ipv4`, `ipv6`, `bgp_config` (or `bgp`).  
- `bgp_config` can include: `ipv4_enabled`, `ipv6_enabled`, neighbors, ASN, timers, address families, etc.

---

## 10. OSPF

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/ospf/status/<device_id>` | OSPF status for device. |
| GET | `/api/ospf/status/database/<device_id>` | OSPF LSDB for device. |
| POST | `/api/ospf/cleanup` | Clean up OSPF. |
| POST | `/api/ospf/monitor/start` | Start OSPF monitor. |
| POST | `/api/ospf/monitor/stop` | Stop OSPF monitor. |
| GET | `/api/ospf/monitor/status` | OSPF monitor status. |
| POST | `/api/ospf/monitor/force-check` | Force OSPF monitor check. |
| POST | `/api/ospf/monitor/config` | Configure OSPF monitor. |
| GET | `/api/ospf/pools` | List OSPF pools. |
| POST | `/api/ospf/pools` | Create OSPF pool. |
| PUT | `/api/ospf/pools/<pool_name>` | Update OSPF pool. |
| DELETE | `/api/ospf/pools/<pool_name>` | Delete OSPF pool. |

---

## 11. ISIS

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/isis/status/<device_id>` | ISIS status for device. |
| GET | `/api/isis/status/database/<device_id>` | ISIS LSDB for device. |
| POST | `/api/isis/cleanup` | Clean up ISIS. |

---

## 12. FRR

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/frr/status` | Global FRR / container status. |

---

## 13. DHCP

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/dhcp/pools` | List DHCP pools. |
| POST | `/api/dhcp/pools` | Create DHCP pool. |
| GET | `/api/dhcp/pools/<pool_name>` | Get DHCP pool. |
| PUT | `/api/dhcp/pools/<pool_name>` | Update DHCP pool. |
| DELETE | `/api/dhcp/pools/<pool_name>` | Delete DHCP pool. |

---

## 14. ARP & Ping

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/device/ping` | Ping from device. |
| POST | `/api/device/arp/check` | ARP check for device. |
| POST | `/api/device/arp/check/batch` | Batch ARP check. |
| POST | `/api/device/arp/request` | Send ARP request. |
| GET | `/api/device/arp/<device_id>` | Get ARP table for device. |
| POST | `/api/arp/monitor/start` | Start ARP monitor. |
| POST | `/api/arp/monitor/stop` | Stop ARP monitor. |
| GET | `/api/arp/monitor/status` | ARP monitor status. |
| POST | `/api/arp/monitor/force-check` | Force ARP monitor check. |
| POST | `/api/arp/monitor/config` | Configure ARP monitor. |

---

## 15. Capture & PCAP

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/capture/start` | Start packet capture: `interface`, and optionally `filename`, `filter` (tcpdump), `max_packets`, `max_seconds`, `max_bytes_of_each`. |
| POST | `/api/capture/stop` | Stop packet capture. Returns the file, its packets and how many were dropped. |
| GET | `/api/capture/list` | All captures of the server, also those that run, and its free space. |
| POST | `/api/capture/delete` | Delete captures: `filepaths`. |
| GET | `/api/capture/download` | Download capture file. |
| GET | `/api/capture/summary` | Capture summary, of the first 10,000 packets. |
| GET | `/api/pcap/file` | Whether the server has a PCAP file already: `name`, `sha256`, `size`. |
| POST | `/api/pcap/upload` | Upload PCAP file: the file as the body with `?name=`, up to 2 GB, or multipart/form-data. |

---

## 16. Interfaces

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/interfaces` | List server interfaces. |
| POST | `/api/interface/reset` | Reset interface configuration. |

---

## 17. Device Database

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/device/database/info` | Database info and statistics. |
| GET | `/api/device/database/devices` | All devices. Query: `status`. |
| GET | `/api/device/database/devices/<device_id>` | Single device. |
| GET | `/api/device/database/devices/<device_id>/events` | Device events. Query: `limit`. |
| GET | `/api/device/database/devices/<device_id>/statistics` | Device statistics. Query: `hours`. |
| POST | `/api/device/database/backup` | Backup device database. |
| POST | `/api/device/database/restore` | Restore device database. |
| POST | `/api/device/database/cleanup` | Clean up database. |

---

## 18. Pools (BGP / OSPF / DHCP)

- BGP route pools: see [BGP](#5-bgp) section.
- OSPF pools: see [OSPF](#6-ospf) section.
- DHCP pools: see [DHCP](#9-dhcp) section.

---

## 19. DPDK

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/dpdk/status` | DPDK status. |
| GET | `/api/dpdk/interfaces` | DPDK-capable interfaces. |
| POST | `/api/dpdk/bind` | Bind interface to DPDK. |
| POST | `/api/dpdk/unbind` | Unbind interface from DPDK. |
| GET | `/api/dpdk/verify` | Verify DPDK setup. |
| POST | `/api/dpdk/hugepages` | Configure hugepages. |
| GET | `/api/dpdk/cpu-vendor` | CPU vendor info. |
| POST | `/api/dpdk/load_modules` | Load DPDK kernel modules. |
| POST | `/api/dpdk/iommu` | Configure IOMMU. |

---

## 20. AI & Assistant

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/ai/settings` | Get AI settings. |
| POST | `/api/ai/settings` | Update AI settings. |
| POST | `/api/ai/troubleshoot` | Run troubleshooting. |
| POST | `/api/ai/troubleshoot/unified` | Unified troubleshoot. |
| POST | `/api/ai/troubleshoot/code` | Code troubleshoot. |
| POST | `/api/ai/troubleshoot/system` | System troubleshoot. |
| POST | `/api/ai/troubleshoot/integration` | Integration troubleshoot. |
| POST | `/api/ai/chat` | AI chat. |
| POST | `/api/ai/add-config` | Add configuration. |
| POST | `/api/ai/train-case` | Train case. |
| POST | `/api/ai/import-ostg-configs` | Import OSTG configs. |
| POST | `/api/ai/suggest-config-fix` | Suggest config fix. |
| POST | `/api/ai/device/discover` | Discover devices. |
| POST | `/api/ai/device/provision` | Provision device. |
| POST | `/api/ai/device/manage-config` | Manage device config. |
| GET | `/api/ai/device/health/<device_id>` | Device health. |
| POST | `/api/ai/device/auto-remediate` | Auto-remediate device. |
| POST | `/api/ai/test/suggest` | Suggest tests. |
| POST | `/api/ai/test/run` | Run tests. |
| GET | `/api/ai/test/report/<report_id>` | Get test report. |
| GET | `/api/ai/test/reports/<device_id>` | Get device test reports. |
| POST | `/api/ai/test/case/create` | Create test case. |
| GET | `/api/ai/test/case/list` | List test cases. |
| GET/PUT/DELETE | `/api/ai/test/case/<test_id>` | Get/update/delete test case. |
| POST | `/api/ai/pytest/generate` | Generate pytest. |
| POST | `/api/ai/pytest/run` | Run pytest. |
| GET | `/api/ai/pytest/scripts` | List pytest scripts. |
| GET/DELETE | `/api/ai/pytest/script/<script_name>` | Get/delete pytest script. |
| POST | `/api/ai/pytest/generate-device-specific` | Generate device-specific pytest. |
| POST | `/api/ai/pytest/execute-devices` | Execute pytest on devices. |
| POST | `/api/ai/pytest/execute-device-type` | Execute pytest by device type. |
| POST | `/api/ai/code/generate` | Generate code. |
| POST | `/api/ai/code/refactor` | Refactor code. |
| POST | `/api/ai/code/fix` | Fix code. |
| POST | `/api/ai/code/explain` | Explain code. |
| POST | `/api/ai/code/optimize` | Optimize code. |
| POST | `/api/ai/code/test` | Generate tests for code. |
| POST | `/api/ai/code/documentation` | Generate documentation. |
| POST | `/api/ai/code/generate-advanced` | Advanced code generation. |
| POST | `/api/ai/code/generate-network-script` | Generate network script. |
| POST | `/api/ai/code/generate-config` | Generate config. |
| POST | `/api/ai/code/analyze` | Analyze code. |
| POST | `/api/ai/code/security-scan` | Security scan. |
| POST | `/api/ai/code/optimize-suggestions` | Optimization suggestions. |
| POST | `/api/ai/assistant/suggest` | Assistant suggestion. |
| POST | `/api/ai/assistant/learn` | Assistant learn. |
| GET | `/api/ai/assistant/personalize/<user_id>` | Get personalized assistant. |
| POST | `/api/ai/assistant/contextual-help` | Contextual help. |
| POST | `/api/ai/analytics/performance` | Performance analytics. |
| POST | `/api/ai/analytics/traffic` | Traffic analytics. |
| GET | `/api/ai/analytics/protocol/<protocol>` | Protocol analytics. |
| POST | `/api/ai/analytics/insights` | Analytics insights. |
| POST | `/api/ai/test/plan/generate` | Generate test plan. |
| POST | `/api/ai/test/plan/generate-unit` | Generate unit test plan. |
| POST | `/api/ai/test/plan/generate-document` | Generate test document. |
| POST | `/api/ai/test/plan/generate-pytest` | Generate pytest from plan. |
| POST | `/api/ai/test/plan/generate-pytest-from-spec` | Generate pytest from spec. |
| POST | `/api/ai/test/plan/agent` | Test plan agent. |
| POST | `/api/ai/test/generate-unit` | Generate unit tests. |
| POST | `/api/ai/test/generate-integration` | Generate integration tests. |
| POST | `/api/ai/test/generate-suite` | Generate test suite. |
| POST | `/api/ai/test/coverage` | Test coverage. |
| POST | `/api/ai/model/backup` | Backup AI model. |
| POST | `/api/ai/model/train` | Train AI model. |
| POST | `/api/ai/model/activate` | Activate model. |
| POST | `/api/ai/model/rollback` | Rollback model. |
| GET | `/api/ai/model/versions` | List model versions. |

---

## 21. L2 frame generators &amp; multicast

Periodic-frame emitters for the protocols every datacenter / enterprise lab tests. Built on scapy's existing layer definitions so the wire format follows whatever scapy contrib currently ships.

| Method | Path | Description |
|---|---|---|
| POST | `/api/l2/lacp/start` | LACPDU emitter (IEEE 802.1AX) |
| POST | `/api/l2/lldp/start` | LLDP neighbour-discovery advertiser |
| POST | `/api/l2/vrrp/start` | VRRP v2 or v3 master advertisement |
| POST | `/api/l2/igmp/start` | IGMP v2 or v3 membership-report emitter |
| POST | `/api/l2/pim/start`  | PIM Hello (RFC 7761) — adjacency only |
| POST | `/api/l2/bfd/start`  | BFD control packets (RFC 5880) |
| POST | `/api/l2/stop` | Stop one session by ID, or all if no ID given |
| GET  | `/api/l2/sessions` | List all sessions |
| GET  | `/api/l2/peers` | The devices heard on the ports of the server, and which session each belongs to |
| GET  | `/api/l2/stats/<session_id>` | Live counters: frames sent / failed / bytes |

Start bodies (every protocol needs at least `iface`):

```json
// LACP — Slow Protocols multicast at 1s (fast) or 30s (slow) cadence
{ "iface": "eth0", "system_mac": "00:11:22:33:44:01", "key": 1, "fast": true }

// LLDP — Chassis/Port/TTL/SystemName TLVs at 30s default
{ "iface": "eth0", "chassis_id": "netgen-host", "port_id": "eth0",
  "ttl_s": 120, "system_name": "netgen" }

// VRRP v3 IPv4 — sends to 224.0.0.18 at 1s default
{ "iface": "eth0", "version": 3, "vrid": 42, "priority": 200,
  "virtual_ips": ["192.168.1.254"], "src_ip": "10.0.0.1" }

// VRRP v3 IPv6 — sends to ff02::12
{ "iface": "eth0", "version": 3, "family": "ipv6", "vrid": 1,
  "virtual_ips": ["fe80::1"], "src_ip": "fe80::aabb:ccdd:eeff:1" }

// IGMP v2 Report — TTL=1, IP-dst = group, type 0x16
{ "iface": "eth0", "version": 2, "group": "239.1.1.1",
  "src_ip": "10.0.0.10" }

// IGMP v2 Leave — override type byte
{ "iface": "eth0", "version": 2, "group": "239.1.1.1",
  "type_code": 23, "src_ip": "10.0.0.10" }

// PIM Hello — 224.0.0.13, IP-proto 103
{ "iface": "eth0", "hold_time": 105, "dr_priority": 1,
  "generation_id": 2882400001 }
```

Several ports, or several sessions on a port: `ifaces` instead of `iface`, and `count`. `per_port` says what changes from port to port:

| `per_port` | Meaning |
|---|---|
| `same` (default) | The same values on every port. A blank MAC, port ID or address still becomes that of each port. An LACP `system_mac` and a BFD `my_discriminator` always differ. |
| `count` | The numbers go on from port to port: VRID and virtual IPs, IGMP group, PIM generation ID, BFD addresses. LLDP and LACP: as `same`. |
| `bundle` | LACP only: one system and key on all ports, with a port number of its own each, as the members of one LAG. |

```json
// One LAG on two ports
{ "ifaces": ["eth1", "eth2"], "per_port": "bundle", "fast": true }
```

The answer has one entry per port in `results`: `iface`, `session_ids` and `error`. A port that can not start does not stop the others.

`GET /api/l2/peers` starts listening on the network cards of the server (Linux only) and sends nothing. The first call therefore has little to tell; LLDP devices show up within about 30 seconds. `ports` marks the ones that the server itself is reached through as `management`; when the server can't tell, `management_known` is false.

Stats snapshot:

```json
{
  "session_id": "abc-...",
  "protocol": "lacp",
  "iface": "eth0",
  "config": { ... },
  "running": true,
  "counters": {
    "uptime_s": 14.2,
    "frames_sent": 14, "frames_failed": 0,
    "bytes_sent": 1736,
    "last_send_at": 1747044738.4,
    "last_error": null
  }
}
```

`PermissionError` lands in `last_error` and stops the session — scapy's `sendp()` needs `CAP_NET_RAW` (or root) on Linux, and raw sockets are root-only on macOS BSD. Run the server with the capability or as root if you want L2 frames on the wire.

---

## 22. Debug & Utilities

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/debug/mapping` | Get debug mapping. |
| POST | `/api/debug/populate_mapping` | Populate debug mapping. |

---

## General Notes

- **Authentication:** When `NETGEN_AUTH_TOKEN` is set in the server's environment, every endpoint except `/api/health` requires `Authorization: Bearer <token>`. The GUI client and `netgen-cli` auto-inject the header when the same env var is set client-side. See the [Authentication](#authentication) section near the top of this doc for details. For deployments behind a reverse proxy or VPN, use that in addition.
- **Errors:** On failure, endpoints typically return JSON like `{"error": "message"}` with HTTP 4xx/5xx.
- **Logs:** Server logs are written by the server process; use `journalctl -u ostg-server` / `journalctl -u netgen-server` (or equivalent) for debugging.

For request/response examples for a specific endpoint, refer to `run_tgen_server.py` or the GUI client code that calls that endpoint.
