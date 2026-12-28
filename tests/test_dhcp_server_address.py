"""The address of a DHCP server, and the mask that its clients get.

A server on 192.0.2.1/24 with the pool .50 to .60 got a second address,
192.0.2.49/24, which stayed after Remove, and its clients got the mask /28:
they did not reach their gateway. A server that the monitor started again ran
on the card instead of the VLAN.
"""
import types

import pytest

from tests.test_same_vlan_on_two_cards import D1, apply, lab, server_of     # noqa: F401
from utils import dhcp, host_state, vlan_names

ANSWER = {"returncode": 0, "stdout": "", "stderr": ""}


@pytest.fixture
def ip(monkeypatch, tmp_path):
    """An interface with addresses, as `ip` shows and changes them."""
    has, ran = [], []

    def run(cmd, *_a, **_kw):
        text = " ".join(map(str, cmd))
        ran.append(text)
        out, family = "", "inet6" if " -6 " in text else "inet"
        if "addr show" in text:
            shown = [a for a in has if (":" in a) == (family == "inet6")]
            out = "\n".join(shown if "awk" in text else [f"7: vlan30    {family} {a} scope global" for a in shown])
        elif "addr add" in text:
            has.append(cmd[cmd.index("add") + 1])
        elif "addr del" in text:
            has.remove(cmd[cmd.index("del") + 1])
        elif cmd[0] in ("which", "ping"):       # its own address answers a ping
            return types.SimpleNamespace(**{**ANSWER, "returncode": int(cmd[0] == "which" or cmd[-1] not in {
                a.split("/")[0] for a in has})})
        return types.SimpleNamespace(**{**ANSWER, "stdout": out})

    monkeypatch.setattr(dhcp, "_run_command", run)
    monkeypatch.setattr(dhcp, "_probe_ip_conflict", lambda *_a, **_k: False)
    monkeypatch.setattr(host_state, "FILE", str(tmp_path / "host-state.json"))
    return types.SimpleNamespace(has=has, ran=ran)


@pytest.mark.parametrize("own", ["192.0.2.1/24", "192.0.2.50/28"])
def test_an_address_whose_network_has_the_pool_is_enough(ip, own):
    ip.has.append(own)
    assert dhcp._ensure_ipv4_address("vlan30", "192.0.2.50", "192.0.2.60") is None
    assert ip.has == [own]


def test_without_one_the_interface_gets_an_address_and_gives_it_back(ip):
    """It has the mask of the other address there, so Remove did not know it."""
    ip.has.append("198.51.100.1/24")
    dhcp._ensure_ipv4_address("vlan30", "192.0.2.50", "192.0.2.60")
    assert ip.has == ["198.51.100.1/24", "192.0.2.49/24"]
    wanted = dhcp._collect_ipv4_anchor_candidates({"pool_start": "192.0.2.50", "pool_end": "192.0.2.60"})
    assert dhcp._remove_matching_ipv4_anchors("vlan30", wanted) == ["192.0.2.49/24"]
    assert ip.has == ["198.51.100.1/24"] and not host_state.is_anchor("vlan30", "192.0.2.49/24")


def test_an_address_that_somebody_else_set_stays(ip):
    ip.has.append("192.0.2.49/24")
    wanted = dhcp._collect_ipv4_anchor_candidates({"pool_start": "192.0.2.50", "pool_end": "192.0.2.60"})
    assert not dhcp._remove_matching_ipv4_anchors("vlan30", wanted) and ip.has == ["192.0.2.49/24"]


@pytest.mark.parametrize("own,mask", [
    ("192.0.2.1/24", "255.255.255.0"), ("192.0.2.1/25", "255.255.255.128"),
    ("", ""), ("198.51.100.1/24", "")])         # behind a relay: the network of the pool
def test_the_clients_get_the_mask_of_the_interface(ip, own, mask):
    ip.has += [own] if own else []
    assert dhcp._own_netmask_of_pool("vlan30", "192.0.2.50", "192.0.2.60") == mask


# ───────── the monitor

@pytest.mark.parametrize("name,vlan,right", [
    ("ens2f0", "30", "vlan30"), ("TG 0 - Port: ens2f0", "30", "vlan30"), (None, "30", "vlan30"),
    ("vlan30", "30", "vlan30"), ("ens2f0", "0", "ens2f0"), ("br7", "30", "br7")])
def test_a_device_with_a_vlan_is_not_on_the_card(monkeypatch, name, vlan, right):
    monkeypatch.setattr(vlan_names, "second_vlan_name", lambda *_a: "")
    assert vlan_names.own_name(name, {"interface": "TG 0 - ens2f0", "vlan": vlan}) == right


def test_the_monitor_looks_for_the_server_on_the_vlan(lab, monkeypatch):    # noqa: F811
    from utils import dhcp_monitor
    config = {key: value for key, value in server_of("server").items() if key != "interface"}
    apply(lab, D1, dhcp_config=config, dhcp_mode="server", protocols=["DHCP"], bgp_config={})
    seen = []
    monitor = dhcp_monitor.DHCPClientMonitor(lab.db)
    monkeypatch.setattr(monitor, "_check_server_device", lambda _d, interface, _c: seen.append(interface))
    monitor._check_clients()
    assert seen == ["vlan30"]


# ───────── IPv6

@pytest.mark.parametrize("address", ["2001:db8::1", "2001:db8:0:0::1"])
def test_its_own_ipv6_address_is_no_duplicate(ip, address):
    ip.has.append("2001:db8::1/64")
    assert dhcp._v6_probe_conflict("vlan30", address) == ""
    assert not [c for c in ip.ran if "ping" in c]
