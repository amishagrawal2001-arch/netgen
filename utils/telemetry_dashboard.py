"""A ready-made dashboard for the user's own Grafana. The file has no address
and no login: Grafana asks for the data source."""
from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

SOURCE = {"type": "prometheus", "uid": "${datasource}"}
STREAM = 'stream=~"$stream"'
PORT = 'switch=~"$switch", port=~"$port"'


def _rate(name: str, which: str) -> str:
    return f"rate({name}{{{which}}}[$__rate_interval])"


# (title, unit of Grafana, what it says, [(query, name of the line)]), two in a row
PANELS: List[Tuple[str, List[Tuple[str, str, str, List[Tuple[str, str]]]]]] = [
    ("Test traffic of netgen", [
        ("Lost packets", "pps", "What each stream sent and nobody received.", [
            (f"clamp_min(sum by (stream) ({_rate('netgen_stream_sent_packets_total', STREAM)}) - "
             f"sum by (stream) ({_rate('netgen_stream_received_packets_total', STREAM)}), 0)",
             "{{stream}}")]),
        ("Dropped by the switches", "pps",
         "By queue. The same shape as the lost packets points to the place of the loss.", [
             (f"{_rate('switch_queue_dropped_packets_total', PORT)} > 0",
              "{{switch}} {{port}}, queue {{queue}}"),
             (f"{_rate('switch_port_out_discards_total', PORT)} > 0",
              "{{switch}} {{port}}, all queues"),
             (f"{_rate('switch_port_in_discards_total', PORT)} > 0",
              "{{switch}} {{port}}, coming in")]),
        ("Sent and received", "pps", "", [
            (f"sum by (stream) ({_rate('netgen_stream_sent_packets_total', STREAM)})",
             "{{stream}} sent"),
            (f"sum by (stream) ({_rate('netgen_stream_received_packets_total', STREAM)})",
             "{{stream}} received")]),
        ("Ports of the netgen servers", "bps", "", [
            ("rate(netgen_port_sent_bytes_total[$__rate_interval]) * 8 > 0",
             "{{server}} {{port}} sent"),
            ("rate(netgen_port_received_bytes_total[$__rate_interval]) * 8 > 0",
             "{{server}} {{port}} received")]),
    ]),
    ("Switches", [
        ("Traffic out of the ports", "bps", "", [
            (f"{_rate('switch_port_out_bytes_total', PORT)} * 8", "{{switch}} {{port}}")]),
        ("Traffic into the ports", "bps", "", [
            (f"{_rate('switch_port_in_bytes_total', PORT)} * 8", "{{switch}} {{port}}")]),
        ("Queues", "pps", "", [
            (f"{_rate('switch_queue_out_packets_total', PORT)} > 0",
             "{{switch}} {{port}}, queue {{queue}}")]),
        ("Pause frames (PFC) and ECN marks", "pps",
         "A switch that is full asks its neighbours to wait, or marks packets.", [
             (f"{_rate('switch_pfc_in_frames_total', PORT)} > 0",
              "{{switch}} {{port}} got PFC, priority {{priority}}"),
             (f"{_rate('switch_pfc_out_frames_total', PORT)} > 0",
              "{{switch}} {{port}} sent PFC, priority {{priority}}"),
             (f"{_rate('switch_queue_ecn_marked_packets_total', PORT)} > 0",
              "{{switch}} {{port}} marked, queue {{queue}}")]),
        ("Damaged packets", "pps", "Look at the cable and the optics of this port.", [
            (f"{_rate('switch_port_in_errors_total', PORT)} > 0", "{{switch}} {{port}}")]),
        ("BGP, OSPF and IS-IS neighbours", "", "1 is up, 0 is down.", [
            ('switch_session_up{switch=~"$switch"}', "{{switch}} {{protocol}} {{neighbor}}")]),
        ("Optics: power that comes in", "dBm", "", [
            ('switch_optic_in_power_dbm{switch=~"$switch"}',
             "{{switch}} {{component}} {{channel}}")]),
        ("CPU", "percent", "", [
            ('switch_cpu_percent{switch=~"$switch"}', "{{switch}} {{cpu}}")]),
    ]),
]


def _choice(name: str, label: str, query: str) -> Dict[str, Any]:
    return {"name": name, "label": label, "type": "query", "datasource": SOURCE,
            "definition": query, "query": {"query": query, "refId": name}, "refresh": 2,
            "sort": 1, "multi": True, "includeAll": True, "allValue": ".*",
            "current": {"selected": True, "text": ["All"], "value": ["$__all"]}, "options": []}


def _panel(number: int, x: int, y: int, title, unit, text, queries) -> Dict[str, Any]:
    return {
        "id": number, "type": "timeseries", "title": title, "description": text,
        "datasource": SOURCE, "gridPos": {"h": 8, "w": 12, "x": x, "y": y},
        "fieldConfig": {"defaults": {
            "unit": unit or "none", **({} if unit == "dBm" else {"min": 0}),
            "custom": {"drawStyle": "line", "lineWidth": 2, "fillOpacity": 0,
                       "showPoints": "never", "spanNulls": False}}, "overrides": []},
        "options": {"legend": {"showLegend": True, "displayMode": "list", "placement": "bottom"},
                    "tooltip": {"mode": "multi", "sort": "desc"}},
        "targets": [{"refId": chr(65 + n), "datasource": SOURCE, "expr": query,
                     "legendFormat": name, "editorMode": "code", "range": True}
                    for n, (query, name) in enumerate(queries)]}


def dashboard() -> Dict[str, Any]:
    panels: List[Dict[str, Any]] = []
    y, number = 0, 1
    for heading, some in PANELS:
        panels.append({"id": number, "type": "row", "title": heading, "collapsed": False,
                       "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}, "panels": []})
        y, number = y + 1, number + 1
        for place, one in enumerate(some):
            panels.append(_panel(number, 12 * (place % 2), y + 8 * (place // 2), *one))
            number += 1
        y += 8 * ((len(some) + 1) // 2)
    return {
        "title": "netgen telemetry", "tags": ["netgen"], "timezone": "browser", "editable": True,
        "schemaVersion": 39, "version": 1, "refresh": "10s",
        "time": {"from": "now-15m", "to": "now"}, "graphTooltip": 1,
        "templating": {"list": [
            {"name": "datasource", "label": "Data source", "type": "datasource",
             "query": "prometheus", "refresh": 1, "hide": 0, "options": []},
            _choice("switch", "Switch", "label_values(switch_port_up, switch)"),
            _choice("port", "Port", 'label_values(switch_port_up{switch=~"$switch"}, port)'),
            _choice("stream", "Stream", "label_values(netgen_stream_running, stream)")]},
        "annotations": {"list": []}, "panels": panels}


def text() -> str:
    return json.dumps(dashboard(), indent=1) + "\n"


def queries() -> List[str]:
    """Every query, as Prometheus gets it with everything chosen"""
    out = []
    for _heading, some in PANELS:
        for *_about, asks in some:
            out += [q.replace("$__rate_interval", "1m").replace("$switch", ".*")
                    .replace("$port", ".*").replace("$stream", ".*") for q, _name in asks]
    return out
