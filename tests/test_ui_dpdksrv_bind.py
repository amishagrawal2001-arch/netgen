"""What a card loses when DPDK takes it: the server says it before, and says
what is not back afterwards."""
import os
import subprocess
import time
from types import SimpleNamespace

import pytest

from tests.admin_console_host import saved_binds, server  # noqa: F401
from utils import rdma_perf

CARD = "0000:2b:00.0"        # ens2f0
CALLER = {"REMOTE_ADDR": "10.9.9.9"}


def post(server, path, **body):
    r = server.client.post(path, json=body, environ_base=CALLER)
    return r.status_code, r.get_json()


def bind(server, **more):
    return post(server, "/api/dpdk/bind", interface="ens2f0", pci=CARD, **more)


def unbind(server, **more):
    return post(server, "/api/dpdk/unbind", pci=CARD, **more)


def bond(host):
    host.on_top("bond1", "ens2f0", kind="bond")
    host.addresses["10.6.0.5/24"] = "bond1"


def vlan(host):
    host.on_top("vlan104", "ens2f0", kind="vlan")
    host.addresses["10.4.0.1/24"] = "vlan104"


def bridged_vlan(host):
    host.on_top("vlan104", "ens2f0", kind="vlan")
    host.on_top("br0", "vlan104", kind="bridge")
    host.addresses["10.4.0.1/24"] = "br0"


def ipv6(host):
    host.addresses["2001:db8:33::5/64"] = "ens2f0"


def bridge(host):
    host.on_top("br0", "ens2f0", kind="bridge")


def route(host):
    host.table = "198.51.100.0/24 via 10.6.0.1 dev ens2f0 proto static \n"


def unnumbered(host):
    """BGP unnumbered: the address is on lo."""
    host.table = "203.0.113.0/24 via inet6 fe80::9 dev ens2f0 proto bgp \n"


def over_two_cards(host):
    host.table = ("2001:db8:9::/64 proto static metric 1024 pref medium\\"
                  "\tnexthop via fe80::8 dev eno1 weight 1 \\"
                  "\tnexthop via fe80::9 dev ens2f0 weight 1 \n")


def many_routes(host):
    host.table = "".join(f"10.70.{n}.0/24 dev ens2f0 \n" for n in range(200))


@pytest.mark.parametrize("prepare, used", [
    (bond, "member of the bond bond1 (10.6.0.5/24)"),
    (vlan, "VLAN vlan104 (10.4.0.1/24)"),
    (bridged_vlan, "VLAN vlan104 (10.4.0.1/24)"),
    (ipv6, "address 2001:db8:33::5/64"),
    (bridge, "port of the bridge br0"),
    (route, "route 198.51.100.0/24 via 10.6.0.1"),
    (unnumbered, "route 203.0.113.0/24 via fe80::9"),
    (over_two_cards, "route 2001:db8:9::/64 via fe80::8"),
    (many_routes, "200 routes"),
])
def test_a_card_in_use_is_not_taken_without_a_question(server, prepare, used):
    prepare(server.host)
    code, answer = bind(server)
    # Released clients offer to go on for this code.
    assert (code, answer["code"], answer["can_force"]) == (
        409, "BIND_UNSAFE", True)
    assert answer["in_use"] == [used]
    assert f"ens2f0 is in use: {used}." in answer["error"]
    assert not server.host.ran(server.script)

    code, answer = bind(server, force=True)
    assert (code, answer["success"]) == (200, True)
    # The server has asked, so the script does not look again.
    assert "--checked" in server.host.ran(server.script)[-1]
    server.host.bind_to_dpdk("ens2f0", CARD)
    code, answer = unbind(server)
    assert answer["had"] == [used] and used in answer["message"]
    # Said once. A later unbind has nothing to do with it.
    assert "had" not in server.srv._load_bind_history()[CARD]


def test_what_every_card_has_is_no_reason(server):
    server.host.addresses["fe80::1/64"] = "ens2f0"
    server.host.table = (
        "fe80::/64 dev ens2f0 proto kernel metric 256 pref medium\n"
        "2001:db8:7::/64 dev ens2f0 proto ra metric 100 pref medium\n"
        "10.7.0.0/24 dev ens2f0 proto kernel scope link src 10.7.0.1 \n"
        "10.8.0.0/24 via 10.0.0.1 dev eno1 proto static \n")
    server.host.addresses["10.0.0.7/24"] = "eno1"
    assert bind(server)[0] == 200


def with_linux_again(server, prepare=lambda host: None):
    """A card with an MTU and two addresses goes to DPDK and comes back."""
    host = server.host
    (host.net / "ens2f0/mtu").write_text("9000\n")
    assert bind(server, force=True)[0] == 200
    for address in [a for a, card in host.addresses.items() if card == "ens2f0"]:
        del host.addresses[address]
    kernel = host.give
    host.bind_to_dpdk("ens2f0", CARD)

    def give(pci, driver):
        kernel(pci, driver)
        if driver == "ice":
            host.give = kernel
            host.card("ens2f0", CARD, "ice")
            (host.net / "ens2f0/mtu").write_text("1500\n")
    host.give = give
    prepare(host)
    return unbind(server)[1]


def test_another_mtu_is_no_reason_and_comes_back(server):
    """It was lost: jumbo frames did not come through any more."""
    answer = with_linux_again(server)
    assert (answer["set_up_again"], answer["had"]) == (["MTU 9000"], [])
    assert (server.host.net / "ens2f0/mtu").read_text() == "9000\n"
    assert "Set up again: MTU 9000" in answer["message"]


def test_the_addresses_come_back(server):
    server.host.addresses.update({"10.6.0.9/24": "ens2f0", "2001:db8:33::5/64": "ens2f0"})
    answer = with_linux_again(server)
    assert answer["had"] == []
    assert answer["set_up_again"] == ["address 10.6.0.9/24", "address 2001:db8:33::5/64", "MTU 9000"]
    assert server.host.addresses["10.6.0.9/24"] == "ens2f0"


@pytest.mark.parametrize("prepare", [
    lambda host: host.addresses.update({"10.6.0.9/16": "eno1"}),
    lambda host: host.devices.append({"status": "Stopped", "ipv4_address": "10.6.0.9"}),
], ids=["another card", "a device"])
def test_an_address_that_someone_else_has_now_does_not_come_back(server, prepare):
    server.host.addresses["10.6.0.9/24"] = "ens2f0"
    answer = with_linux_again(server, prepare)
    assert (answer["set_up_again"], answer["had"]) == (["MTU 9000"], ["address 10.6.0.9/24"])


def test_an_address_from_dhcp_does_not_come_back(server, monkeypatch):
    host, run = server.host, server.host.run
    host.addresses["10.6.0.9/24"] = "ens2f0"

    def dynamic(cmd, **kw):
        done = run(cmd, **kw)
        done.stdout = done.stdout.replace("inet 10.6.0.9/24 brd x scope global",
                                          "inet 10.6.0.9/24 brd x scope global dynamic")
        return done
    monkeypatch.setattr(subprocess, "run", dynamic)
    answer = with_linux_again(server)
    assert answer["had"] == ["address 10.6.0.9/24 (dynamic)"]
    assert not [cmd for cmd in host.commands if cmd[:3] == ["ip", "addr", "add"]]


@pytest.mark.parametrize("vlan_too", [True, False])
def test_what_linux_sets_up_again_itself_is_not_named(
        server, monkeypatch, vlan_too):
    """What is in the network settings of the server is back in a moment."""
    host = server.host
    vlan(host)
    route(host)
    host.addresses["10.6.0.9/24"] = "ens2f0"
    (host.net / "ens2f0/mtu").write_text("9000\n")
    assert bind(server, force=True)[0] == 200
    host.bind_to_dpdk("ens2f0", CARD)
    waited = []

    def a_moment(_seconds):
        waited.append(1)
        if len(waited) == 2:
            host.card("ens2f0", CARD, "ice")
            (host.net / "ens2f0/mtu").write_text("9000\n")
        if len(waited) == 3 and vlan_too:
            (host.net / "ens2f0/upper_vlan104").mkdir()
        assert len(waited) < 100
    clock = iter(range(1000))
    monkeypatch.setattr(server.srv, "_SET_UP_WAIT", 10)
    monkeypatch.setattr(server.srv, "time", type("Clock", (), {
        "sleep": staticmethod(a_moment), "time": time.time,
        "monotonic": staticmethod(lambda: next(clock))}))
    code, answer = unbind(server)
    assert (code, answer["success"]) == (200, True)
    left = [] if vlan_too else ["VLAN vlan104 (10.4.0.1/24)"]
    assert answer["had"] == left
    assert ("Not set up again: VLAN vlan104" in answer["message"]) == bool(left)
    assert "10.6.0.9" not in answer["message"]


def test_what_cannot_be_read_is_asked(server):
    server.host.answer("ip", "-o", "addr", "show", code=1, err="broken")
    server.host.default4 = "default via 10.0.0.1 dev eno1 proto static\n"
    code, answer = bind(server)
    assert (code, answer["can_force"]) == (409, True)
    assert "could not check" in answer["error"]
    assert not server.host.ran(server.script)


@pytest.mark.parametrize("device", [
    {"interface": "ens2f0"},
    {"interface": "vlan104@ens2f0"},
    {"interface": "vlan104"},
    {"interface": "vlan104", "server_interface": "TG 0 - Port: ens2f0"},
])
def test_running_devices_keep_the_card(server, device):
    vlan(server.host)
    server.host.addresses.clear()
    server.host.addresses["10.0.0.5/24"] = "eno1"
    server.host.devices = [
        {"device_id": n, "status": "Running", **device} for n in "ab"] + [
        {"device_id": "c", "status": "Running", "interface": "ens2f01"}]
    code, answer = bind(server)
    assert (code, answer["code"], answer["devices"]) == (409, "BIND_UNSAFE", 2)
    assert "2 devices run on ens2f0. Stop or move them first." in answer["error"]
    assert not server.host.ran(server.script)
    assert bind(server, force=True)[0] == 200


def test_stopped_devices_do_not(server):
    server.host.devices = [
        {"device_id": "a", "status": "Stopped", "interface": "ens2f0"}]
    assert bind(server)[0] == 200


# ---- RDMA tests go by the name of the RDMA device ----

@pytest.fixture
def rdma(server, monkeypatch, tmp_path):
    """bnxt_re0 is the RDMA side of ens2f0; its jobs are in the list."""
    folder = tmp_path / "infiniband/bnxt_re0"
    folder.mkdir(parents=True)
    (folder / "device").symlink_to(server.host.pci / CARD)
    monkeypatch.setattr(rdma_perf, "_IB_SYSFS_ROOT",
                        str(tmp_path / "infiniband"))
    jobs = {}
    monkeypatch.setattr(rdma_perf, "_jobs", jobs)
    return jobs


def job(role, running=True, stream_id=""):
    return {role: SimpleNamespace(
        job_id=f"job-{role}", role=role, device="bnxt_re0", test="send_bw",
        note="", stream_id=stream_id, finished_at=None if running else 1.0)}


def test_the_sender_of_an_rdma_test_keeps_the_card(server, rdma):
    server.streams.rows = [{"stream_id": "s", "interface": "bnxt_re0",
                            "rx_interface": "bnxt_re0"}]
    rdma.update(job("client", stream_id="s"))
    code, answer = bind(server)
    assert (code, answer["streams"]) == (409, 1)     # one test, not two
    assert not server.host.ran(server.script)


def test_the_receiver_of_an_rdma_test_keeps_the_card(server, rdma):
    rdma.update(job("server"))
    code, answer = bind(server)
    assert (code, answer["streams"]) == (409, 1)
    assert not server.host.ran(server.script)


def test_a_finished_rdma_test_does_not(server, rdma):
    rdma.update(job("server", running=False))
    assert bind(server)[0] == 200


# ---- a bind or unbind that does not end ----

def slow(server, *commands):
    """These commands of the script run into the time limit."""
    real = server.host.run

    def run(cmd, **more):
        if cmd[1:2] and cmd[1] in commands:
            server.host.commands.append(cmd)
            raise subprocess.TimeoutExpired(cmd, more.get("timeout"))
        return real(cmd, **more)
    subprocess.run = run        # the fixture puts the real one back


@pytest.mark.parametrize("left_with", ["", "vfio-pci", "ice"])
def test_a_bind_that_does_not_end_gives_the_card_back(server, left_with):
    slow(server, "bind")
    server.host.bind_to_dpdk("ens2f0", CARD) if left_with != "ice" else None
    server.srv._save_bind_history({CARD: {"name": "ens2f0",
                                          "kernel_driver": "ice"}})
    server.host.give(CARD, left_with)
    code, answer = bind(server)
    assert (code, answer["success"]) == (500, False)
    assert "Command" not in answer["message"]
    assert "ens2f0 is with Linux (driver ice)." in answer["message"]
    assert (server.host.pci / CARD / "driver").resolve().name == "ice"
    back = server.host.ran(server.script, "unbind")
    assert [c[1:] for c in back] == ([] if left_with == "ice" else [
        ["unbind", CARD, "--kernel-driver", "ice"]])
    assert saved_binds(server) == []


def test_a_stopped_bind_says_what_is_gone(server):
    slow(server, "bind")
    route(server.host)
    server.host.addresses["10.6.0.9/24"] = "ens2f0"
    real = subprocess.run

    def run(cmd, **more):
        if cmd[1:2] == ["bind"]:
            server.host.bind_to_dpdk("ens2f0", CARD)
            server.host.give(CARD, "")
            subprocess.run = real
        return real(cmd, **more)
    subprocess.run = run
    code, answer = bind(server, force=True)
    assert code == 500
    assert answer["message"].endswith(
        "ens2f0 is with Linux (driver ice). Not set up again: address "
        "10.6.0.9/24, route 198.51.100.0/24 via 10.6.0.1.")


@pytest.mark.parametrize("listens", [True, False])
def test_the_script_can_give_the_card_back_before_it_is_ended(
        tmp_path, listens):
    """It has a trap for that, which runs when `sleep` has ended too."""
    import run_tgen_server as srv
    script = tmp_path / "dpdk_bind.sh"
    script.write_text(f"""#!/bin/bash
trap '{f'echo back > {tmp_path}/said; exit 1' if listens else ''}' TERM
echo $$ > {tmp_path}/pid
while :; do sleep 30; done
""")
    script.chmod(0o755)
    start = time.monotonic()
    # On a busy computer bash takes its time, to start and for its trap.
    assert srv._run_bind_script([str(script), "bind"], 5, to_end=10 if listens else 1) is None
    assert time.monotonic() - start < 20
    assert (tmp_path / "said").exists() == listens
    with pytest.raises(ProcessLookupError):
        os.killpg(int((tmp_path / "pid").read_text()), 0)


def test_the_script_says_how_it_ended(tmp_path):
    import run_tgen_server as srv
    done = srv._run_bind_script(
        ["sh", "-c", "echo out; echo err >&2; exit 3"], 20)
    assert (done.returncode, done.stdout, done.stderr) == (3, "out\n", "err\n")


def test_a_bind_that_can_not_be_undone_says_so(server):
    slow(server, "bind", "unbind")
    server.srv._save_bind_history({CARD: {"name": "ens2f0"}})
    server.host.bind_to_dpdk("ens2f0", CARD)
    server.host.give(CARD, "")
    code, answer = bind(server)
    assert code == 500 and "has no driver now" in answer["message"]
    assert "Command" not in answer["message"]


def test_an_unbind_that_does_not_end_says_so_in_words(server):
    server.host.bind_to_dpdk("ens2f0", CARD)
    slow(server, "unbind")
    code, answer = unbind(server)
    assert (code, answer["success"]) == (500, False)
    assert "longer than 60 seconds" in answer["message"]
    assert "Command" not in answer["message"]


# ---- an unbind after which Linux does not have the card ----

def test_a_card_without_a_driver_is_not_back(server):
    bind(server)
    server.host.bind_to_dpdk("ens2f0", CARD)
    server.host.gives_back = ""
    code, answer = unbind(server)
    assert (code, answer["success"], answer["reboot_needed"]) == (
        200, False, False)
    assert "ens2f0" in answer["message"] and "no driver" in answer["message"]
    assert saved_binds(server) == []     # a reboot gives it to Linux

    # Name and driver are still known for the second try.
    server.host.gives_back = "ice"
    code, answer = unbind(server)
    assert (code, answer["success"]) == (200, True)
    assert server.host.ran(server.script, "unbind")[-1][-2:] == [
        "--kernel-driver", "ice"]


def test_a_card_that_dpdk_keeps_is_not_free(server):
    server.host.bind_to_dpdk("ens2f0", CARD)
    server.host.gives_back = "vfio-pci"
    code, answer = unbind(server)
    assert (code, answer["success"]) == (500, False)
    assert "DPDK still has" in answer["message"]


# ---- the other half of an IOMMU group ----

def test_the_answer_names_the_neighbour_of_the_card(server):
    server.host.answer(server.script, "bind", out=(
        "\x1b[1;33m[!]\x1b[0m Could not set driver_override\n"
        "\x1b[1;33m[!]\x1b[0m In the same IOMMU group and still with Linux: "
        "ens2f1 (ice). DPDK can use it later\n"))
    code, answer = bind(server)
    assert (code, answer["success"]) == (200, True)
    assert answer["warning"].startswith("In the same IOMMU group and still "
                                        "with Linux: ens2f1 (ice).")
    server.host.answer(server.script, "bind", out="done")
    assert bind(server)[1]["warning"] == ""
