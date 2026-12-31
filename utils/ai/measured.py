"""Numbers about the traffic, the protocols and the devices of this server.
Only what is measured: what nobody measures is None, and the answer says so."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from utils.ai import facts

COVERS = "the streams of the last 24 hours, and the devices as they are now"
NOT_MEASURED = "Latency and packets with errors are not measured."
_PROTOCOLS = {"bgp": "BGP", "ospf": "OSPF", "isis": "IS-IS", "is-is": "IS-IS", "dhcp": "DHCP", "vxlan": "VXLAN"}


def _streams(state: facts.Facts, device: Optional[dict] = None) -> List[dict]:
    return [s for s in state.streams if device is None or s.get("interface") == device.get("interface")]


def _row(stream: dict) -> Dict[str, Any]:
    part = facts.lost(stream)
    return {"name": stream.get("stream_name") or stream.get("stream_id"), "status": stream.get("status"),
            "from": stream.get("interface"), "to": stream.get("rx_interface"), "sent": stream.get("tx_count") or 0,
            "received": stream.get("rx_count") if part is not None else None,
            "loss_percent": None if part is None else round(part, 4),
            "packets_per_second": round(float(stream.get("tx_rate") or 0)) if stream.get("status") == "Running" else 0}


def performance(state: facts.Facts, device: Optional[dict] = None) -> Dict[str, Any]:
    streams = _streams(state, device)
    counted = [s for s in streams if facts.lost(s) is not None]
    sent = sum(s.get("tx_count") or 0 for s in counted)
    got = sum(min(s.get("rx_count") or 0, s.get("tx_count") or 0) for s in counted)
    # A share, not percent: so it was described before.
    loss = (sent - got) / sent if sent else None
    found = [f for s in streams for f in facts.of_stream(s, state.ports)]
    if device is not None:
        found = facts.of_device(device, state.devices, state.ports) + found
    else:
        found = state.problems()
    return {"device_id": device.get("device_id") if device else None, "covers": COVERS,
            "metrics": {"packet_loss": loss, "throughput": sum(_row(s)["packets_per_second"] for s in streams),
                        "average_latency": None, "error_rate": None},
            "streams": [_row(s) for s in streams], "not_measured": NOT_MEASURED,
            "insights": [f.what for f in found[:10]] or [_fine(state, streams)]}


def _fine(state: facts.Facts, streams: List[dict]) -> str:
    if not streams and not state.devices:
        return "This server has no devices and had no streams in the last 24 hours, so there is nothing to tell."
    return "netgen sees no problem."


def traffic(state: facts.Facts, wishes: Dict[str, Any]) -> Dict[str, Any]:
    device = facts.find(state.devices, wishes["device_id"]) if wishes.get("device_id") else None
    rows = [_row(s) for s in _streams(state, device)
            if not wishes.get("protocol") or
            str(wishes["protocol"]).lower() in str(s.get("l4") or s.get("protocol") or "").lower()]
    kinds: Dict[str, int] = {}
    for s in _streams(state, device):
        kind = str(s.get("l4") or s.get("protocol") or "other")
        kinds[kind] = kinds.get(kind, 0) + (s.get("tx_count") or 0)
    return {"filters": wishes, "covers": COVERS,
            "traffic_summary": {"total_packets": sum(r["sent"] for r in rows),
                                "packets_per_second": sum(r["packets_per_second"] for r in rows)},
            "protocol_distribution": kinds, "top_flows": sorted(rows, key=lambda r: -r["sent"])[:10],
            "anomalies": [f.what for s in _streams(state, device) for f in facts.of_stream(s, state.ports)],
            "insights": performance(state, device)["insights"]}


def protocol(state: facts.Facts, wanted: str) -> Optional[Dict[str, Any]]:
    """None for a protocol that netgen does not have"""
    name = _PROTOCOLS.get(wanted.lower())
    if name is None:
        return None
    rows = []
    for d in filter(facts._ours, state.devices):
        for proto, up, words in facts.protocols(d):
            if proto.startswith(name):
                running = facts._running(d)
                rows.append({"device_id": d.get("device_id"), "device_name": facts._name(d), "running": running,
                             "established": bool(up) and running, "state": words})
    live = [r for r in rows if r["running"]]
    up = sum(r["established"] for r in live)
    down = [r["device_name"] for r in live if not r["established"]]
    if not rows:
        says = f"{name} is configured on none of the devices."
    elif not live:
        says = f"No device with {name} is running."
    else:
        says = f"{name} is up on {up} of {len(live)} running devices." + (f" Not up: {facts._some(down)}." if down else "")
    return {"protocol": wanted, "covers": "the devices as they are now",
            "statistics": {"total_devices": len(rows), "running": len(live), "established": up,
                           "not_established": len(live) - up,
                           "establishment_rate": round(100 * up / len(live), 1) if live else None},
            "device_status": rows, "insights": [says]}


def suggestions(state: facts.Facts, about: Dict[str, Any]) -> List[Dict[str, Any]]:
    """What is worth doing now, the most urgent first"""
    device = facts.find(state.devices, about.get("device_id")) if about.get("device_id") else None
    stream = next((s for s in state.streams if s.get("stream_id") == about.get("stream_id")), None) \
        if about.get("stream_id") else None
    if device is not None:
        found = facts.of_device(device, state.devices, state.ports)
    elif stream is not None:
        found = facts.of_stream(stream, state.ports)
    else:
        found = state.problems()
    return [{"action": "troubleshoot", "action_type": "troubleshoot", "description": f.what, "steps": f.do,
             "priority": "high" if f.sure >= .8 else "medium", "confidence": f.sure} for f in found[:10]]
