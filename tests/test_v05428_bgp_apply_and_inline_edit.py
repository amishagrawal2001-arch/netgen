"""v0.5.428: BGP Apply and inline edits of the BGP table, in the client.

* After a BGP Apply the client starts the device. It read the status code of
  that answer only and logged it, so a protocol the server could not start was
  reported as "BGP Applied Successfully".
* That Start carried the client's whole BGP config: with one row selected, an
  edit in another row went to FRR too, but not to the database.
* An edit of a neighbor cell looked for the family in column 1, the status
  icon, so an edit of the second neighbor changed the first one.
"""
import pytest
import requests

from tests.test_v05428_bgp_ospf_client_removal import (  # noqa: F401
    BGP, BGP4, ISIS, OSPF, OSPF4, env, isis_env, quiet)
from tests.test_v05428_isis_client_failure_reports import _response

START = "/api/device/start"
A, B, C = "10.77.0.1", "10.77.0.3", "10.77.0.5"
A6, B6, C6 = "2001:db8:77::1", "2001:db8:77::3", "2001:db8:77::5"
TWO = dict(BGP4, ipv6_enabled=True, bgp_neighbor_ipv4=f"{A}, {B}",
           bgp_neighbor_ipv6=f"{A6}, {B6}", bgp_update_source_ipv6="2001:db8:77::2")


# ── Start after Apply ─────────────────────────────────────────────

@pytest.mark.parametrize("answer, says", [
    (_response(200, {"status": "started", "details": {"protocol_errors": {
        "BGP": "FRR did not answer", "IS-IS": "% no area"}}}),
     "the device runs without BGP (FRR did not answer); IS-IS (% no area)"),
    (_response(500, {"error": "no such interface"}), "Start failed: "),
    (requests.exceptions.ConnectionError("refused"), "Start failed: "),
], ids=["protocol-errors", "500", "no-answer"])
def test_apply_says_what_did_not_start(env, answer, says):          # noqa: F811
    BGP.add(env, "devA", "d-a")
    env.by_path[START] = answer
    told = BGP.apply(env)
    assert f"⚠️ devA: BGP applied, but {says}" in told
    assert "uccessfully" not in told and "❌" not in told and "1 of 1" in told
    if says.startswith("Start failed") and not isinstance(answer, Exception):
        assert "no such interface" in told


@pytest.mark.parametrize("answer", [
    _response(200, {"status": "started", "details": {"device_id": "d-a"}}),
    _response(200, {"status": "started"}),                 # an older server
    _response(200, "started")], ids=["details", "older", "no-json"])
def test_apply_that_started_everything_is_a_success(env, answer):   # noqa: F811
    BGP.add(env)
    env.by_path[START] = answer
    BGP.apply(env)
    assert [b[1] for b in env.boxes] == ["BGP Applied Successfully"] and env.results == []


WARNED = _response(200, {"status": "configured", "warnings": [
    {"code": "unknown_pools", "message": "IPv4: attached pool(s) ['p9'] do not exist on the server."}]})


@pytest.mark.parametrize("p", [BGP, OSPF, ISIS], ids=repr)
def test_apply_shows_what_the_server_warns_of(env, p):              # noqa: F811
    p.add(env)
    env.by_path[p.configure] = WARNED
    if p is ISIS:
        env.tab.update_isis_table()
        env.tab.isis_table.selectRow(0)
        env.tab.apply_isis_button.click()
        assert env.spin(lambda: env.boxes or env.results)
        told = env.told()
    else:
        told = p.apply(env)
    assert "⚠️ dev1: " in told and "applied, but IPv4: attached pool(s) ['p9'] do not exist" in told
    assert "✅" not in told and "❌" not in told and "uccessfully" not in told


def test_device_apply_shows_the_warnings_of_every_protocol(env):    # noqa: F811
    device = BGP.add(env, protocols=["BGP", "OSPF", "IS-IS"], ospf_config=dict(OSPF4),
                     isis_config=dict(ISIS.config))
    for p in (BGP, OSPF, ISIS):
        env.by_path[p.configure] = WARNED
    assert env.tab._apply_device_to_server_sync("http://srv", device)
    assert len(device["_apply_warnings"]) == 3
    env.by_path.clear()
    assert env.tab._apply_device_to_server_sync("http://srv", device)
    assert not device.get("_apply_warnings")               # nor those of the last time


def test_start_after_apply_leaves_the_config_to_the_server(env):    # noqa: F811
    BGP.add(env, config=TWO)
    BGP.apply(env, "dev1")
    (applied,), (started,) = env.sent(BGP.configure), env.sent(START)
    assert applied["bgp_config"]["_apply_address_families"] == ["ipv4"]
    assert "bgp_config" not in started and started["protocols"] == ["BGP"]


# ── Inline edit of a neighbor ─────────────────────────────────────

@pytest.fixture
def table(env):                                                     # noqa: F811
    """Two devices with two neighbors per family; devB's rows are edited."""
    env.device_a = BGP.add(env, "devA", "d-a", config=TWO)
    env.device_b = BGP.add(env, "devB", "d-b", config=TWO)
    env.edit = lambda ip, new: _edit(env, "devB", ip, new)
    env.neighbors = lambda af: env.device_b["bgp_config"][f"bgp_neighbor_{af}"].replace(" ", "")
    BGP.rows(env)
    yield env
    assert env.device_a["bgp_config"] == TWO


def _edit(env, name, ip, new):                                      # noqa: F811
    table = BGP.table(env)
    row, = [i for i in range(table.rowCount())
            if (table.item(i, 0).text(), table.item(i, 3).text()) == (name, ip)]
    table.item(row, 3).setText(new)
    return row


@pytest.mark.parametrize("af, ips, new", [("ipv4", (A, B), C), ("ipv6", (A6, B6), C6)])
def test_an_edit_changes_the_neighbor_of_its_row(table, af, ips, new):
    first, second = ips
    table.edit(second, new)
    assert table.neighbors(af) == f"{first},{new}"
    table.edit(first, second)
    assert table.neighbors(af) == f"{second},{new}"
    other = {"ipv4": f"{A6},{B6}", "ipv6": f"{A},{B}"}[af]
    assert table.neighbors({"ipv4": "ipv6", "ipv6": "ipv4"}[af]) == other


@pytest.mark.parametrize("af, ips, new", [("ipv4", (A, B), C), ("ipv6", (A6, B6), C6)])
@pytest.mark.parametrize("cleared", [0, 1], ids=["first", "second"])
def test_clearing_one_of_two_neighbors_keeps_the_other(table, af, ips, new, cleared):
    left = ips[1 - cleared]
    row = table.edit(ips[cleared], "")
    assert table.neighbors(af) == left
    config = table.device_b["bgp_config"]
    assert config[f"{af}_enabled"] is True and "_removed_address_families" not in config
    # The cleared row is still there: neither it nor the other one is mixed up.
    table.edit(left, new)
    assert table.neighbors(af) == new
    BGP.table(table).item(row, 3).setText(left)
    assert table.neighbors(af) == ",".join([left, new] if cleared == 0 else [new, left])


def test_clearing_both_neighbors_deletes_the_family(table):
    table.edit(B6, "")
    table.edit(A6, "")
    config = table.device_b["bgp_config"]
    assert config["bgp_neighbor_ipv6"] == "" and config["ipv6_enabled"] is False
    assert config["_removed_address_families"] == ["ipv6"]


@pytest.mark.parametrize("ip", [A, B, A6, B6])
def test_a_wrong_address_puts_the_rows_own_one_back(table, ip):
    row = table.edit(ip, "10.77.0.")
    assert BGP.table(table).item(row, 3).text() == ip
    assert len(table.boxes) == 1 and "is not a valid" in table.boxes[0][2]
    assert table.device_b["bgp_config"] == TWO or [
        v.replace(" ", "") for k, v in sorted(table.device_b["bgp_config"].items())
        if k.startswith("bgp_neighbor")] == [f"{A},{B}", f"{A6},{B6}"]
