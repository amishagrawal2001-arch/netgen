"""L2 frame generators + multicast protocols REST surface.

Fourth Blueprint extracted from the monolith (after stateful_tcp,
device_db, events). Same ``configure(require_role=...)`` injection
pattern so auth state stays decoupled.

Routes:
  POST /api/l2/<protocol>/start      role=operator
  POST /api/l2/stop                  role=operator   (by session_id or all)
  GET  /api/l2/sessions              role=viewer
  GET  /api/l2/stats/<session_id>    role=viewer
  GET  /api/l2/peers                 role=viewer     (devices heard on the ports)

A start takes one port (``iface``) or several (``ifaces``, a list).

Design note: per-protocol *start* (one endpoint per protocol kind so
the body schema can be protocol-specific), but ONE generic *stop*
that takes a session_id and routes to the right cleaner. There is
no ``/api/l2/<protocol>/stop`` — the stop endpoint is kind-agnostic
by design.

Supported ``<protocol>`` values (v0.2.81): ``lacp``, ``lldp``,
``vrrp``, ``igmp``, ``pim``, ``bfd``.
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Dict, Optional, Tuple

from flask import Blueprint, jsonify, request


l2_bp = Blueprint("l2", __name__)


try:
    from utils import l2_protocols as _l2
except Exception as _l2_imp_err:
    _l2 = None
    logging.warning(f"[L2] utils.l2_protocols unavailable: {_l2_imp_err}")

from utils import l2_peers as _peers


def _noop_role(_role: str):
    def _decorator(fn):
        return fn
    return _decorator


_require_role: Callable[[str], Callable] = _noop_role

# {port: [neighbor, ...]} from the server's own LLDP service.
_lldp_neighbors: Callable[[], dict] = dict

# {port: why} for the ports that this request and the server's own traffic
# go over. Raises when it can't be told.
_management_ports: Optional[Callable[[], Dict[str, str]]] = None


def configure(*, require_role: Optional[Callable] = None,
              lldp_neighbors: Optional[Callable[[], dict]] = None,
              management_ports: Optional[Callable[[], Dict[str, str]]] = None,
              ) -> None:
    global _require_role, _lldp_neighbors, _management_ports
    if management_ports is not None:
        _management_ports = management_ports
    if require_role is not None:
        _require_role = require_role
    if lldp_neighbors is not None:
        _lldp_neighbors = lldp_neighbors


# ──────────────────────────────────────────────────────────────────────
# Per-protocol start handlers — each one validates required fields and
# dispatches to the matching utils.l2_protocols.start_* factory.
# ──────────────────────────────────────────────────────────────────────


# Every factory also accepts vlan_id + vlan_pcp (inline 802.1Q tag) and,
# as of 0.2.60, outer_vlan_id + outer_vlan_pcp for 802.1ad QinQ (S-VLAN).
# Appended to each allow-list so the body fields reach the factory.
_VLAN_KEYS = ("vlan_id", "vlan_pcp", "outer_vlan_id", "outer_vlan_pcp")
_PROTOCOL_FACTORIES = {
    "lacp": ("start_lacp",      ("system_priority", "system_mac", "key",
                                 "port_priority", "port_number", "state",
                                 "fast", "duration_s", "join") + _VLAN_KEYS),
    "lldp": ("start_lldp",      ("chassis_id", "port_id", "system_name",
                                 "system_description", "ttl_s",
                                 "interval_s", "duration_s", "src_mac") + _VLAN_KEYS),
    "vrrp": ("start_vrrp",      ("version", "vrid", "priority",
                                 "virtual_ips", "interval_s", "duration_s",
                                 "src_ip", "src_mac", "family",
                                 # v0.2.83: VRRPv2 auth (RFC 3768 §5.3.6).
                                 # Silently ignored when version=3 per
                                 # RFC 5798 §5.1 (auth removed from v3).
                                 "auth_type", "auth_data") + _VLAN_KEYS),
    "igmp": ("start_igmp",      ("version", "group", "type_code",
                                 "interval_s", "duration_s",
                                 "src_ip", "src_mac") + _VLAN_KEYS),
    "pim":  ("start_pim_hello", ("hold_time", "dr_priority", "generation_id",
                                 "interval_s", "duration_s",
                                 "src_ip", "src_mac") + _VLAN_KEYS),
    "bfd":  ("start_bfd", ("src_ip", "dst_ip", "src_mac", "dst_mac",
                           "my_discriminator", "your_discriminator",
                           "state", "detect_mult", "diag",
                           "desired_min_tx_us", "required_min_rx_us",
                           "required_min_echo_rx_us", "dst_udp_port",
                           "interval_s", "duration_s") + _VLAN_KEYS),
}


@l2_bp.route("/api/l2/<protocol>/start", methods=["POST"])
def l2_start(protocol):
    """Spawn an L2 frame generator session. Operator-only."""
    return _require_role("operator")(_l2_start_impl)(protocol)


def _l2_start_impl(protocol):
    if _l2 is None:
        return jsonify({"error": "l2_protocols module not available"}), 500
    proto = (protocol or "").strip().lower()
    if proto not in _PROTOCOL_FACTORIES:
        return jsonify({
            "error": f"unknown protocol {protocol!r}",
            "supported": sorted(_PROTOCOL_FACTORIES.keys()),
        }), 400

    try:
        body = request.get_json(force=True, silent=True) or {}
    except Exception as exc:
        return jsonify({"error": f"bad JSON: {exc}"}), 400
    if not isinstance(body, dict):
        return jsonify({"error": "the request must be a JSON object"}), 400

    if "ifaces" in body:
        return _start_on_ports(proto, body)
    iface = body.get("iface")
    if not iface:
        return jsonify({"error": "missing field: iface"}), 400
    if not isinstance(iface, str):
        # A list belongs into "ifaces". Such a session could not send, and
        # nothing could tell its peers.
        return jsonify({"error": "iface must be the name of one port"}), 400

    factory_name, allowed_keys = _PROTOCOL_FACTORIES[proto]
    factory = getattr(_l2, factory_name, None)
    if factory is None:
        return jsonify({"error": f"factory {factory_name} not exported"}), 500

    # Filter the body to only the kwargs this factory understands —
    # this way the same body shape is forward-compatible if we later
    # add fields to a factory.
    kwargs = {k: body[k] for k in allowed_keys if k in body}

    # v0.5.271: scale support. `count` in the body triggers the
    # fan-out helper `start_scaled` which spawns N sessions with
    # per-protocol identity increments (VRID, group, discriminator,
    # etc.). count=1 (default when the field is absent or invalid)
    # takes the single-session path so pre-v0.5.271 clients see
    # the same {"session_id": ...} shape they always did.
    try:
        count = int(body.get("count") or 1)
    except (TypeError, ValueError):
        count = 1
    if count > 1:
        try:
            sids = _l2.start_scaled(proto, iface, count, kwargs)
        except ValueError as exc:
            return jsonify({"error": f"scale rejected: {exc}"}), 400
        except Exception as exc:
            logging.error(f"[L2] start_scaled({proto}) failed: {exc}")
            return jsonify({"error": str(exc)}), 500
        _listen_on([iface])
        return jsonify({
            "session_ids": sids,
            "count":       len(sids),
            "requested":   count,
            "protocol":    proto,
            "iface":       iface,
            # session_id kept so pre-v0.5.271 clients that only read
            # this field see the first spawned id (backwards-compat).
            "session_id":  sids[0] if sids else None,
        }), 200

    try:
        sid = factory(iface=iface, **kwargs)
    except TypeError as exc:
        return jsonify({"error": f"bad arguments: {exc}"}), 400
    except Exception as exc:
        logging.error(f"[L2] {factory_name} failed: {exc}")
        return jsonify({"error": str(exc)}), 500
    _listen_on([iface])
    return jsonify({"session_id": sid, "protocol": proto, "iface": iface}), 200


def _start_on_ports(proto, body):
    """Start on every port of ``ifaces``. ``per_port`` says how the numbers
    go on from port to port (see ``l2_protocols.start_on_ports``). A port
    that fails does not stop the others; ``results`` says which did."""
    ifaces = body.get("ifaces")
    if (not isinstance(ifaces, list) or not ifaces
            or not all(isinstance(i, str) for i in ifaces)):
        return jsonify({"error": "ifaces must be a list of port names"}), 400
    _factory, allowed_keys = _PROTOCOL_FACTORIES[proto]
    kwargs = {k: body[k] for k in allowed_keys if k in body}
    try:
        count = int(body.get("count") or 1)
    except (TypeError, ValueError):
        return jsonify({"error": "count must be a number"}), 400
    try:
        results = _l2.start_on_ports(
            proto, ifaces, count, kwargs, str(body.get("per_port") or "same"))
    except (TypeError, ValueError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        logging.error(f"[L2] start_on_ports({proto}) failed: {exc}")
        return jsonify({"error": str(exc)}), 500
    sids = [sid for r in results for sid in r["session_ids"]]
    if not sids:
        return jsonify({
            "error": "; ".join(f"{r['iface']}: {r['error']}" for r in results),
            "results": results}), 500
    _listen_on([r["iface"] for r in results if r["session_ids"]])
    return jsonify({
        "protocol": proto, "results": results, "session_ids": sids,
        "count": len(sids), "requested": len(results) * max(1, count),
        "session_id": sids[0],
    }), 200


def _listen_on(ports):
    """Hear the peers of an emulation from its first frame on."""
    if _peers.supported():
        _peers.FINDER.watch(ports)


@l2_bp.route("/api/l2/peers", methods=["GET"])
def l2_peers():
    """The devices heard on the ports. Viewer-only.

    Asking starts the listener: it hears the frames that arrive on the
    server's network cards and on every port with an emulation, sends
    nothing, and ends by itself some minutes after the last question."""
    return _require_role("viewer")(_l2_peers_impl)()


_protected_cache: Dict[tuple, Tuple[float, Optional[dict]]] = {}
_PROTECTED_TTL = 15.0


def _protected_ports() -> Optional[Dict[str, str]]:
    """{port: why}, or None when the server can't tell. Asked with every
    refresh of every client, and it runs a few commands: kept for a while,
    for each client and each address of the server that it uses, as each may
    come in over another port."""
    if _management_ports is None:
        return None
    try:
        local = request.environ["werkzeug.socket"].getsockname()[0]
    except Exception:
        local = None
    who, now = (request.remote_addr, local), time.monotonic()
    at, ports = _protected_cache.get(who, (0.0, None))
    if at and now - at < _PROTECTED_TTL:
        return ports
    try:
        ports = _management_ports()
    except Exception as exc:
        logging.warning(f"[L2] the server's own ports are not known: {exc}")
        ports = None
    if len(_protected_cache) > 200:
        _protected_cache.clear()
    _protected_cache[who] = (now, ports)
    return ports


def _l2_peers_impl():
    sessions = _l2.list_sessions() if _l2 is not None else []
    if not _peers.supported():
        return jsonify({
            "supported": False, "peers": [], "ports": [], "sessions": {},
            "reason": "Peers can be heard only on a Linux server."}), 200
    running = [s["iface"] for s in sessions if s.get("running")]
    ports = list(dict.fromkeys(_peers.network_cards() + running))
    _peers.FINDER.watch(ports)
    try:
        lldp = _lldp_neighbors() or {}
    except Exception as exc:
        logging.warning(f"[L2] neighbors of the LLDP service: {exc}")
        lldp = {}
    protected = _protected_ports()
    out = _peers.describe(
        sessions, _peers.FINDER.table.peers(), lldp,
        _peers.port_facts(ports, protected), _peers.FINDER.state())
    out.update(supported=True, reason="",
               management_known=protected is not None)
    return jsonify(out), 200


@l2_bp.route("/api/l2/stop", methods=["POST"])
def l2_stop():
    """Stop one L2 session by ID, or all if no session_id given."""
    return _require_role("operator")(_l2_stop_impl)()


def _l2_stop_impl():
    if _l2 is None:
        return jsonify({"error": "l2_protocols module not available"}), 500
    try:
        body = request.get_json(force=True, silent=True) or {}
        sid = (body.get("session_id") or "").strip()
        if sid:
            # v0.5.252 (audit L2-5): stop_session now returns the
            # snapshot (None on unknown session_id). Include it in
            # the response so the client can render post-mortem
            # counters (frames_sent, bytes_sent, last_error) before
            # the eviction happens — pre-fix the row vanished from
            # /api/l2/sessions on the next poll with no data
            # visible to the operator.
            snap = _l2.stop_session(sid)
            return jsonify({
                "stopped":    snap is not None,
                "session_id": sid,
                "snapshot":   snap,
            }), 200
        n = _l2.stop_all_sessions()
        return jsonify({"stopped_all": True, "count": n}), 200
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@l2_bp.route("/api/l2/sessions", methods=["GET"])
def l2_sessions():
    """List every L2 session (running + finished). Viewer-only."""
    return _require_role("viewer")(_l2_sessions_impl)()


def _l2_sessions_impl():
    if _l2 is None:
        return jsonify({"sessions": [], "count": 0}), 200
    sessions = _l2.list_sessions()
    return jsonify({"sessions": sessions, "count": len(sessions)}), 200


@l2_bp.route("/api/l2/stats/<session_id>", methods=["GET"])
def l2_stats(session_id):
    """Per-session live counters (frames sent / failed / bytes). Viewer-only."""
    return _require_role("viewer")(_l2_stats_impl)(session_id)


def _l2_stats_impl(session_id):
    if _l2 is None:
        return jsonify({"error": "l2_protocols module not available"}), 500
    snap = _l2.get_session(session_id)
    if snap is None:
        return jsonify({"error": "not found", "session_id": session_id}), 404
    return jsonify(snap), 200
