"""v0.5.428: BGP Apply in the client.

* After a BGP Apply the client starts the device. It read the status code of
  that answer only and logged it, so a protocol the server could not start was
  reported as "BGP Applied Successfully".
* That Start carried the client's whole BGP config: with one row selected, an
  edit in another row went to FRR too, but not to the database.
"""
import pytest
import requests

from tests.test_v05428_bgp_ospf_client_removal import BGP, BGP4, env, isis_env, quiet  # noqa: F401
from tests.test_v05428_isis_client_failure_reports import _response

START = "/api/device/start"
A, B = "10.77.0.1", "10.77.0.3"
A6, B6 = "2001:db8:77::1", "2001:db8:77::3"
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


def test_start_after_apply_leaves_the_config_to_the_server(env):    # noqa: F811
    BGP.add(env, config=TWO)
    BGP.apply(env, "dev1")
    (applied,), (started,) = env.sent(BGP.configure), env.sent(START)
    assert applied["bgp_config"]["_apply_address_families"] == ["ipv4"]
    assert "bgp_config" not in started and started["protocols"] == ["BGP"]
