"""Things on the admin console that can cut people off or stop tests.

The management card is refused by bind, unbind, down, reset and address
removal however the request names it, and also when the check itself does
not work. Restart, reboot and upgrade say what they stop.
"""
import inspect
import io
import json
import os
import re
import stat
import subprocess
import time
import zipfile

import pytest

from tests.admin_console_host import PAGE, saved_binds, server  # noqa: F401
from utils.dpdk_bind_safety import (
    SafetyCheckError, collect_management_ifaces, main_name, protected_iface,
)

CALLER = {"REMOTE_ADDR": "10.9.9.9"}


def post(server, path, body=None, **kw):
    kw.setdefault("environ_base", CALLER)
    return server.client.post(path, json=body or {}, **kw)


# ---- which cards are protected ----

def test_default_routes_of_both_families_are_protected(server):
    server.host.default4 = (
        "default proto static metric 100 \\\tnexthop via 10.0.0.1 dev eno1 "
        "weight 1 \\\tnexthop via 10.1.0.1 dev eno2 weight 1\n")
    server.host.default6 = "default via fe80::1 dev ens9 proto static\n"
    cards = collect_management_ifaces()
    assert set(cards) == {"eno1", "eno2", "ens9"}


RA = "default via fe80::{0} dev {1} proto ra metric 1024 pref medium\n"


def test_a_route_that_a_router_announced_counts_only_alone(server):
    """Every IPv6 router on a test network announces one, as soon as the test
    card is up. The card could then no longer be used for anything."""
    server.host.default6 = RA.format(1, "ens2f0") + RA.format(2, "ens9")
    assert set(collect_management_ifaces()) == {"eno1"}
    # One that somebody set counts, also when it is IPv6.
    server.host.default4 = ""
    server.host.default6 += "default via fe80::3 dev eno1 metric 1024\n"
    assert set(collect_management_ifaces()) == {"eno1"}
    # Nothing else is there: each of them can be the way to the server.
    server.host.default6 = RA.format(1, "ens2f0") + RA.format(2, "ens9")
    cards = collect_management_ifaces()
    assert set(cards) == {"ens2f0", "ens9"}
    assert "no other default route" in cards["ens2f0"]


def test_who_comes_in_over_ipv6_keeps_that_card(server):
    server.host.default6 = RA.format(1, "ens2f0")
    server.host.addresses["2001:db8::6/64"] = "ens2f0"
    server.host.routes["2001:db8::77"] = "ens2f0"
    assert collect_management_ifaces(
        remote_addr="2001:db8::77", local_addr="2001:db8::6")["ens2f0"] == (
        "you are connected to the server through it")


def test_the_card_of_this_connection_is_protected(server):
    server.host.routes["192.0.2.7"] = "ens2f0"
    assert "ens2f0" in collect_management_ifaces(remote_addr="192.0.2.7")
    # The address the caller connected to answers it without a route.
    server.host.addresses["10.0.0.6/24"] = "ens2f0"
    assert "ens2f0" in collect_management_ifaces(
        remote_addr="198.51.100.1", local_addr="::ffff:10.0.0.6")


def test_a_caller_on_the_server_itself_protects_no_card(server):
    server.host.default4 = ""
    assert collect_management_ifaces(remote_addr="127.0.0.1",
                                     local_addr="127.0.0.1") == {}


def test_cards_below_vlan_bond_and_bridge_are_protected(server):
    server.host.card("eno2", "0000:01:00.1", "tg3")
    server.host.on_top("bond0", "eno1", "eno2")
    server.host.on_top("bond0.100", "bond0")
    server.host.on_top("br0", "bond0.100")
    server.host.default4 = "default via 10.0.0.1 dev br0\n"
    cards = collect_management_ifaces()
    assert {"br0", "bond0.100", "bond0", "eno1", "eno2"} <= set(cards)
    assert "br0 runs on it" in cards["eno2"]
    assert protected_iface(["ens2f0"], cards) is None


def test_a_check_that_fails_raises(server):
    server.host.ip_broken = True
    with pytest.raises(SafetyCheckError):
        collect_management_ifaces()


# ---- every way to take the management card away ----

TAKE_AWAY = [
    ("/api/dpdk/bind", {"interface": "eno1"}),
    ("/api/dpdk/bind", {"pci": "0000:01:00.0"}),
    ("/api/dpdk/bind", {"interface": "ens2f0", "pci": "0000:01:00.0"}),
    ("/api/dpdk/unbind", {"pci": "0000:01:00.0"}),
    ("/api/admin/iface/eno1/down", {}),
    ("/api/admin/iface/eno1/reset", {}),
    ("/api/interfaces/eno1/admin", {"state": "down"}),
    ("/api/interface/reset", {"interface": "TG 0 - Port: eno1"}),
    ("/api/admin/interface_ip", {"iface": "eno1", "action": "remove",
                                 "address": "10.0.0.5", "prefix_len": 24}),
    ("/api/device/cleanup", {"interface": "eno1"}),
    # either one alone does not limit it to the addresses of a device
    ("/api/device/cleanup", {"interface": "eno1", "device_specific": True}),
    ("/api/device/cleanup", {"interface": "eno1", "device_id": "d1"}),
]


@pytest.fixture
def sys_class_net(monkeypatch):
    """/api/interfaces/<name>/admin looks the card up in /sys itself."""
    real = os.path.isdir
    monkeypatch.setattr(os.path, "isdir", lambda p: (
        True if str(p).startswith("/sys/class/net/") else real(p)))


def changed_something(server):
    return [c for c in server.host.commands
            if server.script in c or c[:3] == ["ip", "link", "set"]
            or c[:3] in (["ip", "addr", "del"], ["ip", "addr", "flush"])]


@pytest.mark.parametrize("path,body", TAKE_AWAY)
def test_management_card_needs_its_name_typed(server, sys_class_net,
                                              path, body):
    for extra in ({}, {"force": True}, {"force": True, "confirm": "ens2f0"},
                  {"confirm": "eno1"}):
        r = post(server, path, {**body, **extra})
        answer = r.get_json()
        assert r.status_code == 409, (extra, answer)
        assert answer["code"] == "MANAGEMENT_CARD"
        assert answer["can_force"] is True
        assert answer["type_to_confirm"] == "eno1"
        assert "management card" in answer["error"]
    assert changed_something(server) == []


@pytest.mark.parametrize("path,body", TAKE_AWAY)
def test_a_failed_check_refuses(server, sys_class_net, path, body):
    server.host.ip_broken = True
    body = {k: (v.replace("eno1", "ens2f0") if isinstance(v, str) else v)
            for k, v in body.items()}
    r = post(server, path.replace("eno1", "ens2f0"), {**body, "force": True})
    assert r.status_code == 409
    assert r.get_json()["code"] == "MANAGEMENT_CARD"
    assert "could not check" in r.get_json()["error"]
    assert changed_something(server) == []


def test_typing_the_name_goes_on(server, sys_class_net):
    server.host.answer("ip", "link", "set")
    server.host.answer("ip", "addr", "del")
    typed = {"force": True, "confirm": "eno1"}
    assert post(server, "/api/admin/iface/eno1/down", typed).status_code == 200
    assert post(server, "/api/interfaces/eno1/admin",
                {"state": "down", **typed}).status_code == 200
    r = post(server, "/api/admin/interface_ip", {
        "iface": "eno1", "action": "remove", "address": "10.0.0.5",
        "prefix_len": 24, **typed})
    assert r.status_code == 200


OTHER_NAME = [
    ("/api/admin/iface/enp1s0f0/down", {}),
    ("/api/admin/iface/enp1s0f0/reset", {}),
    ("/api/interface/reset", {"interface": "enp1s0f0"}),
    ("/api/dpdk/bind", {"interface": "enp1s0f0"}),
    ("/api/admin/interface_ip", {"iface": "enp1s0f0", "action": "remove",
                                 "address": "10.0.0.5", "prefix_len": 24}),
]


@pytest.mark.parametrize("path,body", OTHER_NAME)
def test_the_second_name_of_the_management_card_is_no_way_round(
        server, path, body):
    server.host.answer("ip", "link", "set")
    server.host.answer("ip", "addr")
    for extra in ({}, {"force": True, "confirm": "enp1s0f0"}):
        r = post(server, path, {**body, **extra})
        assert r.status_code == 409, r.get_json()
        assert r.get_json()["code"] == "MANAGEMENT_CARD"
        assert r.get_json()["type_to_confirm"] == "eno1"
    assert changed_something(server) == []


def cleanup(server, **body):
    return post(server, "/api/device/cleanup", body)


def test_a_cleanup_of_the_management_card_can_be_forced(server):
    server.host.answer("ip", "addr", "show",
                       out="    inet 10.0.0.5/24 scope global eno1\n"
                           "    inet6 2001:db8::5/64 scope global\n"
                           "    inet6 fe80::1/64 scope link\n")
    server.host.answer("ip", "addr", "del")
    r = cleanup(server, interface="eno1", force=True, confirm="eno1")
    assert (r.status_code, r.get_json()["removed_ips"]) == (
        200, ["10.0.0.5/24", "2001:db8::5/64"])


def test_a_cleanup_for_one_device_needs_no_question(server, monkeypatch):
    """What the client sends when a device is changed or removed. It takes
    away the addresses of that device only."""
    monkeypatch.setattr(server.srv, "_is_ip_owned_by_device",
                        lambda ip, device, card: ip == "10.0.0.7")
    server.host.answer("ip", "addr", "show",
                       out="    inet 10.0.0.5/24 scope global eno1\n"
                           "    inet 10.0.0.7/24 scope global eno1\n")
    server.host.answer("ip", "addr", "del")
    r = cleanup(server, interface="eno1", device_specific=True,
                device_id="d1", vlan="0", cleanup_only=True)
    assert (r.status_code, r.get_json()["removed_ips"]) == (
        200, ["10.0.0.7/24"])


def test_a_cleanup_does_not_remove_the_management_vlan(server):
    host = server.host
    host.on_top("vlan20", "eno1")
    host.default4 = "default via 10.0.0.1 dev vlan20 proto static\n"
    host.answer("ip", "link", "show", "vlan20")
    host.answer("ip", "link", "show", "vlan20@eno1", code=1)
    for more in ({"remove_vlan": True}, {}):
        r = cleanup(server, interface="eno1", vlan="20", **more)
        assert (r.status_code, r.get_json()["type_to_confirm"]) == (
            409, "vlan20")
    assert changed_something(server) == []


def test_a_cleanup_removes_a_vlan_of_a_test_card(server):
    """The client does this when the VLAN of a device is changed."""
    host = server.host
    host.on_top("vlan30", "ens2f0")
    for words in (("show",), ("set",), ("del",)):
        host.answer("ip", "link", *words)
    r = cleanup(server, interface="ens2f0", vlan="30", remove_vlan=True,
                cleanup_only=True)
    assert (r.status_code, r.get_json()["removed_vlan"]) == (200, "vlan30")
    assert host.ran("del", "vlan30")


def test_a_test_card_can_be_named_by_its_second_name(server):
    server.host.answer("ip", "link", "set")
    server.streams.rows = [{"stream_id": "a", "interface": "ens2f0"}]
    r = post(server, "/api/admin/iface/enp43s0f0/down")
    assert r.get_json()["code"] == "IFACE_DOWN_UNSAFE"      # its stream counts
    server.streams.rows = []
    assert post(server, "/api/admin/iface/enp43s0f0/down").status_code == 200
    assert changed_something(server) == [
        ["ip", "link", "set", "dev", "ens2f0", "down"]]


def test_a_name_that_no_card_has_is_not_the_management_card(server):
    server.host.answer("ip", "link", "set", code=1)
    r = post(server, "/api/admin/iface/nosuch0/down")
    assert r.status_code == 500                 # what `ip` answered
    assert main_name("nosuch0") is None
    assert main_name("enp1s0f0") == main_name("eno1@if7") == "eno1"


def test_the_other_port_of_the_management_card_is_a_test_port(server):
    """mlx4 cards show both ports at one PCI address."""
    server.host.card("eno1d1", "0000:01:00.0", "mlx4_core")
    server.host.answer("ip", "link", "set")
    server.host.answer("ip", "addr", "del")
    assert post(server, "/api/admin/iface/eno1d1/down").status_code == 200
    assert post(server, "/api/admin/interface_ip", {
        "iface": "eno1d1", "action": "remove", "address": "10.7.0.1",
        "prefix_len": 24}).status_code == 200
    # Bind takes the whole device, and the management port with it.
    r = post(server, "/api/dpdk/bind", {"interface": "eno1d1"})
    assert r.get_json()["type_to_confirm"] == "eno1"


@pytest.mark.parametrize("router", ["", RA.format(1, "ens2f0")],
                         ids=["ipv4", "ipv6-router"])
def test_test_cards_work_without_force(server, sys_class_net, router):
    server.host.default6 = router
    server.host.answer("ip", "link", "set")
    server.host.answer("ip", "addr", "del")
    assert post(server, "/api/dpdk/bind",
                {"interface": "ens2f0"}).status_code == 200
    assert post(server, "/api/admin/iface/ens2f0/down").status_code == 200
    assert post(server, "/api/interfaces/ens2f0/admin",
                {"state": "down"}).status_code == 200
    r = post(server, "/api/admin/interface_ip", {
        "iface": "ens2f0", "action": "remove", "address": "10.0.0.6",
        "prefix_len": 24})
    assert r.status_code == 200
    # What a stop of the traffic and a removed device clean up goes by this.
    assert server.srv._server_needs(["ens2f0", "eno1"]) == {"eno1"}


def test_switching_the_management_card_on_is_never_refused(
        server, sys_class_net):
    server.host.answer("ip", "link", "set")
    assert post(server, "/api/interfaces/eno1/admin",
                {"state": "up"}).status_code == 200


# ---- bind ----

def test_a_forced_bind_of_the_management_card_is_not_saved(server):
    typed = {"interface": "eno1", "force": True, "confirm": "eno1"}
    r = post(server, "/api/dpdk/bind", typed)
    assert r.status_code == 200
    assert r.get_json()["persisted"] is False
    assert "reboot gives it back" in r.get_json()["message"]
    assert saved_binds(server) == []
    # Unbind still knows which driver to give it back to.
    post(server, "/api/dpdk/unbind", {"pci": "0000:01:00.0", **typed})
    unbound, = [c for c in server.host.commands if "unbind" in c]
    assert unbound[-2:] == ["--kernel-driver", "tg3"]


def test_an_older_saved_bind_of_the_management_card_goes(server):
    server.srv._dpdk_persist_bind("0000:01:00.0", "vfio-pci", "eno1")
    post(server, "/api/dpdk/bind",
         {"interface": "eno1", "force": True, "confirm": "eno1"})
    assert saved_binds(server) == []


def test_a_normal_bind_is_saved_with_its_driver(server):
    r = post(server, "/api/dpdk/bind", {"interface": "ens2f0"})
    assert r.get_json()["persisted"] is True
    assert saved_binds(server)[0]["original_driver"] == "ice"


def test_forcing_past_no_driver_does_not_skip_the_management_check(server):
    r = post(server, "/api/dpdk/bind", {"interface": "eno1"})
    # Both reasons are in the text, so none comes as a surprise later.
    assert r.get_json()["code"] == "MANAGEMENT_CARD"
    assert "does not support" in r.get_json()["error"]
    r = post(server, "/api/dpdk/bind", {"interface": "eno1", "force": True})
    assert r.status_code == 409


def test_bind_with_a_running_stream_keeps_the_code_clients_know(server):
    server.streams.rows = [{"stream_id": "a", "interface": "ens2f0"}]
    r = post(server, "/api/dpdk/bind", {"interface": "ens2f0"})
    assert (r.status_code, r.get_json()["code"]) == (409, "BIND_UNSAFE")
    assert r.get_json()["streams"] == 1
    r = post(server, "/api/dpdk/bind", {"interface": "ens2f0", "force": True})
    assert r.status_code == 200


# ---- unbind ----

def bound(server, name="ens2f0", pci="0000:2b:00.0"):
    """DPDK owns the card: Linux has no name for it, only our record."""
    server.srv._dpdk_persist_bind(pci, "vfio-pci", name, "ice")
    server.host.bind_to_dpdk(name, pci)


def test_unbind_from_the_page_waits_for_the_streams_on_the_card(server):
    bound(server)
    server.streams.rows = [
        {"stream_id": "a", "interface": "ens2f0"},
        {"stream_id": "b", "interface": "x", "rx_interface": "ens2f0"}]
    r = post(server, "/api/dpdk/unbind", {"pci": "0000:2b:00.0"},
             headers=PAGE)
    answer = r.get_json()
    assert (r.status_code, answer["code"]) == (409, "STREAMS_RUNNING")
    assert answer["streams"] == 2 and "Stop them first" in answer["error"]
    r = post(server, "/api/dpdk/unbind",
             {"pci": "0000:2b:00.0", "force": True}, headers=PAGE)
    assert r.status_code == 200


def test_unbind_from_the_desktop_client_works_as_before(server):
    """It asks its user whether the traffic may stop; it has no force."""
    bound(server)
    server.streams.rows = [{"stream_id": "a", "interface": "ens2f0"}]
    r = post(server, "/api/dpdk/unbind", {
        "interface": None, "pci": "0000:2b:00.0", "kernel_driver": "ice"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["success"] is True and r.get_json()["streams"] == 1


def traffic_program(monkeypatch, stream_id="s", pid=4712):
    from utils import dpdk_orphans
    worker = dpdk_orphans.DpdkWorker(
        pid=pid, role="tx", stream_id=stream_id, bdf="0000:2b:00.0",
        file_prefix=None, etime_seconds=1, cmdline="tx_worker")
    monkeypatch.setattr(dpdk_orphans, "find_dpdk_workers",
                        lambda **_k: [worker])


def test_unbind_sees_traffic_programs_by_pci_address(server, monkeypatch):
    traffic_program(monkeypatch)
    server.streams.rows = [{"stream_id": "s", "interface": "dpdk port 0"}]
    r = post(server, "/api/dpdk/unbind", {"pci": "0000:2b:00.0"},
             headers=PAGE)
    assert r.get_json()["code"] == "STREAMS_RUNNING"
    assert r.get_json()["streams"] == 1
    assert "Stop it first" in r.get_json()["error"]


@pytest.mark.parametrize("stream_id", ["s", None])
def test_a_leftover_traffic_program_is_not_called_a_stream(
        server, monkeypatch, stream_id):
    traffic_program(monkeypatch, stream_id)
    r = post(server, "/api/dpdk/unbind", {"pci": "0000:2b:00.0"},
             headers=PAGE)
    answer = r.get_json()
    assert (r.status_code, answer["code"]) == (409, "STREAMS_RUNNING")
    assert (answer["streams"], answer["leftover_processes"]) == (0, [4712])
    assert "stream is running" not in answer["error"]
    assert "sudo kill -9 4712" in answer["error"]


@pytest.mark.parametrize("action,code", [
    ("down", "IFACE_DOWN_UNSAFE"), ("reset", "IFACE_RESET_UNSAFE")])
def test_a_leftover_traffic_program_is_named_before_a_card_goes_off(
        server, monkeypatch, action, code):
    """As before a bind. Its card is known by the PCI address only."""
    traffic_program(monkeypatch)
    url = f"/api/admin/iface/ens2f0/{action}"
    r = post(server, url)
    answer = r.get_json()
    bind = post(server, "/api/dpdk/bind",
                {"interface": "ens2f0", "pci": "0000:2b:00.0"}).get_json()
    assert (r.status_code, answer["code"]) == (409, code)
    assert "sudo kill -9 4712" in answer["error"]
    for key in ("error", "streams", "leftover_processes", "can_force"):
        assert answer[key] == bind[key]
    assert changed_something(server) == []
    server.host.answer("ip", "link", "set")
    monkeypatch.setattr("time.sleep", lambda _s: None)
    assert post(server, url, {"force": True}).status_code == 200


def test_the_desktop_client_can_end_a_leftover_traffic_program(
        server, monkeypatch):
    from utils import dpdk_orphans
    traffic_program(monkeypatch)
    ended = []
    monkeypatch.setattr(dpdk_orphans, "reap_workers", lambda pids: (
        ended.extend(pids), {"terminated": pids, "killed": [],
                             "failed": []})[1])
    r = post(server, "/api/streams/orphans/reap", {"pids": [4712]})
    assert (r.status_code, ended) == (200, [4712]), r.get_json()
    assert post(server, "/api/streams/orphans/reap",
                {"pids": [1]}).status_code == 400
    assert ended == [4712]


@pytest.mark.parametrize("name", ["bnxt_en; reboot", "--force", "a b", "../x"])
def test_unbind_passes_only_plain_driver_names(server, name):
    bound(server)
    r = post(server, "/api/dpdk/unbind",
             {"pci": "0000:2b:00.0", "kernel_driver": name})
    assert r.status_code == 200
    assert server.host.commands[-1][-1] == "ice"


def test_unbind_says_when_linux_did_not_get_the_card_back(server):
    server.host.answer(
        server.script, "unbind",
        out="Could not return this card. A server reboot is needed.")
    server.host.gives_back = ""
    r = post(server, "/api/dpdk/unbind", {"pci": "0000:2b:00.0"})
    assert (r.status_code, r.get_json()["success"]) == (200, False)
    assert r.get_json()["reboot_needed"] is True
    assert "server reboot" in r.get_json()["message"]


@pytest.mark.parametrize("action", ["bind", "unbind"])
def test_a_failed_bind_or_unbind_names_the_reason(server, action):
    """The page said only "Binding failed"."""
    server.host.answer(
        server.script, action, code=1,
        out="\x1b[0;34m[INFO]\x1b[0m Working on it...\n"
            "\x1b[0;31m[✗]\x1b[0m IOMMU is off on this server.\n")
    r = post(server, f"/api/dpdk/{action}", {"pci": "0000:2b:00.0"})
    assert r.status_code == 500 and r.get_json()["success"] is False
    assert r.get_json()["message"] == "IOMMU is off on this server."


# ---- the bind script must not drop other cards ----

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                      "resources", "dpdk", "dpdk_bind.sh")


def reload_driver(tmp_path, cards, force="0"):
    """Run reload_kernel_driver with rmmod and modprobe replaced."""
    folder = tmp_path / "bus/pci/drivers/bnxt_en"
    folder.mkdir(parents=True)
    for card in cards:
        (folder / card).mkdir()
    with open(SCRIPT) as f:
        text = f.read()
    functions = "\n".join(
        re.search(rf"^{name}\(\) \{{\n.*?^\}}", text, re.S | re.M)[0]
        for name in ("other_cards_on_driver", "reload_kernel_driver"))
    return subprocess.run(
        ["bash", "-c", f"""set -euo pipefail
        log_warning() {{ echo "WARN $*"; }}
        rmmod() {{ echo "rmmod $*"; }}
        modprobe() {{ echo "modprobe $*"; }}
        sleep() {{ :; }}
        {functions}
        reload_kernel_driver bnxt_en 0000:8a:00.0 {force} || echo skipped"""],
        capture_output=True, text=True, timeout=20,
        env={**os.environ, "NETGEN_SYSFS": str(tmp_path)}).stdout


def test_driver_is_not_reloaded_while_other_cards_use_it(tmp_path):
    out = reload_driver(tmp_path, ["0000:8a:00.1"])
    assert "rmmod" not in out and "skipped" in out
    assert "0000:8a:00.1" in out


def test_driver_reload_for_the_only_card_or_with_force(tmp_path):
    out = reload_driver(tmp_path / "a", ["0000:8a:00.0"])
    assert "rmmod bnxt_en" in out and "modprobe bnxt_en" in out
    out = reload_driver(tmp_path / "b", ["0000:8a:00.1"], force="1")
    assert "rmmod bnxt_en" in out


def test_an_upgraded_server_uses_the_script_of_its_own_version(server):
    """A package upgrade leaves /opt/netgen alone; the old script there
    unloaded the driver of every card."""
    srv = server.srv
    with open(server.script, "w") as f:
        f.write('rmmod "$kernel_driver"\n')
    beside = os.path.join(os.path.dirname(server.script), "tx_worker_build")
    open(beside, "w").close()
    srv._ensure_dpdk_bind_script_current()
    with open(srv._resolve_dpdk_bind_script()) as f, open(SCRIPT) as new:
        assert f.read() == new.read()
    assert os.access(server.script, os.X_OK)
    assert os.path.exists(beside)
    assert "_ensure_dpdk_bind_script_current()" in inspect.getsource(srv.main)


def test_a_host_without_the_script_does_not_get_one(server):
    os.unlink(server.script)
    server.srv._ensure_dpdk_bind_script_current()
    assert not os.path.exists(server.script)


def test_the_script_unloads_a_driver_only_through_that_check():
    with open(SCRIPT) as f:
        lines = [x.strip() for x in f if x.strip().startswith("rmmod")]
    assert lines == ['rmmod "$driver" 2>/dev/null || true']


# ---- restart, reboot, upgrade ----

STOPPING = ["/api/system/restart_service", "/api/system/reboot"]


@pytest.mark.parametrize("path", STOPPING)
def test_the_page_is_told_what_a_restart_stops(server, path):
    server.streams.rows = [{"stream_id": str(i)} for i in range(4)]
    server.host.devices = [{}] * 12
    r = post(server, path, headers=PAGE)
    answer = r.get_json()
    assert (r.status_code, answer["code"]) == (409, "STREAMS_RUNNING")
    assert (answer["streams"], answer["devices"]) == (4, 12)
    assert "4 running streams" in answer["error"]
    assert "12 running devices" in answer["error"]
    assert not server.host.commands
    assert post(server, path, {"force": True},
                headers=PAGE).status_code == 200


@pytest.mark.parametrize("path", STOPPING)
def test_the_desktop_client_gets_its_answer_and_the_numbers(server, path):
    server.streams.rows = [{"stream_id": "a"}]
    r = post(server, path, {"delay_s": 5})
    assert r.status_code == 200
    assert r.get_json()["ok"] is True and r.get_json()["delay_s"] == 5
    assert r.get_json()["streams"] == 1


@pytest.mark.parametrize("path", STOPPING)
def test_nothing_running_needs_no_question(server, path):
    assert post(server, path, headers=PAGE).status_code == 200


def install_running(server, kind="dpdk"):
    from types import SimpleNamespace
    server.srv._job_states()[kind].update(
        process=SimpleNamespace(poll=lambda: None), log_path="/x/log",
        started_at="2026-12-23T19:40:00")


@pytest.mark.parametrize("path,body", [
    *((p, {}) for p in STOPPING),
    ("/api/dpdk/bind", {"interface": "ens2f0"}),
    ("/api/dpdk/unbind", {"pci": "0000:2b:00.0"}),
])
def test_an_install_blocks_what_would_break_it(server, path, body):
    install_running(server)
    r = post(server, path, body, headers=PAGE)
    answer = r.get_json()
    assert (r.status_code, answer["code"]) == (409, "BUSY")
    assert answer["error"].startswith("The DPDK install is running.")
    assert not server.host.commands or path.startswith("/api/dpdk")
    assert not server.host.ran(server.script)
    assert post(server, path, {**body, "force": True},
                headers=PAGE).status_code == 200


@pytest.mark.parametrize("path", STOPPING)
def test_the_desktop_client_can_restart_a_server_whose_install_hangs(
        server, path):
    install_running(server)
    r = post(server, path, {"delay_s": 2})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["busy"]["kind"] == "dpdk"
    assert len(server.host.commands) == 1


@pytest.fixture
def no_grub(monkeypatch):
    """Never write the boot settings of the machine that runs the tests."""
    real = os.path.exists
    monkeypatch.setattr(os.path, "exists", lambda p: (
        False if str(p) == "/etc/default/grub" else real(p)))


@pytest.mark.parametrize("prepare,code", [
    (lambda s: install_running(s), "BUSY"),
    (lambda s: s.streams.rows.append({"stream_id": "a"}), "STREAMS_RUNNING"),
])
def test_the_reboot_after_iommu_settings_asks_too(
        server, no_grub, prepare, code):
    prepare(server)
    body = {"enable": True, "cpu_vendor": "intel", "confirm": "REBOOT"}
    r = post(server, "/api/dpdk/iommu", {**body, "reboot": True})
    assert (r.status_code, r.get_json()["code"]) == (409, code)
    # Force goes on, and without a reboot there is nothing to ask.
    for more in ({"reboot": True, "force": True}, {}):
        r = post(server, "/api/dpdk/iommu", {**body, **more})
        assert (r.status_code, "GRUB" in r.get_json()["message"]) == (
            404, True)


def test_a_package_install_from_the_table_counts_as_running(
        server, monkeypatch):
    monkeypatch.setattr(server.srv, "_dep_installed", lambda dep: False)
    during = []

    def script(cmd):
        if "package" not in cmd:
            return False
        for path in ("/api/system/restart_service",
                     "/api/admin/install_dpdk", "/api/admin/install_rdma"):
            r = server.srv.app.test_client().post(
                path, json={}, headers=PAGE, environ_base=CALLER)
            during.append((r.status_code, r.get_json().get("code")))
        return True
    server.host.answers.insert(0, (script, 0, ""))
    post(server, "/api/admin/deps/install", {"name": "lldpd"})
    assert during == [(409, "BUSY")] * 3
    assert server.srv._busy()["kind"] == ""
    assert server.srv._last_install() is None


def test_a_package_install_waits_for_other_installs(server, monkeypatch):
    monkeypatch.setattr(server.srv, "_dep_installed", lambda dep: False)
    install_running(server)
    r = post(server, "/api/admin/deps/install", {"name": "lldpd"})
    assert (r.status_code, r.get_json()["code"]) == (409, "BUSY")
    assert not server.host.ran("install_tool.sh")


@pytest.fixture
def rdma_tools_missing(server, monkeypatch):
    """The package install that the server starts by itself. apt-get asks
    what the server says meanwhile and puts it into the returned list."""
    from utils import system_deps
    during = []

    def apt_get(cmd):
        if cmd[0] == "apt-get":
            r = post(server, "/api/system/restart_service", headers=PAGE)
            during.append((cmd[1], r.status_code, r.get_json().get("code")))
        return cmd[0] == "apt-get"
    server.host.answers.insert(0, (apt_get, 0, ""))
    monkeypatch.setattr(system_deps, "_attempted", False)
    monkeypatch.setattr(system_deps, "last_problem", "")
    monkeypatch.setattr(system_deps, "_is_killed", lambda: False)
    monkeypatch.setattr(system_deps, "_perftest_installed", lambda: False)
    monkeypatch.setattr(system_deps, "_detect_package_manager",
                        lambda: "apt")
    monkeypatch.setattr(system_deps, "_log", lambda *a: None)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    return during


def test_the_package_install_at_the_start_counts_as_running(
        server, rdma_tools_missing):
    from utils.system_deps import ensure_rdma_userspace_installed
    ensure_rdma_userspace_installed(turn=server.srv._package_install_turn)
    # The list of packages, the download and the install.
    assert [d[1:] for d in rdma_tools_missing] == [(409, "BUSY")] * 3
    assert server.srv._busy()["kind"] == ""
    row = server.client.get("/api/admin/actions").get_json()["actions"][-1]
    assert (row["action"], row["target"], row["caller"]) == (
        "install_package", "RDMA tools", "this server")
    source = inspect.getsource(server.srv.main)
    assert "(turn=_package_install_turn)" in source


def test_the_package_install_at_the_start_waits_for_its_turn(
        server, rdma_tools_missing, monkeypatch):
    """An install that outlived a restart still holds the package lock."""
    from utils.system_deps import ensure_rdma_userspace_installed
    srv, waits = server.srv, []
    install_running(server)

    def sleep(seconds):
        waits.append(seconds)
        assert not rdma_tools_missing
        if len(waits) == 3:
            srv._job_states()["dpdk"].update(process=None)
    monkeypatch.setattr(srv.time, "sleep", sleep)
    ensure_rdma_userspace_installed(turn=srv._package_install_turn)
    assert len(waits) == 3 and len(rdma_tools_missing) == 3


def test_the_package_install_at_the_start_gives_up_in_the_end(
        server, rdma_tools_missing):
    from functools import partial
    from utils.system_deps import ensure_rdma_userspace_installed
    install_running(server)
    ensure_rdma_userspace_installed(
        turn=partial(server.srv._package_install_turn, wait=0))
    assert not rdma_tools_missing
    assert server.srv._busy()["kind"] == "dpdk"


def test_only_one_install_at_a_time(server):
    install_running(server, "rdma")
    r = post(server, "/api/admin/install_dpdk", {"force": True})
    assert (r.status_code, r.get_json()["code"]) == (409, "BUSY")
    assert r.get_json()["rdma_log_path"] == "/x/log"
    r = post(server, "/api/admin/install_rdma")
    assert "already running" in r.get_json()["error"]
    assert r.get_json()["log_path"] == "/x/log"


# ---- installs and upgrades: what the server knows about them ----

def test_an_unknown_unit_is_not_a_success(server):
    # systemd answers 0 for a unit it has forgotten.
    server.host.answer("systemctl", "is-active", code=3, out="inactive\n")
    server.host.answer("systemctl", "show",
                       out="ExecMainStatus=0\nLoadState=not-found\n")
    assert server.srv._systemd_unit_state("x.service") == (False, None)
    server.host.answer("systemctl", "show",
                       out="ExecMainStatus=3\nLoadState=loaded\n")
    assert server.srv._systemd_unit_state("x.service") == (False, 3)


def test_an_upgrade_counts_as_running_while_its_unit_runs(server):
    from types import SimpleNamespace
    # The launcher itself ends at once.
    server.srv._ADMIN_UPGRADE_STATE.update(
        process=SimpleNamespace(poll=lambda: 0), systemd_unit="u.service",
        started_at="2026-12-23T19:40:00")
    server.host.answer("systemctl", "is-active", out="active\n")
    assert server.srv._busy()["kind"] == "upgrade"
    r = server.client.post("/api/admin/upgrade_wheel", data={
        "wheel": (io.BytesIO(b"x"), "ostg_trafficgen-1-py3-none-any.whl")})
    assert (r.status_code, r.get_json()["code"]) == (409, "BUSY")


@pytest.mark.parametrize("log,code", [
    ("Successfully installed ostg-trafficgen-1\n"
     "[INFO] netgen-server upgrade complete.\n", 0),
    ("Successfully installed ostg-trafficgen-1\n"
     "[ERROR] Post-upgrade import check failed:\n", 1),
    ("Successfully installed ostg-trafficgen-1\n", 0),
    ("still going\n", None),
])
def test_upgrade_result_from_its_log(server, tmp_path, log, code):
    path = tmp_path / "log"
    path.write_text(log)
    assert server.srv._infer_upgrade_rc_from_log(str(path)) == code


def test_a_finished_install_is_known_after_a_server_restart(
        server, tmp_path):
    srv = server.srv
    log = tmp_path / "log"
    log.write_text("  Step 5: Building DPDK\nninja: failed\n")
    code = tmp_path / "code"
    srv._install_started("dpdk", None, str(log), "netgen-x.service",
                         str(code))
    for state in srv._job_states().values():        # the new process
        state.update({k: None for k in state})
    srv._install_state_load()
    server.host.answer("systemctl", "is-active", out="active\n")
    assert srv._busy()["text"] == "The DPDK install is running."
    assert srv._last_install() is None

    code.write_text("1\n")
    server.host.answer("systemctl", "is-active", out="inactive\n")
    server.host.answer("systemctl", "show",
                       out="ExecMainStatus=0\nLoadState=not-found\n")
    assert srv._busy()["kind"] == ""
    last = srv._last_install()
    assert (last["kind"], last["ok"]) == ("dpdk", False)
    assert "failed at step 5 (Building DPDK)" in last["text"]
    assert last["log_path"] == str(log)
    answer = server.client.get("/api/admin/install_dpdk/log").get_json()
    assert (answer["running"], answer["return_code"]) == (False, 1)


def test_a_dpdk_install_that_needs_a_reboot_worked(server):
    server.srv._ADMIN_INSTALL_STATE.update(
        started_at="2026-12-23T19:40:00", finished_at="2026-12-23T19:58:00",
        return_code=75)
    last = server.srv._last_install()
    assert last["ok"] is True and "reboot is needed" in last["text"]
    assert last["started"].startswith("2026-12-23T19:40:00")


def test_health_knows_an_install_that_outlived_the_server(server):
    """After a server restart there is no process, only the unit."""
    server.host.answer("systemctl", "is-active", out="active\n")
    for kind, field in (("dpdk", "install_running"),
                        ("rdma", "rdma_install_running"),
                        ("upgrade", "upgrade_running")):
        answer = server.client.get("/api/admin/health").get_json()
        assert answer[field] is False
        server.srv._job_states()[kind].update(
            systemd_unit="u.service", log_path="/x/log",
            started_at="2026-12-23T19:40:00")
        answer = server.client.get("/api/admin/health").get_json()
        assert answer[field] is True
        assert server.srv._busy(kind)["kind"] == kind


def test_forcing_a_new_install_ends_the_old_script(tmp_path, monkeypatch):
    """Without systemd the script runs below a shell; stopping only that
    shell left the script and its apt-get running."""
    import run_tgen_server as srv       # without the pretend host: runs sh
    steps = tmp_path / "steps"
    script = tmp_path / "install.sh"
    script.write_text(f"for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do\n"
                      f"  echo $i >> {steps}; sleep 0.2\ndone\n")
    proc = subprocess.Popen(
        srv._keep_exit_code(["bash", str(script)], str(tmp_path / "code")),
        start_new_session=True)
    monkeypatch.setattr(srv, "_ADMIN_INSTALL_STATE", {"process": proc})
    until = time.monotonic() + 5
    while not steps.exists() and time.monotonic() < until:
        time.sleep(0.02)
    srv._stop_install("dpdk")
    done = steps.read_text()
    time.sleep(0.6)
    assert steps.read_text() == done
    assert srv._job_result("dpdk")[0] is False


def test_the_exit_code_is_kept_for_later(tmp_path):
    import run_tgen_server as srv       # without the pretend host: runs sh
    path = str(tmp_path / "code")
    r = subprocess.run(srv._keep_exit_code(["sh", "-c", "exit 7"], path))
    assert r.returncode == 7
    assert srv._read_exit_code(path) == 7


def test_a_restarted_server_remembers_who_restarts_it(server):
    """Without the mode it took a finished tarball upgrade for a plain
    one and restarted a second time."""
    srv = server.srv
    srv._ADMIN_UPGRADE_STATE["upgrade_mode"] = "tarball:netgen-upgrade"
    srv._admin_upgrade_persist()
    srv._ADMIN_UPGRADE_STATE["upgrade_mode"] = None
    srv._admin_upgrade_load()
    assert srv._ADMIN_UPGRADE_STATE["upgrade_mode"] == "tarball:netgen-upgrade"


# ---- upload ----

def wheel():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("ostg_trafficgen-1.dist-info/METADATA",
                   "Name: ostg-trafficgen\n")
    data.seek(0)
    return data


def upload(server, **kw):
    return server.client.post(
        "/api/admin/upgrade_wheel", environ_base=CALLER, data={
            "wheel": (wheel(), "ostg_trafficgen-1-py3-none-any.whl"),
            **kw.pop("form", {})}, **kw)


def test_uploads_go_to_a_private_new_folder(server, monkeypatch):
    folders = []
    for _ in range(2):
        server.srv._ADMIN_UPGRADE_STATE.update(process=None,
                                               systemd_unit=None)
        r = upload(server)
        assert r.status_code == 200, r.get_json()
        assert len(r.get_json()["sha256"]) == 64
        path = server.srv._ADMIN_UPGRADE_STATE["wheel_path"]
        folders.append(os.path.dirname(path))
        assert os.path.isfile(path)
        assert stat.S_IMODE(os.stat(folders[-1]).st_mode) == 0o700
    base = server.srv._UPGRADE_UPLOAD_DIR
    assert stat.S_IMODE(os.stat(base).st_mode) == 0o700
    assert folders[0] != folders[1]
    assert os.listdir(base) == [os.path.basename(folders[1])]
    assert not server.srv._UPGRADE_UPLOAD_DIR.startswith("/tmp/netgen")


def packages(server):
    return os.listdir(server.srv._UPGRADE_UPLOAD_DIR)


def test_a_slow_upload_leaves_the_running_upgrade_its_package(
        server, monkeypatch):
    """Upload B begins, upload A starts its upgrade, then B is complete."""
    srv, real, first = server.srv, server.srv._refuse_stop, []

    def then_a_overtakes(*args, **kw):
        answer = real(*args, **kw)
        if not first:
            first.append(None)
            first[0] = srv.app.test_client().post(
                "/api/admin/upgrade_wheel", environ_base=CALLER, data={
                    "wheel": (wheel(), "ostg_trafficgen-1-py3-none-any.whl")})
            with open(srv._ADMIN_UPGRADE_STATE["log_path"], "ab") as log:
                log.write(b"A's own line\n")
        return answer
    monkeypatch.setattr(srv, "_refuse_stop", then_a_overtakes)
    b = upload(server, headers=PAGE, form={"force": "true"})
    assert (first[0].status_code, b.status_code) == (200, 409)
    assert "already in progress" in b.get_json()["error"]
    package = srv._ADMIN_UPGRADE_STATE["wheel_path"]
    assert os.path.isfile(package)
    with open(srv._ADMIN_UPGRADE_STATE["log_path"]) as log:
        assert "A's own line" in log.read()
    assert packages(server) == [os.path.basename(os.path.dirname(package))]


def test_an_upgrade_leaves_uploads_that_are_still_checked(server):
    other = server.srv._new_upgrade_dir()
    assert upload(server).status_code == 200
    assert os.path.isdir(other)


def test_a_refused_package_does_not_stay(server):
    r = server.client.post("/api/admin/upgrade_wheel", data={
        "wheel": (io.BytesIO(b"x"), "ostg_trafficgen-1-py3-none-any.whl")})
    assert r.status_code == 400
    assert packages(server) == []


def test_a_package_that_was_cut_off_or_damaged(server):
    """pip would find out after it removed the version that runs."""
    whole = wheel().getvalue()
    at = whole.index(b"ostg-trafficgen")
    for data in (whole[:-30], whole[:at] + b"X" + whole[at + 1:]):
        r = server.client.post("/api/admin/upgrade_wheel", data={
            "wheel": (io.BytesIO(data), "ostg_trafficgen-1-py3-none-any.whl")})
        assert r.status_code == 400
        assert "not a complete netgen package" in r.get_json()["error"]
        assert r.get_json()["error"].endswith("Download it again.")
    assert packages(server) == [] and server.host.commands == []


# ---- the first moments of an upgrade ----

@pytest.fixture
def upgrade(server, monkeypatch):
    """A server with systemd-run, before systemd knows the new unit."""
    from types import SimpleNamespace
    launcher = SimpleNamespace(pid=1, code=None)
    launcher.poll = lambda: launcher.code
    monkeypatch.setattr(server.srv, "_systemd_run_available",
                        lambda: "systemd-run")
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **_k: (
        server.host.commands.append(cmd), launcher)[1])
    server.host.answer("systemctl", "is-active", code=3, out="inactive\n")
    server.host.answer("systemctl", "show",
                       out="ExecMainStatus=0\nLoadState=not-found\n")
    return launcher


def upgrade_log(server):
    return server.client.get("/api/admin/upgrade_wheel/log").get_json()


@pytest.mark.parametrize("launcher_code", [None, 0])
def test_an_upgrade_that_was_just_started_is_running(
        server, upgrade, launcher_code):
    assert upload(server).status_code == 200
    upgrade.code = launcher_code
    answer = upgrade_log(server)
    assert (answer["running"], answer["return_code"]) == (True, None)
    assert answer["finished_at"] is None
    assert upload(server).status_code == 409
    assert len(server.host.ran("systemd-run")) == 1


def test_the_result_of_an_upgrade_is_reported_at_once(server, upgrade):
    upload(server)
    upgrade.code = 0
    with open(server.srv._ADMIN_UPGRADE_STATE["log_path"], "a") as log:
        log.write("[INFO] netgen-server upgrade complete.\n")
    answer = upgrade_log(server)
    assert (answer["running"], answer["return_code"]) == (False, 0)


@pytest.mark.parametrize("line, code, reason", [
    ("[INFO] NETGEN-RESULT upgrade=failed  reason=No space left.", 1, "No space left."),
    ("[INFO] NETGEN-RESULT upgrade=ok  reason=DPDK was not updated.", 0, "DPDK was not updated."),
    ("[INFO] NETGEN-RESULT upgrade=ok  reason=", 0, ""),
    ("", 1, ""),       # a netgen-upgrade from before
])
def test_an_upgrade_gives_its_reason(server, upgrade, line, code, reason):
    upload(server)
    log = server.srv._ADMIN_UPGRADE_STATE["log_path"]
    with open(log, "a") as f:
        f.write(line + "\n")
    assert upgrade_log(server)["reason"] == ""       # it still runs
    upgrade.code = 0
    with open(log, "a") as f:
        f.write("[ERROR] x\n" if code else "[INFO] netgen-server upgrade complete.\n")
    answer = upgrade_log(server)
    assert (answer["return_code"], answer["reason"]) == (code, reason)


def finish(server, upgrade):
    """The package is installed; systemd forgot the unit."""
    upgrade.code = 0
    with open(server.srv._ADMIN_UPGRADE_STATE["log_path"], "a") as log:
        log.write("Successfully installed ostg-trafficgen-1\n")


def restarts(server):
    return server.host.ran("systemctl restart netgen-server")


def test_reading_the_log_does_not_restart_the_server(server, upgrade):
    """Any website can make a browser read it."""
    upload(server)
    finish(server, upgrade)
    for _ in range(2):
        answer = upgrade_log(server)
        assert (answer["running"], answer["return_code"],
                answer["restart_scheduled"]) == (False, 0, True)
        assert answer["finished_at"]
    assert restarts(server) == []


def test_the_new_version_starts_without_anybody_reading_the_log(
        server, upgrade):
    """The restart came only when a client asked for the log."""
    upload(server)
    assert server.srv._note_upgrade_end() is False
    assert restarts(server) == []
    finish(server, upgrade)
    server.watch_upgrade()
    until = time.monotonic() + 5
    while not restarts(server) and time.monotonic() < until:
        time.sleep(0.01)
    assert server.srv._note_upgrade_end() is True
    assert len(restarts(server)) == 1
    with open(server.srv._ADMIN_UPGRADE_STATE_FILE) as f:
        saved = json.load(f)
    assert (saved["return_code"], saved["restart_scheduled"]) == (0, True)
    assert saved["finished_at"]


@pytest.mark.parametrize("why", ["helper", "new", "failed"])
def test_no_restart_that_is_not_needed(server, upgrade, monkeypatch, why):
    srv = server.srv
    upload(server)
    finish(server, upgrade)
    if why == "helper":         # it restarts the server itself
        srv._ADMIN_UPGRADE_STATE["upgrade_mode"] = "tarball:netgen-upgrade"
    elif why == "new":          # started after the upgrade had ended
        monkeypatch.setattr(srv, "_PROCESS_STARTED", time.time() + 5)
    else:
        with open(srv._ADMIN_UPGRADE_STATE["log_path"], "w") as log:
            log.write("ERROR: no space left\n")
        upgrade.code = 1
    assert srv._note_upgrade_end() is True
    assert restarts(server) == []
    answer = upgrade_log(server)
    assert (answer["return_code"], answer["restart_scheduled"]) == (
        (1, False) if why == "failed" else (0, True))


def test_without_an_upgrade_nothing_is_waited_for(server):
    assert server.srv._note_upgrade_end() is True
    assert not (server.state / "upgrade-state.json").exists()


def test_an_upgrade_that_could_not_be_started_failed(server, upgrade):
    upload(server)
    upgrade.code = 1
    answer = upgrade_log(server)
    assert (answer["running"], answer["return_code"]) == (False, 1)


def test_an_unknown_upgrade_does_not_run_forever(server, upgrade):
    upload(server)
    upgrade.code = 0
    server.srv._ADMIN_UPGRADE_STATE["started_at"] = "2026-12-23T19:40:00"
    answer = upgrade_log(server)
    assert (answer["running"], answer["return_code"]) == (False, None)
    assert upload(server).status_code == 200


def test_upload_from_the_page_asks_before_it_stops_streams(server):
    server.streams.rows = [{"stream_id": "a"}]
    r = upload(server, headers=PAGE)
    assert (r.status_code, r.get_json()["code"]) == (409, "STREAMS_RUNNING")
    assert upload(server, headers=PAGE,
                  form={"force": "true"}).status_code == 200


def test_a_client_that_can_ask_its_user_is_told_what_runs(server):
    server.streams.rows = [{"stream_id": "a"}]
    r = upload(server, form={"ask": "1"})
    assert (r.status_code, r.get_json()["can_force"]) == (409, True)
    assert upload(server, form={"force": "1"}).status_code == 200


def test_a_client_that_can_ask_need_not_ask_for_devices(server):
    """They go on during an upgrade."""
    server.host.devices = [{}] * 2
    assert upload(server, form={"ask": "1"}).status_code == 200


def test_a_client_that_can_ask_is_told_what_happens_to_both(server):
    server.host.devices, server.streams.rows = [{}] * 2, [{"stream_id": "a"}]
    r = upload(server, form={"ask": "1"})
    assert r.status_code == 409 and "2 running devices" in r.get_json()["error"]


def test_upload_from_an_older_client_works_as_before(server):
    server.streams.rows = [{"stream_id": "a"}]
    r = upload(server)
    assert r.status_code == 200 and r.get_json()["ok"] is True
    assert r.get_json()["streams"] == 1
