"""v0.5.428: what the client shows after Apply, Start, Stop and Delete.

The server's side: tests/test_v05428_apply_tells_the_truth.py. These tests
drive the real DevicesTab offscreen, with requests.post mocked.
"""
import pytest
import requests

from tests.test_v05428_isis_client_failure_reports import (
    FAIL_JSON, IFACE, OK, OTHER_SERVER, PROTOCOLS, REFUSED, SERVER, TIMEOUT, _apply_device, _edit_device, _response,
    _select_device, _start_devices, _started)
from tests.test_v05428_isis_client_failure_reports import env, no_late_refresh  # noqa: F401

APPLY = f"{SERVER}/api/device/apply"
NOT_STARTED = {"code": "container_not_started", "message": "Its container could not be started: no Docker"}
BGP = {"bgp_asn": "65001", "bgp_neighbor_ipv4": "10.77.0.1", "ipv4_enabled": True}
OSPF = {"area_id": "0.0.0.0", "ipv4_enabled": True}
BOTH = {"interface": IFACE, "area_id": "49.0001.1922.5500.0012.00", "ipv4_enabled": True, "ipv6_enabled": True}


def _answers(env, answers):  # noqa: F811
    """{end of the URL: answer, or a function that is called and gives it}"""
    plain = env.post

    def post(url, json=None, timeout=None, **kw):
        answer = next((a for end, a in answers.items() if url.endswith(end)), None)
        if answer is None:
            return plain(url, json=json, timeout=timeout, **kw)
        env.posts.append((url, json))
        env.timeouts[url] = timeout
        answer = answer() if callable(answer) else answer
        if isinstance(answer, Exception):
            raise answer
        return answer

    env.timeouts = {}
    requests.post = post        # the fixture's monkeypatch puts the real one back


def _warns(*warnings):
    return _response(200, {"status": "applied", "warnings": list(warnings)})


# ── Device Apply ───────────────────────────────────────────────────


def test_apply_shows_that_the_container_did_not_start(env, no_late_refresh):  # noqa: F811
    env.add(protocols=[], isis_config={})
    _answers(env, {"/api/device/apply": _warns(NOT_STARTED)})
    _apply_device(env, "isisB")
    seen, = env.results
    assert seen["title"] == "Applied with Warnings" and "no Docker" in seen["results"][0]


def test_a_later_step_that_started_the_container_takes_the_warning_back(env, no_late_refresh):  # noqa: F811
    env.add()
    _answers(env, {"/api/device/apply": _warns(NOT_STARTED, {"code": "x", "message": "something else"})})
    _apply_device(env, "isisB")
    seen, = env.results
    assert "something else" in seen["results"][0] and "no Docker" not in seen["results"][0]


@pytest.mark.parametrize("fields", [
    {"protocols": ["DHCP"], "isis_config": {}, "dhcp_config": {"mode": "client"}, "bgp_config": BGP},
    {"protocols": ["IS-IS"], "isis_config": {"_marked_for_removal": True}},
], ids=["bgp-without-its-label", "isis-marked-for-removal"])
def test_a_step_that_sent_nothing_does_not_take_the_warning_back(env, no_late_refresh, fields):  # noqa: F811
    """The device was shown as applied, and its container was not there."""
    env.add(**fields)
    _answers(env, {"/api/device/apply": _warns(NOT_STARTED)})
    _apply_device(env, "isisB")
    assert [url for url, _body in env.posts] == [APPLY]
    seen, = env.results
    assert seen["title"] == "Applied with Warnings" and "no Docker" in seen["results"][0]


def test_the_warnings_of_the_bgp_step_do_not_replace_the_others(env, no_late_refresh):  # noqa: F811
    env.add(protocol="BGP", key="bgp_config", config=BGP)
    _answers(env, {"/api/device/apply": _warns({"code": "dhcp_failed", "message": "DHCP does not work"}),
                   "/api/device/bgp/configure": _warns({"code": "p", "message": "pool p1 is unknown"})})
    _apply_device(env, "isisB")
    line, = env.results[0]["results"]
    assert "DHCP does not work" in line and "pool p1 is unknown" in line


def test_the_warnings_of_the_last_apply_are_gone(env, no_late_refresh):  # noqa: F811
    env.add(protocols=[], isis_config={})
    _answers(env, {"/api/device/apply": _warns(NOT_STARTED)})
    _apply_device(env, "isisB")
    env.results.clear()
    _answers(env, {"/api/device/apply": OK})
    _apply_device(env, "isisB")
    assert env.results == []


def test_apply_sends_the_mac_address(env, no_late_refresh):  # noqa: F811
    """The server made one up, and the table showed another."""
    env.add(**{"MAC Address": "00:11:22:33:44:AA"})
    _apply_device(env, "isisB")
    assert [body["mac"] for url, body in env.posts if url == APPLY] == ["00:11:22:33:44:AA"]


@pytest.mark.parametrize("protocol,key,slug,config", PROTOCOLS[:2])
def test_unticked_protocol_the_server_could_not_remove(env, no_late_refresh, protocol, key, slug, config):  # noqa: F811
    """It stays in the table as a pending removal: Apply there tries again."""
    device = env.add(protocols=["IS-IS"], **{key: {}})
    _answers(env, {"/api/device/apply": _warns(
        {"code": f"{slug}_not_removed", "message": f"{protocol} could not be removed"})})
    _apply_device(env, "isisB")
    assert device[key] == {"_marked_for_removal": True} and protocol in device["protocols"]
    line, = env.results[0]["results"]
    assert f"{protocol} could not be removed. It is marked for removal: click 'Apply {protocol}" in line


def _no_failure_dialog(monkeypatch):
    """The "Device apply failed" dialog, which waits for a click."""
    from widgets import devices_tab as dt

    class _Box:
        Warning = Ok = ActionRole = 0
        __init__ = setIcon = setWindowTitle = setText = setStandardButtons = lambda self, *_a: None
        addButton = exec_ = clickedButton = lambda self, *_a: None

    monkeypatch.setattr(dt, "QMessageBox", _Box)


@pytest.mark.parametrize("answer", [OK, FAIL_JSON], ids=["applied", "failed"])
def test_an_edit_during_an_apply_still_has_to_be_applied(env, no_late_refresh, monkeypatch, answer):  # noqa: F811
    """The answer cleared the mark, and the next reload brought the old
    address back."""
    device = env.add()
    device["_needs_apply"] = True

    def edited_meanwhile():
        device.update(IPv4="10.77.0.99", _needs_apply=True)
        return answer

    _answers(env, {"/api/device/apply": edited_meanwhile})
    if answer is FAIL_JSON:
        _no_failure_dialog(monkeypatch)
    _apply_device(env, "isisB")
    assert device["_needs_apply"] is True
    if answer is OK:
        assert "changed while it was being applied" in env.results[0]["results"][0]


def test_an_ospf_edit_during_a_failed_apply_keeps_the_mark_of_the_device(env, no_late_refresh, monkeypatch):  # noqa: F811
    """"OSPF" was left as the mark, and Apply OSPF took that one away: the
    new address, never applied, counted as applied."""
    from utils.pending_apply import ospf_applied, ospf_edited
    device = env.add(protocol="OSPF", key="ospf_config", config=OSPF)
    device.update(IPv4="10.77.0.99", _needs_apply=True)

    def edited_meanwhile():
        ospf_edited(device)
        return FAIL_JSON

    _answers(env, {"/api/device/apply": edited_meanwhile})
    _no_failure_dialog(monkeypatch)
    _apply_device(env, "isisB")
    assert device["_needs_apply"] is True
    ospf_applied(device)
    assert device["_needs_apply"] is True


def test_an_apply_without_an_edit_clears_the_mark(env, no_late_refresh):  # noqa: F811
    device = env.add()
    device["_needs_apply"] = True
    _apply_device(env, "isisB")
    assert device["_needs_apply"] is False and env.results == []


def test_apply_ospf_does_not_take_the_mark_of_the_device(env):  # noqa: F811
    """Its new address was never sent."""
    device = env.add(protocol="OSPF", key="ospf_config", config=OSPF)
    device.update(IPv4="10.77.0.99", _needs_apply=True)
    env.tab.update_ospf_table()
    env.tab.ospf_table.selectRow(0)
    env.tab.ospf_handler.apply_ospf_configurations()
    assert env.spin(lambda: env.boxes or env.results), "no result"
    env.spin(lambda: False, timeout=0.2)
    assert device["_needs_apply"] is True


# ── VXLAN Apply ────────────────────────────────────────────────────

VXLAN = {"vni": 100, "remote_peers": ["10.9.9.9"], "local_ip": "10.77.0.2"}


def _apply_vxlan(env):  # noqa: F811
    env.tab.update_device_table(env.mw.all_devices)
    env.tab.vxlan_table.clearSelection()
    env.tab.devices_table.selectAll()
    env.tab.apply_vxlan_configurations()
    assert env.spin(lambda: env.results or env.boxes)
    workers = [getattr(env.tab, name, None) for name in ("_vxlan_apply_worker", "db_worker")]
    env.spin(lambda: all(worker.isFinished() for worker in workers if worker))
    return env.results[0]


def test_vxlan_apply_reports_what_the_server_said(env, no_late_refresh):  # noqa: F811
    """"applied" for each device as soon as its request was on the way. And
    with several devices the client could crash: each request took the place
    of the thread of the one before, which was still running."""
    for i, name in enumerate(("good", "bad", "odd")):
        env.add(name, f"d{i}", protocols=["VXLAN"], isis_config={}, vxlan_config=dict(VXLAN))
    env.answers.update(d1=FAIL_JSON, d2=_warns({"code": "vxlan_failed", "message": "no route to 10.9.9.9"}))
    seen = _apply_vxlan(env)
    assert seen["title"] == "VXLAN Configuration Partially Applied"
    lines = {line.split(":")[0].split()[-1]: line for line in seen["results"]}
    assert lines["good"].startswith("✅") and "no route to 10.9.9.9" in lines["odd"]
    assert lines["bad"].startswith("❌") and "area-tag instance does not exist" in lines["bad"]


def test_vxlan_apply_does_not_bring_an_unticked_bgp_back(env, no_late_refresh, monkeypatch):  # noqa: F811
    from tests.test_v05428_isis_client_failure_reports import _serve_rows
    env.add(protocols=["VXLAN"], isis_config={}, vxlan_config=dict(VXLAN))
    _serve_rows(monkeypatch, {
        "device_id": "d-b", "protocols": ["BGP", "OSPF", "DHCP"], "bgp_config": BGP, "ospf_config": OSPF,
        "dhcp_config": {"mode": "server"}, "dhcp_mode": "server"})
    _apply_vxlan(env)
    body, = [body for url, body in env.posts if url == APPLY]
    assert body["protocols"] == ["VXLAN"]
    assert not body["bgp_config"] and not body["ospf_config"] and not body["dhcp_config"]


TUNNELS = [VXLAN, {"vni": 200, "remote_peers": ["10.9.9.8"], "local_ip": "10.77.0.2"}]


@pytest.mark.parametrize("how", ["vxlan-apply", "device-apply"])
@pytest.mark.parametrize("count", [1, 2])
def test_apply_sends_and_keeps_the_tunnels(env, no_late_refresh, count, how):  # noqa: F811
    """Add VXLAN stores {"tunnels": [...]}. Both Applies took that for a
    tunnel without a VNI: {} went to the server, which deleted them, and the
    client forgot them and said "applied"."""
    device = env.add(protocols=["VXLAN"], isis_config={}, vxlan_config={"tunnels": [dict(t) for t in TUNNELS[:count]]})
    if how == "vxlan-apply":
        assert "applied successfully" in _apply_vxlan(env)["results"][0]
    else:
        _apply_device(env, "isisB")
    body, = [body for url, body in env.posts if url == APPLY]
    sent = body["vxlan_config"]["tunnels"]
    assert body["protocols"] == ["VXLAN"] and device["vxlan_config"]["tunnels"] == sent
    assert [{key: tunnel[key] for key in VXLAN} for tunnel in sent] == TUNNELS[:count]
    assert len({tunnel["vxlan_interface"] for tunnel in sent}) == count
    assert all(tunnel["underlay_interface"] and tunnel["overlay_interface"] for tunnel in sent)


def test_edit_device_shows_the_first_tunnel_and_keeps_the_others(env, monkeypatch):  # noqa: F811
    """Its VXLAN fields were empty, so it could not be saved; with a VNI
    typed in, the other tunnels were gone."""
    device = env.add(protocols=["VXLAN"], isis_config={}, vxlan_config={"tunnels": [dict(t) for t in TUNNELS]})
    seen = []

    def change(dialog):
        seen.append((dialog.vxlan_enable_checkbox.isChecked(), dialog.vxlan_vni_input.text(),
                     dialog.vxlan_remote_input.text()))
        dialog.vxlan_remote_input.setText("10.9.9.7")

    _edit_device(env, monkeypatch, change)
    assert seen == [(True, "100", "10.9.9.9")]
    assert [(t["vni"], t["remote_peers"]) for t in device["vxlan_config"]["tunnels"]] == [
        (100, ["10.9.9.7"]), (200, ["10.9.9.8"])]
    assert device["VXLAN"] == "VNI 100 -> 10.9.9.7; VNI 200 -> 10.9.9.8"


def test_a_pasted_device_gets_tunnels_of_its_own(env):  # noqa: F811
    """It would have used the VXLAN interface of the device it was copied from."""
    from PyQt5.QtWidgets import QLabel, QTreeWidget, QTreeWidgetItem
    source = env.add(protocols=["VXLAN"], isis_config={}, vxlan_config={"tunnels": [
        {**tunnel, "vxlan_interface": f"vx{tunnel['vni']}-db"} for tunnel in TUNNELS]})
    tree = env.mw.server_tree = QTreeWidget()
    server = QTreeWidgetItem(tree)
    port = QTreeWidgetItem(server, ["ngt7"])
    tree.setItemWidget(server, 0, QLabel("TG 0"))
    label = QLabel("TG 0", tree.itemWidget(server, 0))
    port.setSelected(True)
    env.mw.copied_device = source
    env.tab.paste_device_to_interface()
    pasted, = env.mw.all_devices["TG 0 - ngt7"]
    tunnels = pasted["vxlan_config"]["tunnels"]
    assert [t["vni"] for t in tunnels] == [100, 200] and label is not None
    assert {t["underlay_interface"] for t in tunnels} == {"ngt7"}
    assert not {t["vxlan_interface"] for t in tunnels} & {"vx100-db", "vx200-db"}


# ── Start and Stop ─────────────────────────────────────────────────


@pytest.mark.parametrize("answer,reason", [
    (FAIL_JSON, "area-tag instance does not exist"), (REFUSED, "could not reach the server")])
def test_a_failed_device_start_says_why_and_does_not_stay_starting(env, answer, reason):  # noqa: F811
    lines, (device,) = _start_devices(env, answer)
    assert lines == [f"❌ dev0: Not started: {reason}"] and device["Status"] == "Stopped"
    assert env.results[0]["title"] == "Device Start Failed" and env.results[0]["results"] == lines


def test_a_device_start_that_timed_out_is_still_polled(env):  # noqa: F811
    lines, (device,) = _start_devices(env, TIMEOUT)
    assert lines == ["❌ dev0: Not started: the server did not answer in time"]
    assert device["Status"] == "Starting"


def _stop_device(env, answer):  # noqa: F811
    device = env.add("dev0", "d0", Status="Running")
    env.answers["d0"] = answer
    env.tab.update_device_table(env.mw.all_devices)
    env.tab.devices_table.selectAll()
    done = []
    finish = env.tab._on_device_operation_finished
    env.tab._on_device_operation_finished = lambda *a: (finish(*a), done.append(a))
    env.tab.stop_selected_devices()
    assert env.spin(lambda: done and env.tab.operation_worker.isFinished())
    env.spin(lambda: False, timeout=0.3)
    return done[0][0], device


def test_a_device_that_did_not_stop(env):  # noqa: F811
    lines, device = _stop_device(env, _response(500, {"error": "Docker on the server does not answer"}))
    assert lines == ["❌ dev0: Not stopped: Docker on the server does not answer"]
    assert device["Status"] == "Running"
    assert env.results[0]["title"] == "Device Stop Failed" and env.results[0]["results"] == lines


def test_a_device_whose_dhcp_did_not_stop(env):  # noqa: F811
    lines, device = _stop_device(env, _warns({"code": "dhcp_not_stopped", "message": "DHCP may still run: x"}))
    assert lines == ["⚠️ dev0: Stopped, but DHCP may still run: x"] and device["Status"] == "Stopped"
    assert env.results[0]["title"] == "Device Stop Incomplete"


def test_a_device_that_stopped_has_no_dialog(env):  # noqa: F811
    lines, _device = _stop_device(env, OK)
    assert lines == ["✅ dev0: Stopped successfully"] and env.results == []


@pytest.mark.parametrize("protocol,key,slug,config", PROTOCOLS)
def test_start_waits_long_enough_and_refreshes_the_stopped_device(env, monkeypatch, protocol, key, slug, config):  # noqa: F811
    """A Start that has to create the container takes more than 10 s. And it
    starts the device, whose row went on saying "Stopped"."""
    env.add("dev1", "d1", protocol=protocol, key=key, config=config, Status="Stopped")
    env.add("dev2", "d2", protocols=[], isis_config={}, Status="Stopped")       # not its business
    env.tab.update_device_table(env.mw.all_devices)
    asked = []
    monkeypatch.setattr(env.tab, "_refresh_device_table_from_database", lambda rows: asked.append(rows))
    _answers(env, {f"/api/device/{slug}/start": OK})
    env.tab._toggle_protocol_action(protocol, starting=True)
    assert env.spin(lambda: asked), "the device's row was not refreshed"
    name = env.tab.COL["Device Name"]
    assert {env.tab.devices_table.item(row, name).text() for rows in asked for row in rows} == {"dev1"}
    connect, read = env.timeouts[f"{SERVER}/api/device/{slug}/start"]
    assert connect <= 10 and read >= 30


@pytest.mark.parametrize("protocol,key,slug,config", PROTOCOLS)
def test_apply_refreshes_the_stopped_device_it_started(env, monkeypatch, protocol, key, slug, config):  # noqa: F811
    env.add("dev1", "d1", protocol=protocol, key=key, config=config, Status="Stopped")
    env.tab.update_device_table(env.mw.all_devices)
    asked = []
    monkeypatch.setattr(env.tab, "_refresh_device_table_from_database", lambda rows: asked.append(rows))
    getattr(env.tab, f"update_{slug}_table")()
    getattr(env.tab, f"{slug}_table").selectRow(0)
    getattr(getattr(env.tab, f"{slug}_handler"), f"apply_{slug}_configurations")()
    assert env.spin(lambda: asked), (env.boxes, env.results)
    assert asked == [[0]]


@pytest.mark.parametrize("error,reason", [(TIMEOUT, "did not answer in time"), (REFUSED, "could not reach the server")])
def test_isis_apply_names_a_network_error_in_plain_words(env, error, reason):  # noqa: F811
    env.add()
    env.answer = error
    env.tab.update_isis_table()
    env.tab.isis_handler.apply_isis_configurations()
    assert env.spin(lambda: env.results)
    line, = env.results[0]["results"]
    assert reason in line and "HTTPConnectionPool" not in line and "read timed out" not in line


# ── Delete with several rows selected ──────────────────────────────


def _delete(env, monkeypatch, slug, rows=None):  # noqa: F811
    """Select these rows of the table (default: all), click Delete; the
    questions that were asked."""
    from PyQt5.QtWidgets import QMessageBox
    questions = []
    monkeypatch.setattr(QMessageBox, "question", staticmethod(
        lambda _p, _t, text, *_a: questions.append(text) or QMessageBox.Yes))
    env.posts.clear()
    getattr(env.tab, f"update_{slug}_table")()
    table = getattr(env.tab, f"{slug}_table")
    table.setSelectionMode(table.MultiSelection)
    table.clearSelection()
    for row in range(table.rowCount()) if rows is None else rows:
        table.selectRow(row)
    getattr(getattr(env.tab, f"{slug}_handler"), f"prompt_delete_{slug}")()
    env.answered()
    return questions


@pytest.mark.parametrize("protocol,key,slug,config", PROTOCOLS)
def test_delete_takes_every_selected_device(env, monkeypatch, protocol, key, slug, config):  # noqa: F811
    """The first one was deleted, and nothing said of the others."""
    first = env.add("dev1", "d1", protocol=protocol, key=key, config=config)
    second = env.add("dev2", "d2", iface="TG 1 - ngt1", protocol=protocol, key=key, config=config)
    third = env.add("dev3", "d3", protocol=protocol, key=key, config=config)
    env.answers["d3"] = FAIL_JSON
    question, = _delete(env, monkeypatch, slug)
    assert all(name in question for name in ("dev1", "dev2", "dev3"))
    assert sorted((url, body["device_id"]) for url, body in env.posts) == [
        (f"{SERVER}/api/{slug}/cleanup", "d1"), (f"{SERVER}/api/{slug}/cleanup", "d3"),
        (f"{OTHER_SERVER}/api/{slug}/cleanup", "d2")]
    assert all(device[key]["_marked_for_removal"] for device in (first, second, third))
    assert env.boxes == []
    seen, = env.results
    assert seen["summary"] == "2 of 3 done."
    marks = {name: line[0] for name in ("dev1", "dev2", "dev3") for line in seen["results"] if f"'{name}'" in line}
    assert marks == {"dev1": "✅", "dev2": "✅", "dev3": "❌"}


@pytest.mark.parametrize("protocol,key,slug,config", PROTOCOLS)
def test_delete_of_several_without_a_server_is_no_success(env, monkeypatch, protocol, key, slug, config):  # noqa: F811
    for i in (1, 2):
        env.add(f"dev{i}", f"d{i}", protocol=protocol, key=key, config=config)
    env.mw.server_url = None
    _delete(env, monkeypatch, slug)
    assert env.posts == []
    lines = env.results[0]["results"]
    assert [line[:2] for line in lines] == ["⚠️"] * 2 and all("server was not contacted" in line for line in lines)


@pytest.mark.parametrize("protocol,key,slug,config", PROTOCOLS)
def test_no_to_the_question_deletes_nothing(env, monkeypatch, protocol, key, slug, config):  # noqa: F811
    from PyQt5.QtWidgets import QMessageBox
    devices = [env.add(f"dev{i}", f"d{i}", protocol=protocol, key=key, config=config) for i in (1, 2)]
    getattr(env.tab, f"update_{slug}_table")()
    getattr(env.tab, f"{slug}_table").selectAll()
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *_a: QMessageBox.No))
    getattr(getattr(env.tab, f"{slug}_handler"), f"prompt_delete_{slug}")()
    assert env.posts == [] and env.results == [] and env.boxes == []
    assert [device[key] for device in devices] == [config] * 2


def test_delete_one_family_here_and_all_of_it_there(env, monkeypatch):  # noqa: F811
    one = env.add("dev1", "d1", config=BOTH, IPv6="2001:db8::1")
    both = env.add("dev2", "d2", config=BOTH, IPv6="2001:db8::2")
    names = [row[0] for row in env.isis_rows()]
    assert names == ["dev1", "dev1", "dev2", "dev2"]
    question, = _delete(env, monkeypatch, "isis", rows=(1, 2, 3))
    assert "• dev1 IPv6\n• dev2" in question
    assert (one["isis_config"]["ipv4_enabled"], one["isis_config"]["ipv6_enabled"]) == (True, False)
    assert both["isis_config"]["_marked_for_removal"] is True
    assert [body["device_id"] for _url, body in env.posts] == ["d2"]


def test_both_ospf_rows_of_a_device_delete_ospf(env, monkeypatch):  # noqa: F811
    device = env.add("dev1", "d1", protocol="OSPF", key="ospf_config", IPv6="2001:db8::1",
                     config=dict(OSPF, ipv6_enabled=True))
    _delete(env, monkeypatch, "ospf")
    assert device["ospf_config"] == {"_marked_for_removal": True}
    assert [url for url, _body in env.posts] == [f"{SERVER}/api/ospf/cleanup"]


def test_two_of_three_bgp_neighbors(env, monkeypatch):  # noqa: F811
    device = env.add("dev1", "d1", protocol="BGP", key="bgp_config",
                     config=dict(BGP, bgp_neighbor_ipv4="10.0.0.1,10.0.0.2,10.0.0.3"))
    _delete(env, monkeypatch, "bgp", rows=(0, 2))
    assert device["bgp_config"]["bgp_neighbor_ipv4"] == "10.0.0.2" and env.posts == []


# ── Add IS-IS ──────────────────────────────────────────────────────


@pytest.mark.parametrize("vlan,interface", [
    ("0", IFACE), ("", IFACE), (0, IFACE), ("21", "vlan21")])
def test_add_isis_shows_the_port_of_a_device_without_a_vlan(env, monkeypatch, vlan, interface):  # noqa: F811
    from widgets import add_isis_dialog
    shown = []
    dialog = add_isis_dialog.AddIsisDialog
    monkeypatch.setattr(dialog, "exec_", lambda self: shown.append(self.get_values()["interface"]) or dialog.Rejected)
    env.add(protocols=[], isis_config={}, VLAN=vlan)
    _select_device(env)
    env.tab.isis_handler.prompt_add_isis()
    assert shown == [interface]
