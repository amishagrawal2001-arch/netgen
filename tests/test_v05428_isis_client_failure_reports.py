"""v0.5.428: the client must say so when the server fails to remove, stop or
start a protocol.

Live run on san-rt-ai-srv01 (23 Dec): GUI IS-IS Delete got HTTP 500 from
/api/isis/cleanup and still said "marked for removal, click Apply"; Apply
counted every failed removal as a success and dropped the config, so it could
not be retried; Stop IS-IS got HTTP 500 and only logged it.

These tests drive the real DevicesTab offscreen, with requests.post mocked.
"""
import json
import os
import time
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import requests  # noqa: E402
from PyQt5.QtCore import QThread, QTimer  # noqa: E402
from PyQt5.QtWidgets import QCheckBox, QMessageBox, QTreeWidget, QWidget  # noqa: E402

from traffic_client.menu_actions import TrafficGenClientMenuAction  # noqa: E402

SERVER = "http://srv0:5050"
OTHER_SERVER = "http://srv1:5050"
IFACE = "TG 0 - ngt1"


# ── harness ───────────────────────────────────────────────────────

def _response(status, body):
    r = requests.Response()
    r.status_code = status
    r._content = (body if isinstance(body, str) else json.dumps(body)).encode()
    return r


OK = _response(200, {"status": "success"})
GONE = _response(404, {"error": "Device not found"})
FAIL_JSON = _response(500, {"error": "area-tag instance does not exist"})
FAIL_HTML = _response(502, "<html><h1>502 Bad Gateway</h1></html>")
FAIL_JSON_LIST = _response(500, ["not", "a", "dict"])
TIMEOUT = requests.exceptions.ReadTimeout("read timed out (10)")
REFUSED = requests.exceptions.ConnectionError("HTTPConnectionPool(...): refused")

# (outcome, what the user must be told)
FAILURES = [
    pytest.param(FAIL_JSON, "area-tag instance does not exist", id="500-json"),
    pytest.param(FAIL_HTML, "HTTP 502", id="502-html"),
    pytest.param(FAIL_JSON_LIST, "HTTP 500", id="500-json-not-a-dict"),
    pytest.param(TIMEOUT, "did not answer in time", id="timeout"),
    pytest.param(REFUSED, "could not reach the server", id="refused"),
]


class _MainWindow(TrafficGenClientMenuAction, QWidget):
    def __init__(self):
        QWidget.__init__(self)
        self.server_tree = QTreeWidget(self)
        self.server_url = SERVER
        self.server_interfaces = [
            {"tg_id": 0, "address": SERVER, "online": True, "interfaces": []},
            {"tg_id": 1, "address": OTHER_SERVER, "online": True, "interfaces": []},
        ]
        self.all_devices = {}
        self.streams = {}
        self.removed_servers = set()
        self.removed_interfaces = set()
        self.bgp_route_pools = []
        self.saves = 0

    def save_session(self, *a, **kw):
        self.saves += 1


class _Env:
    """The tab, every dialog shown, every POST sent, and what POST answers."""

    def __init__(self):
        self.boxes = []       # (kind, title, text)
        self.results = []     # MultiDeviceResultsDialog: dict(title, summary, results, ...)
        self.posts = []       # (url, json)
        self.answers = {}     # device_id -> Response | Exception
        self.answer = OK

    def post(self, url, json=None, timeout=None, **kw):
        if "force-check" in url:         # the tabs' own background probes
            raise REFUSED
        self.posts.append((url, json))
        out = self.answers.get((json or {}).get("device_id"), self.answer)
        if isinstance(out, Exception):
            raise out
        return out

    def add(self, name="isisB", device_id="d-b", iface=IFACE, protocol="IS-IS",
            key="isis_config", config=None, **extra):
        device = {
            "Device Name": name, "device_id": device_id, "Interface": iface,
            "VLAN": "0", "IPv4": "10.77.0.2", "IPv6": "",
            "protocols": [protocol],
            key: dict(config if config is not None else
                      {"interface": iface, "area_id": "49.0001.1922.5500.0012.00",
                       "ipv4_enabled": True, "ipv6_enabled": False}),
        }
        device.update(extra)
        self.mw.all_devices.setdefault(iface, []).append(device)
        return device

    def rows(self, table):
        return [[table.item(r, c).text() if table.item(r, c) else None
                 for c in range(table.columnCount())] for r in range(table.rowCount())]

    def isis_rows(self):
        self.tab.update_isis_table()
        return self.rows(self.tab.isis_table)

    def spin(self, until, timeout=5.0):
        end = time.monotonic() + timeout
        while not until() and time.monotonic() < end:
            self.app.processEvents()
            time.sleep(0.005)
        self.app.processEvents()
        return until()

    def answered(self):
        """Wait until the server has answered a Delete, and that is told."""
        from utils import devices_tab_background as background
        assert self.spin(lambda: not background.busy())


@pytest.fixture
def env(qapp, monkeypatch):
    from widgets import devices_tab as dt

    e = _Env()
    e.app = qapp

    def _no_get(*a, **kw):
        raise requests.exceptions.ConnectionError("no server in tests")

    monkeypatch.setattr(requests, "get", _no_get)
    monkeypatch.setattr(requests, "post", e.post)

    def _box(kind):
        def show(parent, title, text, *a, **kw):
            e.boxes.append((kind, title, text))
            return QMessageBox.Ok
        return staticmethod(show)

    for kind in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, kind, _box(kind))
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **kw: QMessageBox.Yes))

    class _Results:
        def __init__(self, title, summary, results, parent=None):
            self.seen = {"title": title, "summary": summary, "results": list(results),
                         "ui_thread": QThread.currentThread() is qapp.thread()}

        def _show(self):
            e.results.append(self.seen)

        exec_ = open = _show

        def setAttribute(self, *a):
            pass

    e.real_results_dialog = dt.MultiDeviceResultsDialog
    monkeypatch.setattr(dt, "MultiDeviceResultsDialog", _Results)

    e.mw = _MainWindow()
    e.tab = dt.DevicesTab(e.mw)
    e.mw.devices_tab = e.tab
    for t in e.tab.findChildren(QTimer) + [
            v for v in vars(e.tab).values() if isinstance(v, QTimer)]:
        t.stop()
    e.posts.clear()
    e.boxes.clear()
    yield e
    # No worker may outlive the monkeypatched requests.
    e.answered()
    e.spin(lambda: not e.tab.device_db_snapshot.is_fetching())
    for attr in ("bgp", "ospf", "isis"):
        getattr(e.tab, f"stop_{attr}_monitoring")()
    e.tab.deleteLater()
    e.mw.deleteLater()
    qapp.processEvents()


def _delete_selected(env):
    env.tab.update_isis_table()
    env.tab.isis_table.selectRow(0)
    env.tab.isis_handler.prompt_delete_isis()
    env.answered()


def _marked(device):
    return (device.get("isis_config") or {}).get("_marked_for_removal") is True


# ── C1: Delete says what the server did ───────────────────────────

@pytest.mark.parametrize("outcome,reason", FAILURES)
def test_delete_warns_when_the_server_cleanup_fails(env, outcome, reason):
    device = env.add()
    env.answer = outcome
    _delete_selected(env)

    assert [u for u, _ in env.posts] == [f"{SERVER}/api/isis/cleanup"]
    assert len(env.boxes) == 1, env.boxes
    kind, title, text = env.boxes[0]
    assert kind == "warning", (title, text)
    assert "isisB" in text and reason in text
    assert "may still be running" in text and "try again" in text
    assert "<html>" not in text
    # The marker flow is unchanged, so Apply can retry.
    assert _marked(device)
    assert env.mw.saves == 1


def test_delete_says_removed_when_the_server_cleanup_worked(env):
    device = env.add()
    _delete_selected(env)
    assert len(env.boxes) == 1
    kind, title, text = env.boxes[0]
    assert kind == "information"
    assert "isisB" in text and "was removed from the server" in text
    assert "Apply ISIS Configuration" in text          # what Apply still does
    assert "may still be running" not in text
    assert _marked(device)


def test_delete_404_means_already_gone_not_a_failure(env):
    device = env.add()
    env.answer = GONE
    _delete_selected(env)
    assert len(env.boxes) == 1
    kind, _, text = env.boxes[0]
    assert kind == "information"
    assert "isisB" in text and "already gone from the server" in text
    assert _marked(device)


def test_delete_without_a_server_says_marked_here_only(env):
    device = env.add()
    env.mw.server_url = None
    _delete_selected(env)
    assert env.posts == []
    assert len(env.boxes) == 1, env.boxes              # one message, not two
    kind, _, text = env.boxes[0]
    assert kind == "information"
    assert "isisB" in text and "only marked for removal in this client" in text
    assert _marked(device)


def test_delete_asks_the_server_that_runs_the_device(env):
    """404 now reads as "already gone": that is only true of the device's own
    server, the one Apply configures it on, not of whichever is selected."""
    env.add(iface="TG 1 - ngt1")
    _delete_selected(env)
    assert [u for u, _ in env.posts] == [f"{OTHER_SERVER}/api/isis/cleanup"]


def _remove_server_tg1(env):
    """What Remove Server leaves: the entry is gone, its devices are not."""
    env.mw.server_interfaces = [s for s in env.mw.server_interfaces if s["tg_id"] != 1]


def test_delete_does_not_ask_an_unrelated_server(env):
    """The device's server was removed from the client: the 404 of whichever
    server is left does not mean IS-IS is gone."""
    device = env.add(iface="TG 1 - ngt1")
    _remove_server_tg1(env)
    env.answer = GONE
    _delete_selected(env)
    assert env.posts == []
    assert len(env.boxes) == 1
    _, _, text = env.boxes[0]
    assert "already gone" not in text
    assert "isisB" in text and "only marked for removal in this client" in text
    assert "TG 1" in text and "may still be running" in text
    assert _marked(device)


def test_delete_still_asks_the_devices_own_server_while_it_is_offline(env):
    env.add(iface="TG 1 - ngt1")
    env.mw.server_interfaces[1]["online"] = False
    env.answer = REFUSED
    _delete_selected(env)
    assert [u for u, _ in env.posts] == [f"{OTHER_SERVER}/api/isis/cleanup"]
    assert env.boxes[0][0] == "warning"


def test_delete_long_reason_is_capped(env):
    env.add()
    env.answer = _response(500, {"error": "vtysh failed\n" + "x" * 5000})
    _delete_selected(env)
    text = env.boxes[0][2]
    assert "vtysh failed" in text and len(text) < 600


# ── C2: Apply keeps a removal the server refused, and says so ─────

PENDING_CONFIG = {"_marked_for_removal": True}


def _apply(env, select=None):
    """Apply on the `select`ed device's row, or with no row selected (= every
    device); returns the results dialog."""
    env.results.clear()
    env.posts.clear()
    table = env.tab.isis_table
    table.clearSelection()
    if select:
        table.selectRow([r[0] for r in env.isis_rows()].index(select))
    env.tab.isis_handler.apply_isis_configurations()
    assert env.spin(lambda: env.results), "Apply never reported a result"
    assert len(env.results) == 1
    return env.results[0]


def _gone_locally(device):
    return ("IS-IS" not in device["protocols"]
            and "isis_config" not in device and "is_is_config" not in device)


@pytest.mark.parametrize("outcome,reason", FAILURES)
def test_apply_keeps_the_pending_removal_when_the_server_fails(env, outcome, reason):
    device = env.add(config=PENDING_CONFIG)
    env.answer = outcome
    seen = _apply(env)

    assert [u for u, _ in env.posts] == [f"{SERVER}/api/device/isis/stop"]
    assert seen["title"] == "ISIS Configuration Removal Failed"
    assert "0 succeeded, 1 failed" in seen["summary"]
    assert len(seen["results"]) == 1
    line = seen["results"][0]
    assert line.startswith("❌ isisB") and reason in line and "<html>" not in line
    # Still pending, on screen too, so the next Apply retries ...
    assert _marked(device) and device["protocols"] == ["IS-IS"]
    assert [r[2] for r in env.isis_rows()] == ["Pending Removal"]
    # ... and finishes once the server answers.
    env.answer = OK
    seen = _apply(env)
    assert [u for u, _ in env.posts] == [f"{SERVER}/api/device/isis/stop"]
    assert seen["title"] == "ISIS Configuration Removed"
    assert _gone_locally(device) and env.isis_rows() == []


@pytest.mark.parametrize("outcome", [OK, GONE], ids=["200", "404"])
def test_apply_drops_the_config_when_removed_or_already_gone(env, outcome):
    device = env.add(config=PENDING_CONFIG, is_is_config={"area_id": "old"})
    env.answer = outcome
    seen = _apply(env)
    assert seen["title"] == "ISIS Configuration Removed"
    assert "1 succeeded, 0 failed" in seen["summary"]
    assert seen["results"][0].startswith("✅ isisB")
    assert _gone_locally(device) and env.isis_rows() == []


def test_apply_reports_a_partial_removal(env):
    good = env.add("isisA", "d-a", config=PENDING_CONFIG)
    bad = env.add("isisB", "d-b", config=PENDING_CONFIG)
    env.answers["d-b"] = FAIL_JSON
    seen = _apply(env)
    assert seen["title"] == "ISIS Configuration Removal Partial"
    assert "1 succeeded, 1 failed" in seen["summary"]
    assert _gone_locally(good) and _marked(bad)


def test_apply_on_a_selected_row_removes_only_that_device(env):
    """Selecting the Pending Removal row and clicking Apply is the usual
    retry. The marker must go to stop, never to configure."""
    other = env.add("isisA", "d-a", config=PENDING_CONFIG)
    device = env.add("isisB", "d-b", config=PENDING_CONFIG)
    seen = _apply(env, select="isisB")
    assert [(u, j["device_id"]) for u, j in env.posts] == [
        (f"{SERVER}/api/device/isis/stop", "d-b")]
    assert seen["title"] == "ISIS Configuration Removed"
    assert _gone_locally(device)
    assert _marked(other) and [r[0] for r in env.isis_rows()] == ["isisA"]


def test_failed_configure_is_not_titled_partially_applied(env):
    env.add()
    env.answer = FAIL_JSON
    seen = _apply(env)
    assert seen["title"] == "ISIS Configuration Failed"
    assert "0 succeeded, 1 failed" in seen["summary"]


def test_apply_removes_on_the_server_that_runs_the_device(env):
    env.add(iface="TG 1 - ngt1", config=PENDING_CONFIG)
    _apply(env)
    assert [u for u, _ in env.posts] == [f"{OTHER_SERVER}/api/device/isis/stop"]


def test_apply_does_not_ask_an_unrelated_server(env):
    device = env.add(iface="TG 1 - ngt1", config=PENDING_CONFIG)
    _remove_server_tg1(env)
    env.answer = GONE
    seen = _apply(env)
    assert env.posts == []
    line, = seen["results"]
    assert line.startswith("⚠️ isisB") and "removed locally only" in line
    assert "TG 1" in line and "may still be running" in line
    assert "already gone" not in line
    assert _gone_locally(device)


def test_remove_without_a_server_stays_local_only(env):
    device = env.add(config=PENDING_CONFIG)
    out = env.tab.isis_handler._remove_isis_network([device], None)
    assert env.posts == []
    assert (out["success_count"], out["failed_count"]) == (1, 0)
    assert out["results"][0].startswith("⚠️ isisB")
    assert _gone_locally(device)


def test_synchronous_twin_behaves_the_same(env):
    """_remove_isis_from_devices popped only is_is_config, so isis_config kept
    the marker on a device whose IS-IS label was gone."""
    device = env.add(config=PENDING_CONFIG, is_is_config={"area_id": "old"})
    env.answer = FAIL_JSON
    env.tab._remove_isis_from_devices([device], SERVER)
    assert _marked(device) and device["protocols"] == ["IS-IS"]
    assert env.results[-1]["title"] == "ISIS Configuration Removal Failed"
    assert "0 succeeded, 1 failed" in env.results[-1]["summary"]

    env.answer = OK
    env.tab._remove_isis_from_devices([device], SERVER)
    assert _gone_locally(device)
    assert env.results[-1]["title"] == "ISIS Configuration Removed"


def test_pending_removal_survives_a_session_reload(env, tmp_path):
    env.add(config=PENDING_CONFIG)
    env.answer = FAIL_JSON
    _apply(env)

    env.mw._current_session_path = str(tmp_path / "session.json")
    env.mw._save_session_impl()
    env.mw.load_session(skip_servers=True)
    env.mw.server_url = SERVER
    device = env.mw.all_devices[IFACE][0]
    assert _marked(device)
    assert [r[2] for r in env.isis_rows()] == ["Pending Removal"]

    env.answer = OK
    assert _apply(env)["title"] == "ISIS Configuration Removed"
    assert _gone_locally(device)


def test_old_format_device_can_be_deleted_and_retried(env):
    """Sessions with a protocols dict keep the marker in protocols["IS-IS"];
    Apply looked only at isis_config and silently skipped them."""
    device = env.add(config={})
    device.pop("isis_config")
    device["protocols"] = {"IS-IS": {"interface": IFACE, "ipv4_enabled": True}}
    env.answer = FAIL_JSON
    _delete_selected(env)
    assert "try again" in env.boxes[-1][2]
    _delete_selected(env)
    assert env.boxes[-1][1] == "Already Marked for Removal"

    assert _apply(env)["title"] == "ISIS Configuration Removal Failed"
    assert device["protocols"]["IS-IS"] == PENDING_CONFIG
    env.answer = OK
    assert _apply(env)["title"] == "ISIS Configuration Removed"
    assert _gone_locally(device)


def _old_format(device, config):
    """An old session: `protocols` is a dict that holds the configs."""
    device.pop("isis_config", None)
    device["protocols"] = {"IS-IS": dict(config)}


@pytest.mark.parametrize("old_format", [False, True], ids=["list", "protocols-dict"])
def test_apply_always_asks_for_a_removal_not_a_stop(env, old_format):
    """Without the marker the server takes /isis/stop for a plain Stop: it
    keeps the stored config, and Device Start brings IS-IS back."""
    device = env.add()
    if old_format:
        _old_format(device, device["isis_config"])
    env.answer = REFUSED
    _delete_selected(env)
    env.answer = OK
    assert _apply(env)["title"] == "ISIS Configuration Removed"
    (url, body), = env.posts
    assert url == f"{SERVER}/api/device/isis/stop"
    assert body["isis_config"] == PENDING_CONFIG
    assert _gone_locally(device)


def test_adding_isis_again_cancels_the_pending_removal(env):
    device = env.add(config=PENDING_CONFIG)
    env.tab._update_device_protocol("isisB", "IS-IS", {
        "area_id": "49.0001.1922.5500.0012.00", "ipv4_enabled": True, "ipv6_enabled": False})
    assert not _marked(device)
    assert [r[2] for r in env.isis_rows()] == ["IPv4"]


ADDED_IPV4 = {"area_id": "49.0001.1922.5500.0012.00", "system_id": "1922.5500.0012",
              "ipv4_enabled": True, "ipv6_enabled": False,
              "route_pools": {"IPv4": ["p1"]}}


def _select_device(env, name="isisB"):
    env.tab.update_device_table(env.mw.all_devices)
    table = env.tab.devices_table
    col = env.tab.COL["Device Name"]
    names = [table.item(r, col).text() for r in range(table.rowCount())]
    table.selectRow(names.index(name))


def _add_isis_ipv6_only(env, monkeypatch):
    """Add IS-IS through its real dialog, with only IPv6 ticked."""
    from widgets.add_isis_dialog import AddIsisDialog

    def accept(dialog):
        dialog.enable_ipv4_checkbox.setChecked(False)
        dialog.enable_ipv6_checkbox.setChecked(True)
        return dialog.Accepted

    monkeypatch.setattr(AddIsisDialog, "exec_", accept)
    _select_device(env)
    env.tab.isis_handler.prompt_add_isis()


@pytest.mark.parametrize("saved_by_older_client", [False, True])
def test_adding_isis_again_starts_clean(env, monkeypatch, saved_by_older_client):
    """Add IS-IS merges into the config that is there. The one that was
    deleted must not come back through that merge."""
    device = env.add(IPv6="2001:db8::2")
    env.tab._update_device_protocol("isisB", "IS-IS", dict(ADDED_IPV4))
    env.answer = FAIL_JSON
    _delete_selected(env)
    assert _apply(env)["title"] == "ISIS Configuration Removal Failed"
    if saved_by_older_client:                  # its Delete left the mirror
        device["is_is_config"] = dict(ADDED_IPV4)

    _add_isis_ipv6_only(env, monkeypatch)
    config = device["isis_config"]
    assert (config["ipv4_enabled"], config["ipv6_enabled"]) == (False, True)
    # The server refused the Delete, so it still has the pools: without the
    # key it would keep them.
    assert config["route_pools"] == {"IPv4": [], "IPv6": []} and not _marked(device)
    assert [r[2] for r in env.isis_rows()] == ["IPv6"]


def _edit_device(env, monkeypatch, change):
    """Edit Device through its real dialog: `change` edits it, then Save.
    Returns whether it opened with IS-IS ticked."""
    from widgets import devices_tab as dt
    opened = []

    def accept(dialog):
        opened.append(dialog.isis_enable_checkbox.isChecked())
        change(dialog)
        return dialog.Accepted

    monkeypatch.setattr(dt.AddDeviceDialog, "exec_", accept)
    for proto in ("bgp", "ospf", "isis"):      # background probes, not under test
        monkeypatch.setattr(getattr(env.tab, f"{proto}_handler"),
                            f"refresh_{proto}_status", lambda: None)
    _select_device(env)
    env.tab.prompt_edit_device()
    assert env.boxes[-1][1] == "Device Updated"
    return opened[0]


@pytest.mark.parametrize("old_format", [False, True], ids=["list", "protocols-dict"])
def test_editing_the_device_keeps_the_pending_removal(env, monkeypatch, old_format):
    """The marker is a truthy config: Edit Device opened with IS-IS ticked,
    and saving, say, a new MTU put a default IS-IS config in its place."""
    device = env.add()
    if old_format:
        device["protocols"] = {"IS-IS": device.pop("isis_config")}
    env.answer = FAIL_JSON
    _delete_selected(env)
    _apply(env)

    ticked = _edit_device(env, monkeypatch, lambda d: d.mtu_input.setText("9000"))
    assert not ticked
    assert device["MTU"] == "9000"
    assert device["isis_config"] == PENDING_CONFIG and device["protocols"] == ["IS-IS"]
    assert [r[2] for r in env.isis_rows()] == ["Pending Removal"]

    env.answer = OK
    assert _apply(env)["title"] == "ISIS Configuration Removed"
    assert [u for u, _ in env.posts] == [f"{SERVER}/api/device/isis/stop"]
    assert _gone_locally(device)


def test_ticking_isis_in_edit_device_cancels_the_pending_removal(env, monkeypatch):
    device = env.add()
    env.tab._update_device_protocol("isisB", "IS-IS", dict(ADDED_IPV4))
    env.answer = FAIL_JSON
    _delete_selected(env)

    _edit_device(env, monkeypatch, lambda d: d.isis_enable_checkbox.setChecked(True))
    assert not _marked(device) and device["isis_config"]["area_id"]
    assert device["protocols"] == ["IS-IS"]
    assert device["isis_config"]["route_pools"] == {"IPv4": [], "IPv6": []}
    # Nothing left of the deleted config for a later Add IS-IS to merge in.
    assert "is_is_config" not in device


def test_unticking_isis_in_edit_device_still_drops_it(env, monkeypatch):
    device = env.add()
    assert _edit_device(env, monkeypatch,
                        lambda d: d.isis_enable_checkbox.setChecked(False))
    assert "isis_config" not in device and device["protocols"] == []


FULL = {"area_id": "49.0001.1922.5500.0012.00", "system_id": "1922.5500.0012",
        "interface": "ngt1", "ipv4_enabled": True, "ipv6_enabled": False,
        "level": "Level-1", "metric": "77", "hello_interval": "7", "hello_multiplier": "5",
        "route_pools": {"IPv4": ["p1"], "IPv6": []}}


@pytest.mark.parametrize("old_format", [False, True], ids=["list", "protocols-dict"])
def test_editing_the_device_keeps_the_other_isis_settings(env, monkeypatch, old_format):
    """The dialog has no route pools, level, metric or multiplier. Saving a
    new MTU put its defaults in place, and the pools were gone."""
    device = env.add(config=FULL)
    if old_format:
        _old_format(device, FULL)
    assert _edit_device(env, monkeypatch, lambda d: d.mtu_input.setText("9000"))
    assert {**device["isis_config"], "interface": "ngt1"} == FULL

    _edit_device(env, monkeypatch, lambda d: d.isis_hello_interval_input.setText("9"))
    assert {**device["isis_config"], "interface": "ngt1"} == dict(FULL, hello_interval="9")


def test_unticking_isis_of_an_old_session(env, monkeypatch, no_late_refresh):
    """Its `protocols` is a dict: Save raised, and the device was half saved."""
    bgp = {"bgp_asn": "65001", "bgp_neighbor_ipv4": "10.77.0.1"}
    device = env.add()
    device["protocols"] = {"BGP": dict(bgp), "IS-IS": device.pop("isis_config")}
    assert _edit_device(env, monkeypatch, lambda d: d.isis_enable_checkbox.setChecked(False))
    assert device["protocols"] == ["BGP"] and "isis_config" not in device
    assert device["bgp_config"]["bgp_asn"] == "65001"
    _apply_device(env, "isisB")
    assert _sent_without_isis(env)


# ── The label "ISIS": servers before v0.5.428 store it ─────────────

def test_isis_with_the_other_label_can_be_deleted(env):
    device = env.add(protocols=["ISIS", "BGP"])
    _delete_selected(env)
    assert [u for u, _ in env.posts] == [f"{SERVER}/api/isis/cleanup"]
    assert _marked(device)
    device["protocols"] = ["ISIS", "BGP"]
    assert _apply(env)["title"] == "ISIS Configuration Removed"
    assert _gone_locally(device) and device["protocols"] == ["BGP"]


def test_isis_with_the_other_label_is_applied_and_toggled(env, monkeypatch, no_late_refresh):
    device = env.add(protocols=["ISIS"])
    _apply_device(env, "isisB")
    assert f"{SERVER}/api/device/isis/configure" in [u for u, _ in env.posts]
    assert device["protocols"] == ["ISIS"]
    for starting in (True, False):
        assert _toggle_isis(env, monkeypatch, starting) == ["d-b"]
        assert env.posts[0][1]["isis_config"]["area_id"] == "49.0001.1922.5500.0012.00"


def test_isis_never_gets_both_labels(env, monkeypatch):
    device = env.add(protocols=["ISIS"])
    env.tab._update_device_protocol("isisB", "IS-IS", dict(ADDED_IPV4))
    assert device["protocols"] == ["ISIS"]
    _edit_device(env, monkeypatch, lambda d: d.mtu_input.setText("9000"))
    assert device["protocols"] == ["IS-IS"]


# ── C2b: IS-IS unticked in Edit Device is removed by Device Apply ──

APPLY = f"{SERVER}/api/device/apply"
NOT_REMOVED = "IS-IS could not be removed and may still be running: vtysh exit code 1"
APPLIED_WITHOUT_REMOVAL = _response(200, {"status": "applied", "details": {}, "warnings": [
    {"code": "isis_not_removed", "message": NOT_REMOVED}]})
SERVER_ROW = {"device_id": "d-b", "device_name": "isisB", "interface": "ngt1",
              "protocols": ["ISIS"], "isis_config": dict(ADDED_IPV4), "bgp_config": {},
              "ospf_config": {}, "dhcp_config": {}, "vxlan_config": {}, "Status": "Running"}


@pytest.fixture
def no_late_refresh(env, monkeypatch):
    """A finished Apply refreshes the tab up to 3 s later: after this test."""
    from widgets import devices_tab as dt
    monkeypatch.setattr(dt, "QTimer", type("_Timer", (QTimer,), {
        "singleShot": staticmethod(lambda *a: None)}))


def _untick(env, monkeypatch, name="isisB"):
    from widgets import devices_tab as dt

    def accept(dialog):
        dialog.isis_enable_checkbox.setChecked(False)
        return dialog.Accepted

    with monkeypatch.context() as m:
        m.setattr(dt.AddDeviceDialog, "exec_", accept)
        _select_device(env, name)
        env.tab.prompt_edit_device()
    assert env.boxes.pop()[1] == "Device Updated"


def _apply_device(env, *names):
    """Apply on the Devices tab, for these devices."""
    env.posts.clear()
    env.tab.update_device_table(env.mw.all_devices)
    table = env.tab.devices_table
    table.clearSelection()
    table.setSelectionMode(table.MultiSelection)
    for r in range(table.rowCount()):
        if table.item(r, env.tab.COL["Device Name"]).text() in names:
            table.selectRow(r)
    env.tab.apply_selected_device_silent()
    assert env.spin(lambda: not hasattr(env.tab, "multi_device_apply_worker")
                    and not getattr(env.tab, "_apply_force_check_workers", None))


def _sent_without_isis(env):
    body, = [j for u, j in env.posts if u == APPLY]
    return not body["isis_config"] and not {"IS-IS", "ISIS"} & set(body["protocols"])


def _serve_rows(monkeypatch, *rows):
    """What the server has in its database."""
    def get(url, **kw):
        if url.endswith("/api/device/database/devices"):
            return _response(200, {"devices": [dict(r) for r in rows]})
        for r in rows:
            if url.endswith(f"/api/device/database/devices/{r['device_id']}"):
                return _response(200, r)
        raise REFUSED
    monkeypatch.setattr(requests, "get", get)


@pytest.mark.parametrize("label", ["IS-IS", "ISIS"])
def test_unticked_isis_is_not_sent_again(env, monkeypatch, no_late_refresh, label):
    """Add IS-IS keeps the config twice, and a reload brings the label the
    server writes: Apply then sent the unticked IS-IS all the same."""
    device = env.add()
    env.tab._update_device_protocol("isisB", "IS-IS", dict(ADDED_IPV4))
    device["protocols"] = [label]
    _untick(env, monkeypatch)
    _apply_device(env, "isisB")
    assert _sent_without_isis(env)
    assert device["Status"] == "Running" and device["_needs_apply"] is False
    assert _gone_locally(device) and env.isis_rows() == []
    assert not [k for k in device if "isis" in k]
    assert env.results == [] and env.boxes == []


def test_unticked_isis_the_server_could_not_remove(env, monkeypatch, no_late_refresh):
    good, bad = env.add("isisA", "d-a"), env.add("isisB", "d-b")
    for name in ("isisA", "isisB"):
        _untick(env, monkeypatch, name)
    env.answers["d-b"] = APPLIED_WITHOUT_REMOVAL
    _apply_device(env, "isisA", "isisB")

    seen, = env.results
    assert seen["title"] == "IS-IS Not Removed from Server" and seen["ui_thread"]
    assert "from 1 device(s)" in seen["summary"] and "to try again" in seen["summary"]
    assert seen["results"] == [f"❌ isisB: {NOT_REMOVED}"]
    # The device itself was applied; only its IS-IS is left to do.
    assert bad["Status"] == "Running" and bad["_needs_apply"] is False
    assert _marked(bad) and bad["protocols"] == ["IS-IS"] and _gone_locally(good)
    assert [(r[0], r[2]) for r in env.isis_rows()] == [("isisB", "Pending Removal")]

    del env.answers["d-b"]
    assert _apply(env)["title"] == "ISIS Configuration Removed"
    assert [u for u, _ in env.posts] == [f"{SERVER}/api/device/isis/stop"]
    assert _gone_locally(bad)
    # The message is not shown again.
    env.results.clear()
    _apply_device(env, "isisB")
    assert env.results == []


def test_isis_added_again_while_the_device_is_applied(env):
    device = env.add()
    env.tab.isis_handler.read_device_apply_answer(device, APPLIED_WITHOUT_REMOVAL.json())
    assert not _marked(device) and "_isis_not_removed" not in device


VXLAN = {"vni": 100, "local_ip": "10.77.0.2", "remote_peers": ["10.77.0.1"]}


@pytest.mark.parametrize("answer", [OK, APPLIED_WITHOUT_REMOVAL], ids=["removed", "failed"])
def test_vxlan_apply_does_not_bring_unticked_isis_back(env, monkeypatch, no_late_refresh, answer):
    """It fills in what the device lacks from the server's row."""
    device = env.add()
    _untick(env, monkeypatch)
    device["vxlan_config"] = dict(VXLAN)
    _serve_rows(monkeypatch, SERVER_ROW)
    env.answer = answer
    env.posts.clear()
    assert env.tab._apply_device_to_server(SERVER, device)
    assert env.spin(lambda: not hasattr(env.tab, "db_worker"))
    assert _sent_without_isis(env)
    if answer is OK:
        assert not device.get("isis_config") and device["protocols"] == ["VXLAN"]
        assert "_isis_unticked" not in device and env.results == []
        return
    seen, = env.results
    assert seen["title"] == "IS-IS Not Removed from Server"
    assert seen["results"] == [f"❌ isisB: {NOT_REMOVED}"]
    assert _marked(device) and device["protocols"] == ["VXLAN", "IS-IS"]
    assert [r[2] for r in env.isis_rows()] == ["Pending Removal"]


def _apply_vxlan(env, device):
    """Apply on the VXLAN table; returns what it sent."""
    env.posts.clear()
    assert env.tab._apply_device_to_server(SERVER, device)
    assert env.spin(lambda: not hasattr(env.tab, "db_worker"))
    body, = [j for u, j in env.posts if u == APPLY]
    return body


@pytest.mark.parametrize("back", ["edit", "add", "reload"])
def test_vxlan_apply_keeps_isis_that_came_back_after_an_untick(
        env, monkeypatch, no_late_refresh, back):
    """The untick was remembered, and VXLAN Apply took the label off a
    running IS-IS: no row in the table, so no way left to stop it."""
    device = env.add()
    _untick(env, monkeypatch)
    if back == "edit":
        _edit_device(env, monkeypatch, lambda d: d.isis_enable_checkbox.setChecked(True))
        assert "_isis_unticked" not in device
    elif back == "add":
        env.tab._update_device_protocol("isisB", "IS-IS", dict(ADDED_IPV4))
    else:
        device.pop("_needs_apply")             # Apply on the OSPF table does this
        _reload(env, monkeypatch, SERVER_ROW)
    config = dict(device["isis_config"])
    device["vxlan_config"] = dict(VXLAN)
    _serve_rows(monkeypatch, SERVER_ROW)
    body = _apply_vxlan(env, device)
    assert {"IS-IS", "ISIS"} & set(body["protocols"]) and body["isis_config"] == config
    assert device["isis_config"] == config and env.isis_rows()


def test_another_edit_does_not_forget_the_untick(env, monkeypatch, no_late_refresh):
    device = env.add()
    _untick(env, monkeypatch)
    assert not _edit_device(env, monkeypatch, lambda d: d.mtu_input.setText("9000"))
    device["vxlan_config"] = dict(VXLAN)
    _serve_rows(monkeypatch, SERVER_ROW)
    _apply_vxlan(env, device)
    assert _sent_without_isis(env)


def test_removing_isis_added_after_an_untick_leaves_nothing(env, monkeypatch):
    """Else VXLAN Apply would remove an IS-IS that another client adds."""
    device = env.add()
    _untick(env, monkeypatch)
    env.tab._update_device_protocol("isisB", "IS-IS", dict(ADDED_IPV4))
    _delete_selected(env)
    assert _apply(env)["title"] == "ISIS Configuration Removed"
    assert _gone_locally(device) and not [k for k in device if "isis" in k]


def test_vxlan_apply_still_fills_in_isis_that_is_only_on_the_server(env, monkeypatch, no_late_refresh):
    device = env.add(config={}, protocols=[], vxlan_config=dict(VXLAN))
    _serve_rows(monkeypatch, SERVER_ROW)
    body = _apply_vxlan(env, device)
    assert body["isis_config"] == ADDED_IPV4 and "ISIS" in body["protocols"]


def _reload(env, monkeypatch, *rows):
    """F5, or an event from the server, while it has `rows`."""
    env.mw.server_interfaces[1]["online"] = False
    _serve_rows(monkeypatch, *rows)
    monkeypatch.setattr(env.tab, "_ensure_sse_worker", lambda: None)
    # A nested event loop would delete the tabs of earlier tests here. The
    # reload also waits for its fetch thread.
    monkeypatch.setattr("PyQt5.QtCore.QEventLoop", MagicMock)
    env.tab.reload_devices_from_server()


@pytest.mark.parametrize("row,pending", [
    (SERVER_ROW, True),
    (dict(SERVER_ROW, isis_config={}, protocols=["BGP", "IS-IS"]), True),
    (dict(SERVER_ROW, isis_config={}, protocols=["BGP"]), False),
], ids=["config", "label-only", "gone"])
def test_reload_keeps_a_removal_the_server_has_yet_to_do(env, monkeypatch, row, pending):
    """The server announces each Device Apply, and the client reloads. With
    the stored config in place of the marker, Apply would configure IS-IS."""
    device = env.add(config=PENDING_CONFIG)
    _reload(env, monkeypatch, row)
    assert device["Status"] == "Running" and device["interface"] == "ngt1"   # it was merged
    assert _marked(device) is pending
    assert ("IS-IS" in device["protocols"]) is pending


ADDED_ELSEWHERE = dict(ADDED_IPV4, area_id="49.0002.1922.5500.0099.00")


@pytest.mark.parametrize("edited", [False, True], ids=["", "device-edited-meanwhile"])
@pytest.mark.parametrize("outcome", [OK, GONE], ids=["removed", "gone"])
def test_reload_shows_an_isis_added_after_a_confirmed_delete(
        env, monkeypatch, no_late_refresh, outcome, edited):
    """By an import, another client or the CLI. Only the marker is left here:
    kept, the next Apply (no row selected: all devices) removes the new one."""
    device = env.add()
    env.answer = outcome
    _delete_selected(env)
    env.answer = OK
    if edited:
        _edit_device(env, monkeypatch, lambda d: d.mtu_input.setText("9000"))
        assert _marked(device)
        _apply_device(env, "isisB")
    _reload(env, monkeypatch, dict(SERVER_ROW, isis_config=ADDED_ELSEWHERE))
    assert device["isis_config"] == ADDED_ELSEWHERE and device["protocols"] == ["ISIS"]
    assert _apply(env)["title"] == "ISIS Configuration Applied"
    assert [u for u, _ in env.posts] == [f"{SERVER}/api/device/isis/configure"]


def test_reload_after_a_refused_delete_keeps_the_removal(env, monkeypatch):
    device = env.add()
    env.answer = FAIL_JSON
    _delete_selected(env)
    _reload(env, monkeypatch, SERVER_ROW)
    assert _marked(device) and device["protocols"] == ["IS-IS"]


@pytest.mark.parametrize("next_row,left", [
    (dict(SERVER_ROW, isis_config={}, protocols=[]), {}),
    (dict(SERVER_ROW, isis_config=ADDED_ELSEWHERE), ADDED_ELSEWHERE),
], ids=["deleted", "added-elsewhere"])
def test_delete_during_a_reload_is_not_undone_by_it(env, monkeypatch, next_row, left):
    """The reload asked the server before the Delete: its rows are older."""
    device = env.add()
    env.tab.update_isis_table()
    real = env.tab.isis_handler.keep_unapplied_isis

    def _deleted_first(*args):
        _delete_selected(env)
        real(*args)

    with monkeypatch.context() as m:
        m.setattr(env.tab.isis_handler, "keep_unapplied_isis", _deleted_first)
        _reload(env, monkeypatch, SERVER_ROW)
    assert "was removed from the server" in env.boxes[-1][2]
    assert _marked(device) and device["protocols"] == ["IS-IS"]
    # The next one has what came after it.
    _reload(env, monkeypatch, next_row)
    assert device["isis_config"] == left


def _add_isis(env):
    env.tab._update_device_protocol("isisB", "IS-IS", dict(ADDED_IPV4))


@pytest.mark.parametrize("change", [
    lambda env, mp: _edit_isis(env, mp, "77"),
    lambda env, mp: _edit_hello(env, "7"),
    lambda env, mp: _delete_rows(env, "IPv6"),
    lambda env, mp: _add_isis(env),
], ids=["edit", "inline-edit", "delete-family", "add"])
def test_reload_keeps_isis_changes_that_are_not_applied(env, monkeypatch, change):
    """The server announces every Device Apply, of any device, and the client
    reloads: what was changed on the ISIS table was gone without a word."""
    device = env.add(IPv6="2001:db8::2", config=dict(ADDED_ELSEWHERE, ipv6_enabled=True))
    row = dict(SERVER_ROW, isis_config=dict(device["isis_config"]))
    if change.__code__.co_names[0] == "_add_isis":
        device.update(isis_config={}, protocols=[])
        row.update(isis_config={}, protocols=["BGP"])
    change(env, monkeypatch)
    changed = dict(device["isis_config"])
    assert changed != row["isis_config"]
    env.posts.clear()

    _reload(env, monkeypatch, row)
    assert device["interface"] == "ngt1"                                     # it was merged
    assert device["isis_config"] == changed
    assert {"IS-IS", "ISIS"} & set(device["protocols"]) and env.isis_rows()
    env.answer = FAIL_JSON
    assert _apply(env)["title"] == "ISIS Configuration Failed"
    _reload(env, monkeypatch, row)
    assert device["isis_config"] == changed

    # Applied: from here on the server's is the one that counts.
    env.answer = OK
    assert _apply(env)["title"] == "ISIS Configuration Applied"
    assert env.posts[0][1]["isis_config"]["area_id"] == changed["area_id"]
    _reload(env, monkeypatch, SERVER_ROW)
    assert device["isis_config"] == ADDED_IPV4


def test_reload_after_an_edit_during_the_apply_keeps_it(env, monkeypatch):
    device = env.add()
    _edit_hello(env, "7")

    def _edited_meanwhile(url, **kw):
        device["isis_config"] = dict(device["isis_config"], hello_interval="8")
        return OK

    monkeypatch.setattr(requests, "post", _edited_meanwhile)
    assert _apply(env)["title"] == "ISIS Configuration Applied"
    _reload(env, monkeypatch, SERVER_ROW)
    assert device["isis_config"]["hello_interval"] == "8"


def test_reload_after_a_device_apply_takes_the_servers_isis(env, monkeypatch, no_late_refresh):
    device = env.add()
    _edit_hello(env, "7")
    _apply_device(env, "isisB")
    _reload(env, monkeypatch, SERVER_ROW)
    assert device["isis_config"] == ADDED_IPV4


@pytest.mark.parametrize("reload", [False, True], ids=["session", "reload"])
def test_an_old_copy_of_the_config_does_not_bring_isis_back(env, monkeypatch, reload):
    """Older versions wrote is_is_config next to isis_config and left it
    there. With IS-IS gone, Apply (no row selected) configured it again."""
    device = env.add(config=ADDED_IPV4, is_is_config=dict(ADDED_IPV4))
    if reload:
        _reload(env, monkeypatch, dict(SERVER_ROW, isis_config={}, protocols=["BGP"]))
        assert "is_is_config" not in device
    else:
        del device["isis_config"]
        device["protocols"] = ["BGP"]
    env.posts.clear()
    env.tab.isis_handler.apply_isis_configurations()
    env.spin(lambda: env.posts, timeout=0.5)
    assert env.posts == []


def test_an_old_session_with_only_that_copy_still_has_isis(env):
    device = env.add(config=ADDED_IPV4)
    device["is_is_config"] = device.pop("isis_config")
    _apply(env)
    assert env.posts[0][1]["isis_config"]["area_id"] == ADDED_IPV4["area_id"]


def test_edit_device_after_a_reload_has_no_vxlan(env, monkeypatch):
    """The server stores a VXLAN config for every device. Edit Device opened
    with VXLAN ticked and refused to save without a VNI."""
    from utils.vxlan import normalize_config
    device = env.add()
    stored = dict(normalize_config({"udp_port": 4789}), enabled=False)
    _reload(env, monkeypatch, dict(SERVER_ROW, vxlan_config=stored))
    assert device["vxlan_config"] == stored
    ticked = []
    _edit_device(env, monkeypatch, lambda d: ticked.append(d.vxlan_enable_checkbox.isChecked()))
    assert ticked == [False] and "vxlan_config" not in device
    device["vxlan_config"] = dict(VXLAN)
    _edit_device(env, monkeypatch, lambda d: ticked.append(d.vxlan_enable_checkbox.isChecked()))
    assert ticked[1] and device["vxlan_config"]["vni"] == 100


def test_a_device_first_seen_on_the_server_can_be_used(env, monkeypatch):
    """It came with the database's column names only: no name in any table,
    and no address in what Apply sends."""
    _reload(env, monkeypatch, dict(
        SERVER_ROW, vlan="20", ipv4_address="10.77.0.2", ipv4_mask="30", ipv4_gateway="10.77.0.1",
        ipv6_address="", mac_address="02:00:00:00:00:02"),
        dict(SERVER_ROW, device_id="d-c", device_name="isisC", dhcp_mode="client", ipv4_address="10.9.9.9"))
    device, client = env.mw.all_devices[IFACE]
    assert (device["Device Name"], device["VLAN"], device["IPv4"], device["ipv4_mask"]) == (
        "isisB", "20", "10.77.0.2", "30")
    assert (device["IPv4 Gateway"], device["MAC Address"]) == ("10.77.0.1", "02:00:00:00:00:02")
    assert client["IPv4"] == "" and client["VLAN"] == "0"         # that one is a lease
    assert [r[0] for r in env.isis_rows()] == ["isisB", "isisC"]
    _apply(env, select="isisB")
    (_, body), = env.posts
    assert (body["device_name"], body["vlan"], body["ipv4"]) == ("isisB", "20", "10.77.0.2")
    _edit_device(env, monkeypatch, lambda d: d.mtu_input.setText("9000"))
    assert device["MTU"] == "9000" and device["IPv4"] == "10.77.0.2"


def test_edit_of_a_device_that_lost_the_label_keeps_isis(env, monkeypatch):
    """Row of a DHCP client: Apply takes "IS-IS" off its protocols."""
    device = env.add(protocols=[])
    ticked = _edit_device(env, monkeypatch, lambda d: d.mtu_input.setText("9000"))
    assert ticked and device["MTU"] == "9000"
    assert device["isis_config"]["area_id"] == "49.0001.1922.5500.0012.00"
    assert device["protocols"] == ["IS-IS"]


def test_applying_the_device_does_not_configure_a_pending_removal(env):
    """The marker has no NET: configure would answer 400 and fail the whole
    device start."""
    device = env.add(config=PENDING_CONFIG)
    env.answer = _response(400, {"error": "ISIS NET is empty"})
    assert env.tab._apply_isis_to_server_sync(SERVER, device) is True
    assert env.posts == [] and "_apply_error" not in device


# ── Address families: what is shown, said and sent ────────────────
#
# The server runs IS-IS for the families the config enables, so every
# request must carry ipv4_enabled and ipv6_enabled as the table shows them.
# No flag means "on once it has an address"; False is only for "switched off".

NET_ONLY = {"area_id": "49.0001.1922.5500.0012.00", "system_id": "1922.5500.0012"}
BOTH = dict(NET_ONLY, ipv4_enabled=True, ipv6_enabled=True)
# Add several, older versions: False for each family without an address.
OLD_BULK_IPV4 = dict(NET_ONLY, ipv4_enabled=True, ipv6_enabled=False)
OLD_BULK_IPV6 = dict(NET_ONLY, ipv4_enabled=False, ipv6_enabled=True)
OLD_BULK_DHCP = dict(NET_ONLY, ipv4_enabled=False, ipv6_enabled=False)


def _flags(config):
    return config.get("ipv4_enabled"), config.get("ipv6_enabled")


def _questions(env, monkeypatch):
    asked = []
    monkeypatch.setattr(QMessageBox, "question", staticmethod(
        lambda parent, title, text, *a, **kw: asked.append(text) or QMessageBox.Yes))
    return asked


def _families(env):
    return [r[2] for r in env.isis_rows()]


def _delete_rows(env, *families):
    """Select the device's row(s) of these families, click Delete."""
    env.boxes.clear()
    env.posts.clear()
    shown = _families(env)
    table = env.tab.isis_table
    table.setSelectionMode(table.MultiSelection)
    table.clearSelection()
    for family in families:
        table.selectRow(shown.index(family))
    env.tab.isis_handler.prompt_delete_isis()
    env.answered()
    table.clearSelection()


DHCP_CLIENT = {"mode": "client", "ipv4_enabled": True, "ipv6_enabled": False}
V6 = "2001:db8::2"


@pytest.mark.parametrize("old_format", [False, True], ids=["list", "protocols-dict"])
@pytest.mark.parametrize("config,extra,expected", [
    pytest.param(BOTH, {"IPv6": "2001:db8::2"}, (True, True), id="both"),
    pytest.param(dict(BOTH, ipv6_enabled=False), {"IPv6": "2001:db8::2"}, (True, False),
                 id="ipv4-only"),
    pytest.param(NET_ONLY, {"IPv6": "2001:db8::2"}, (True, True), id="no-flags-dual-stack"),
    pytest.param(NET_ONLY, {}, (True, None), id="no-flags-ipv4"),
    pytest.param(NET_ONLY, {"IPv4": "", "IPv6": "2001:db8::2"}, (None, True), id="no-flags-ipv6"),
    pytest.param(NET_ONLY, {"IPv4": "", "dhcp_mode": "client", "dhcp_config": DHCP_CLIENT},
                 (True, None), id="no-flags-dhcp-client"),
    pytest.param(OLD_BULK_DHCP, {"IPv4": "", "dhcp_mode": "client", "dhcp_config": DHCP_CLIENT},
                 (True, False), id="old-bulk-dhcp-client"),
    pytest.param(NET_ONLY, {"IPv4": ""}, (True, True), id="no-flags-no-address"),
])
def test_every_request_carries_the_family_flags(env, monkeypatch, config, extra,
                                                 expected, old_format):
    device = env.add(config=config, **extra)
    if old_format:
        _old_format(device, config)
    assert _families(env) == [af for af, on in zip(("IPv4", "IPv6"), expected) if on]

    _apply(env)
    assert [u for u, _ in env.posts] == [f"{SERVER}/api/device/isis/configure"]
    assert _toggle_isis(env, monkeypatch) == ["d-b"]
    sent = [env.posts[0][1]]
    env.posts.clear()
    assert env.tab._apply_device_to_server_sync(SERVER, device)
    assert [u.rsplit("/api/")[-1] for u, _ in env.posts] == ["device/apply", "device/isis/configure"]
    for body in sent + [body for _, body in env.posts]:
        assert _flags(body["isis_config"]) == expected
        assert body["isis_config"]["area_id"] == NET_ONLY["area_id"]


def test_device_apply_keeps_the_pending_removal_of_an_old_session(env):
    """Device Apply turns the protocols dict into a list of names, and the
    marker in it was lost: Apply ISIS then did nothing at all."""
    device = env.add()
    _old_format(device, device["isis_config"])
    env.answer = REFUSED
    _delete_selected(env)
    env.answer = OK
    assert env.tab._apply_device_to_server_sync(SERVER, device)
    assert _marked(device) and _families(env) == ["Pending Removal"]
    assert _apply(env)["title"] == "ISIS Configuration Removed"
    assert _gone_locally(device)


def test_vxlan_apply_keeps_the_pending_removal_of_an_old_session(env, monkeypatch):
    """This path fills an empty isis_config from the server's row, which
    still has the config when Delete failed."""
    device = env.add()
    _old_format(device, device["isis_config"])
    env.answer = REFUSED
    _delete_selected(env)
    env.answer = OK
    env.posts.clear()
    monkeypatch.setattr(requests, "get", lambda *a, **kw: _response(
        200, {"isis_config": BOTH, "protocols": ["IS-IS"]}))
    assert env.tab._apply_device_to_server(SERVER, device)
    assert env.spin(lambda: env.posts and not hasattr(env.tab, "db_worker"))
    assert env.posts[0][1]["isis_config"] == PENDING_CONFIG
    assert _marked(device) and _families(env) == ["Pending Removal"]


def _edit_hello(env, value):
    env.tab.update_isis_table()
    env.tab.isis_table.item(0, 9).setText(value)


def test_inline_edit_of_an_old_config_switches_no_family_off(env):
    device = env.add(config=NET_ONLY)
    _edit_hello(env, "7")
    assert device["isis_config"]["hello_interval"] == "7"
    assert _families(env) == ["IPv4"]
    device["IPv6"] = V6
    assert _families(env) == ["IPv4", "IPv6"]
    _apply(env)
    assert _flags(env.posts[0][1]["isis_config"]) == (True, True)


FORMATS = [
    pytest.param(BOTH, False, id="flags"),
    pytest.param(NET_ONLY, False, id="no-flags"),
    pytest.param(BOTH, True, id="flags-protocols-dict"),
    pytest.param(NET_ONLY, True, id="no-flags-protocols-dict"),
]


@pytest.mark.parametrize("gone,kept", [("IPv4", "IPv6"), ("IPv6", "IPv4")])
@pytest.mark.parametrize("config,old_format", FORMATS)
def test_delete_one_family_of_two(env, monkeypatch, config, old_format, gone, kept):
    device = env.add(IPv6="2001:db8::2", config=config)
    if old_format:
        _old_format(device, config)
    asked = _questions(env, monkeypatch)
    assert _families(env) == ["IPv4", "IPv6"]
    _delete_rows(env, gone)

    assert env.posts == []                      # nothing changed on the server yet,
    assert f"{kept} IS-IS is kept" in asked[0]
    (_, title, text), = env.boxes               # and that is what the user is told
    assert title == f"{gone} IS-IS Disabled"
    assert "disabled in this client only" in text
    assert "Click 'Apply ISIS Configuration' to disable it on the server" in text
    assert _families(env) == [kept]

    assert _apply(env)["title"] == "ISIS Configuration Applied"
    (url, body), = env.posts
    assert url == f"{SERVER}/api/device/isis/configure"
    assert _flags(body["isis_config"]) == (kept == "IPv4", kept == "IPv6")
    assert body["isis_config"]["area_id"] == NET_ONLY["area_id"]
    assert _toggle_isis(env, monkeypatch) == ["d-b"]
    assert _flags(env.posts[0][1]["isis_config"]) == (kept == "IPv4", kept == "IPv6")

    # The last family: IS-IS goes as a whole.
    _delete_rows(env, kept)
    assert [u for u, _ in env.posts] == [f"{SERVER}/api/isis/cleanup"]
    assert _families(env) == ["Pending Removal"]
    assert "was removed from the server" in env.boxes[0][2]


def test_delete_with_both_rows_selected_deletes_isis(env, monkeypatch):
    device = env.add(IPv6="2001:db8::2", config=BOTH)
    asked = _questions(env, monkeypatch)
    _delete_rows(env, "IPv4", "IPv6")
    assert asked == ["Are you sure you want to delete ISIS configuration for 'isisB'?"]
    assert [u for u, _ in env.posts] == [f"{SERVER}/api/isis/cleanup"]
    assert _marked(device)


def test_deleting_the_only_family_with_an_address_deletes_isis(env, monkeypatch):
    """Add IS-IS ticks both families, also on an IPv4-only device. Without
    IPv4 nothing would run there, whatever the flag says."""
    device = env.add(config=BOTH)
    asked = _questions(env, monkeypatch)
    _delete_rows(env, "IPv4")
    assert "the device has no IPv6 address" in asked[0] and "no IS-IS would be left" in asked[0]
    assert _marked(device)


def test_deleting_the_family_without_an_address_keeps_the_other(env, monkeypatch):
    device = env.add(config=BOTH)
    asked = _questions(env, monkeypatch)
    _delete_rows(env, "IPv6")
    assert "IPv4 IS-IS is kept" in asked[0]
    assert _flags(device["isis_config"]) == (True, False)


def test_deleting_a_family_detaches_its_route_pools(env):
    device = env.add(IPv6="2001:db8::2",
                     config=dict(BOTH, route_pools={"IPv4": ["p4"], "IPv6": ["p6"]}))
    _delete_rows(env, "IPv6")
    assert device["isis_config"]["route_pools"] == {"IPv4": ["p4"], "IPv6": []}


def test_already_marked_does_not_say_it_is_still_on_the_server(env):
    env.add()
    _delete_selected(env)
    env.boxes.clear()
    _delete_selected(env)
    (_, title, text), = env.boxes
    assert title == "Already Marked for Removal"
    assert "finish the removal" in text and "from the server" not in text


def test_delete_then_add_again_before_apply(env, monkeypatch):
    device = env.add(IPv6="2001:db8::2", config=BOTH)
    _delete_rows(env, "IPv4", "IPv6")
    _add_isis_ipv6_only(env, monkeypatch)
    assert _families(env) == ["IPv6"]
    assert _toggle_isis(env, monkeypatch) == ["d-b"]      # nothing pending any more
    assert _flags(env.posts[0][1]["isis_config"]) == (False, True)
    assert _apply(env)["title"] == "ISIS Configuration Applied"
    (url, body), = env.posts
    assert url == f"{SERVER}/api/device/isis/configure"
    assert _flags(body["isis_config"]) == (False, True)
    assert not _marked(device)


def _edit_isis(env, monkeypatch, metric):
    """Edit IS-IS through its real dialog."""
    from widgets.add_isis_dialog import AddIsisDialog

    def accept(dialog):
        dialog.metric_input.setText(metric)
        return dialog.Accepted

    monkeypatch.setattr(AddIsisDialog, "exec_", accept)
    env.tab.update_isis_table()
    env.tab.isis_table.selectRow(0)
    env.tab.isis_handler.prompt_edit_isis()


def test_editing_isis_does_not_bring_a_deleted_family_back(env, monkeypatch):
    """The dialog has no family checkboxes in edit mode; its values replaced
    the whole config, and without flags both families run."""
    device = env.add(IPv6="2001:db8::2", config=dict(BOTH, route_pools={"IPv4": ["p4"]}))
    _delete_rows(env, "IPv6")
    _edit_isis(env, monkeypatch, "77")
    config = device["isis_config"]
    assert config["metric"] == "77"
    assert _flags(config) == (True, False) and _families(env) == ["IPv4"]
    assert config["route_pools"]["IPv4"] == ["p4"]


@pytest.mark.parametrize("old_format", [False, True], ids=["list", "protocols-dict"])
def test_editing_the_device_does_not_bring_a_deleted_family_back(env, monkeypatch, old_format):
    device = env.add(IPv6="2001:db8::2", config=BOTH)
    if old_format:
        _old_format(device, BOTH)
    _delete_rows(env, "IPv6")
    assert _edit_device(env, monkeypatch, lambda d: d.mtu_input.setText("9000"))
    assert _flags(device["isis_config"]) == (True, False) and _families(env) == ["IPv4"]


def _give(ipv4=None, ipv6=None, dhcp_client=None):
    """Edit Device: set the addresses; "" takes one away."""
    def change(dialog):
        if dhcp_client is not None:
            dialog.dhcp_enable_checkbox.setChecked(dhcp_client)
        if dhcp_client:
            dialog.dhcp_mode_combo.setCurrentText("Client")
        for af, value in (("ipv4", ipv4), ("ipv6", ipv6)):
            if value is not None:
                getattr(dialog, f"{af}_checkbox").setChecked(bool(value))
                getattr(dialog, f"{af}_input").setText(value)
    return change


def _runs(env, device):
    """Apply; the families the server then runs: with an address, not off."""
    _apply(env)
    (_, body), = env.posts
    ipv4, ipv6 = _flags(body["isis_config"])
    return [af for af, flag, address in (
        ("IPv4", ipv4, device["IPv4"] or device.get("dhcp_mode") == "client"),
        ("IPv6", ipv6, device["IPv6"])) if address and flag is not False]


OLD_DHCP_DEVICE = {"IPv4": "", "dhcp_mode": "client", "dhcp_config": DHCP_CLIENT,
                   "protocols": ["IS-IS", "DHCP"]}
IPV6_DEVICE = {"IPv4": "", "IPv6": V6}


@pytest.mark.parametrize("with_bgp", [False, True], ids=["isis", "isis-and-bgp"])
@pytest.mark.parametrize("config,extra,change,runs", [
    pytest.param(NET_ONLY, {}, _give(ipv6=V6), ["IPv4", "IPv6"], id="no-flags-add-ipv6"),
    pytest.param(OLD_BULK_IPV4, {}, _give(ipv6=V6), ["IPv4", "IPv6"], id="bulk-add-ipv6"),
    pytest.param(NET_ONLY, {}, _give("", V6), ["IPv6"], id="no-flags-ipv4-to-ipv6"),
    pytest.param(OLD_BULK_IPV4, {}, _give("", V6), ["IPv6"], id="bulk-ipv4-to-ipv6"),
    pytest.param(OLD_BULK_IPV6, IPV6_DEVICE, _give("10.1.1.2"), ["IPv4", "IPv6"],
                 id="bulk-add-ipv4"),
    pytest.param(OLD_BULK_IPV6, IPV6_DEVICE, _give(dhcp_client=True), ["IPv4"],
                 id="bulk-ipv6-to-dhcp"),
    pytest.param(OLD_BULK_DHCP, OLD_DHCP_DEVICE, _give("10.1.1.2", dhcp_client=False), ["IPv4"],
                 id="bulk-dhcp-to-static"),
])
def test_a_family_runs_isis_once_edit_device_gives_it_an_address(
        env, monkeypatch, config, extra, change, runs, with_bgp):
    """It was off, or taken for off, only because it had no address. With BGP
    on, the dialog does not even show the IS-IS family boxes."""
    device = env.add(config=config, **extra)
    if with_bgp:
        device["protocols"] = ["BGP"] + device["protocols"]
        device["bgp_config"] = {"bgp_asn": "65000", "bgp_remote_asn": "65001",
                                "bgp_neighbor_ipv4": "10.77.0.1", "ipv4_enabled": True}
    _edit_device(env, monkeypatch, change)
    assert _runs(env, device) == runs


def test_a_family_unticked_while_it_gets_its_address_stays_off(env, monkeypatch):
    device = env.add(config=OLD_BULK_IPV4)
    _edit_device(env, monkeypatch, lambda d: (_give(ipv6=V6)(d),
                                              d.isis_toggle_ipv6.setChecked(False)))
    assert _families(env) == _runs(env, device) == ["IPv4"]


def test_a_new_address_does_not_bring_a_deleted_family_back(env, monkeypatch):
    device = env.add(IPv6=V6, config=BOTH)
    _delete_rows(env, "IPv6")
    _edit_device(env, monkeypatch, _give(ipv6="2001:db8::3"))
    assert device["IPv6"] == "2001:db8::3"
    assert _families(env) == _runs(env, device) == ["IPv4"]


def test_editing_an_ipv4_device_does_not_bring_the_ipv6_row_back(env, monkeypatch):
    """Add IS-IS ticks both, so an IPv4-only device has an IPv6 row too."""
    env.add(config=BOTH)
    _delete_rows(env, "IPv6")
    _edit_device(env, monkeypatch, lambda d: d.mtu_input.setText("9000"))
    assert _families(env) == ["IPv4"]


def _type_ipv6(env, value):
    """Type an address in the device table."""
    _select_device(env)
    table = env.tab.devices_table
    table.item(table.currentRow(), env.tab.COL["IPv6"]).setText(value)


@pytest.mark.parametrize("old_format", [False, True], ids=["list", "protocols-dict"])
def test_a_first_address_typed_in_the_device_table_runs_isis(env, old_format):
    device = env.add(config=OLD_BULK_IPV4)
    if old_format:
        _old_format(device, OLD_BULK_IPV4)
    _type_ipv6(env, V6)
    assert device["IPv6"] == V6
    assert _families(env) == _runs(env, device) == ["IPv4", "IPv6"]
    # A family deleted while it has an address stays deleted.
    _delete_rows(env, "IPv6")
    _type_ipv6(env, "2001:db8::3")
    assert device["IPv6"] == "2001:db8::3"
    assert _families(env) == _runs(env, device) == ["IPv4"]


def test_inline_edit_does_not_bring_an_unticked_family_back(env, monkeypatch):
    """Edit Device updates isis_config only. The inline edit then merged into
    the older is_is_config, where IPv6 was still on."""
    device = env.add(IPv6="2001:db8::2")
    env.tab._update_device_protocol("isisB", "IS-IS", dict(BOTH))
    _edit_device(env, monkeypatch, lambda d: d.isis_toggle_ipv6.setChecked(False))
    assert _flags(device["isis_config"]) == (True, False)
    _edit_hello(env, "7")
    assert device["isis_config"]["hello_interval"] == "7"
    assert _flags(device["isis_config"]) == (True, False)


@pytest.mark.parametrize("change,expected,shown", [
    pytest.param(lambda d: None, (True, True), ["IPv4", "IPv6"], id="both"),
    pytest.param(lambda d: d.isis_toggle_ipv6.setChecked(False), (True, False), ["IPv4"],
                 id="ipv6-unticked"),
    pytest.param(lambda d: d.ipv6_checkbox.setChecked(False), (True, None), ["IPv4"],
                 id="no-ipv6-address"),
    pytest.param(lambda d: (d.dhcp_enable_checkbox.setChecked(True),
                            d.dhcp_mode_combo.setCurrentText("Client"),
                            d.isis_toggle_ipv6.setChecked(False)), (True, False), ["IPv4"],
                 id="dhcp-client"),
])
def test_adding_several_devices_sets_the_ticked_families(env, monkeypatch, change, expected,
                                                         shown):
    from PyQt5.QtWidgets import QTreeWidgetItem
    from widgets import devices_tab as dt

    def accept(dialog):
        dialog.ipv4_checkbox.setChecked(True)
        dialog.ipv6_checkbox.setChecked(True)
        dialog.isis_enable_checkbox.setChecked(True)
        dialog.increment_checkbox_mac.setChecked(True)
        dialog.increment_count.setValue(2)
        change(dialog)
        return dialog.Accepted

    monkeypatch.setattr(dt.AddDeviceDialog, "exec_", accept)
    server = QTreeWidgetItem(env.mw.server_tree, ["TG 0"])
    port = QTreeWidgetItem(server, ["ngt1"])
    env.mw.server_tree.setCurrentItem(port)
    env.tab.prompt_add_device()
    devices = [d for lst in env.mw.all_devices.values() for d in lst]
    assert len(devices) == 2, env.boxes
    assert [_flags(d["isis_config"]) for d in devices] == [expected] * 2
    assert _families(env) == shown * 2


# ── C3: Start / Stop failures reach the user ──────────────────────

PROTOCOLS = [
    pytest.param("BGP", "bgp_config", "bgp",
                 {"bgp_asn": "65001", "bgp_neighbor_ipv4": "10.77.0.1"}, id="BGP"),
    pytest.param("OSPF", "ospf_config", "ospf",
                 {"area_id": "0.0.0.0", "ipv4_enabled": True}, id="OSPF"),
    pytest.param("IS-IS", "isis_config", "isis",
                 {"area_id": "49.0001.1922.5500.0012.00", "ipv4_enabled": True}, id="IS-IS"),
]


def _refreshes(env, monkeypatch):
    """Record the table refreshes a finished toggle asks for."""
    seen = []
    monkeypatch.setattr(env.tab.device_db_snapshot, "refresh_after_write",
                        lambda key, cb: seen.append(key))
    return seen


@pytest.mark.parametrize("starting", [True, False], ids=["start", "stop"])
@pytest.mark.parametrize("protocol,key,slug,config", PROTOCOLS)
def test_toggle_failure_shows_one_dialog(env, monkeypatch, protocol, key, slug, config, starting):
    for name, did in (("dev1", "d1"), ("dev2", "d2"), ("dev3", "d3")):
        env.add(name, did, protocol=protocol, key=key, config=config)
    env.answers = {"d2": FAIL_JSON, "d3": TIMEOUT}
    refreshed = _refreshes(env, monkeypatch)
    env.tab._toggle_protocol_action(protocol, starting=starting)
    assert env.spin(lambda: env.results and refreshed), (env.results, refreshed)

    act = "start" if starting else "stop"
    assert {u for u, _ in env.posts} == {f"{SERVER}/api/device/{slug}/{act}"}
    assert len(env.results) == 1 and env.boxes == []
    seen = env.results[0]
    assert seen["ui_thread"]
    assert seen["title"] == f"{protocol} {act.capitalize()} Failed"
    assert f"Could not {act} {protocol} on 2 of 3 device(s)" in seen["summary"]
    assert len(seen["results"]) == 2
    assert "dev2" in seen["results"][0] and "area-tag instance" in seen["results"][0]
    assert "dev3" in seen["results"][1] and "did not answer in time" in seen["results"][1]
    assert refreshed == [slug]                          # refresh kept, once


@pytest.mark.parametrize("outcome,reason", FAILURES)
def test_stop_isis_failure_reasons(env, outcome, reason):
    env.add()
    env.answer = outcome
    env.tab.isis_handler.stop_isis_protocol()
    assert env.spin(lambda: env.results), "Stop failed and the user was not told"
    line, = env.results[0]["results"]
    assert "isisB" in line and reason in line and "<html>" not in line


@pytest.mark.parametrize("protocol,key,slug,config", PROTOCOLS)
def test_stop_404_does_not_say_it_may_still_be_running(env, protocol, key, slug, config):
    """404 = no such device or container there. Stop with no selection covers
    every device, so never-applied ones would warn on each Stop."""
    for name, did in (("dev1", "d1"), ("dev2", "d2"), ("dev3", "d3")):
        env.add(name, did, protocol=protocol, key=key, config=config)
    env.answers = {"d2": GONE, "d3": GONE}
    env.tab._toggle_protocol_action(protocol, starting=False)
    assert env.spin(lambda: env.results)

    seen, = env.results
    assert "Failed" not in seen["title"] and protocol in seen["title"]
    assert "Could not" not in seen["summary"]
    assert "may still be running" not in seen["summary"]
    assert "2 of 3 device(s) not found on their server" in seen["summary"]
    assert [line[:7] for line in seen["results"]] == ["ℹ️ dev2", "ℹ️ dev3"]
    assert all("Device not found" in line for line in seen["results"])


def test_stop_lists_a_404_apart_from_real_failures(env):
    for name, did in (("dev1", "d1"), ("dev2", "d2"), ("dev3", "d3")):
        env.add(name, did)
    env.answers = {"d2": GONE, "d3": FAIL_JSON}
    env.tab.isis_handler.stop_isis_protocol()
    assert env.spin(lambda: env.results)

    seen, = env.results
    assert seen["title"] == "IS-IS Stop Failed"
    assert "Could not stop IS-IS on 1 of 3 device(s)" in seen["summary"]
    assert "may still be running" in seen["summary"]
    assert "1 of 3 device(s) not found on their server" in seen["summary"]
    failed, missing = seen["results"]
    assert failed.startswith("❌ dev3") and "area-tag instance" in failed
    assert missing.startswith("ℹ️ dev2")


def test_start_404_is_a_failure(env):
    env.add()
    env.answer = GONE
    env.tab.isis_handler.start_isis_protocol()
    assert env.spin(lambda: env.results)
    seen, = env.results
    assert seen["title"] == "IS-IS Start Failed"
    assert "Could not start IS-IS on 1 of 1 device(s)" in seen["summary"]
    assert seen["results"] == ["❌ isisB: Device not found"]


@pytest.mark.parametrize("outcome", [REFUSED, GONE], ids=["refused", "404"])
@pytest.mark.parametrize("protocol,key,slug,config", PROTOCOLS)
def test_toggle_refreshes_the_table_when_every_device_failed(
        env, monkeypatch, protocol, key, slug, config, outcome):
    env.add(protocol=protocol, key=key, config=config)
    env.answer = outcome
    refreshed = _refreshes(env, monkeypatch)
    env.tab._toggle_protocol_action(protocol, starting=False)
    assert env.spin(lambda: refreshed, timeout=3.0), "failed Stop never refreshed the table"
    assert refreshed == [slug]


def test_toggle_long_reason_is_capped(env):
    env.add()
    env.answer = _response(500, {"error": "y" * 5000})
    env.tab.isis_handler.stop_isis_protocol()
    assert env.spin(lambda: env.results)
    assert len(env.results[0]["results"][0]) < 300


@pytest.mark.parametrize("protocol,key,slug,config", PROTOCOLS)
def test_toggle_success_stays_silent(env, monkeypatch, protocol, key, slug, config):
    env.add(protocol=protocol, key=key, config=config)
    refreshed = _refreshes(env, monkeypatch)
    env.tab._toggle_protocol_action(protocol, starting=False)
    assert env.spin(lambda: refreshed)
    assert env.results == [] and env.boxes == []


# ── Start leaves out an IS-IS that is pending removal ─────────────

def _toggle_isis(env, monkeypatch, starting=True):
    """Click Start / Stop IS-IS; returns the devices the server was asked for."""
    refreshed = _refreshes(env, monkeypatch)
    env.posts.clear()
    env.results.clear()
    env.boxes.clear()
    env.tab._toggle_protocol_action("IS-IS", starting=starting)
    env.spin(lambda: refreshed or (env.results and not env.posts))
    assert env.boxes == []
    act = "start" if starting else "stop"
    assert {u for u, _ in env.posts} <= {f"{SERVER}/api/device/isis/{act}"}
    return [body["device_id"] for _, body in env.posts]


@pytest.mark.parametrize("starting", [True, False], ids=["start", "stop"])
@pytest.mark.parametrize("protocol,key,slug,config", PROTOCOLS)
def test_toggle_asks_the_server_that_runs_the_device(env, protocol, key, slug, config, starting):
    """As Apply and Delete. Its device on another server got a 404 from the
    selected one, and its protocol went on running."""
    env.add("dev1", "d1", protocol=protocol, key=key, config=config)
    env.add("dev2", "d2", iface="TG 1 - ngt1", protocol=protocol, key=key, config=config)
    act = "start" if starting else "stop"
    env.answer = FAIL_JSON
    env.tab._toggle_protocol_action(protocol, starting=starting)
    assert env.spin(lambda: env.results)
    assert {u: b["device_id"] for u, b in env.posts} == {
        f"{SERVER}/api/device/{slug}/{act}": "d1", f"{OTHER_SERVER}/api/device/{slug}/{act}": "d2"}


@pytest.mark.parametrize("alone", [False, True])
@pytest.mark.parametrize("protocol,key,slug,config", PROTOCOLS[2:])
def test_toggle_names_a_device_whose_server_is_not_here(env, protocol, key, slug, config, alone):
    env.add("dev2", "d2", iface="TG 1 - ngt1", protocol=protocol, key=key, config=config)
    if not alone:
        env.add("dev1", "d1", protocol=protocol, key=key, config=config)
    _remove_server_tg1(env)
    env.tab._toggle_protocol_action(protocol, starting=False)
    assert env.spin(lambda: env.results)
    assert [b["device_id"] for _, b in env.posts] == ([] if alone else ["d1"])
    seen, = env.results
    assert f"Could not stop {protocol} on 1 of {1 if alone else 2} device(s)" in seen["summary"]
    assert seen["results"] == ["❌ dev2: its server (TG 1) is not in this client"]


@pytest.mark.parametrize("starting", [True, False], ids=["start", "stop"])
@pytest.mark.parametrize("protocol,key,slug,config", PROTOCOLS[:2])
def test_toggle_goes_where_apply_goes_without_an_own_server(env, protocol, key, slug, config, starting):
    """A server that was removed and added again has another number. Apply
    used the selected server, but Stop was refused. A 404 there is not
    "nothing to stop": the device may run on the server that is gone."""
    env.add("dev2", "d2", iface="TG 1 - ngt1", protocol=protocol, key=key, config=config)
    _remove_server_tg1(env)
    env.answer = GONE
    act = "start" if starting else "stop"
    env.tab._toggle_protocol_action(protocol, starting=starting)
    assert env.spin(lambda: env.results)
    assert [u for u, _ in env.posts] == [f"{SERVER}/api/device/{slug}/{act}"]
    seen, = env.results
    assert f"Could not {act} {protocol} on 1 of 1 device(s)" in seen["summary"]
    assert seen["results"] == [
        "❌ dev2: not found on the selected server, and its own (TG 1) is not in this client"]


@pytest.mark.parametrize("action", ["start", "stop"])
def test_device_start_and_stop_ask_the_server_that_runs_the_device(env, action):
    from widgets.devices_tab import DeviceOperationWorker
    devices = [env.add("dev1", "d1"), env.add("dev2", "d2", iface="TG 1 - ngt1")]
    DeviceOperationWorker(action, [(r, d["Device Name"], d) for r, d in enumerate(devices)],
                          SERVER, env.tab).run()
    assert {b["device_id"]: u for u, b in env.posts} == {
        "d1": f"{SERVER}/api/device/{action}", "d2": f"{OTHER_SERVER}/api/device/{action}"}


@pytest.mark.parametrize("protocol,key,slug,config", PROTOCOLS)
def test_device_apply_goes_to_the_server_that_runs_the_device(env, protocol, key, slug, config):
    """It went to the selected one, where Stop no longer looks for it."""
    device = env.add("dev2", "d2", iface="TG 1 - ngt1", protocol=protocol, key=key, config=config)
    assert env.tab._apply_device_to_server_sync(SERVER, device)
    assert {u for u, _ in env.posts} == {
        f"{OTHER_SERVER}/api/device/apply", f"{OTHER_SERVER}/api/device/{slug}/configure"}


def test_device_apply_shows_what_the_server_warned_of(env):
    """It went to the log only, unless another device had failed."""
    from widgets.devices_tab import MultiDeviceApplyWorker
    good, bad, failed = (env.add(name, name) for name in ("good", "bad", "failed"))
    bad["_apply_warnings"] = [{"message": "pool x does not exist"}, {"message": "10.0.0.2 is still stopped"}]
    failed.update(_apply_warnings=[{"message": "not shown"}], _apply_error="refused")
    env.tab.multi_device_apply_worker = MultiDeviceApplyWorker(
        [(0, good), (1, bad), (2, failed)], SERVER, env.tab)
    env.tab._on_multi_device_apply_finished(["✅ good: applied", "⚠ bad: applied"], 2, 0)
    assert [(r["title"], r["results"]) for r in env.results] == [
        ("Applied with Warnings", ["⚠️ bad: pool x does not exist; 10.0.0.2 is still stopped"])]


def test_an_apply_that_works_forgets_the_error_of_the_last_one(env):
    device = env.add("dev1", "d1", _apply_error="refused", _apply_error_details={"force_supported": True})
    assert env.tab._apply_device_to_server_sync(SERVER, device)
    assert "_apply_error" not in device and "_apply_error_details" not in device


def test_the_pool_dialog_keeps_the_type_of_a_pool(env, monkeypatch):
    """Saved without it, a pool of networks was advertised as single hosts."""
    from widgets import add_bgp_route_dialog as dialogs
    pools = [{"name": n, "subnet": f"10.{i}.0.0/24", "address_family": "ipv4", "count": 3,
              "first_host": "", "last_host": "", "increment_type": t}
             for i, (n, t) in enumerate((("net", "network"), ("hosts", "host"), ("old", "network")))]
    monkeypatch.setattr(requests, "get", lambda *a, **kw: _response(200, {"pools": pools}))
    monkeypatch.setattr(requests, "delete", lambda *a, **kw: _response(200, {}))
    dialog = dialogs.ManageRoutePoolsDialog(env.mw, [], SERVER)

    def kinds():
        assert env.spin(dialog.save_button.isEnabled)       # the server has answered
        return {p["name"]: p["increment_type"] for p in dialog.route_pools}

    try:
        assert kinds() == {"net": "network", "hosts": "host", "old": "network"}
        dialog.remove_pool_row(2)
        assert kinds() == {"net": "network", "hosts": "host"}
        dialog.pools_table.cellWidget(1, 0).setChecked(True)
        dialog.delete_selected_pools()
        assert kinds() == {"net": "network"}
    finally:
        dialog.deleteLater()


@pytest.mark.parametrize("starting", [True, False], ids=["start", "stop"])
def test_toggle_isis_acts_on_the_selected_rows(env, monkeypatch, starting):
    """As BGP and OSPF. Stop on one row stopped IS-IS on every device."""
    for name, did in (("dev1", "d1"), ("dev2", "d2"), ("dev3", "d3")):
        env.add(name, did)
    env.isis_rows()
    env.tab.isis_table.selectRow(1)
    assert _toggle_isis(env, monkeypatch, starting) == ["d2"]
    env.tab.isis_table.clearSelection()
    assert _toggle_isis(env, monkeypatch, starting) == ["d1", "d2", "d3"]


@pytest.mark.parametrize("old_format", [False, True], ids=["list", "protocols-dict"])
def test_start_does_not_start_a_deleted_isis(env, monkeypatch, old_format):
    """The server could not be reached during Delete: Start ran the stored
    config again and reported success. After a Delete that worked, it asked
    for a NET for the IS-IS that had just been deleted."""
    device = env.add()
    if old_format:
        _old_format(device, device["isis_config"])
    env.answer = REFUSED
    _delete_selected(env)
    env.answer = OK

    assert _toggle_isis(env, monkeypatch) == []
    seen, = env.results
    assert seen["title"] == "IS-IS Marked for Removal"
    assert seen["summary"] == (
        "1 device(s) not started: IS-IS is marked for removal there. "
        "Click 'Apply ISIS Configuration' to finish the removal.")
    assert seen["results"] == ["ℹ️ isisB: marked for removal, not started"]
    # What it says is true: Apply finishes it.
    assert _apply(env)["title"] == "ISIS Configuration Removed"
    assert _gone_locally(device)


def test_start_starts_the_others_and_names_the_ones_left_out(env, monkeypatch):
    env.add("dev1", "d1")
    env.add("dev2", "d2", config=PENDING_CONFIG)
    env.add("dev3", "d3")
    assert _toggle_isis(env, monkeypatch) == ["d1", "d3"]
    seen, = env.results
    assert seen["title"] == "IS-IS Marked for Removal"
    assert "Could not start" not in seen["summary"]
    assert seen["results"] == ["ℹ️ dev2: marked for removal, not started"]

    env.answers["d3"] = FAIL_JSON
    assert _toggle_isis(env, monkeypatch) == ["d1", "d3"]
    seen, = env.results
    assert seen["title"] == "IS-IS Start Failed"
    assert "Could not start IS-IS on 1 of 2 device(s)" in seen["summary"]
    assert "Apply ISIS Configuration" in seen["summary"]
    failed, left_out = seen["results"]
    assert failed.startswith("❌ dev3") and left_out.startswith("ℹ️ dev2")


def test_stop_may_still_be_sent_for_a_pending_removal(env, monkeypatch):
    env.add(config=PENDING_CONFIG)
    assert _toggle_isis(env, monkeypatch, starting=False) == ["d-b"]
    assert env.posts[0][1]["isis_config"] == PENDING_CONFIG
    assert env.results == []


# The server's answers when another client deleted the IS-IS meanwhile.
START_REFUSED = _response(409, {"error": "IS-IS is marked for removal"})
REMOVED_MEANWHILE = _response(409, {"error": "IS-IS was removed while it was being applied"})


def test_start_409_shows_the_reason(env, monkeypatch):
    env.add()
    env.answer = START_REFUSED
    _toggle_isis(env, monkeypatch)
    seen, = env.results
    assert seen["title"] == "IS-IS Start Failed"
    assert seen["results"] == ["❌ isisB: IS-IS is marked for removal"]


def test_configure_409_shows_the_reason(env):
    device = env.add()
    env.answer = REMOVED_MEANWHILE
    seen = _apply(env)
    assert seen["title"] == "ISIS Configuration Failed"
    line, = seen["results"]
    assert line.startswith("❌ isisB")
    assert "IS-IS was removed while it was being applied" in line
    # Device Apply configures IS-IS through the same endpoint.
    assert env.tab._apply_isis_to_server_sync(SERVER, device) is False
    assert "IS-IS was removed while it was being applied" in device["_apply_error"]


def test_failed_bgp_stop_dialog_does_not_hold_up_the_refresh(env, monkeypatch):
    """Real dialog, left open: the row must still leave the interim "Stopping"
    state, although the server is unreachable."""
    from widgets import devices_tab as dt
    monkeypatch.setattr(dt, "MultiDeviceResultsDialog", env.real_results_dialog)
    # exec_() would hold up the caller (and hang this test): fail instead.
    held_up = []
    monkeypatch.setattr(env.real_results_dialog, "exec_",
                        lambda self: held_up.append(True))
    env.add("dev1", "d1", protocol="BGP", key="bgp_config",
            config={"bgp_asn": "65001", "bgp_neighbor_ipv4": "10.77.0.1"})
    env.tab.update_bgp_table()
    # Let the fetch that render started land first: landing later, it would
    # clear "Stopping" whether or not the failed Stop asks for a refresh.
    assert env.spin(lambda: not env.tab.device_db_snapshot.is_fetching())
    env.answer = REFUSED

    def status():
        return env.tab.bgp_table.item(0, 1).toolTip()

    env.tab._toggle_protocol_action("BGP", starting=False)
    assert status() == "BGP Stopping"

    def dialogs():
        return [d for d in env.tab.findChildren(env.real_results_dialog) if d.isVisible()]

    assert env.spin(lambda: dialogs() or held_up), "no dialog"
    assert not held_up, "the dialog blocks the caller"
    dialog, = dialogs()
    assert env.spin(lambda: status() != "BGP Stopping"), "row stuck on Stopping"
    assert dialogs() == [dialog]                        # still open meanwhile
    dialog.accept()
    assert env.spin(lambda: not dialogs())


# ── Device Start: the device runs, a protocol does not ────────────


def _start_devices(env, *answers):
    """Select every row, press Start; the log lines and the devices."""
    devices = [env.add(f"dev{i}", f"d{i}") for i in range(len(answers))]
    env.answers.update({f"d{i}": answer for i, answer in enumerate(answers)})
    env.tab.update_device_table(env.mw.all_devices)
    env.tab.devices_table.selectAll()
    done = []
    finish = env.tab._on_device_operation_finished
    env.tab._on_device_operation_finished = lambda *a: (finish(*a), done.append(a))
    env.tab.start_selected_devices()
    assert env.spin(lambda: done and env.tab.operation_worker.isFinished())
    env.tab.stop_device_status_monitoring()
    env.spin(lambda: False, timeout=0.3)    # its refreshes, 250 ms later at most
    lines, _good, _bad, _rows = done[0]
    return lines, devices


def _started(**details):
    return _response(200, {"status": "started", "details": details})


def test_device_start_names_a_protocol_that_was_not_restored(env):
    lines, devices = _start_devices(
        env,
        _started(protocol_errors={"IS-IS": "isisd is not running", "OSPF": "x\n" * 500}),
        _started(interface_up=True))
    assert [device["Status"] for device in devices] == ["Running", "Running"]
    assert lines[0].startswith("⚠️ dev0: Started, but without IS-IS (isisd is not running); OSPF (x x")
    assert len(lines[0]) < 300
    assert lines[1] == "✅ dev1: Started successfully"
    seen, = env.results
    assert seen["ui_thread"]
    assert seen["title"] == "Device Start Incomplete" and seen["results"] == lines[:1]


@pytest.mark.parametrize("answer", [
    OK, _started(), _started(protocol_errors={}), _started(protocol_errors="?"),
    _response(200, {"details": None}), _response(200, ["?"]), _response(200, "started"),
], ids=["no-details", "older-server", "empty", "not-a-dict", "null", "list", "no-json"])
def test_device_start_without_protocol_errors_stays_silent(env, answer):
    lines, (device,) = _start_devices(env, answer)
    assert lines == ["✅ dev0: Started successfully"] and device["Status"] == "Running"
    assert env.results == []


def test_failed_device_start_says_why(env):
    lines, (device,) = _start_devices(env, FAIL_JSON)
    assert lines == [f"❌ dev0: Not started: {FAIL_JSON.json()['error']}"]
    seen, = env.results
    assert seen["title"] == "Device Start Failed" and seen["results"] == lines
    assert device["Status"] == "Stopped"        # it stayed "Starting"
