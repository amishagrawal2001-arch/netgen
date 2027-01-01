"""Protocol/VXLAN status tables must not do HTTP on the UI thread.

Live macOS `sample` of the client connected to srv06 caught the main thread
in QTimer::timerEvent -> PyQt slot -> sock_recv_into for 0.9-1.5 s every
10-30 s: the BGP (30 s), OSPF (20 s), IS-IS (20 s) monitor timers and the
VXLAN (10 s) timer each did one synchronous requests.get per device or
neighbor (VXLAN: one full-DB GET) inside the table render. They now render
from utils.device_db_snapshot, fetched by one bulk GET in a QThread.
"""
import ast
import json
import os
import textwrap
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QObject  # noqa: E402

from utils import device_db_snapshot as snapmod  # noqa: E402
from utils.device_db_snapshot import (  # noqa: E402
    FOUND, MISSING, PENDING, DeviceDbSnapshot, _SnapshotWorker, ospf_status_from_row,
)

REPO = Path(__file__).resolve().parents[1]
SERVER = "http://srv:5050"


class _Tab(QObject):
    def __init__(self, server=SERVER, all_devices=None):
        super().__init__()
        self.server = server
        self.main_window = MagicMock()
        self.main_window.all_devices = all_devices or {}

    def get_server_url(self, silent=False):
        return self.server


def _snap(qapp, **kw):
    tab = _Tab(**kw)
    return tab, DeviceDbSnapshot(tab)


def _land(snap, rows, ok=True, server=SERVER):
    snap._on_done({"server": server, "rows": rows, "ok": ok, "error": "" if ok else "ConnectionError"})


# ── snapshot semantics ────────────────────────────────────────────

def test_pending_until_first_fetch_then_found_or_missing(qapp):
    _, snap = _snap(qapp)
    assert snap.lookup("d1") == (PENDING, None)
    assert snap.rows() == []
    _land(snap, {"d1": {"device_id": "d1", "status": "Running"}})
    assert snap.lookup("d1")[0] == FOUND
    assert snap.lookup("gone") == (MISSING, None)
    assert [r["device_id"] for r in snap.rows()] == ["d1"]


def test_server_switch_reads_pending_again(qapp):
    tab, snap = _snap(qapp)
    _land(snap, {"d1": {"device_id": "d1"}})
    tab.server = "http://other:5050"
    assert snap.lookup("d1") == (PENDING, None)
    assert not snap.is_fresh()


def test_one_failed_fetch_keeps_rows_second_drops_them(qapp):
    _, snap = _snap(qapp)
    _land(snap, {"d1": {"device_id": "d1"}})
    _land(snap, {}, ok=False)
    assert snap.lookup("d1")[0] == FOUND            # transient blip
    _land(snap, {}, ok=False)
    assert snap.lookup("d1") == (MISSING, None)     # really unreachable


def test_invalidate_forget_rows_reads_missing_and_stale(qapp):
    _, snap = _snap(qapp)
    _land(snap, {"d1": {"device_id": "d1"}})
    assert snap.is_fresh()
    snap.invalidate(forget_rows=True)
    assert snap.lookup("d1") == (MISSING, None)
    assert not snap.is_fresh()


def test_request_refresh_coalesces_and_runs_each_callback_once(qapp):
    _, snap = _snap(qapp)
    calls = []
    with patch.object(_SnapshotWorker, "start") as start:
        snap.request_refresh("bgp", lambda: calls.append("bgp"))
        snap.request_refresh("ospf", lambda: calls.append("ospf"))
        snap.request_refresh("bgp", lambda: calls.append("bgp"))   # same key: one render
        assert start.call_count == 1                               # one fetch in flight
    assert snap.is_fetching()
    _land(snap, {})
    assert sorted(calls) == ["bgp", "ospf"]
    assert not snap.is_fetching()


def test_request_refresh_with_fresh_snapshot_renders_now_without_fetch(qapp):
    _, snap = _snap(qapp)
    _land(snap, {})
    calls = []
    with patch.object(_SnapshotWorker, "start") as start:
        snap.request_refresh("bgp", lambda: calls.append(1), max_age=5.0)
    assert calls == [1] and start.call_count == 0


def test_ensure_fresh_noop_when_fresh_fetches_when_stale(qapp, monkeypatch):
    _, snap = _snap(qapp)
    _land(snap, {})
    with patch.object(_SnapshotWorker, "start") as start:
        snap.ensure_fresh("ospf", lambda: None)
        assert start.call_count == 0
        snap._of[SERVER].fetched_at = time.monotonic() - (snapmod.FRESH_SEC + 1)
        snap.ensure_fresh("ospf", lambda: None)
        assert start.call_count == 1


def test_render_after_landing_does_not_refetch(qapp):
    """render -> ensure_fresh -> fetch -> land -> render: the second render
    sees a fresh snapshot, so there is no fetch loop."""
    _, snap = _snap(qapp)
    renders = []

    def render():
        renders.append(1)
        snap.ensure_fresh("ospf", render)

    with patch.object(_SnapshotWorker, "start") as start:
        render()
        _land(snap, {})
        assert start.call_count == 1
    assert len(renders) == 2


def test_invalidate_mid_fetch_discards_that_result_and_refetches(qapp):
    """A fetch that started before a force-check / Clear-All must not paint:
    its result is dropped, a new fetch starts, renders wait for it."""
    _, snap = _snap(qapp)
    _land(snap, {"d1": {"device_id": "d1", "status": "Running"}})
    renders = []
    with patch.object(_SnapshotWorker, "start") as start:
        snap.request_refresh("ospf", lambda: renders.append(snap.lookup("d1")[0]))
        snap.invalidate(forget_rows=True)                   # e.g. Clear All mid-fetch
        _land(snap, {"d1": {"device_id": "d1"}})            # pre-wipe result lands
        assert renders == [] and start.call_count == 2      # dropped, re-fetching
        assert snap.lookup("d1") == (MISSING, None)         # wipe not undone
        _land(snap, {})                                     # post-wipe result
    assert renders == [MISSING]
    assert snap.is_fresh()


def test_manual_refresh_probes_rerender_from_a_post_probe_fetch():
    """After the probe the rows are fetched anew, and only then painted."""
    from tests.devices_window import run_devices
    out = run_devices("""
found = {}
for slug in ("bgp", "ospf", "isis"):
    handler, steps = getattr(d, slug + "_handler"), []
    SERVERS[0].answers[("POST", f"/api/{slug}/monitor/force-check")] = lambda request, steps=steps: (steps.append("probe"), {})[1]
    rows = SERVERS[0].answers[DEVICES]
    SERVERS[0].answers[DEVICES] = lambda request, steps=steps, rows=rows: (steps.append("rows"), rows)[1]
    table = getattr(d, slug + "_table"); wait(lambda: table.rowCount()); wait(lambda: not d.device_db_snapshot.is_fetching()); pump(.6)
    steps.clear(); table.model().rowsInserted.connect(lambda *a, steps=steps: steps.append("paint"))
    getattr(handler, f"refresh_{slug}_status")(); wait(lambda: "probe" in steps and "paint" in steps[steps.index("probe"):]); found[slug] = steps
    SERVERS[0].answers[DEVICES] = rows
say(found=found)
""", '''
has(SERVERS[0], row("a1", bgp_config=BGP, ospf_config=OSPF, isis_config=ISIS, protocols=["BGP", "OSPF", "ISIS"]))
''')
    for slug, steps in out["found"].items():
        # OSPF and IS-IS show what is known first; that is before the probe
        after = list(dict.fromkeys(steps[steps.index("probe"):]))
        assert after == ["probe", "rows", "paint"], (slug, steps)


def test_no_server_drops_callbacks_and_starts_nothing(qapp):
    _, snap = _snap(qapp, server=None)
    with patch.object(_SnapshotWorker, "start") as start:
        snap.request_refresh("bgp", lambda: None)
    assert start.call_count == 0 and not snap.is_fetching()


def test_callback_error_does_not_block_others(qapp):
    _, snap = _snap(qapp)
    calls = []
    with patch.object(_SnapshotWorker, "start"):
        snap.request_refresh("a", lambda: 1 / 0)
        snap.request_refresh("b", lambda: calls.append("b"))
    _land(snap, {})
    assert calls == ["b"]


# ── worker (off-thread fetch) ─────────────────────────────────────

def _session_returning(*responses):
    """Stand-in for requests: s.get replays responses (the worker calls the
    module-level requests.get, which run_tgen_client wraps with auth)."""
    s = MagicMock()
    s.get.side_effect = list(responses)
    return s


def _resp(status, body):
    r = MagicMock(status_code=status)
    r.json.return_value = body
    return r


def _run_worker(qapp, session, want=()):
    w = _SnapshotWorker(SERVER, want)
    got = []
    w.done.connect(got.append)
    with patch("requests.get", new=session.get):
        w.run()
    return got[0]


def test_worker_sends_the_clients_bearer_token(qapp, monkeypatch):
    """run_tgen_client adds `Authorization: Bearer` by wrapping module-level
    requests.get & co. A Session bypassed that: every snapshot fetch got 401
    on an auth server and all four tables read Unknown/Down."""
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    import requests

    seen = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            ok = self.headers.get("Authorization") == "Bearer s3cret"
            if not ok:
                body = b"{}"
            elif self.path.endswith("/devices"):
                body = _json.dumps({"devices": [{"device_id": "a"}, {"device_id": "b"}]}).encode()
            else:
                body = _json.dumps({"device_id": self.path.rsplit("/", 1)[1]}).encode()
            self.send_response(200 if ok else 401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    real_get = requests.get

    def wrapped(url, **kw):                              # same shape as launch()'s wrapper
        h = dict(kw.get("headers") or {})
        h.setdefault("Authorization", "Bearer s3cret")
        kw["headers"] = h
        return real_get(url, **kw)

    monkeypatch.setattr(requests, "get", wrapped)
    monkeypatch.setattr(snapmod, "_SERVER_ROW_CAP", 2)  # force the per-id tail too
    try:
        w = _SnapshotWorker(f"http://127.0.0.1:{srv.server_address[1]}", ["a", "c"])
        got = []
        w.done.connect(got.append)
        w.run()
    finally:
        srv.shutdown()
    assert got[0]["ok"] and set(got[0]["rows"]) == {"a", "b", "c"}, got[0]
    assert [a for _, a in seen] == ["Bearer s3cret", "Bearer s3cret"], seen


def test_snapshot_never_uses_a_requests_session():
    src = (REPO / "utils/device_db_snapshot.py").read_text(encoding="utf-8")
    assert "Session(" not in src


def test_worker_one_bulk_get_keyed_by_device_id(qapp):
    s = _session_returning(_resp(200, {"devices": [{"device_id": "a"}, {"device_id": "b"}], "count": 2}))
    out = _run_worker(qapp, s, want=["a", "b", "ghost"])
    assert out["ok"] and set(out["rows"]) == {"a", "b"}
    assert s.get.call_count == 1
    assert s.get.call_args.args[0] == f"{SERVER}/api/device/database/devices"


def test_worker_fetches_missing_ids_only_when_list_is_capped(qapp, monkeypatch):
    monkeypatch.setattr(snapmod, "_SERVER_ROW_CAP", 2)
    s = _session_returning(
        _resp(200, {"devices": [{"device_id": "a"}, {"device_id": "b"}]}),
        _resp(200, {"device_id": "c"}),
    )
    out = _run_worker(qapp, s, want=["a", "c"])
    assert set(out["rows"]) == {"a", "b", "c"}
    assert s.get.call_args.args[0] == f"{SERVER}/api/device/database/devices/c"


def test_worker_unreachable_reports_failure(qapp):
    import requests
    s = MagicMock()
    s.__enter__.return_value = s
    s.get.side_effect = requests.ConnectionError()
    out = _run_worker(qapp, s)
    assert out["ok"] is False and out["error"] == "ConnectionError"


_REAL_THREAD_SCRIPT = r'''
import sys
from unittest.mock import MagicMock, patch
from PyQt5.QtCore import QCoreApplication, QEventLoop, QObject, QThread, QTimer
from utils.device_db_snapshot import FOUND, DeviceDbSnapshot

app = QCoreApplication([])
class Tab(QObject):
    main_window = MagicMock(all_devices={})
    def get_server_url(self, silent=False):
        return "http://srv:5050"
tab = Tab()
snap = DeviceDbSnapshot(tab)
seen = {}
loop = QEventLoop()
def render():
    seen["ui_thread"] = QThread.currentThread() is app.thread()
    loop.quit()
resp = MagicMock(status_code=200)
resp.json.return_value = {"devices": [{"device_id": "a"}]}
s = MagicMock()
s.get.return_value = resp
with patch("requests.get", new=s.get):
    snap.request_refresh("bgp", render)
    QTimer.singleShot(5000, loop.quit)
    loop.exec_()
print("UI_THREAD", seen.get("ui_thread"), "FOUND", snap.lookup("a")[0] == FOUND)
'''


def test_worker_result_reaches_ui_thread_slot():
    """Real QThread: the done signal is queued to the snapshot's thread and
    the render callback runs there. Own process: a live event loop inside
    the suite would also dispatch other tests' leftover events."""
    import subprocess
    import sys
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONPATH=str(REPO))
    out = subprocess.run([sys.executable, "-c", _REAL_THREAD_SCRIPT], cwd=REPO, env=env,
                         capture_output=True, text=True, timeout=60)
    assert "UI_THREAD True FOUND True" in out.stdout, out.stdout + out.stderr


# ── row → OSPF status (parity with GET /api/ospf/status/database/<id>) ──

def test_ospf_status_from_row_matches_server_endpoint_shape():
    row = {"ospf_ipv4_running": 1, "ospf_state": "Full",
           "ospf_neighbors": json.dumps([{"type": "IPv4", "state": "Full/DR", "neighbor_id": "1.1.1.1"}])}
    st = ospf_status_from_row(row)
    assert st["ospf_ipv4_running"] == 1 and st["ospf_state"] == "Full"
    assert st["neighbors"][0]["neighbor_id"] == "1.1.1.1"
    assert ospf_status_from_row({"ospf_neighbors": "not json"})["neighbors"] == []
    assert ospf_status_from_row({})["neighbors"] == []
    src = (REPO / "run_tgen_server.py").read_text(encoding="utf-8")
    start = src.index("def get_device_ospf_status_from_database")
    endpoint = src[start:start + 3000]
    for key in st:
        if key != "neighbors":
            assert f"'{key}'" in endpoint, f"{key} not in the server's ospf_status"


# ── handlers read the snapshot, never the network ─────────────────

class _Parent:
    def __init__(self, snap):
        self.device_db_snapshot = snap


def _no_network():
    return patch("requests.get", side_effect=AssertionError("HTTP on the UI thread"))


def test_bgp_state_from_snapshot(qapp):
    from utils.devices_tab_bgp import BGPHandler
    _, snap = _snap(qapp)
    h = BGPHandler.__new__(BGPHandler)
    h.parent = _Parent(snap)
    dev = {"IPv4": "10.0.0.2", "Gateway": "10.0.0.1"}
    with _no_network():
        assert h._get_bgp_neighbor_state_from_database("d1", "10.0.0.1", dev) == "Checking"
        _land(snap, {"d1": {"device_id": "d1", "status": "Running", "bgp_ipv4_established": True,
                            "bgp_ipv6_state": "Active"}})
        assert h._get_bgp_neighbor_state_from_database("d1", "10.0.0.1", dev) == "Established"
        assert h._get_bgp_neighbor_state_from_database("d1", "2001::1", dev) == "Active"
        assert h._get_bgp_neighbor_state_from_database("gone", "10.0.0.1", dev) == "Unknown"


def test_isis_status_from_snapshot(qapp):
    from utils.devices_tab_isis import ISISHandler
    _, snap = _snap(qapp)
    h = ISISHandler.__new__(ISISHandler)
    h.parent = _Parent(snap)
    with _no_network():
        assert h._get_isis_status_from_database("d1") == {"_pending": True}
        _land(snap, {"d1": {"device_id": "d1", "isis_established": True,
                            "isis_neighbors": json.dumps([{"state": "Up", "system_id": "0000.0000.0001"}])}})
        st = h._get_isis_status_from_database("d1")
        assert st["isis_established"] is True and st["neighbors"][0]["system_id"] == "0000.0000.0001"
        assert h._get_isis_status_from_database("gone") == {}


# ── source guards ─────────────────────────────────────────────────

def _func_src(rel, name):
    src = (REPO / rel).read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return textwrap.dedent(ast.get_source_segment(src, node))
    raise AssertionError(f"{name} not found in {rel}")


def _has_call(fn_src, dotted):
    for node in ast.walk(ast.parse(fn_src)):
        if isinstance(node, ast.Call):
            f = node.func
            parts = []
            while isinstance(f, ast.Attribute):
                parts.append(f.attr)
                f = f.value
            if isinstance(f, ast.Name):
                parts.append(f.id)
            if ".".join(reversed(parts)).endswith(dotted):
                return True
    return False


@pytest.mark.parametrize("rel,name", [
    ("utils/devices_tab_bgp.py", "update_bgp_table"),
    ("utils/devices_tab_bgp.py", "_get_bgp_neighbor_state_from_database"),
    ("utils/devices_tab_bgp.py", "periodic_bgp_status_check"),
    ("utils/devices_tab_ospf.py", "update_ospf_table"),
    ("utils/devices_tab_ospf.py", "periodic_ospf_status_check"),
    ("utils/devices_tab_isis.py", "update_isis_table"),
    ("utils/devices_tab_isis.py", "_get_isis_status_from_database"),
    ("utils/devices_tab_isis.py", "periodic_isis_status_check"),
    ("utils/devices_tab_vxlan.py", "refresh_vxlan_table"),
    ("utils/devices_tab_vxlan.py", "_on_timer"),
])
def test_render_paths_make_no_http_calls(rel, name):
    fn = _func_src(rel, name)
    for call in ("requests.get", "requests.post", "session.get"):
        assert not _has_call(fn, call), f"{rel}:{name} still calls {call}"


@pytest.mark.parametrize("rel,name,key", [
    ("utils/devices_tab_bgp.py", "periodic_bgp_status_check", '"bgp"'),
    ("utils/devices_tab_ospf.py", "periodic_ospf_status_check", '"ospf"'),
    ("utils/devices_tab_isis.py", "periodic_isis_status_check", '"isis"'),
    ("utils/devices_tab_vxlan.py", "_on_timer", '"vxlan"'),
])
def test_periodic_ticks_fetch_off_thread_then_render(rel, name, key):
    fn = _func_src(rel, name)
    assert _has_call(fn, "device_db_snapshot.request_refresh") and key in fn
    assert "singleShot(0" not in fn


@pytest.mark.parametrize("rel,name,key", [
    ("utils/devices_tab_bgp.py", "update_bgp_table", '"bgp"'),
    ("utils/devices_tab_ospf.py", "update_ospf_table", '"ospf"'),
    ("utils/devices_tab_isis.py", "update_isis_table", '"isis"'),
    ("utils/devices_tab_vxlan.py", "refresh_vxlan_table", '"vxlan"'),
])
def test_renders_refresh_a_stale_snapshot_in_background(rel, name, key):
    fn = _func_src(rel, name)
    assert _has_call(fn, "ensure_fresh") and key in fn


def test_vxlan_timer_is_wired_to_the_gated_tick():
    src = (REPO / "utils/devices_tab_vxlan.py").read_text(encoding="utf-8")
    assert "self._timer.timeout.connect(self._on_timer)" in src
    assert "self._timer.timeout.connect(self.refresh_vxlan_table)" not in src
    assert "isVisible()" in _func_src("utils/devices_tab_vxlan.py", "_on_timer")


def test_vxlan_merges_into_copies_not_the_shared_rows():
    fn = _func_src("utils/devices_tab_vxlan.py", "refresh_vxlan_table")
    assert "[dict(r) for r in snap.rows()]" in fn


def test_devices_tab_owns_the_snapshot_before_handlers():
    src = (REPO / "widgets/devices_tab.py").read_text(encoding="utf-8")
    assert src.index("self.device_db_snapshot = DeviceDbSnapshot(self)") < src.index("self.bgp_handler = BGPHandler(self)")


def test_clear_all_drops_cached_rows_before_repainting():
    src = (REPO / "traffic_client/main.py").read_text(encoding="utf-8")
    inv = src.index("device_db_snapshot.invalidate(forget_rows=True)")
    assert src.index("reload_devices_from_server()", inv - 600) < inv < src.index('"update_ospf_table"', inv)


# ── review fixes: post-write freshness, deferred renders, view, row cap ──

def test_refresh_after_write_never_paints_a_pre_write_snapshot(qapp):
    """Stop BGP -> the re-render must not reuse rows read before the stop,
    whether they are cached-and-fresh or still in flight."""
    _, snap = _snap(qapp)
    est = {"d1": {"device_id": "d1", "bgp_ipv4_state": "Established"}}
    idle = {"d1": {"device_id": "d1", "bgp_ipv4_state": "Idle"}}
    seen = []
    paint = lambda: seen.append(snap.lookup("d1")[1]["bgp_ipv4_state"])  # noqa: E731
    _land(snap, est)                                    # fresh, but pre-write
    with patch.object(_SnapshotWorker, "start") as start:
        snap.refresh_after_write("bgp", paint)
        assert start.call_count == 1 and seen == []     # fetched, didn't paint cache
        _land(snap, idle)
    assert seen == ["Idle"]

    seen.clear()
    with patch.object(_SnapshotWorker, "start") as start:
        snap.request_refresh("ospf", lambda: None)      # tick fetch, started pre-write
        snap.refresh_after_write("bgp", paint)
        _land(snap, est)                                # pre-write result: dropped
        assert seen == [] and start.call_count == 2
        _land(snap, idle)
    assert seen == ["Idle"]


def test_protocol_start_stop_rerenders_from_a_post_write_fetch():
    fn = _func_src("widgets/devices_tab.py", "_on_toggle_done")
    for key, render in (("bgp", "update_bgp_table"), ("ospf", "update_ospf_table"),
                        ("isis", "update_isis_table")):
        assert f'refresh_after_write("{key}", self.{render})' in fn
        assert f"self.{render}()" not in fn


@pytest.mark.parametrize("rel,name,render", [
    ("utils/devices_tab_bgp.py", "_on_bgp_apply_finished", "update_bgp_table"),
    ("utils/devices_tab_ospf.py", "_on_ospf_apply_finished", "update_ospf_table"),
    ("utils/devices_tab_isis.py", "_on_isis_apply_finished", "update_isis_table"),
    ("widgets/devices_tab.py", "_on_device_operation_finished", None),
    ("widgets/devices_tab.py", "_on_device_apply_finished", None),
    ("widgets/devices_tab.py", "_on_multi_device_apply_finished", None),
    ("widgets/devices_tab.py", "_on_vxlan_apply_finished", "refresh_vxlan_table"),
    ("utils/devices_tab_vxlan.py", "_tell_tunnels_deleted", "refresh_vxlan_table"),
])
def test_server_write_completions_invalidate_before_rendering(rel, name, render):
    try:
        fn = _func_src(rel, name)
    except AssertionError:
        pytest.skip(f"{name} not in {rel}")
    i = min(j for j in (fn.find("device_db_snapshot.invalidate()"),
                        fn.find("device_db_snapshot.refresh_after_write("), len(fn)) if j != -1)
    assert i != len(fn), name
    if render and render in fn[i:]:
        assert i < fn.rindex(render)


@pytest.mark.parametrize("rel,name,call", [
    ("utils/devices_tab_bgp.py", "_on_bgp_apply_finished", 'refresh_after_write("bgp", self.update_bgp_table)'),
    ("utils/devices_tab_isis.py", "_on_isis_apply_finished", 'refresh_after_write("isis", self.update_isis_table)'),
    ("utils/devices_tab_vxlan.py", "_tell_tunnels_deleted", 'refresh_after_write("vxlan", self.refresh_vxlan_table)'),
    ("widgets/devices_tab.py", "_on_device_apply_finished",
     'refresh_after_write("vxlan", self.vxlan_handler.refresh_vxlan_table)'),
])
def test_write_completions_render_only_from_a_post_write_fetch(rel, name, call):
    """No paint from the pre-write cache (immediate or delayed), then a corrected one."""
    import re
    fn = _func_src(rel, name)
    assert call in fn, name
    render = call.split(", self.")[1].rstrip(")")
    assert f"{render}()" not in fn, name
    assert not re.search(rf"singleShot\(\s*\d+\s*,\s*self\.{re.escape(render)}\s*\)", fn), name


def test_device_start_stop_refreshes_its_tables_from_one_post_write_fetch():
    fn = _func_src("widgets/devices_tab.py", "_refresh_protocols_for_selected_devices")
    for key, render in (("bgp", "_safe_update_bgp_table"), ("ospf", "_safe_update_ospf_table"),
                        ("isis", "_safe_update_isis_table")):
        assert f'renders["{key}"] = self.{render}' in fn
        assert f"self.{render}()" not in fn
    assert "refresh_after_write_all(renders)" in fn and "refresh_after_write(" not in fn


def test_one_write_for_several_tables_is_one_fetch(qapp):
    """Three refresh_after_write calls in a row discarded each other's fetch
    (two round trips before any table repainted)."""
    _, snap = _snap(qapp)
    _land(snap, {"d1": {"device_id": "d1", "bgp_ipv4_state": "Established"}})
    seen = []
    with patch.object(_SnapshotWorker, "start") as start:
        snap.refresh_after_write_all({k: (lambda k=k: seen.append((k, snap.lookup("d1")[1]["bgp_ipv4_state"])))
                                      for k in ("bgp", "ospf", "isis")})
        assert start.call_count == 1 and seen == []
        _land(snap, {"d1": {"device_id": "d1", "bgp_ipv4_state": "Idle"}})
        assert start.call_count == 1
    assert seen == [("bgp", "Idle"), ("ospf", "Idle"), ("isis", "Idle")]


def test_deferred_retry_rides_a_pending_post_write_fetch(qapp):
    """Editor open on a tick, then Stop BGP: when the editor closes the retry
    must not repaint the pre-write cache while the post-write fetch runs."""
    from PyQt5.QtCore import QTimer
    _, snap = _snap(qapp)
    _land(snap, {"d1": {"device_id": "d1", "bgp_ipv4_state": "Established"}})
    editing = {"open": True}
    painted = []

    def render():
        if editing["open"]:
            if snap.is_delivering():
                snap.defer("bgp", render)
            return
        painted.append(snap.lookup("d1")[1]["bgp_ipv4_state"])

    with patch.object(_SnapshotWorker, "start"), patch.object(QTimer, "singleShot") as ss:
        snap.request_refresh("bgp", render, max_age=5.0)      # fresh fast path: bails, defers
        retry = ss.call_args.args[1]
        snap.refresh_after_write("ospf", lambda: None)        # the write; fetch in flight
        editing["open"] = False
        retry()
        assert painted == []                                  # waits for the fetch
        _land(snap, {"d1": {"device_id": "d1", "bgp_ipv4_state": "Idle"}})
    assert painted == ["Idle"]


def test_render_bailing_on_open_editor_is_retried_not_lost(qapp):
    from PyQt5.QtCore import QTimer
    _, snap = _snap(qapp)
    editing = {"open": True}
    calls = []

    def render():
        calls.append(snap.is_delivering())
        if editing["open"]:
            if snap.is_delivering():
                snap.defer("isis", render)
            return

    with patch.object(_SnapshotWorker, "start"), patch.object(QTimer, "singleShot") as ss:
        snap.request_refresh("isis", render)
        _land(snap, {})
        assert calls == [True] and ss.call_count == 1
        snap.defer("isis", render)                      # already queued: no duplicate
        assert ss.call_count == 1
        retry = ss.call_args.args[1]
        retry()                                         # editor still open: re-queued
        assert ss.call_count == 2
        editing["open"] = False
        ss.call_args.args[1]()
    assert calls == [True, True, True] and not snap._deferred
    assert not snap.is_delivering()


@pytest.mark.parametrize("rel,table,key", [
    ("utils/devices_tab_bgp.py", "bgp_table", "bgp"),
    ("utils/devices_tab_ospf.py", "ospf_table", "ospf"),
    ("utils/devices_tab_isis.py", "isis_table", "isis"),
])
def test_editor_guards_defer_delivered_renders(rel, table, key):
    src = (REPO / rel).read_text(encoding="utf-8")
    i = src.index(f"if table_has_open_editor(self.parent.{table}):")
    block = src[i:i + 400]
    assert "is_delivering()" in block and f'defer("{key}"' in block
    assert block.index("defer(") < block.index("return")


_SELECTION_SCRIPT = r'''
from unittest.mock import MagicMock, patch
from PyQt5.QtCore import QItemSelectionModel, QObject
from PyQt5.QtWidgets import QAbstractItemView, QApplication, QTableWidget, QTableWidgetItem
from utils.device_db_snapshot import DeviceDbSnapshot, _SnapshotWorker

app = QApplication([])
class Tab(QObject):
    main_window = MagicMock(all_devices={})
    def get_server_url(self, silent=False):
        return "http://srv:5050"
tab = Tab()
snap = DeviceDbSnapshot(tab)
t = QTableWidget()
t.setColumnCount(2)
t.setSelectionBehavior(QAbstractItemView.SelectRows)
t.setSelectionMode(QAbstractItemView.ExtendedSelection)
names = [f"dev{i}" for i in range(60)]
def build():                                   # what the renders do
    t.setRowCount(0)
    for i, n in enumerate(names):
        t.insertRow(i)
        t.setItem(i, 0, QTableWidgetItem(n))
        t.setItem(i, 1, QTableWidgetItem("x"))
build()
t.resize(300, 200)
t.show()
app.processEvents()
tab.bgp_table = t
for r in (3, 7):
    t.selectionModel().select(t.model().index(r, 0),
                              QItemSelectionModel.Select | QItemSelectionModel.Rows)
t.verticalScrollBar().setValue(5)
names[7] = "renamed"                           # row 7 is another device now
with patch.object(_SnapshotWorker, "start"):
    snap.request_refresh("bgp", build)
    snap._on_done({"server": "http://srv:5050", "rows": {}, "ok": True, "error": ""})
print("SELECTED", sorted({i.row() for i in t.selectedIndexes()}),
      "SCROLL", t.verticalScrollBar().value(), "MAX", t.verticalScrollBar().maximum())
'''


_VXLAN_SHOW_SCRIPT = r'''
from PyQt5.QtWidgets import QApplication, QTabWidget, QWidget
from utils.devices_tab_vxlan import _OnShow

app = QApplication([])
outer, inner = QTabWidget(), QTabWidget()
other_top, other_sub, vx = QWidget(), QWidget(), QWidget()
inner.addTab(other_sub, "BGP")
inner.addTab(vx, "VXLAN")
outer.addTab(inner, "Devices")
outer.addTab(other_top, "Streams")
hits = []
f = _OnShow(vx, lambda: hits.append(1))
vx.installEventFilter(f)
outer.show(); app.processEvents()
inner.setCurrentIndex(1); app.processEvents()      # switch to the VXLAN sub-tab
a = len(hits)
outer.setCurrentIndex(1); app.processEvents()      # leave Devices...
outer.setCurrentIndex(0); app.processEvents()      # ...come back, VXLAN still current
print("SUBTAB", a >= 1, "RETURN", len(hits) > a)
'''


def _run_qt_script(script):
    """Own process: a live event loop inside the suite would also dispatch
    other tests' leftover events (and abort the run)."""
    import subprocess
    import sys
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONPATH=str(REPO))
    out = subprocess.run([sys.executable, "-c", script], cwd=REPO, env=env,
                         capture_output=True, text=True, timeout=60)
    return out.stdout + out.stderr


def test_delivered_rebuild_keeps_selection_and_scroll():
    out = _run_qt_script(_SELECTION_SCRIPT)
    assert "SELECTED [3]" in out, out                  # renamed row 7 not re-selected
    line = next(l for l in out.splitlines() if l.startswith("SELECTED"))
    scroll, mx = int(line.split("SCROLL ")[1].split()[0]), int(line.split("MAX ")[1])
    assert mx < 5 or scroll == 5, out


_IDENTITY_SCRIPT = r'''
import time
from unittest.mock import MagicMock, patch
from PyQt5.QtCore import QItemSelectionModel, QObject
from PyQt5.QtWidgets import QAbstractItemView, QApplication, QTableWidget, QTableWidgetItem
from utils.device_db_snapshot import DeviceDbSnapshot, _SnapshotWorker

app = QApplication([])
class Tab(QObject):
    main_window = MagicMock(all_devices={})
    def get_server_url(self, silent=False):
        return "http://srv:5050"
tab = Tab()
snap = DeviceDbSnapshot(tab)
t = QTableWidget()
t.setColumnCount(12)                           # BGP layout: Device, Status, Type, Neighbor IP, ...
t.setSelectionBehavior(QAbstractItemView.SelectRows)
t.setSelectionMode(QAbstractItemView.ExtendedSelection)
tab.bgp_table = t
emits = []
t.selectionModel().selectionChanged.connect(lambda *a: emits.append(len(t.selectionModel().selectedRows())))
def build(rows):
    def render():
        t.setRowCount(0)
        for i, (dev, ip) in enumerate(rows):
            t.insertRow(i)
            for c, v in ((0, dev), (2, "IPv4"), (3, ip)):
                t.setItem(i, c, QTableWidgetItem(v))
    return render
def deliver(render):
    with patch.object(_SnapshotWorker, "start"):
        snap.request_refresh("bgp", render)
        snap._on_done({"server": "http://srv:5050", "rows": {}, "ok": True, "error": ""})

# 1) identity: device A owns three neighbor rows; A/.2 and B/.1 are selected
build([("A", ".1"), ("A", ".2"), ("A", ".3"), ("B", ".1")])()
for r in (1, 3):
    t.selectionModel().select(t.model().index(r, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
deliver(build([("B", ".1"), ("A", ".3"), ("A", ".2")]))   # rows moved; A/.1 gone
sel = sorted({i.row() for i in t.selectedIndexes()})
print("IDENTITY", [(t.item(r, 0).text(), t.item(r, 3).text()) for r in sel])

# 2) scale: every one of 1000 rows selected -> ONE selection change, fast
big = [(f"d{i}", f"10.0.{i // 250}.{i % 250}") for i in range(1000)]
build(big)()
t.selectAll()
def rebuild_then_count():                       # count only what the restore emits
    build(big)()
    emits.clear()
t0 = time.monotonic()
deliver(rebuild_then_count)
print("SCALE", len({i.row() for i in t.selectedIndexes()}), "EMITS", len(emits),
      "SECONDS", round(time.monotonic() - t0, 2))
'''


def test_identity_columns_are_config_columns_of_the_real_tables():
    """Tie _TABLE_FOR_KEY to the header lists; never a status/state column."""
    expected = {
        "bgp": ("utils/devices_tab_bgp.py", "bgp_headers", ["Device", "Neighbor Type", "Neighbor IP"]),
        "ospf": ("utils/devices_tab_ospf.py", "ospf_headers", ["Device", "Area ID", "Neighbor Type"]),
        "isis": ("utils/devices_tab_isis.py", "isis_headers", ["Device", "Neighbor Type", "Interface"]),
        "vxlan": ("utils/devices_tab_vxlan.py", "table_headers", ["Device", "VNI"]),
    }
    for key, (rel, var, labels) in expected.items():
        tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
        headers = next(ast.literal_eval(n.value) for n in ast.walk(tree)
                       if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == var for t in n.targets)
                       and isinstance(n.value, ast.List))
        table, cols = snapmod._TABLE_FOR_KEY[key]
        got = [headers[c] for c in cols]
        assert got == labels, (key, got)
        assert not any(w in h for h in got for w in ("Status", "State", "Uptime", "Neighbor ID",
                                                     "Neighbor Hostname")), (key, got)
    # OSPF's Interface column shows FRR's ifaceName once adjacent: not identity.
    assert 4 not in snapmod._TABLE_FOR_KEY["ospf"][1]


_OSPF_IDENTITY_SCRIPT = r'''
from unittest.mock import MagicMock, patch
from PyQt5.QtCore import QItemSelectionModel
from PyQt5.QtGui import QIcon
from PyQt5.QtWidgets import QApplication, QWidget, QTableWidget, QAbstractItemView
from utils.device_db_snapshot import DeviceDbSnapshot, _SnapshotWorker
from utils.devices_tab_ospf import OSPFHandler

app = QApplication([])
class Tab(QWidget):
    def get_server_url(self, silent=False):
        return "http://srv:5050"
tab = Tab()
tab.main_window = MagicMock()
tab.main_window.server_tree = None
dev = {"Device Name": "dev1", "device_id": "d1", "protocols": ["OSPF"], "IPv4": "10.0.0.2",
       "IPv6": "2001::2", "VLAN": "100",
       "ospf_config": {"area_id": "0.0.0.0", "ipv4_enabled": True, "ipv6_enabled": True}}
dev2 = dict(dev, **{"Device Name": "dev2", "device_id": "d2"})
tab.main_window.all_devices = {"TG 0 - ens4np0": [dev, dev2]}
tab.ospf_monitoring_active = True
tab.green_dot = tab.orange_dot = tab.red_dot = tab.yellow_dot = QIcon()
tab.ospf_table = QTableWidget(0, 13)
tab.ospf_table.setSelectionBehavior(QAbstractItemView.SelectRows)
tab.device_db_snapshot = snap = DeviceDbSnapshot(tab)
h = OSPFHandler(tab)
tab.update_ospf_table = h.update_ospf_table
def land(rows):
    with patch.object(_SnapshotWorker, "start"):
        snap.request_refresh("ospf", h.update_ospf_table)
        snap._on_done({"server": "http://srv:5050", "rows": rows, "ok": True, "error": ""})
def picked():
    t = tab.ospf_table
    return [(t.item(r, 0).text(), t.item(r, 3).text()) for r in sorted({i.row() for i in t.selectedIndexes()})]
land({"d1": {"device_id": "d1", "ospf_ipv4_running": True, "ospf_neighbors": []},
      "d2": {"device_id": "d2", "ospf_neighbors": []}})
t = tab.ospf_table
r0 = next(r for r in range(t.rowCount()) if (t.item(r, 0).text(), t.item(r, 3).text()) == ("dev1", "IPv4"))
t.selectionModel().select(t.model().index(r0, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
before_iface = t.item(r0, 4).text()
land({"d1": {"device_id": "d1", "ospf_ipv4_running": True,      # adjacency forms (FRR ifaceName)
             "ospf_neighbors": [{"type": "IPv4", "neighbor_id": "1.1.1.1", "state": "Full/DR",
                                 "interface": "vlan100:10.0.0.2"}]},
      "d2": {"device_id": "d2", "ospf_neighbors": []}})
r1 = next(r for r in range(t.rowCount()) if (t.item(r, 0).text(), t.item(r, 3).text()) == ("dev1", "IPv4"))
print("IFACE_CHANGED", before_iface != t.item(r1, 4).text(), "PICKED", picked())
'''


def test_ospf_selection_survives_an_adjacency_forming():
    """Real OSPF render: Interface flips to FRR's ifaceName under the selected
    row; an empty selection would make Start/Stop act on every OSPF device."""
    out = _run_qt_script(_OSPF_IDENTITY_SCRIPT)
    assert "IFACE_CHANGED True PICKED [('dev1', 'IPv4')]" in out, out


_ANCHOR_SCRIPT = r'''
from unittest.mock import MagicMock, patch
from PyQt5.QtCore import Qt, QObject, QItemSelectionModel
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QTableWidget, QTableWidgetItem, QAbstractItemView
from utils.device_db_snapshot import DeviceDbSnapshot, _SnapshotWorker

app = QApplication([])
class Tab(QObject):
    main_window = MagicMock(all_devices={})
    def get_server_url(self, silent=False):
        return "http://srv:5050"
tab = Tab()
snap = DeviceDbSnapshot(tab)
t = QTableWidget(0, 6)
t.setSelectionBehavior(QAbstractItemView.SelectRows)
t.setSelectionMode(QAbstractItemView.ExtendedSelection)
tab.vxlan_table = t
order = list(range(20))
def build():
    t.setRowCount(0)
    for i, n in enumerate(order):
        t.insertRow(i)
        t.setItem(i, 0, QTableWidgetItem(f"dev{n}"))
        t.setItem(i, 5, QTableWidgetItem(str(1000 + n)))
build()
t.resize(500, 700); t.show(); app.processEvents()
def click(row, mod=Qt.NoModifier):
    QTest.mouseClick(t.viewport(), Qt.LeftButton, mod, t.visualRect(t.model().index(row, 0)).center())
    app.processEvents()
sel = lambda: sorted({i.row() for i in t.selectedIndexes()})
def deliver(fast=False):
    with patch.object(_SnapshotWorker, "start"):
        if fast:
            snap.request_refresh("vxlan", build, max_age=60.0)   # periodic tick, fresh snapshot
        else:
            snap.request_refresh("vxlan", build)
            snap._on_done({"server": "http://srv:5050", "rows": {}, "ok": True, "error": ""})
    app.processEvents()
click(10)
deliver()
print("CURRENT", t.currentRow())
click(12, Qt.ShiftModifier)
print("SHIFT", sel())
click(3)
order.insert(0, 99)                                # a new row pushes dev3 down to row 4
deliver(fast=True)
print("FAST", sel(), t.item(sel()[0], 0).text() if sel() else None)
'''


def test_rebuild_keeps_the_shift_click_anchor():
    """setRowCount(0) drops the current index: Shift+click after a tick then
    extended from row 0 (Start/Stop acted on rows never picked)."""
    out = _run_qt_script(_ANCHOR_SCRIPT)
    assert "CURRENT 10" in out and "SHIFT [10, 11, 12]" in out, out


def test_fresh_fast_path_keeps_selection_by_identity():
    out = _run_qt_script(_ANCHOR_SCRIPT)
    assert "FAST [4] dev3" in out, out


_ANCHOR_SIDE_EFFECTS_SCRIPT = r"""
from unittest.mock import MagicMock, patch
from PyQt5.QtCore import Qt, QObject, QPoint
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import (QApplication, QTableWidget, QTableWidgetItem, QAbstractItemView,
                             QLineEdit, QWidget, QVBoxLayout, QCheckBox, QTabWidget)
from utils.device_db_snapshot import DeviceDbSnapshot, _SnapshotWorker
from utils.qt_table_guard import table_has_open_editor

app = QApplication([])
class Tab(QObject):
    main_window = MagicMock(all_devices={})
    def get_server_url(self, silent=False):
        return "http://srv:5050"
tab = Tab()
snap = DeviceDbSnapshot(tab)
win = QWidget(); lay = QVBoxLayout(win)
filt = QLineEdit(); lay.addWidget(filt)
tabs = QTabWidget(); lay.addWidget(tabs)
t = QTableWidget(0, 13); other = QWidget()
tabs.addTab(t, "OSPF"); tabs.addTab(other, "BGP")
t.setSelectionBehavior(QAbstractItemView.SelectRows)
t.setEditTriggers(QTableWidget.DoubleClicked | QTableWidget.EditKeyPressed)
tab.ospf_table = t
renders = {"n": 0, "bail": 0}
def build():                                     # OSPF-like: checkbox cells in 10, 11
    if table_has_open_editor(t):
        renders["bail"] += 1
        return
    renders["n"] += 1
    t.setRowCount(0)
    for i in range(200):
        t.insertRow(i)
        t.setItem(i, 0, QTableWidgetItem(f"dev{i}"))
        t.setItem(i, 2, QTableWidgetItem("0.0.0.0"))
        t.setItem(i, 3, QTableWidgetItem("IPv4"))
        for c in (10, 11):
            t.setCellWidget(i, c, QCheckBox())
def deliver():
    with patch.object(_SnapshotWorker, "start"):
        snap.request_refresh("ospf", build)
        snap._on_done({"server": "http://srv:5050", "rows": {}, "ok": True, "error": ""})
    app.processEvents()
build()
for c in range(13):
    t.setColumnWidth(c, 90)
win.resize(700, 500); win.show(); win.activateWindow(); app.processEvents()
cb = t.cellWidget(5, 11)                         # toggle P2P on row 5: current = (5, 11)
QTest.mouseClick(cb, Qt.LeftButton, Qt.NoModifier, QPoint(8, cb.height() // 2))
app.processEvents()
filt.setFocus(); app.processEvents()
deliver(); deliver()
print("FOCUS", type(app.focusWidget()).__name__, "BAILS", renders["bail"], "CURRENT", t.currentRow())
t.verticalScrollBar().setValue(150)              # scroll down, switch sub-tab, rebuild hidden
tabs.setCurrentIndex(1); app.processEvents()
deliver()
tabs.setCurrentIndex(0); app.processEvents()
print("VSCROLL_AFTER_SHOW", t.verticalScrollBar().value())
t.horizontalScrollBar().setValue(0); t.verticalScrollBar().setValue(0); app.processEvents()
QTest.mouseClick(t.viewport(), Qt.LeftButton, Qt.NoModifier,     # current = (2, Device)
                 t.visualRect(t.model().index(2, 0)).center())
app.processEvents()
t.horizontalScrollBar().setValue(max(1, t.horizontalScrollBar().maximum() // 2))   # mid: no clamping
app.processEvents()
h = t.horizontalScrollBar().value()
deliver()
print("HSCROLL", h > 0 and t.horizontalScrollBar().value() == h)
"""


def test_restoring_the_current_cell_has_no_view_side_effects():
    """setCurrentIndex with live signals ran the view's currentChanged: it
    focused an OSPF checkbox cell (every later render bailed as 'editor
    open'), snapped the horizontal scroll to the cell, and scrolled to it
    on the next Show of a table rebuilt while hidden."""
    out = _run_qt_script(_ANCHOR_SIDE_EFFECTS_SCRIPT)
    assert "FOCUS QLineEdit BAILS 0 CURRENT 5" in out, out
    assert "HSCROLL True" in out, out
    assert "VSCROLL_AFTER_SHOW 150" in out, out


def test_selection_follows_row_identity_not_position():
    """A device owns several rows (per neighbor / family / VNI): re-select the
    same neighbor wherever it moved, never a sibling that took its index."""
    out = _run_qt_script(_IDENTITY_SCRIPT)
    assert "IDENTITY [('B', '.1'), ('A', '.2')]" in out, out


def test_selection_restore_is_one_change_even_for_1000_rows():
    """Per-row select() fired selectionChanged per row; BGP's handler calls
    selectedRows() -> about O(n^3): ~7 s for 1000 selected rows on the UI thread."""
    out = _run_qt_script(_IDENTITY_SCRIPT)
    line = next(l for l in out.splitlines() if l.startswith("SCALE"))
    _, n, _, emits, _, secs = line.split()
    assert int(n) == 1000 and int(emits) == 1 and float(secs) < 2.0, out


def test_fast_path_render_also_goes_through_delivery(qapp):
    """A periodic tick on a fresh snapshot must keep selection and defer on
    an open editor too, like a render queued on a fetch."""
    _, snap = _snap(qapp)
    _land(snap, {"d1": {"device_id": "d1"}})
    seen = []
    with patch.object(_SnapshotWorker, "start") as start:
        snap.request_refresh("vxlan", lambda: seen.append(snap.is_delivering()), max_age=5.0)
    assert seen == [True] and start.call_count == 0
    assert not snap.is_delivering()


def test_nested_delivery_keeps_the_outer_flag(qapp):
    _, snap = _snap(qapp)
    seen = []

    def outer():
        snap._deliver({"inner": lambda: None})
        seen.append(snap.is_delivering())

    snap._deliver({"outer": outer})
    assert seen == [True] and not snap.is_delivering()


def test_failed_fetch_after_a_write_does_not_repaint_pre_write_rows(qapp):
    """Stop BGP, then the one post-write fetch fails: the old Established rows
    must not come back as current (the monitor timer was just stopped)."""
    _, snap = _snap(qapp)
    _land(snap, {"d1": {"device_id": "d1", "bgp_ipv4_state": "Established"}})
    seen = []
    with patch.object(_SnapshotWorker, "start"):
        snap.refresh_after_write("bgp", lambda: seen.append(snap.lookup("d1")[0]))
        _land(snap, {}, ok=False)
    assert seen == [MISSING]
    assert snap.is_fresh()                              # no refetch loop on a fast failure


def test_refresh_after_write_without_a_server_still_renders(qapp):
    _, snap = _snap(qapp, server=None)
    seen = []
    with patch.object(_SnapshotWorker, "start") as start:
        snap.refresh_after_write("bgp", lambda: seen.append(1))
    assert seen == [1] and start.call_count == 0


def test_isis_dual_stack_second_row_shows_checking_while_pending():
    fn = _func_src("utils/devices_tab_isis.py", "update_isis_table")
    assert fn.count('isis_status_data.get("_pending")') >= 2


def test_row_cap_fallback_only_wants_protocol_devices(qapp):
    devs = {"TG 0 - eth0": [
        {"device_id": "a", "protocols": ["BGP"]},
        {"device_id": "b", "protocols": []},
        {"device_id": "c", "ospf_config": {"area_id": "0.0.0.0"}},
        {"device_id": "d", "protocols": '["IS-IS"]'},
        {"device_id": "e", "vxlan_config": {"vni": 10}},
        {"device_id": "f"},
    ]}
    _, snap = _snap(qapp, all_devices=devs)
    with patch.object(snapmod, "_SnapshotWorker") as W:
        snap.request_refresh("bgp", lambda: None)
    assert W.call_args.args == (SERVER, ["a", "c", "d", "e"])


def test_row_cap_tail_stops_at_a_dead_server(qapp, monkeypatch):
    import requests
    monkeypatch.setattr(snapmod, "_SERVER_ROW_CAP", 2)
    s = _session_returning(
        _resp(200, {"devices": [{"device_id": "a"}, {"device_id": "b"}]}),
        requests.ConnectionError("down"),
        _resp(200, {"device_id": "d"}),
    )
    out = _run_worker(qapp, s, want=["c", "d"])
    assert out["ok"] and set(out["rows"]) == {"a", "b"}
    assert s.get.call_count == 2                        # didn't keep hammering


def test_row_cap_tail_has_an_overall_deadline(qapp, monkeypatch):
    monkeypatch.setattr(snapmod, "_SERVER_ROW_CAP", 2)
    monkeypatch.setattr(snapmod, "_TAIL_DEADLINE_SEC", 0.0)
    s = _session_returning(_resp(200, {"devices": [{"device_id": "a"}, {"device_id": "b"}]}))
    out = _run_worker(qapp, s, want=["c", "d"])
    assert out["ok"] and s.get.call_count == 1
    assert out["unreached"] == ["c", "d"]


def test_row_cap_tail_reports_every_id_it_did_not_reach(qapp, monkeypatch):
    import requests
    monkeypatch.setattr(snapmod, "_SERVER_ROW_CAP", 2)
    s = _session_returning(
        _resp(200, {"devices": [{"device_id": "a"}, {"device_id": "b"}]}),
        ValueError("bad json"),                          # skipped, reported
        _resp(200, {"device_id": "d"}),
        requests.Timeout("slow"),                        # ends the tail
    )
    out = _run_worker(qapp, s, want=["a", "c", "d", "e", "f"])
    assert out["ok"] and set(out["rows"]) == {"a", "b", "d"}
    assert out["unreached"] == ["c", "e", "f"]


def test_unreached_ids_go_first_in_the_order_the_tail_left_them(qapp):
    """A tail longer than two deadlines' worth must rotate as a ring: sorting
    the missed ids in session order re-fetched the same early ones forever."""
    devs = {"TG 0 - eth0": [{"device_id": f"t{i}", "protocols": ["BGP"]} for i in range(6)]}
    _, snap = _snap(qapp, all_devices=devs)
    snap._on_done({"server": SERVER, "ok": True, "error": "", "rows": {},
                   "unreached": ["t4", "t5", "t0", "t1"]})     # tail order: reached t2, t3
    with patch.object(snapmod, "_SnapshotWorker") as W:
        snap.request_refresh("bgp", lambda: None)
    assert W.call_args.args[1] == ["t4", "t5", "t0", "t1", "t2", "t3"]


def test_unreached_ids_never_keep_rows_from_before_a_write(qapp):
    devs = {"TG 0 - eth0": [{"device_id": "c", "protocols": ["BGP"]}]}
    _, snap = _snap(qapp, all_devices=devs)
    _land(snap, {"c": {"device_id": "c", "bgp_ipv4_state": "Established"}})
    seen = []
    with patch.object(_SnapshotWorker, "start"):
        snap.refresh_after_write("bgp", lambda: seen.append(snap.lookup("c")))
        snap._on_done({"server": SERVER, "ok": True, "error": "", "rows": {}, "unreached": ["c"]})
    assert seen == [(PENDING, None)]                    # Checking, not the pre-stop Established


def test_unreached_ids_from_another_server_read_pending(qapp):
    tab, snap = _snap(qapp)
    _land(snap, {"c": {"device_id": "c", "bgp_ipv4_state": "Established"}})
    tab.server = "http://other:5050"
    snap._on_done({"server": "http://other:5050", "ok": True, "error": "", "rows": {}, "unreached": ["c"]})
    assert snap.lookup("c") == (PENDING, None)


def test_pending_ids_turn_missing_when_the_server_stays_down(qapp):
    _, snap = _snap(qapp)
    snap._on_done({"server": SERVER, "ok": True, "error": "", "rows": {}, "unreached": ["d"]})
    assert snap.lookup("d") == (PENDING, None)
    _land(snap, {}, ok=False)
    _land(snap, {}, ok=False)
    assert snap.lookup("d") == (MISSING, None)


def test_unreached_tail_ids_keep_their_rows_or_read_pending_and_go_first(qapp):
    devs = {"TG 0 - eth0": [{"device_id": i, "protocols": ["BGP"]} for i in ("a", "c", "d")]}
    _, snap = _snap(qapp, all_devices=devs)
    _land(snap, {"a": {"device_id": "a"}, "c": {"device_id": "c", "bgp_ipv4_state": "Established"}})
    snap._on_done({"server": SERVER, "ok": True, "error": "",
                   "rows": {"a": {"device_id": "a"}}, "unreached": ["c", "d"]})
    assert snap.lookup("c") == (FOUND, {"device_id": "c", "bgp_ipv4_state": "Established"})
    assert snap.lookup("d") == (PENDING, None)          # never seen: Checking, not Unknown
    with patch.object(snapmod, "_SnapshotWorker") as W:
        snap.request_refresh("bgp", lambda: None)
    assert W.call_args.args == (SERVER, ["c", "d", "a"])   # missed ones first
    snap._of[SERVER].worker = None
    snap._on_done({"server": SERVER, "ok": True, "error": "",
                   "rows": {"a": {"device_id": "a"}, "d": {"device_id": "d"}}, "unreached": []})
    assert snap.lookup("d")[0] == FOUND and snap.lookup("c") == (MISSING, None)


def test_vxlan_refreshes_whenever_its_page_is_shown():
    out = _run_qt_script(_VXLAN_SHOW_SCRIPT)
    assert "SUBTAB True RETURN True" in out, out


def test_vxlan_show_filter_replaces_subtab_signal():
    fn = _func_src("utils/devices_tab_vxlan.py", "setup_vxlan_subtab")
    assert "vxlan_subtab.installEventFilter(" in fn
    assert "currentChanged.connect" not in fn


def test_vxlan_show_renders_through_the_snapshot():
    """Show re-renders via request_refresh, so selection/scroll are kept."""
    fn = _func_src("utils/devices_tab_vxlan.py", "setup_vxlan_subtab")
    i = fn.index("_OnShow(")
    call = fn[i:fn.index("installEventFilter", i)]
    assert 'request_refresh(' in call and '"vxlan", self.refresh_vxlan_table' in call
    assert "max_age=FRESH_SEC" in call
