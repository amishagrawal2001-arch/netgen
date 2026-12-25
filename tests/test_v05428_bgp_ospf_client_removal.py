"""v0.5.428: BGP and OSPF Delete / Apply-removal tell the truth, like IS-IS.

F1  BGP Delete answered "marked for removal" and Apply "removed successfully"
    whatever the server did; the row disappeared at once.
F2  Same for OSPF.
F3  OSPF Delete dropped "OSPF" from the device, so its row was gone and Apply
    answered "Please select OSPF table rows"; the leftover removal marker was
    sent to /api/device/apply, where the server took it for a config.

These tests drive the real DevicesTab offscreen, with requests mocked.
"""
import copy
import os
import sys

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import requests  # noqa: E402
from PyQt5.QtCore import Qt  # noqa: E402

from tests.test_v05428_isis_client_failure_reports import (  # noqa: E402
    FAIL_JSON, FAILURES, GONE, IFACE, OK, OTHER_SERVER, PENDING_CONFIG, REFUSED, SERVER,
    _remove_server_tg1, _response, _select_device)
from tests.test_v05428_isis_client_failure_reports import env as isis_env  # noqa: E402,F401

BGP4 = {"bgp_mode": "eBGP", "bgp_asn": "65001", "bgp_remote_asn": "65000",
        "bgp_keepalive": "30", "bgp_hold_time": "90",
        "ipv4_enabled": True, "ipv6_enabled": False,
        "bgp_neighbor_ipv4": "10.77.0.1", "bgp_update_source_ipv4": "10.77.0.2",
        "bgp_neighbor_ipv6": "", "bgp_update_source_ipv6": ""}
OSPF4 = {"area_id": "0.0.0.0", "router_id": "", "hello_interval": "10", "dead_interval": "40",
         "graceful_restart": False, "ipv4_enabled": True, "ipv6_enabled": False}


class Proto:
    """Where one protocol lives in the client, and its server route."""

    def __init__(self, name, config, type_col):
        self.name, self.slug = name, name.lower()
        self.key, self.config, self.type_col = f"{self.slug}_config", config, type_col
        self.cleanup = f"/api/{self.slug}/cleanup"
        self.configure = f"/api/device/{self.slug}/configure"
        self.other = "BGP" if name == "OSPF" else "OSPF"      # also on the device

    def __repr__(self):
        return self.name

    def add(self, env, name="dev1", device_id="d-1", config=None, **extra):
        config = self.config if config is None else config
        return env.add(name, device_id, protocol=self.name, key=self.key, config=config, **extra)

    def table(self, env):
        return getattr(env.tab, f"{self.slug}_table")

    def rows(self, env):
        getattr(env.tab, f"update_{self.slug}_table")()
        return env.rows(self.table(env))

    def shown(self, env):
        """[(device, type)] of every row."""
        return [(r[0], r[self.type_col]) for r in self.rows(env)]

    def click(self, env, what):
        """The toolbar button, so the wiring is under test too."""
        env.boxes.clear()
        env.results.clear()
        env.posts.clear()
        getattr(env.tab, f"{what}_{self.slug}_button").click()
        if what == "delete":
            env.answered()

    def delete(self, env, row=0):
        self.rows(env)
        self.table(env).selectRow(row)
        self.click(env, "delete")

    def apply(self, env, select=None):
        """Apply with the rows of device `select`, or with nothing, selected.
        Returns everything the user was shown."""
        table = self.table(env)
        rows = self.rows(env)
        table.clearSelection()
        if select:
            table.selectRow([r[0] for r in rows].index(select))
        self.click(env, "apply")
        assert env.spin(lambda: env.boxes or env.results), "Apply never reported a result"
        env.spin(lambda: False, timeout=0.05)          # the deferred reload
        return env.told()

    def pending(self, device):
        config = device.get(self.key) or {}
        if isinstance(device["protocols"], dict):
            config = device["protocols"].get(self.name) or {}
        return config.get("_marked_for_removal") is True

    def gone(self, device):
        return self.key not in device and self.name not in device["protocols"]


BGP = Proto("BGP", BGP4, 2)
OSPF = Proto("OSPF", OSPF4, 3)
BOTH = pytest.mark.parametrize("p", [BGP, OSPF], ids=repr)


def _no_poll(*a, **kw):
    """Not a lambda: PyQt keeps no reference to a slot's function, so it must
    exist for as long as a timer may call it."""


@pytest.fixture
def quiet(monkeypatch):
    """No background polls, which are not under test. They start from one-shot
    timers that outlive the test, and its mocked requests."""
    from utils.devices_tab_dhcp import DHCPHandler
    from utils.devices_tab_vxlan import VXLANHandler
    from widgets.devices_tab import DevicesTab
    from widgets.evpn_active_chip import EvpnActiveChip
    from widgets.preflight_bar import PreflightBar
    for cls, poll in ((DevicesTab, "_refresh_monitor_health"), (EvpnActiveChip, "refresh"),
                      (PreflightBar, "refresh"), (DHCPHandler, "refresh_dhcp_status"),
                      (VXLANHandler, "refresh_vxlan_table")):
        monkeypatch.setattr(cls, poll, _no_poll)


@pytest.fixture
def env(quiet, isis_env, monkeypatch):                  # noqa: F811
    e = isis_env
    e.by_path = {}     # end of the URL -> Response | Exception; else as in isis_env
    e.db = {}          # device_id -> row the server's device DB holds
    base_post = e.post

    def post(url, json=None, timeout=None, **kw):
        json = copy.deepcopy(json)                      # as sent, not as changed later
        for path, out in e.by_path.items():
            if url.endswith(path):
                e.posts.append((url, json))
                if isinstance(out, Exception):
                    raise out
                return out
        return base_post(url, json=json, timeout=timeout)

    def get(url, timeout=None, **kw):
        device_id = url.rsplit("/", 1)[-1]
        if "/api/device/database/devices/" in url and device_id in e.db:
            return _response(200, e.db[device_id])
        raise REFUSED

    def told():
        texts = [f"{title}\n{text}" for _, title, text in e.boxes]
        texts += ["\n".join([r["title"], r["summary"], *r["results"]]) for r in e.results]
        return "\n".join(texts)

    def sent(path):
        return [j for u, j in e.posts if u.endswith(path)]

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "get", get)
    for slug in ("bgp", "ospf", "isis"):                # background probes, not under test
        monkeypatch.setattr(getattr(e.tab, f"{slug}_handler"),
                            f"refresh_{slug}_status", lambda: None)
    e.told, e.sent = told, sent
    # PyQt aborts the process on an exception in a slot: fail the test instead.
    crashes = []
    monkeypatch.setattr(sys, "excepthook", lambda *exc: crashes.append(exc[1]))
    yield e
    # Timers and threads of an earlier test's window may still fire: not this
    # test's fault. "argument: 'w'": every `lambda w=worker:` in the client has
    # that default, it is only missing once Python has torn the window down.
    leftovers = ("has been deleted", "() missing 1 required positional argument: 'w'")
    assert [c for c in crashes if not any(text in str(c) for text in leftovers)] == []


def _urls(env):
    return [u for u, _ in env.posts]


# ── Delete says what the server did ───────────────────────────────

@BOTH
@pytest.mark.parametrize("outcome,reason", FAILURES)
def test_delete_warns_when_the_server_fails(env, p, outcome, reason):
    device = p.add(env)
    env.answer = outcome
    p.delete(env)

    assert _urls(env) == [f"{SERVER}{p.cleanup}"]
    assert len(env.boxes) == 1, env.boxes
    kind, title, text = env.boxes[0]
    assert kind == "warning", (title, text)
    assert title == f"{p.name} Not Removed from Server"
    assert "dev1" in text and reason in text
    assert "may still be running" in text and "try again" in text
    assert "<html>" not in text and len(text) < 600
    assert p.pending(device) and env.mw.saves == 1


@BOTH
@pytest.mark.parametrize("outcome,says", [(OK, "was removed from the server"),
                                          (GONE, "already gone from the server")],
                         ids=["200", "404"])
def test_delete_says_removed_or_already_gone(env, p, outcome, says):
    device = p.add(env)
    env.answer = outcome
    p.delete(env)
    (kind, title, text), = env.boxes
    assert kind == "information"
    assert title == f"{p.name} Configuration Removed from Server"
    assert "dev1" in text and says in text
    assert f"Apply {p.name} Configuration" in text      # what Apply still does
    assert p.pending(device)


@BOTH
def test_delete_without_a_server_says_marked_here_only(env, p):
    device = p.add(env)
    env.mw.server_url = None
    p.delete(env)
    assert env.posts == []
    (kind, _, text), = env.boxes                        # one message, not two
    assert kind == "information"
    assert "only marked for removal in this client" in text
    assert p.pending(device)


@BOTH
def test_delete_asks_the_server_that_runs_the_device(env, p):
    p.add(env, iface="TG 1 - ngt1")
    p.delete(env)
    assert _urls(env) == [f"{OTHER_SERVER}{p.cleanup}"]


@BOTH
def test_delete_does_not_ask_an_unrelated_server(env, p):
    device = p.add(env, iface="TG 1 - ngt1")
    _remove_server_tg1(env)
    env.answer = GONE
    p.delete(env)
    assert env.posts == []
    (_, _, text), = env.boxes
    assert "already gone" not in text and "TG 1" in text and "may still be running" in text
    assert p.pending(device)


# ── The row stays until the removal is finished (F3) ──────────────

@BOTH
def test_the_deleted_row_stays_as_pending_removal(env, p):
    """The OSPF row vanished with the "OSPF" label, the BGP row with its
    neighbors. The name must stay as it is: Apply looks the device up by it."""
    device = p.add(env, protocols=[p.name, p.other])
    p.delete(env)
    assert p.shown(env) == [("dev1", "Pending Removal")]
    assert device["protocols"] == [p.name, p.other]
    table = p.table(env)
    for col in range(table.columnCount()):              # nothing to edit in it
        item = table.item(0, col)
        assert table.cellWidget(0, col) is None
        assert item is None or not item.flags() & Qt.ItemIsEditable
    assert table.item(0, 0).flags() & Qt.ItemIsSelectable


@BOTH
def test_delete_again_says_already_marked(env, p):
    p.add(env)
    p.delete(env)
    p.delete(env)
    assert env.posts == []
    assert [b[1] for b in env.boxes] == ["Already Marked for Removal"]


@BOTH
def test_edit_on_a_pending_row_does_not_open_the_dialog(env, p, monkeypatch):
    from widgets.add_bgp_dialog import AddBgpDialog
    from widgets.add_ospf_dialog import AddOspfDialog
    opened = []
    for cls in (AddBgpDialog, AddOspfDialog):
        monkeypatch.setattr(cls, "exec_", lambda d: opened.append(d) or d.Accepted)
    device = p.add(env, config=PENDING_CONFIG)
    p.rows(env)
    p.table(env).selectRow(0)
    p.click(env, "edit")
    assert not opened and device[p.key] == PENDING_CONFIG
    assert [b[1] for b in env.boxes] == ["Marked for Removal"]


# ── Apply finishes, or keeps, the removal ─────────────────────────

@BOTH
@pytest.mark.parametrize("select", [None, "dev1"], ids=["nothing-selected", "row-selected"])
@pytest.mark.parametrize("outcome,reason", FAILURES)
def test_apply_keeps_a_removal_the_server_refused(env, p, outcome, reason, select):
    device = p.add(env, config=PENDING_CONFIG, protocols=[p.name, p.other])
    env.answer = outcome
    told = p.apply(env, select)

    assert _urls(env) == [f"{SERVER}{p.cleanup}"]
    assert f"❌ dev1: {p.name} not removed from the server: " in told and reason in told
    assert "still marked for removal" in told
    assert "uccessfully" not in told and "<html>" not in told
    assert p.pending(device) and device["protocols"] == [p.name, p.other]
    assert p.shown(env) == [("dev1", "Pending Removal")]

    env.answer = OK                                      # the retry finishes it
    told = p.apply(env, select)
    assert _urls(env) == [f"{SERVER}{p.cleanup}"]
    assert "❌" not in told and "removed" in told.lower()
    assert p.gone(device) and device["protocols"] == [p.other] and p.shown(env) == []


@BOTH
@pytest.mark.parametrize("outcome", [OK, GONE], ids=["200", "404"])
def test_apply_drops_the_config_when_removed_or_already_gone(env, p, outcome):
    device = p.add(env, config=PENDING_CONFIG)
    env.answer = outcome
    env.mw.saves = 0
    assert "❌" not in p.apply(env)
    assert p.gone(device) and p.shown(env) == []
    assert env.mw.saves >= 1                             # or a reload brings it back


@BOTH
def test_apply_reports_a_partial_removal(env, p):
    good = p.add(env, "devA", "d-a", config=PENDING_CONFIG)
    bad = p.add(env, "devB", "d-b", config=PENDING_CONFIG)
    env.answers["d-b"] = FAIL_JSON
    told = p.apply(env)
    assert "1 of 2" in told
    assert f"✅ devA: {p.name} removed" in told and "❌ devB" in told
    assert p.gone(good) and p.pending(bad)


@BOTH
def test_apply_on_a_selected_row_touches_only_that_device(env, p):
    other = p.add(env, "devA", "d-a", config=PENDING_CONFIG)
    device = p.add(env, "devB", "d-b", config=PENDING_CONFIG)
    p.apply(env, "devB")
    assert [(u, j["device_id"]) for u, j in env.posts] == [(f"{SERVER}{p.cleanup}", "d-b")]
    assert p.gone(device) and p.pending(other)


@BOTH
def test_apply_removes_on_the_server_that_runs_the_device(env, p):
    p.add(env, iface="TG 1 - ngt1", config=PENDING_CONFIG)
    p.apply(env)
    assert _urls(env) == [f"{OTHER_SERVER}{p.cleanup}"]


@BOTH
def test_apply_does_not_ask_an_unrelated_server(env, p):
    device = p.add(env, iface="TG 1 - ngt1", config=PENDING_CONFIG)
    _remove_server_tg1(env)
    env.answer = GONE
    told = p.apply(env)
    assert env.posts == []
    assert "⚠️ dev1" in told and "removed locally only" in told and "TG 1" in told
    assert "already gone" not in told
    assert p.gone(device)


@BOTH
def test_apply_with_nothing_selected_covers_every_device(env, p):
    """OSPF answered "Please select OSPF table rows to apply configuration"."""
    p.add(env, "devA", "d-a")
    gone = p.add(env, "devB", "d-b", config=PENDING_CONFIG)
    told = p.apply(env)
    assert [j["device_id"] for j in env.sent(p.configure)] == ["d-a"]
    assert [j["device_id"] for j in env.sent(p.cleanup)] == ["d-b"]
    assert "❌" not in told and "select" not in told.lower()
    assert p.gone(gone)


@BOTH
def test_apply_failure_with_an_html_answer_is_readable(env, p):
    p.add(env)
    env.answer = _response(502, "<html><h1>502 Bad Gateway</h1></html>")
    told = p.apply(env)
    assert "❌ dev1: the server returned HTTP 502" in told and "<html>" not in told


# ── A server older than this client ───────────────────────────────

OLD_BGP_ANSWER = _response(200, {"message": "Cleaned up BGP configuration for device d-1",
                                 "device_id": "d-1", "docker_cleanup": False})


def test_old_server_that_did_not_remove_bgp_is_not_a_success(env):
    """Before v0.5.428 /api/bgp/cleanup removed nothing and answered 200 with
    docker_cleanup false."""
    device = BGP.add(env)
    env.db["d-1"] = {"protocols": ["BGP"], "bgp_config": BGP4}
    env.answer = OLD_BGP_ANSWER
    BGP.delete(env)
    (kind, _, text), = env.boxes
    assert kind == "warning" and "did not remove it" in text
    assert "❌ dev1" in BGP.apply(env)
    assert BGP.pending(device)


@pytest.mark.parametrize("row", [{"protocols": [], "bgp_config": {}},
                                 {"protocols": '["OSPF"]', "bgp_config": None}])
def test_nothing_left_to_remove_is_a_success(env, row):
    """The same key on a repeated cleanup: the server's own record decides."""
    device = BGP.add(env, config=PENDING_CONFIG)
    env.db["d-1"] = row
    env.answer = OLD_BGP_ANSWER
    assert "❌" not in BGP.apply(env)
    assert BGP.gone(device)


# ── The BGP Delete button removes the selected neighbor ───────────

def test_bgp_delete_button_removes_only_the_selected_neighbor(env):
    """The button was wired to an older handler that always deleted every
    neighbor of the device."""
    device = BGP.add(env, config=dict(BGP4, bgp_neighbor_ipv4="10.77.0.1,10.77.0.9"))
    BGP.delete(env, row=1)
    assert env.posts == []
    assert device["bgp_config"]["bgp_neighbor_ipv4"] == "10.77.0.1"
    assert [r[3] for r in BGP.rows(env)] == ["10.77.0.1"]
    assert "10.77.0.9" in env.told()


# ── The removal survives everything else in the client ────────────

@BOTH
def test_pending_removal_survives_a_session_reload(env, p, tmp_path):
    p.add(env)
    env.answer = FAIL_JSON
    p.delete(env)

    env.mw._current_session_path = str(tmp_path / "session.json")
    env.mw._save_session_impl()
    env.mw.load_session(skip_servers=True)
    env.mw.server_url = SERVER
    device = env.mw.all_devices[IFACE][0]
    assert p.pending(device) and p.shown(env) == [("dev1", "Pending Removal")]

    env.answer = OK
    p.apply(env)
    assert p.gone(device)


@BOTH
def test_marker_left_by_an_older_client_can_be_finished(env, p):
    """Its OSPF Delete took the label off and kept the marker."""
    device = p.add(env, config=PENDING_CONFIG, protocols=[p.other])
    assert p.shown(env) == [("dev1", "Pending Removal")]
    p.apply(env, "dev1")
    assert _urls(env) == [f"{SERVER}{p.cleanup}"]
    assert p.gone(device) and device["protocols"] == [p.other]


@BOTH
def test_old_format_device_can_be_deleted_and_retried(env, p):
    """Old sessions keep the configs in a protocols dict."""
    device = p.add(env)
    device["protocols"] = {p.name: device.pop(p.key)}
    env.answer = FAIL_JSON
    p.delete(env)
    assert "try again" in env.told()
    assert p.shown(env) == [("dev1", "Pending Removal")]
    p.delete(env)
    assert [b[1] for b in env.boxes] == ["Already Marked for Removal"]
    assert "❌ dev1" in p.apply(env) and p.pending(device)
    env.answer = OK
    p.apply(env)
    assert p.gone(device)


@BOTH
def test_adding_it_again_starts_clean(env, p, monkeypatch):
    """The pools and timers of the deleted config must not come back."""
    device = p.add(env, IPv6="2001:db8::2",
                   config=dict(p.config, route_pools={"IPv4": ["p1"]}, p2p_ipv4=True))
    env.answer = FAIL_JSON
    p.delete(env)

    from widgets.add_bgp_dialog import AddBgpDialog
    from widgets.add_ospf_dialog import AddOspfDialog

    def ospf_v6(dialog):
        dialog.enable_ipv4_checkbox.setChecked(False)
        dialog.enable_ipv6_checkbox.setChecked(True)
        return dialog.Accepted

    def bgp_v6(dialog):
        dialog.ipv4_enabled.setChecked(False)
        dialog.ipv6_enabled.setChecked(True)
        dialog.bgp_neighbor_ipv6_input.setText("2001:db8::1")
        return dialog.Accepted

    monkeypatch.setattr(AddOspfDialog, "exec_", ospf_v6)
    monkeypatch.setattr(AddBgpDialog, "exec_", bgp_v6)
    _select_device(env, "dev1")
    getattr(getattr(env.tab, f"{p.slug}_handler"), f"prompt_add_{p.slug}")()

    config = device[p.key]
    assert not p.pending(device)
    assert (config["ipv4_enabled"], config["ipv6_enabled"]) == (False, True)
    assert "route_pools" not in config and "p2p_ipv4" not in config
    assert p.shown(env) == [("dev1", "IPv6")]
    # The server refused the removal, so the IPv4 half still runs there.
    assert config["_removed_address_families"] == ["ipv4"]


def _edit_device(env, monkeypatch, p, change):
    """Edit Device through its real dialog. Returns whether it opened with
    the protocol ticked."""
    from widgets import devices_tab as dt
    opened = []

    def accept(dialog):
        opened.append(getattr(dialog, f"{p.slug}_enable_checkbox").isChecked())
        change(dialog)
        return dialog.Accepted

    monkeypatch.setattr(dt.AddDeviceDialog, "exec_", accept)
    _select_device(env, "dev1")
    env.boxes.clear()
    env.tab.prompt_edit_device()
    assert env.boxes[-1][1] == "Device Updated", env.boxes
    return opened[0]


@BOTH
@pytest.mark.parametrize("old_format", [False, True], ids=["list", "protocols-dict"])
def test_editing_the_device_keeps_the_pending_removal(env, p, monkeypatch, old_format):
    device = p.add(env)
    if old_format:
        device["protocols"] = {p.name: device.pop(p.key)}
    env.answer = FAIL_JSON
    p.delete(env)

    ticked = _edit_device(env, monkeypatch, p, lambda d: d.mtu_input.setText("9000"))
    assert not ticked
    assert device["MTU"] == "9000"
    assert device[p.key] == PENDING_CONFIG and device["protocols"] == [p.name]
    assert p.shown(env) == [("dev1", "Pending Removal")]
    env.answer = OK
    p.apply(env)
    assert p.gone(device)


@BOTH
def test_ticking_it_in_edit_device_cancels_the_pending_removal(env, p, monkeypatch):
    device = p.add(env)
    env.answer = FAIL_JSON
    p.delete(env)

    def tick(dialog):
        getattr(dialog, f"{p.slug}_enable_checkbox").setChecked(True)

    _edit_device(env, monkeypatch, p, tick)
    assert not p.pending(device) and device["protocols"] == [p.name]
    assert (device[p.key].get("area_id") or device[p.key].get("bgp_asn"))


@BOTH
def test_unticking_it_in_edit_device_still_drops_it(env, p, monkeypatch):
    device = p.add(env)
    assert _edit_device(env, monkeypatch, p, lambda d: getattr(
        d, f"{p.slug}_enable_checkbox").setChecked(False))
    assert p.gone(device)
    assert env.tab._apply_device_to_server_sync(SERVER, device) is True
    payload, = env.sent("/api/device/apply")
    assert payload[p.key] == {} and "pending_removals" not in payload


# ── The marker is never sent as a config (F3) ─────────────────────

ISIS = Proto("IS-IS", {"area_id": "49.0001.1922.5500.0012.00", "ipv4_enabled": True}, 2)
ISIS.key, ISIS.configure = "isis_config", "/api/device/isis/configure"
ALL = pytest.mark.parametrize("p", [BGP, OSPF, ISIS], ids=repr)


def _as_sent(p):
    """What stands for a pending removal in /api/device/apply. The server
    knows the marker of IS-IS and leaves that IS-IS to its own Apply."""
    return PENDING_CONFIG if p is ISIS else {}


def _named(p):
    """{} is also what a protocol unticked in Edit Device looks like."""
    return None if p is ISIS else [p.name]


def _no_marker(value):
    if isinstance(value, dict):
        return "_marked_for_removal" not in value and all(map(_no_marker, value.values()))
    return not isinstance(value, (list, tuple)) or all(map(_no_marker, value))


@ALL
@pytest.mark.parametrize("old_format", [False, True], ids=["list", "protocols-dict"])
def test_device_apply_does_not_send_the_marker(env, p, old_format):
    device = p.add(env, config=PENDING_CONFIG, protocols=[p.name, p.other])
    if old_format:
        device["protocols"] = {p.name: device.pop(p.key), p.other: {}}
    assert env.tab._apply_device_to_server_sync(SERVER, device) is True
    payload, = env.sent("/api/device/apply")
    assert _urls(env) == [f"{SERVER}/api/device/apply"]  # and it is not configured
    assert payload.pop(p.key) == _as_sent(p) and _no_marker(payload)
    assert payload.get("pending_removals") == _named(p)
    assert payload["protocols"] == [p.other]
    assert p.pending(device) and p.name in device["protocols"]


@ALL
def test_background_device_apply_does_not_send_the_marker(env, p):
    """The other two /api/device/apply callers."""
    device = p.add(env, config=PENDING_CONFIG, protocols=[p.name, p.other])
    env.by_path["/api/device/check"] = _response(200, {"existing_ips": []})
    env.tab._apply_device_to_server(SERVER, device)
    assert env.spin(lambda: env.sent("/api/device/apply"))
    assert env.spin(lambda: not hasattr(env.tab, "db_worker"))      # it finished
    env.tab._add_device_to_server(SERVER, device, force_reconfigure=True)
    payloads = env.sent("/api/device/apply")
    assert len(payloads) == 2
    for payload in payloads:
        assert payload.pop(p.key) == _as_sent(p) and _no_marker(payload)
        assert payload.get("pending_removals") == _named(p)
        assert payload["protocols"] == [p.other]
    assert p.pending(device)


def _reload(env, monkeypatch, row):
    """Reload Devices (F5, or a change event from the server)."""
    def get(url, **kw):
        if url == f"{SERVER}/api/device/database/devices":
            return _response(200, [dict(row, device_id="d-1", Interface=IFACE)])
        raise REFUSED

    monkeypatch.setattr(requests, "get", get)
    # Its thread asks the server for events until the test run ends. A later
    # test that makes time.sleep() return at once turned that into full load.
    monkeypatch.setattr(env.tab, "_ensure_sse_worker", lambda: None)
    env.tab.reload_devices_from_server()
    env.answered()
    return env.mw.all_devices[IFACE][0]


@ALL
@pytest.mark.parametrize("old_format", [False, True], ids=["list", "protocols-dict"])
def test_reload_from_the_server_keeps_the_pending_removal(env, monkeypatch, p, old_format):
    """The server's record still has the protocol: that is why it is pending."""
    device = p.add(env, config=PENDING_CONFIG)
    if old_format:
        device["protocols"] = {p.name: device.pop(p.key)}
    device = _reload(env, monkeypatch, {"protocols": [p.other, p.name], p.key: p.config,
                                        "Status": "Running"})
    assert device["Status"] == "Running" and device["protocols"] == [p.other, p.name]
    assert p.pending(device)
    device = _reload(env, monkeypatch, {"protocols": [p.other], p.key: {}})
    if p is ISIS:       # the server no longer has it: that ends the removal
        assert not p.pending(device) and device["protocols"] == [p.other]
    else:
        assert p.pending(device) and device["protocols"] == [p.other, p.name]


@BOTH
def test_reload_from_the_server_still_updates_a_config(env, monkeypatch, p):
    p.add(env)
    changed = dict(p.config, router_id="192.0.2.9")
    device = _reload(env, monkeypatch, {"protocols": [p.name], p.key: changed})
    assert device[p.key] == changed


@ALL
def test_device_start_does_not_name_a_pending_removal(env, p):
    from widgets import devices_tab as dt
    device = p.add(env, config=PENDING_CONFIG, protocols=[p.name, p.other])
    worker = dt.DeviceOperationWorker("start", [(0, "dev1", device)], SERVER, env.tab)
    worker.run()
    payload, = env.sent("/api/device/start")
    assert payload["protocols"] == [p.other] and _no_marker(payload)


@BOTH               # Stop of IS-IS sends its marker, which the server knows
def test_stop_does_not_send_the_marker(env, p):
    p.add(env, config=PENDING_CONFIG)
    p.rows(env)
    p.table(env).selectRow(0)
    env.tab._toggle_protocol_action(p.name, starting=False)
    assert env.spin(lambda: env.posts)
    (_, payload), = env.posts
    assert _no_marker(payload)
    assert "" not in payload.get("selected_neighbors", [])


@ALL
@pytest.mark.parametrize("select", [False, True], ids=["nothing-selected", "all-selected"])
def test_start_leaves_out_a_pending_removal(env, p, select):
    """A server that refused the Delete still has the config: Start would set
    the deleted protocol up again."""
    p.add(env, "devA", "d-a")
    p.add(env, "devB", "d-b", config=PENDING_CONFIG)
    if select and p is not ISIS:
        p.rows(env)
        p.table(env).selectAll()
    env.tab._toggle_protocol_action(p.name, starting=True)
    assert env.spin(lambda: env.results)
    assert [j["device_id"] for _, j in env.posts] == ["d-a"]
    assert env.boxes == []
    assert env.results[0]["results"] == ["ℹ️ devB: marked for removal, not started"]


@ALL
def test_start_of_only_pending_removals_says_so(env, p):
    p.add(env, config=PENDING_CONFIG)
    env.tab._toggle_protocol_action(p.name, starting=True)
    env.spin(lambda: False, timeout=0.05)
    assert env.posts == []
    seen, = env.results
    assert seen["title"] == f"{p.name} Marked for Removal" and "dev1" in seen["results"][0]


@ALL
def test_stop_still_covers_a_pending_removal(env, p):
    """It may still run there, and stopping it does no harm."""
    p.add(env, config=PENDING_CONFIG)
    env.tab._toggle_protocol_action(p.name, starting=False)
    assert env.spin(lambda: env.posts)
    assert [j["device_id"] for _, j in env.posts] == ["d-1"]
