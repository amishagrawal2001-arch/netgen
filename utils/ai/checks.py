"""Quick checks of one device: what netgen knows about it now, as tests with a
report. Own checks are written as a sentence, as in a test plan."""
from __future__ import annotations

import contextlib
import html
import json
import os
import sqlite3
import subprocess
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from utils.ai import facts, test_plans

# {id: (name, what it looks at, category, severity)}
BUILT_IN = {
    "ping_test": ("Gateway answers", "The gateway of the device answers ARP or neighbor discovery; a real switch "
                  "answers a ping.", "connectivity", "high"),
    "interface_status": ("Link is up", "The port of the device has a link.", "connectivity", "critical"),
    "bgp_neighbor_status": ("BGP is up", "Each BGP neighbor is established.", "protocol", "high"),
    "ospf_neighbor_status": ("OSPF is up", "OSPF has a full neighbor.", "protocol", "high"),
    "isis_neighbor_status": ("IS-IS is up", "IS-IS has a neighbor.", "protocol", "high"),
    "packet_loss_test": ("No packets are lost", "The running streams from the port of the device lose nothing.",
                         "performance", "medium")}
_PROTOCOL = {"bgp_neighbor_status": "BGP", "ospf_neighbor_status": "OSPF", "isis_neighbor_status": "IS-IS"}
PASSED, FAILED, SKIPPED = "passed", "failed", "skipped"
Said = Tuple[str, str, List[str]]       # how it went, what was seen, what helps


class Case(NamedTuple):
    test_id: str
    name: str
    description: str = ""       # what has to be true, in one sentence
    category: str = "custom"
    severity: str = "medium"
    expected_result: str = ""
    parameters: Dict[str, Any] = {}


# ------------------------------------------------------------------ measure

def _protocol(name: str, rows: List[dict]) -> Said:
    seen, down = [], []
    for row in rows:
        for proto, up, words in facts.protocols(row):
            if proto == name:
                seen.append(f"{facts._name(row)}: {words}")
                if not up or not facts._running(row):
                    down.append(row)
    if not seen:
        return SKIPPED, f"{name} is not configured.", []
    helps = [step for row in down for f in facts.of_device(row) for step in f.do]
    return FAILED if down else PASSED, "; ".join(seen), helps[:4]


def _gateway(rows: List[dict]) -> Said:
    with_one = [r for r in rows if r.get("ipv4_gateway") or r.get("ipv6_gateway")]
    if not with_one:
        return SKIPPED, "There is no gateway to look for.", []
    off = [facts._name(r) for r in with_one if not facts._running(r)]
    if off:
        return SKIPPED, f"{facts._some(off)} does not run.", ["Start it first."]
    unasked = [facts._name(r) for r in with_one if not r.get("last_arp_check")]
    if unasked:
        return SKIPPED, f"netgen has not looked for the gateway of {facts._some(unasked)} yet.", []
    silent = {facts._name(r): facts._silent_gateway(r) for r in with_one if facts._silent_gateway(r)}
    if silent:
        return FAILED, "; ".join(f"{', '.join(g)} does not answer {name}" for name, g in silent.items()), [
            "Check the VLAN of the switch port, and that the address is up on the other side."]
    return PASSED, "The gateway answers.", []


def _ports(names: List[str], state: facts.Facts) -> Said:
    known = {str(p.get("name")): p for p in state.ports}
    missing = [n for n in names if n not in known]
    if not names or missing:
        return SKIPPED, f"This server has no port {', '.join(missing)}." if missing else "No port is named.", []
    down = [n for n in names if str(known[n].get("operstate") or known[n].get("status")).lower() == "down"]
    if down:
        return FAILED, f"No link: {', '.join(down)}", ["Check the cable or the optic, and the port of the switch."]
    return PASSED, f"Link is up: {', '.join(names)}", []


def _streams(streams: List[dict], allowed: float) -> Said:
    counted = [(s, facts.lost(s)) for s in streams if facts.lost(s) is not None]
    if not counted:
        return SKIPPED, "There is no stream whose packets are counted where they arrive.", []
    bad = [(s, part) for s, part in counted if part > allowed and facts._really(s, part)]
    seen = "; ".join(f"{s.get('stream_name')} loses {part:.3g} %" for s, part in counted)
    return FAILED if bad else PASSED, seen, [step for s, _p in bad for f in facts.of_stream(s) for step in f.do][:4]


def _own(case: Case, state: facts.Facts) -> Said:
    """The sentence of a case that somebody wrote"""
    way = test_plans.check(case.description or case.name, state)
    values = way.values
    if way.kind == "neighbor":
        rows = [facts.find(state.devices, n) for n in values["devices"]]
        return _protocol({"bgp": "BGP", "ospf": "OSPF", "isis": "IS-IS"}[values["protocol"]], [r for r in rows if r])
    if way.kind == "gateway":
        return _gateway([r for r in (facts.find(state.devices, n) for n in values["devices"]) if r])
    if way.kind == "port":
        return _ports(values["ports"], state)
    if way.kind == "stream":
        return _streams([s for s in state.streams if s.get("stream_name") in values["streams"]], values["loss"])
    return SKIPPED, "This needs a test script: make a test plan of it, and run it there." \
        if way.kind != "by hand" else way.says[:1].upper() + way.says[1:], []


def _switch(test_id: str, row: dict) -> Said:
    host = str(row.get("connection_host") or "")
    if test_id == "ping_test" and host and not host.startswith("-"):
        try:
            done = subprocess.run(["ping", "-c", "3", "-W", "2", host], capture_output=True, timeout=15)
            return (PASSED, f"{host} answers.", []) if done.returncode == 0 else (
                FAILED, f"{host} does not answer.", ["Check its address, and the network between."])
        except (OSError, subprocess.TimeoutExpired):
            return FAILED, f"{host} does not answer.", ["Check its address, and the network between."]
    if test_id == "interface_status":
        from utils.external_device_manager import ExternalDeviceManager
        cards = ExternalDeviceManager().get_interface_status(row["device_id"])
        down = [str(c.get("name") or c.get("ifname") or c.get("ifDescr") or "?") for c in cards
                if c.get("status") == "down"]
        if not cards:
            return SKIPPED, "The switch did not tell its interfaces.", ["Check the login in the settings of the device."]
        return (FAILED if down else PASSED), f"{len(cards)} interfaces, down: {facts._some(down) or 'none'}", []
    return SKIPPED, "This can't be tested on a real switch.", []


def measure(case: Case, row: dict, state: facts.Facts) -> Said:
    if case.test_id not in BUILT_IN:
        return _own(case, state)
    if not facts._ours(row):
        return _switch(case.test_id, row)
    if case.test_id in _PROTOCOL:
        return _protocol(_PROTOCOL[case.test_id], [row])
    if case.test_id == "ping_test":
        return _gateway([row])
    port = str(row.get("interface") or "").split("Port: ")[-1].split(" - ")[-1]
    if case.test_id == "interface_status":
        return _ports([port] if port else [], state)
    return _streams([s for s in state.streams if s.get("status") == "Running" and s.get("interface") == row.get(
        "interface")], 0)


def suggested(row: dict) -> List[str]:
    """The built-in checks that make sense for a device"""
    if not facts._ours(row):
        return ["ping_test", "interface_status"]
    has = {name for name, _up, _words in facts.protocols(row)}
    return [i for i in BUILT_IN if i not in _PROTOCOL or _PROTOCOL[i] in has]


def run(cases: List[Case], row: dict, state: facts.Facts, suite: str = "") -> Dict[str, Any]:
    """The report, with the names that programs know since the first version"""
    begun = datetime.now(timezone.utc).isoformat()
    results, helps = [], []
    for case in cases:
        start = datetime.now(timezone.utc)
        how, seen, steps = measure(case, row, state)
        end = datetime.now(timezone.utc)
        helps += [s for s in steps if s not in helps]
        results.append({"test_id": case.test_id, "test_name": case.name, "status": how, "passed": how == PASSED,
                        "actual_result": seen, "error_message": None if how == PASSED else seen,
                        "start_time": start.isoformat(), "end_time": end.isoformat(),
                        "duration": round((end - start).total_seconds(), 3), "result_data": {}})
    count = {how: sum(r["status"] == how for r in results) for how in (PASSED, FAILED, SKIPPED)}
    return {"report_id": str(uuid.uuid4()), "device_id": row.get("device_id"), "device_name": facts._name(row),
            "test_suite_name": suite or "Quick checks", "start_time": begun,
            "end_time": datetime.now(timezone.utc).isoformat(), "total_tests": len(results),
            "passed_tests": count[PASSED], "failed_tests": count[FAILED], "skipped_tests": count[SKIPPED],
            "test_results": results, "recommendations": helps,
            "summary": f"{facts._name(row)}: {count[PASSED]} passed, {count[FAILED]} failed, {count[SKIPPED]} not tested."}


def as_html(report: Dict[str, Any]) -> str:
    def text(value: Any) -> str:
        return html.escape(str(value if value is not None else ""))
    color = {PASSED: "#1a7f37", FAILED: "#cf222e"}
    rows = "".join(f"<tr><td>{text(r.get('test_name'))}</td><td style='color:{color.get(r.get('status'), '#57606a')}'>"
                   f"{text(r.get('status'))}</td><td>{text(r.get('actual_result'))}</td></tr>"
                   for r in report.get("test_results") or ())
    helps = "".join(f"<li>{text(h)}</li>" for h in report.get("recommendations") or ())
    return (f"<!doctype html><meta charset='utf-8'><title>{text(report.get('test_suite_name'))}</title>"
            "<style>body{font:15px sans-serif;margin:2em}td,th{padding:.4em .8em;border-bottom:1px solid #ddd;"
            "text-align:left}</style>"
            f"<h1>{text(report.get('test_suite_name'))}</h1><p>{text(report.get('summary'))} "
            f"{text(str(report.get('end_time'))[:19])} UTC</p>"
            f"<table><tr><th>Check</th><th>Result</th><th>What was seen</th></tr>{rows}</table>"
            + (f"<h2>What helps</h2><ul>{helps}</ul>" if helps else ""))


# --------------------------------------------------------------------- kept

def _own_cases_path() -> str:
    folder = os.environ.get("NETGEN_DATA_DIR") or (
        "/opt/netgen" if os.path.isdir("/opt/netgen") and os.access("/opt/netgen", os.W_OK) else
        os.path.join(os.path.expanduser("~"), ".netgen"))
    return os.path.join(folder, "user_test_cases.db")


class Kept:
    """The own checks and the reports, in the files that the first version
    has made"""

    def __init__(self, cases: str = "", reports: str = "/opt/OSTG/test_reports.db"):
        self.cases_path, self.reports_path = cases or _own_cases_path(), reports

    @contextlib.contextmanager
    def _open(self, path: str, table: str):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with contextlib.closing(sqlite3.connect(path, timeout=20)) as con, con:
            con.execute(f"CREATE TABLE IF NOT EXISTS {table}")
            yield con

    def _cases(self):
        return self._open(self.cases_path, "user_test_cases (test_id TEXT PRIMARY KEY, name TEXT NOT NULL, description "
                          "TEXT, category TEXT, test_function TEXT, parameters TEXT, expected_result TEXT, severity "
                          "TEXT, vendor_specific TEXT, prerequisites TEXT, created_at TIMESTAMP DEFAULT "
                          "CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, created_by TEXT, enabled "
                          "BOOLEAN DEFAULT 1)")

    def cases(self) -> List[Case]:
        with self._cases() as con:
            return [Case(r[0], r[1], r[2] or "", r[3] or "custom", r[4] or "medium", r[5] or "", json.loads(r[6] or "{}"))
                    for r in con.execute("SELECT test_id, name, description, category, severity, expected_result, "
                                         "parameters FROM user_test_cases WHERE enabled = 1 ORDER BY rowid")]

    def keep_case(self, case: Case, new: bool) -> bool:
        """False: a new one that is there already, or an old one that is not"""
        there = any(c.test_id == case.test_id for c in self.cases())
        if there == new:
            return False
        with self._cases() as con:
            con.execute("DELETE FROM user_test_cases WHERE test_id = ?", (case.test_id,))
            con.execute("INSERT INTO user_test_cases (test_id, name, description, category, severity, expected_result, "
                        "parameters) VALUES (?, ?, ?, ?, ?, ?, ?)", (
                            case.test_id, case.name, case.description, case.category, case.severity,
                            case.expected_result, json.dumps(case.parameters)))
        return True

    def drop_case(self, test_id: str) -> bool:
        with self._cases() as con:
            return con.execute("DELETE FROM user_test_cases WHERE test_id = ?", (test_id,)).rowcount > 0

    def _reports(self):
        return self._open(self.reports_path, "test_reports (report_id TEXT PRIMARY KEY, device_id TEXT, device_name "
                          "TEXT, test_suite_name TEXT, start_time TIMESTAMP, end_time TIMESTAMP, total_tests INTEGER, "
                          "passed_tests INTEGER, failed_tests INTEGER, skipped_tests INTEGER, report_data TEXT, "
                          "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")

    _OF_REPORT = ("report_id", "device_id", "device_name", "test_suite_name", "start_time", "end_time", "total_tests",
                  "passed_tests", "failed_tests", "skipped_tests")

    def keep_report(self, report: Dict[str, Any]) -> None:
        with self._reports() as con:
            con.execute(f"INSERT INTO test_reports ({', '.join(self._OF_REPORT)}, report_data) VALUES "
                        f"({', '.join('?' * (len(self._OF_REPORT) + 1))})",
                        [report[n] for n in self._OF_REPORT] + [json.dumps(report)])

    def report(self, report_id: str) -> Optional[Dict[str, Any]]:
        with self._reports() as con:
            row = con.execute("SELECT report_data FROM test_reports WHERE report_id = ?", (report_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def reports(self, device_id: str, most: int = 10) -> List[Dict[str, Any]]:
        with self._reports() as con:
            return [dict(zip(self._OF_REPORT, row)) for row in con.execute(
                f"SELECT {', '.join(self._OF_REPORT)} FROM test_reports WHERE device_id = ? ORDER BY start_time DESC "
                "LIMIT ?", (device_id, most))]
