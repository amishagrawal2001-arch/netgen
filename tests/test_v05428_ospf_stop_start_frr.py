"""v0.5.428: OSPF configure / Stop / Start against real FRR 8.5.2 rules.

  F4   Start sent ``no shutdown``, F8 Stop sent ``shutdown``: neither
       exists under ``router ospf`` / ``router ospf6``, so both buttons
       answered 500 for every device.
  F5/F6  ``ospf_config.interface`` is the client's label ("TG 0 - ngt0");
       it was sent to vtysh as it is, so on an untagged port only the
       ``router ospf`` block of a configure or start was applied.
  F12  Stop and Start used the base port of a VLAN device for OSPFv3.
  F13  A device starts with ``ip ospf area`` on its interface (from
       frr.conf.template). FRR then refuses ``network N area A``, without
       a "%", and Stop only ever sent ``no network``: IPv4 OSPF kept
       running while the server reported it stopped.

The tests assert the resulting running-config, see _frr_ospf_model.
"""
from __future__ import annotations

import re

import pytest

from tests._frr_ospf_model import (
    BGP_ISIS_BLOCKS, DEVICE_ID, DEVICE_NAME, V4, V6, ExecResult, FakeFrr,
    join_threads, make_rig, ui_config,
)

BOTH = ["IPv4", "IPv6"]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    yield from make_rig(tmp_path, monkeypatch)


def only(*families, **over):
    return ui_config(ipv4_enabled="IPv4" in families, ipv6_enabled="IPv6" in families, **over)


def configured(rig, *families, **over):
    """A device with OSPF applied, next to BGP and IS-IS."""
    rig.add_device()
    rig.frr.static_blocks = BGP_ISIS_BLOCKS
    # "ngt0", not the label: each test below shows its own bug only.
    resp = rig.configure(only(*(families or BOTH), interface="ngt0", **over))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    return rig.frr.running_config()


def apply_body(ospf_config, **over):
    return dict({
        "device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0", "vlan": "0",
        "ipv4": "10.77.0.1", "ipv4_mask": "30", "ipv6": "2001:db8:77::1", "ipv6_mask": "64",
        "loopback_ipv4": "192.255.0.11", "protocols": ["OSPF"], "ospf_config": ospf_config}, **over)


def add_pools(rig, **pools):
    for name, subnet in pools.items():
        assert rig.db.add_route_pool({
            "name": name, "subnet": subnet, "route_count": 2,
            "first_host_ip": "", "last_host_ip": "", "increment_type": "host"})


# ─── The model gives the answers the real FRR gave ───────────────────


def test_model_matches_live_transcripts():
    frr = FakeFrr()
    out = frr.session(f"configure terminal\n{V4}\n shutdown\n network 10.77.0.0/30 area 0\nexit\n"
                      f"{V6}\n no shutdown\nexit\ninterface ngt0\n ipv6 ospf6 area 0.0.0.1\nend")
    assert out.count("% Unknown command") == 2
    assert "Please remove all ip ospf area x.x.x.x commands first." in out
    assert "ngt0 already attached to Area 0.0.0.0" in out
    frr = FakeFrr(template=False)
    out = frr.session(f"configure terminal\n{V4}\n network 10.77.0.0/30 area 0\nexit\n"
                      "interface ngt0\n ip ospf area 0\nexit\ninterface TG 0 - ngt0\n"
                      " ipv6 ospf6 area 0\nexit\ninterface ngt0\nend")
    assert "Please remove all network commands first." in out
    assert out.count("% Unknown command") == 3


# ─── F13: one form, and a refusal without "%" is a failure ───────────


@pytest.mark.parametrize("refusal", [
    "Please remove all ip ospf area x.x.x.x commands first.",
    "Please remove all network commands first.",
    "Must remove previous area config before changing ospf area ",
])
def test_refusal_without_percent_is_an_error(refusal):
    from utils.ospf import _vtysh_output_has_error
    assert _vtysh_output_has_error(f"x(config-router)# network 10.0.0.0/8 area 0\n{refusal}\nx#")


@pytest.mark.parametrize("info", [
    "ngt0 already attached to Area 0.0.0.0", "OSPFv3 is not configured", "[OK]",
    'For this router-id change to take effect run the "clear ipv6 ospf6 process" command',
])
def test_informational_answers_are_not_errors(info):
    from utils.ospf import _vtysh_output_has_error
    assert not _vtysh_output_has_error(f"x(config)# line\n{info}\nx#")


def test_configure_of_a_real_device_uses_the_interface_form(rig):
    """The template's ``ip ospf area`` is there before the first Apply."""
    configured(rig)
    assert rig.frr.refusals() == []
    assert rig.frr.attached("IPv4") == {"ngt0": "0.0.0.0"}
    assert rig.frr.attached("IPv6") == {"ngt0": "0.0.0.0"}


@pytest.mark.parametrize("mixed", [False, True])
def test_configure_converts_the_network_form(rig, mixed):
    """Left by an older server, or by a container without the template line."""
    rig.add_device()
    rig.frr.session("configure terminal\ninterface ngt0\nno ip ospf area 0.0.0.0\nexit\n"
                    f"{V4}\nnetwork 10.77.0.0/30 area 0.0.0.0\nend")
    if mixed:  # accepted while the interface was not in the VRF yet
        rig.frr.ifaces["ngt0"].append("ip ospf area 0.0.0.0")
    del rig.frr.answers[:]
    resp = rig.configure(ui_config())
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.refusals() == []
    assert rig.frr.attached("IPv4") == {"ngt0": "0.0.0.0"}


def test_area_change_replaces_the_old_area(rig):
    configured(rig)
    resp = rig.configure(ui_config(area_id_ipv4="1", area_id_ipv6="0.0.0.2"))
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.attached("IPv4") == {"ngt0": "1"}
    assert rig.frr.attached("IPv6") == {"ngt0": "0.0.0.2"}
    before = rig.frr.running_config()
    assert rig.configure(ui_config(area_id_ipv4="0.0.0.1", area_id_ipv6="2")).status_code == 200
    join_threads()
    assert rig.frr.running_config() == before


# ─── F6 / F12: one interface rule for configure ──────────────────────

LABELS = ["ngt0", "TG 0 - ngt0", "TG 0 - Port: ngt0", '"TG 0 - ngt0",', "vlan0", None, ""]


@pytest.mark.parametrize("label", LABELS)
def test_configure_with_ui_label(rig, label):
    rig.add_device()
    resp = rig.configure(ui_config(label))
    assert resp.status_code == 200, resp.get_json()
    assert set(rig.frr.ifaces) == {"lo", "ngt0"}
    assert rig.frr.attached("IPv4") == rig.frr.attached("IPv6") == {"ngt0": "0.0.0.0"}
    assert rig.frr.refusals() == []
    assert rig.row()["ospf_config"]["interface"] == "ngt0"


@pytest.mark.parametrize("label", LABELS)
def test_device_apply_with_ui_label(rig, label):
    """Device Apply passes and stores the label as it is."""
    rig.add_device()
    resp = rig.post("/api/device/apply", apply_body(ui_config(label)))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    before = rig.frr.running_config()
    assert rig.frr.attached("IPv4") == rig.frr.attached("IPv6") == {"ngt0": "0.0.0.0"}
    assert rig.toggle("stop").status_code == 200
    assert rig.frr.ospf_lines() == []
    assert rig.toggle("start").status_code == 200
    assert rig.frr.running_config() == before
    assert set(rig.frr.ifaces) == {"lo", "ngt0"} and rig.frr.refusals() == []


def test_p2p_can_be_turned_off(rig):
    configured(rig, p2p_ipv4=True, p2p_ipv6=True)
    assert "ip ospf network point-to-point" in rig.frr.ifaces["ngt0"]
    assert rig.configure(ui_config("ngt0", p2p_ipv4=False, p2p_ipv6=False)).status_code == 200
    assert not [l for l in rig.frr.ifaces["ngt0"] if l.endswith("network point-to-point")
                and not l.startswith("no ")]


def test_configure_of_a_device_not_in_the_db_yet(rig):
    resp = rig.configure(ui_config())
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.attached("IPv6") == {"ngt0": "0.0.0.0"}
    stored = rig.row()["ospf_config"]
    assert stored["interface"] == "ngt0"


def test_configure_without_a_usable_interface_says_so(rig):
    rig.add_device(interface="TG 0")
    before = rig.frr.running_config()
    resp = rig.configure(ui_config("TG 0"), interface="TG 0")
    assert resp.status_code == 500
    assert "interface" in resp.get_json()["error"]
    assert rig.frr.running_config() == before


def test_configure_failure_names_the_reason(rig):
    rig.add_device()
    rig.frr.reject["ip ospf area 0.0.0.0"] = "% Malformed area"
    resp = rig.configure(ui_config())
    assert resp.status_code == 500
    assert "Malformed area" in resp.get_json()["error"]


# ─── F8: Stop ────────────────────────────────────────────────────────


def test_stop_button_ends_both_families(rig):
    configured(rig)
    other = rig.frr.other_protocols()
    rig.db.update_device(DEVICE_ID, {"bgp_established": True})
    resp = rig.toggle("stop")
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.ospf_lines() == []
    assert rig.frr.other_protocols() == other
    assert rig.frr.saved == rig.frr.running_config()
    row = rig.row()
    assert not row["ospf_ipv4_running"] and not row["ospf_ipv6_running"]
    assert row["ospf_state"] == "Down"
    # Stopping OSPF does not stop the device: BGP and IS-IS still run, and
    # the monitors only poll a device that is "Running".
    assert row["status"] == "Running" and row["bgp_established"]
    assert row["ospf_config"]["ipv4_enabled"] and row["ospf_config"]["ipv6_enabled"]


@pytest.mark.parametrize("form", ["network", "mixed"])
def test_stop_ends_the_network_form_too(rig, form):
    rig.add_device(ospf_config=ui_config("ngt0"))
    rig.frr.routers[V4] = ["network 10.77.0.0/30 area 0.0.0.0", "network 10.99.0.0/24 area 0.0.0.3"]
    if form == "network":
        rig.frr.ifaces["ngt0"].remove("ip ospf area 0.0.0.0")
    resp = rig.toggle("stop", af="ipv4")
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.ospf_lines("IPv4") == []


@pytest.mark.parametrize("af", ["ipv4", "ipv6", "IPv4", "IPv6"])
def test_one_family_stops_and_starts_alone(rig, af):
    family = "IPv" + af[-1]
    other = next(f for f in BOTH if f != family)
    before = configured(rig)
    other_lines = rig.frr.ospf_lines(other)
    resp = rig.toggle("stop", af=af)
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.ospf_lines(family) == []
    assert rig.frr.ospf_lines(other) == other_lines
    row = rig.row()
    assert not row[f"ospf_{family.lower()}_running"]
    resp = rig.toggle("start", af=af)
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.running_config() == before
    assert rig.row()[f"ospf_{family.lower()}_running"]


def test_stop_and_start_are_repeatable(rig):
    before = configured(rig)
    for _ in range(2):
        assert rig.toggle("stop").status_code == 200
        assert rig.frr.ospf_lines() == []
    for _ in range(2):
        assert rig.toggle("start").status_code == 200
        join_threads()
        assert rig.frr.running_config() == before
    assert rig.frr.refusals() == []


def test_stop_tells_the_neighbors_and_ospfd_survives(rig):
    """v0.5.432: ospfd crashed at a Stop after route pools were advertised. And
    the neighbors lose the routes at once only while OSPF is on the interface."""
    add_pools(rig, p4="198.51.100.0/24")
    assert rig.configure(only("IPv4", **FULL, route_pools={"IPv4": ["p4"]})).status_code == 200
    join_threads()
    assert rig.frr.timers == {V4}                # ospfd would crash at "no router ospf"
    area = next(line for line in rig.frr.ifaces["ngt0"] if line.startswith("ip ospf area "))
    del rig.frr.sessions[:]
    assert rig.toggle("stop").status_code == 200
    sent = rig.frr.sent()
    order = [sent.index(line) for line in (
        "route-map NETGEN-NONE deny 10", V4, "default-information originate always route-map NETGEN-NONE",
        "no default-information originate", f"no {V4}", "no route-map NETGEN-NONE",
        f"no {area}")]
    assert order == sorted(order) and rig.frr.timers == set() and rig.frr.refusals() == []
    assert "NETGEN-NONE" not in rig.frr.running_config()


def _status(rig):
    row = rig.row()
    return {k: v for k, v in row.items() if "ospf" in k or k == "status"}


@pytest.mark.parametrize("line,answer", [
    (f"no {V4}", "% Configuration failed."),
    ("no ip ospf area 0.0.0.0", "% Unknown command"),
    ("no ip ospf area 0.0.0.0", ""),  # accepted, but nothing happened
])
def test_failed_stop_reports_why_and_leaves_the_db_alone(rig, line, answer):
    configured(rig)
    rig.db.update_device(DEVICE_ID, {"ospf_ipv4_running": True, "ospf_state": "Established"})
    db_before = _status(rig)
    rig.frr.reject[line] = answer
    resp = rig.toggle("stop")
    assert resp.status_code == 500
    reason = resp.get_json()["error"]
    assert reason.startswith("Failed to stop OSPF: ") and len(reason) < 250
    assert _status(rig) == db_before


@pytest.mark.parametrize("action", ["stop", "start"])
@pytest.mark.parametrize("result", [ExecResult(1, b""), ExecResult(0, b"docker noise"), OSError("gone")])
def test_unreadable_running_config_is_not_success(rig, action, result):
    configured(rig)
    db_before = _status(rig)
    rig.frr.running_config_result = result
    resp = rig.toggle(action)
    assert resp.status_code == 500
    assert "running-config" in resp.get_json()["error"]
    assert _status(rig) == db_before


@pytest.mark.parametrize("action", ["stop", "start"])
def test_missing_container_is_a_reason(rig, action):
    import docker.errors
    rig.add_device(ospf_config=ui_config("ngt0"))
    rig.mgr.client.containers.get.side_effect = docker.errors.NotFound("no such container")
    resp = rig.toggle(action)
    assert resp.status_code == 500
    assert "container" in resp.get_json()["error"]


# ─── F4 / F5: Start ──────────────────────────────────────────────────


@pytest.mark.parametrize("label", LABELS)
def test_start_button_with_ui_label(rig, label):
    before = configured(rig)
    assert rig.toggle("stop").status_code == 200
    resp = rig.toggle("start", ui_config(label))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    assert rig.frr.running_config() == before
    row = rig.row()
    assert row["ospf_ipv4_running"] and row["ospf_ipv6_running"]
    assert not row["ospf_established"], "no neighbour yet"


FULL = dict(
    area_id="0.0.0.0", area_id_ipv4="0.0.0.1", area_id_ipv6="0.0.0.2", hello_interval="5",
    dead_interval="20", graceful_restart_ipv4=True, graceful_restart_ipv6=True,
    p2p_ipv4=True, p2p_ipv6=True)


@pytest.mark.parametrize("sent", [
    {}, None, {"_marked_for_removal": True}, {"interface": "TG 0 - ngt0"},
    # what an older client still shows: the stored config is what runs
    dict(ui_config(), area_id_ipv4="0.0.0.0", hello_interval="10"),
])
def test_start_restores_every_setting(rig, sent):
    before = configured(rig, **FULL)
    for line in ("ip ospf area 0.0.0.1", "ipv6 ospf6 area 0.0.0.2", "ip ospf hello-interval 5",
                 "ipv6 ospf6 dead-interval 20", "ip ospf network point-to-point",
                 "ipv6 ospf6 network point-to-point", "graceful-restart",
                 "ospf router-id 192.255.0.11", "ospf6 router-id 192.255.0.11"):
        assert f" {line}\n" in before, line
    assert rig.toggle("stop").status_code == 200
    resp = rig.post("/api/device/ospf/start", {
        "device_id": DEVICE_ID, "device_name": DEVICE_NAME, "ospf_config": sent})
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.running_config() == before


def test_an_apply_without_a_change_leaves_ospfv3_up(rig, monkeypatch):
    """ospf6d resets all adjacencies for a router ID, also for the one it has."""
    before = configured(rig, **FULL)
    lines, session = [], rig.frr.session
    monkeypatch.setattr(rig.frr, "session", lambda more: lines.extend(more) or session(more))
    configured(rig, **FULL)
    assert rig.frr.running_config() == before
    assert not [line for line in lines if "ospf6 router-id" in line]


def test_start_after_a_container_restart(rig):
    """The container's frr.conf is written from the template again."""
    before = configured(rig, **FULL)
    fresh = FakeFrr()
    rig.frr.ifaces, rig.frr.routers = fresh.ifaces, {}
    resp = rig.toggle("start")
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.running_config() == before


def test_start_only_starts_the_enabled_family(rig):
    before = configured(rig, "IPv4")
    assert V6 not in rig.frr.routers
    assert rig.toggle("stop", only("IPv4")).status_code == 200
    # An older client's flag must not add a family that is not configured.
    assert rig.toggle("start", ui_config()).status_code == 200
    assert rig.frr.running_config() == before


@pytest.mark.parametrize("af", ["ipv4", "IPv6"])
def test_start_of_a_family_that_is_off_is_refused(rig, af):
    other = next(f for f in BOTH if f.lower() != af.lower())
    before = configured(rig, other)
    db_before = _status(rig)
    resp = rig.toggle("start", af=af)
    assert resp.status_code == 500
    assert "not enabled" in resp.get_json()["error"]
    assert rig.frr.running_config() == before
    assert _status(rig) == db_before


def test_start_of_one_family_of_a_config_without_flags(rig):
    """Stored before there were flags for the families."""
    config = ui_config("ngt0")
    del config["ipv4_enabled"], config["ipv6_enabled"]
    rig.add_device(ospf_config=config, ipv6_address="")
    assert rig.toggle("start", af="ipv6").status_code == 200
    assert rig.frr.attached("IPv6") and not rig.frr.attached("IPv4")


def test_start_ipv4_of_a_dhcp_client_without_a_lease(rig):
    rig.add_device(ipv4_address="", ospf_config=only("IPv6", interface="ngt0"))
    rig.db.update_device(DEVICE_ID, {"dhcp_mode": "client"})
    assert rig.toggle("start", af="ipv4").status_code == 200
    assert rig.frr.attached("IPv4") and not rig.frr.attached("IPv6")


def test_dhcp_client_whose_address_carries_its_mask(rig):
    """The lease is stored as "10.77.0.9/30". The mask was added to it once
    more, the "network" line of Start was refused, and Stop failed on it."""
    rig.add_device(ipv4_address="10.77.0.9/30", loopback_ipv4="")
    rig.db.update_device(DEVICE_ID, {"dhcp_mode": "client"})
    assert rig.configure(only(*BOTH, interface="ngt0"), ipv4="10.77.0.9/30").status_code == 200
    assert rig.row()["ipv4_address"] == "10.77.0.9/30"
    for af in (None, "ipv4"):
        for action, runs in (("stop", False), ("start", True)):
            resp = rig.toggle(action, af=af, ipv4="10.77.0.9/30")
            assert resp.status_code == 200, resp.get_json()
            assert bool(rig.frr.attached("IPv4")) is runs
    assert rig.cleanup().status_code == 200
    assert rig.frr.ospf_lines("IPv4") == rig.frr.ospf_lines("IPv6") == []


def test_start_ipv6_of_a_dhcp_client_leaves_ipv4_down(rig):
    rig.add_device(dhcp_mode="client", ipv4_address="", ospf_config=ui_config("ngt0"))
    rig.db.update_device(DEVICE_ID, {"dhcp_mode": "client"})
    resp = rig.toggle("start", af="ipv6")
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.attached("IPv6") and not rig.frr.attached("IPv4")


def test_failed_start_reports_why_and_leaves_the_db_alone(rig):
    configured(rig)
    assert rig.toggle("stop").status_code == 200
    db_before = _status(rig)
    rig.frr.reject["ipv6 ospf6 area 0.0.0.0"] = ""  # silently ignored
    resp = rig.toggle("start")
    assert resp.status_code == 500
    assert resp.get_json()["error"].startswith("Failed to start OSPF: ")
    assert _status(rig) == db_before


# ─── F12: VLAN device ────────────────────────────────────────────────


@pytest.fixture
def vlan_rig(tmp_path, monkeypatch):
    for rig in make_rig(tmp_path, monkeypatch, FakeFrr("vlan20")):
        rig.add_device(vlan="20")
        rig.frr.static_blocks = BGP_ISIS_BLOCKS
        yield rig


@pytest.mark.parametrize("label", [None, "TG 0 - ngt0", "vlan20"])
def test_vlan_device_runs_on_the_vlan_interface(vlan_rig, label):
    rig = vlan_rig
    resp = rig.configure(ui_config(label), vlan="20")
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    before = rig.frr.running_config()
    assert rig.frr.attached("IPv4") == rig.frr.attached("IPv6") == {"vlan20": "0.0.0.0"}
    resp = rig.toggle("stop", ui_config(label), vlan="20")
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.ospf_lines() == []
    assert rig.toggle("start", ui_config(label), vlan="20").status_code == 200
    assert rig.frr.running_config() == before
    assert set(rig.frr.ifaces) == {"lo", "vlan20"}


def test_stop_also_clears_what_an_older_start_left_on_the_port(vlan_rig):
    rig = vlan_rig
    assert rig.configure(ui_config(None), vlan="20").status_code == 200
    rig.frr.ifaces["ngt0"] = ["ipv6 ospf6 area 0.0.0.0"]
    assert rig.toggle("stop", ui_config(None), vlan="20").status_code == 200
    assert rig.frr.ospf_lines() == []


@pytest.mark.parametrize("stale", ["vlan20", "vlan20-ngt0", "vlan20@ngt0"])
def test_untagged_device_leaves_its_old_vlan(vlan_rig, stale):
    """Bulk Edit sets VLAN 0 and leaves ``ospf_config.interface`` alone."""
    rig = vlan_rig
    assert rig.configure(ui_config(stale), vlan="20").status_code == 200
    join_threads()
    assert rig.frr.attached("IPv4") == {"vlan20": "0.0.0.0"}
    rig.frr.ifaces["ngt0"] = ["description Uplink-interface"]
    resp = rig.post("/api/device/apply", apply_body(ui_config(stale)))
    assert resp.status_code == 200, resp.get_json()
    join_threads()
    before = rig.frr.running_config()
    assert rig.frr.attached("IPv4") == rig.frr.attached("IPv6") == {"ngt0": "0.0.0.0"}
    assert rig.toggle("stop").status_code == 200
    assert rig.toggle("start").status_code == 200
    assert rig.frr.running_config() == before
    assert rig.configure(ui_config(stale)).status_code == 200
    assert rig.row()["ospf_config"]["interface"] == "ngt0"


def test_untagged_device_on_a_port_that_is_a_vlan_interface(vlan_rig):
    """The host's own vlan20, picked as the port."""
    rig = vlan_rig
    rig.db.update_device(DEVICE_ID, {"vlan": "0", "interface": "vlan20"})
    assert rig.configure(ui_config("vlan20"), interface="TG 0 - vlan20").status_code == 200
    assert rig.frr.attached("IPv4") == {"vlan20": "0.0.0.0"}


# ─── Round trip ──────────────────────────────────────────────────────


@pytest.mark.parametrize("pools", [False, True], ids=["nopools", "pools"])
@pytest.mark.parametrize("vlan", ["0", "20"], ids=["untagged", "vlan20"])
@pytest.mark.parametrize("families", [["IPv4"], ["IPv6"], BOTH], ids="+".join)
def test_round_trip(tmp_path, monkeypatch, families, vlan, pools):
    """configure -> stop -> start -> stop -> cleanup, BGP and IS-IS next to it."""
    frr = FakeFrr("vlan20" if vlan == "20" else "ngt0")
    for rig in make_rig(tmp_path, monkeypatch, frr):
        rig.add_device(vlan=vlan, loopback_ipv6="2001:db8:ff::11")
        frr.static_blocks = BGP_ISIS_BLOCKS
        config = only(*families, interface="TG 0 - ngt0" if vlan == "0" else None, **FULL)
        if pools:
            add_pools(rig, p4="198.51.100.0/24", p6="2001:db8:9::/64")
            config["route_pools"] = {f: [f"p{f[-1]}"] for f in families}
        other = frr.other_protocols()
        resp = rig.configure(config, vlan=vlan)
        assert resp.status_code == 200, resp.get_json()
        join_threads()
        up = frr.running_config()
        for family in BOTH:
            assert bool(frr.attached(family)) == (family in families)
        if pools:
            assert up.count("redistribute static route-map") == len(families)

        # What is neither OSPF nor a pool's route: must never change.
        pool_line = re.compile(r"vrf |exit|!| ip(v6)? route |ip(v6)? prefix-list |route-map | match ")

        def rest():
            return [l for l in frr.other_protocols().splitlines() if not pool_line.match(l)]

        kept = rest()
        for _ in range(2):
            resp = rig.toggle("stop", config, vlan=vlan)
            assert resp.status_code == 200, resp.get_json()
            assert not any(frr.attached(f) for f in BOTH)
            assert frr.ospf_lines(*families) == []
            assert rest() == kept
            resp = rig.toggle("start", config, vlan=vlan)
            assert resp.status_code == 200, resp.get_json()
            join_threads()
            assert frr.running_config() == up
        assert rig.toggle("stop", config, vlan=vlan).status_code == 200
        assert rig.cleanup().status_code == 200
        assert frr.ospf_lines() == []
        assert frr.other_protocols() == other
        assert frr.refusals() == []
        assert rig.row()["ospf_config"] == {}
