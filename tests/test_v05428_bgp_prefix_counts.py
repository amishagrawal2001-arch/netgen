"""v0.5.428 — /api/bgp/status/<id> surfaces per-neighbor prefix counts
and ebgp-requires-policy blocking.

Pre-fix the endpoint returned only neighbor_ip / neighbor_as / state /
uptime per neighbor. An Established eBGP session whose inbound policy
was missing (FRR shows "(Policy)" in State/PfxRcd) looked identical to
a healthy one — the text fallback even maps "(Policy)" to Established —
so the operator saw "Established" and no hint that every received route
was being discarded.

New per-neighbor keys (both the JSON and text-fallback paths):
  prefixes_received   accepted prefix count (int), None unless Established
  prefixes_sent       advertised prefix count (int), None unless Established
  policy_blocked      FRR discards inbound UPDATEs (no inbound policy)
  policy_blocked_out  FRR withholds outbound UPDATEs (no outbound policy)

Existing keys and the top-level shape are unchanged (bgp_monitor.py and
the client only read neighbor_ip / neighbor_as / state / uptime and the
bgp_*_established / bgp_state fields).
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

os.environ.setdefault(
    "NETGEN_DB_PATH",
    str(Path(tempfile.gettempdir()) / f"netgen_v05428_test_{os.getpid()}.db"),
)

NEW_KEYS = ("prefixes_received", "prefixes_sent", "policy_blocked", "policy_blocked_out")
OLD_KEYS = ("neighbor_ip", "neighbor_as", "state", "uptime")


def _get_status(monkeypatch, json_payload, text_summary=None):
    import run_tgen_server as srv
    import utils.frr_docker as fd

    monkeypatch.setattr(fd, "get_bgp_status_json", lambda *a, **k: json_payload)
    monkeypatch.setattr(fd, "get_bgp_status", lambda *a, **k: {
        "status": "success", "output": text_summary or "", "container_name": "ostg-frr-dev1"})
    monkeypatch.setattr(fd, "get_bgp_neighbors", lambda *a, **k: {"status": "success", "output": ""})
    with srv.app.test_client() as client:
        resp = client.get("/api/bgp/status/dev1")
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    return body, {n["neighbor_ip"]: n for n in body["neighbors"]}


# ─── JSON path ───────────────────────────────────────────────────────


def test_json_path_reports_prefix_counts_and_policy(monkeypatch):
    payload = {
        "status": "success",
        "container_name": "ostg-frr-dev1",
        "peers": {
            "10.0.0.1": {"state": "Established", "remoteAs": 65000, "peerUptime": "00:10:00",
                         "pfxRcd": 12, "pfxSnt": 3, "peerState": "OK", "family": "ipv4"},
            # Established, FRR says Policy, direction resolved by the
            # neighbors-JSON enrichment: inbound OK, outbound missing.
            "10.0.0.5": {"state": "Established", "remoteAs": 65000, "peerUptime": "00:10:00",
                         "pfxRcd": 9, "pfxSnt": 0, "peerState": "Policy", "family": "ipv4",
                         "policyDirectionKnown": True,
                         "outboundEbgpRequiresPolicy": "Outbound updates discarded due to missing policy"},
            # Both directions missing — the srv01 "(Policy) (Policy)" case.
            "2001:db8::1": {"state": "Established", "remoteAs": 65000, "peerUptime": "00:10:00",
                            "pfxRcd": 0, "pfxSnt": 0, "peerState": "Policy", "family": "ipv6",
                            "policyDirectionKnown": True,
                            "inboundEbgpRequiresPolicy": "Inbound updates discarded due to missing policy",
                            "outboundEbgpRequiresPolicy": "Outbound updates discarded due to missing policy"},
            "10.0.0.9": {"state": "Active", "remoteAs": 65000, "peerUptime": "never",
                         "pfxRcd": 0, "pfxSnt": 0, "peerState": "OK", "family": "ipv4"},
        },
    }
    body, n = _get_status(monkeypatch, payload)
    assert body["parse_source"] == "json"
    for nb in n.values():
        for k in OLD_KEYS + NEW_KEYS:
            assert k in nb, f"{k} missing from {nb}"

    assert n["10.0.0.1"]["prefixes_received"] == 12
    assert n["10.0.0.1"]["prefixes_sent"] == 3
    assert n["10.0.0.1"]["policy_blocked"] is False
    assert n["10.0.0.1"]["policy_blocked_out"] is False

    assert n["10.0.0.5"]["prefixes_received"] == 9
    assert n["10.0.0.5"]["policy_blocked"] is False
    assert n["10.0.0.5"]["policy_blocked_out"] is True

    assert n["2001:db8::1"]["state"] == "Established"
    assert n["2001:db8::1"]["prefixes_received"] == 0
    assert n["2001:db8::1"]["policy_blocked"] is True
    assert n["2001:db8::1"]["policy_blocked_out"] is True

    # No counts for a session that isn't up.
    assert n["10.0.0.9"]["prefixes_received"] is None
    assert n["10.0.0.9"]["policy_blocked"] is False

    # Unchanged top-level contract.
    assert body["bgp_established"] is True
    assert body["bgp_ipv4_established"] is True
    assert body["bgp_ipv6_established"] is True
    assert body["bgp_state"] == "Established"


# ─── text fallback ───────────────────────────────────────────────────


TEXT_SUMMARY = """IPv4 Unicast Summary (VRF vrf-dev1):
BGP router identifier 1.1.1.1, local AS number 65001 vrf-id 7
Neighbor        V         AS   MsgRcvd   MsgSent   TblVer  InQ OutQ  Up/Down State/PfxRcd   PfxSnt Desc
20.0.0.250      4        300      1132      1017        0    0    0 08:27:28     (Policy) (Policy) N/A
192.168.0.1     4      65000        23        31        4    0    0 00:05:55            7        2 N/A
192.168.0.9     4      65000         0         0        0    0    0    never       Active        0 N/A
"""


def test_text_path_reports_prefix_counts_and_policy(monkeypatch):
    body, n = _get_status(monkeypatch, {"status": "error", "reason": "old frr"}, TEXT_SUMMARY)
    assert body["parse_source"] == "text"
    for nb in n.values():
        for k in OLD_KEYS + NEW_KEYS:
            assert k in nb, f"{k} missing from {nb}"

    pol = n["20.0.0.250"]
    assert pol["state"] == "Established"          # unchanged mapping
    assert pol["policy_blocked"] is True
    assert pol["policy_blocked_out"] is True
    assert pol["prefixes_received"] is None       # FRR printed a marker, not a count

    ok = n["192.168.0.1"]
    assert ok["state"] == "Established"
    assert ok["prefixes_received"] == 7
    assert ok["prefixes_sent"] == 2
    assert ok["policy_blocked"] is False and ok["policy_blocked_out"] is False

    down = n["192.168.0.9"]
    assert down["state"] == "Active"
    assert down["prefixes_received"] is None and down["policy_blocked"] is False


# ─── helper: direction enrichment from `show bgp neighbors json` ─────


@pytest.fixture
def stub_exec():
    import utils.frr_docker as fd
    calls = []
    installed = []

    def _install(answers):
        def _exec(cmd):
            calls.append(cmd)
            for key, out in answers:
                if key in cmd:
                    raw = out if isinstance(out, str) else json.dumps(out)
                    return SimpleNamespace(exit_code=0, output=raw.encode())
            return SimpleNamespace(exit_code=0, output=b"{}")
        container = SimpleNamespace(exec_run=_exec)
        fd.frr_manager.client = SimpleNamespace(containers=SimpleNamespace(get=lambda *a, **k: container))
        fd.frr_manager._get_container_name = lambda *a, **k: "ostg-frr-dev1"
        fd.frr_manager._ensure_client = lambda *a, **k: None
        fd.frr_manager.vrf_name_for_device = lambda *a, **k: "vrf-dev1"
        installed.extend(["client", "_get_container_name", "_ensure_client", "vrf_name_for_device"])
        return calls

    yield _install
    for name in installed:
        try:
            delattr(fd.frr_manager, name)
        except AttributeError:
            pass


def _summary(peer_state, pfx_rcd=5, state="Established"):
    return {"ipv4Unicast": {"peers": {"10.0.0.1": {
        "state": state, "remoteAs": 65000, "pfxRcd": pfx_rcd, "pfxSnt": 0,
        "peerState": peer_state}}}}


def test_status_json_resolves_policy_direction_from_neighbors_json(stub_exec):
    """Established + Policy + nothing accepted: inbound blocking is
    possible, so the direction is resolved from the neighbors JSON.

    Review follow-up: this test used pfxRcd=5 and asserted the
    neighbors query ran. After the inbound permit-all fix every
    pool-less eBGP neighbor still reports Policy (outbound), so
    querying whenever Policy shows up cost a third docker exec on
    nearly every status poll. With routes accepted the inbound side
    is provably fine and the query is skipped (see the next tests);
    here pfxRcd=0, where the query is still needed."""
    import utils.frr_docker as fd
    neighbors = {"10.0.0.1": {"bgpState": "Established", "addressFamilyInfo": {"ipv4Unicast": {
        "acceptedPrefixCounter": 0, "sentPrefixCounter": 0,
        "outboundEbgpRequiresPolicy": "Outbound updates discarded due to missing policy"}}}}
    calls = stub_exec([("neighbors json", neighbors), ("ipv6 summary json", {}),
                       ("summary json", _summary("Policy", pfx_rcd=0))])
    res = fd.get_bgp_status_json("dev1")
    assert res["status"] == "success"
    assert any("show bgp vrf vrf-dev1 neighbors json" in c for c in calls), calls
    info = fd.bgp_peer_prefix_info(res["peers"]["10.0.0.1"])
    assert info == {"prefixes_received": 0, "prefixes_sent": 0,
                    "policy_blocked": False, "policy_blocked_out": True}


def test_status_json_skips_neighbors_query_when_policy_peer_accepts_routes(stub_exec):
    """The default pool-less eBGP neighbor after the fix: inbound
    permit-all bound, routes accepted, outbound still missing so FRR
    says Policy. FRR only counts prefixes it accepted, so the Policy
    flag must be the outbound side: no extra exec needed."""
    import utils.frr_docker as fd
    calls = stub_exec([("ipv6 summary json", {}), ("summary json", _summary("Policy", pfx_rcd=5))])
    res = fd.get_bgp_status_json("dev1")
    assert res["status"] == "success"
    assert not any("neighbors json" in c for c in calls), calls
    assert len(calls) == 2, calls
    info = fd.bgp_peer_prefix_info(res["peers"]["10.0.0.1"])
    assert info == {"prefixes_received": 5, "prefixes_sent": 0,
                    "policy_blocked": False, "policy_blocked_out": True}


def test_status_json_skips_neighbors_query_for_policy_peer_not_established(stub_exec):
    """FRR reports peerState Policy whether or not the session is up,
    and bgp_peer_prefix_info ignores policy for a session that is not
    Established, so a down peer must not cost an extra exec either."""
    import utils.frr_docker as fd
    calls = stub_exec([("ipv6 summary json", {}),
                       ("summary json", _summary("Policy", pfx_rcd=0, state="Active"))])
    res = fd.get_bgp_status_json("dev1")
    assert not any("neighbors json" in c for c in calls), calls
    info = fd.bgp_peer_prefix_info(res["peers"]["10.0.0.1"])
    assert info == {"prefixes_received": None, "prefixes_sent": None,
                    "policy_blocked": False, "policy_blocked_out": False}


def test_status_json_resolved_af_without_policy_flags_is_not_blocked(stub_exec):
    """FRR adds in/outboundEbgpRequiresPolicy only when true. When the
    neighbors JSON resolves the AF and carries neither, the direction
    IS known (nothing blocked) and must not fall back to flagging both
    sides."""
    import utils.frr_docker as fd
    neighbors = {"10.0.0.1": {"bgpState": "Established", "addressFamilyInfo": {"ipv4Unicast": {
        "acceptedPrefixCounter": 0, "sentPrefixCounter": 0}}}}
    calls = stub_exec([("neighbors json", neighbors), ("ipv6 summary json", {}),
                       ("summary json", _summary("Policy", pfx_rcd=0))])
    res = fd.get_bgp_status_json("dev1")
    assert any("neighbors json" in c for c in calls), calls
    info = fd.bgp_peer_prefix_info(res["peers"]["10.0.0.1"])
    assert info["policy_blocked"] is False and info["policy_blocked_out"] is False


def test_prefix_info_policy_with_accepted_prefixes_blames_outbound_only():
    """Unresolved direction (neighbors query skipped or failed) but
    prefixes are being accepted: inbound policy exists, so only the
    outbound side can be the Policy reason."""
    import utils.frr_docker as fd
    info = fd.bgp_peer_prefix_info({"state": "Established", "peerState": "Policy",
                                    "pfxRcd": 7, "pfxSnt": 0})
    assert info == {"prefixes_received": 7, "prefixes_sent": 0,
                    "policy_blocked": False, "policy_blocked_out": True}


def test_status_json_skips_neighbors_query_when_no_policy(stub_exec):
    """Cost guard: the extra exec only runs when some peer reports Policy."""
    import utils.frr_docker as fd
    calls = stub_exec([("ipv6 summary json", {}), ("summary json", _summary("OK"))])
    res = fd.get_bgp_status_json("dev1")
    assert not any("neighbors json" in c for c in calls), calls
    info = fd.bgp_peer_prefix_info(res["peers"]["10.0.0.1"])
    assert info["prefixes_received"] == 5 and info["policy_blocked"] is False


def test_policy_with_unknown_direction_is_reported_conservatively(stub_exec):
    """neighbors JSON unavailable → FRR said Policy but we can't tell
    which side: flag both rather than claim the session is clean."""
    import utils.frr_docker as fd
    stub_exec([("neighbors json", "% Unknown command"), ("ipv6 summary json", {}),
               ("summary json", _summary("Policy", pfx_rcd=0))])
    res = fd.get_bgp_status_json("dev1")
    info = fd.bgp_peer_prefix_info(res["peers"]["10.0.0.1"])
    assert info["policy_blocked"] is True and info["policy_blocked_out"] is True
    assert info["prefixes_received"] == 0
