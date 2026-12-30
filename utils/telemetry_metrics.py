"""netgen's own numbers for Prometheus: the page /metrics.

Its counts are those that the client shows. Every line names this server, so
that several servers can be stored in one database.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional

HELP = {
    "netgen_info": "The version of netgen on this server.",
    "netgen_stream_running": "1 while the stream sends.",
    "netgen_stream_start_time_seconds": "When the stream was started.",
    "netgen_stream_sent_packets_total": "Packets that the stream has sent since its start.",
    "netgen_stream_received_packets_total": "Packets of the stream that its receiver has counted.",
    "netgen_stream_lost_packets": "Sent and not received. While a stream runs, packets on the "
                                  "way count as lost.",
    "netgen_stream_sent_bytes_total": "Bytes that the stream has sent since its start.",
    "netgen_stream_sent_messages_total": "Messages that an RDMA stream has sent.",
    "netgen_stream_received_messages_total": "Messages that an RDMA stream has received.",
    "netgen_port_up": "1 if the port has a link.",
    "netgen_port_speed_bits_per_second": "The speed of the port.",
    "netgen_port_sent_packets_total": "All packets that left the port.",
    "netgen_port_received_packets_total": "All packets that came in on the port.",
    "netgen_port_sent_bytes_total": "All bytes that left the port.",
    "netgen_port_received_bytes_total": "All bytes that came in on the port.",
    "netgen_port_errors_total": "Errors of the port in both directions.",
    "netgen_neighbor_info": "What LLDP says is on the other side of the port.",
    "netgen_device_running": "1 while the emulated device runs.",
    "netgen_device_protocol_up": "1 if the protocol of an emulated device has its neighbours.",
}


def _label(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class Page:
    def __init__(self, server: str):
        self.server = server
        self.lines: Dict[str, List[str]] = {}

    def add(self, name: str, value: Any, **labels: Any) -> None:
        if value is None or isinstance(value, str):
            return
        text = ",".join(f'{key}="{_label(v)}"' for key, v in
                        {"server": self.server, **labels}.items() if v not in (None, ""))
        self.lines.setdefault(name, []).append(
            f"{name}{{{text}}} {value:.10g}" if isinstance(value, float)
            else f"{name}{{{text}}} {int(value)}")

    def text(self) -> str:
        out = []
        for name, lines in self.lines.items():
            kind = "counter" if name.endswith("_total") else "gauge"
            # The same series twice makes Prometheus refuse the whole page.
            seen, once = set(), []
            for line in lines:
                series = line.rpartition(" ")[0]
                if series not in seen:
                    seen.add(series)
                    once.append(line)
            out += [f"# HELP {name} {HELP[name]}", f"# TYPE {name} {kind}", *once]
        return "\n".join(out) + "\n"


def seconds_of(stamp: Any) -> Optional[float]:
    """The time of a stamp of the database, which are all in UTC."""
    if isinstance(stamp, (int, float)):
        return float(stamp)
    try:
        when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()


def add_streams(page: Page, rows: Iterable[Dict[str, Any]]) -> None:
    for row in rows:
        labels = {"stream": row.get("stream_name") or row.get("stream_id"),
                  "stream_id": row.get("stream_id"), "port": row.get("interface"),
                  "rx_port": row.get("rx_interface")}
        sent, received = row.get("tx_count") or 0, row.get("rx_count") or 0
        page.add("netgen_stream_running", row.get("status") == "Running", **labels)
        page.add("netgen_stream_start_time_seconds", seconds_of(row.get("started_at")), **labels)
        if row.get("engine") == "rdma":
            page.add("netgen_stream_sent_messages_total", sent, **labels)
            page.add("netgen_stream_received_messages_total", received, **labels)
            continue
        page.add("netgen_stream_sent_packets_total", sent, **labels)
        page.add("netgen_stream_sent_bytes_total", sent * (row.get("frame_size") or 0), **labels)
        # Without flow tracking nobody counts what arrives.
        if row.get("flow_tracking_enabled"):
            page.add("netgen_stream_received_packets_total", received, **labels)
            page.add("netgen_stream_lost_packets", max(0, sent - received), **labels)


def add_ports(page: Page, rows: Iterable[Dict[str, Any]],
              neighbors: Dict[str, List[Dict[str, Any]]]) -> None:
    for row in rows:
        port = row.get("name")
        if not port or port == "lo":
            continue
        page.add("netgen_port_up", row.get("status") == "up", port=port)
        speed = row.get("speed")
        if isinstance(speed, (int, float)) and speed > 0:
            page.add("netgen_port_speed_bits_per_second", int(speed) * 1000000, port=port)
        for key, name in (("tx", "sent_packets"), ("rx", "received_packets"),
                          ("sent_bytes", "sent_bytes"), ("received_bytes", "received_bytes"),
                          ("errors", "errors")):
            page.add(f"netgen_port_{name}_total", row.get(key), port=port)
        for one in neighbors.get(port) or ():
            page.add("netgen_neighbor_info", 1, port=port, neighbor=one.get("sys_name"),
                     neighbor_port=one.get("port_id"), neighbor_port_name=one.get("port_descr"))


def add_devices(page: Page, rows: Iterable[Dict[str, Any]]) -> None:
    for row in rows:
        labels = {"device": row.get("device_name"), "device_id": row.get("device_id"),
                  "port": row.get("server_interface") or row.get("interface")}
        page.add("netgen_device_running", str(row.get("status")).lower() == "running", **labels)
        protocols = row.get("protocols") or []
        if isinstance(protocols, str):
            protocols = protocols.replace("[", "").replace("]", "").replace('"', "").split(",")
        have = {str(p).strip().upper().replace("-", "") for p in protocols}
        for name, key in (("BGP", "bgp_established"), ("OSPF", "ospf_established"),
                          ("ISIS", "isis_established")):
            if name in have:
                page.add("netgen_device_protocol_up", bool(row.get(key)),
                         protocol="IS-IS" if name == "ISIS" else name, **labels)


def page(server: str, version: str, streams: Callable[[], list], ports: Callable[[], list],
         neighbors: Callable[[], dict], devices: Callable[[], list], log=None) -> str:
    """The whole page. A part that can't be read is left out, the others are
    there: a database that is locked must not hide the counts of a test."""
    made = Page(server)
    made.add("netgen_info", 1, version=version)

    def ports_and_neighbors(to):
        try:
            beside = neighbors()
        except Exception:  # noqa: BLE001
            beside = {}
        add_ports(to, ports(), beside)

    for part in (lambda to: add_streams(to, streams()), ports_and_neighbors,
                 lambda to: add_devices(to, devices())):
        try:
            part(made)
        except Exception as exc:  # noqa: BLE001
            if log:
                log(f"[METRICS] a part is missing: {exc}")
    return made.text()
