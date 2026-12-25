"""Test addresses for RDMA on the server: which ones are refused, two tests
that use the same one, what is put back, and what a crash leaves behind."""
import json
import subprocess
from pathlib import Path

import pytest

from utils import rdma_perf, rdma_test_ifaces as test_ips

A, B = "ens1f0np0", "ens1f1np1"
FIRST, SECOND = "10.142.0.1/24", "10.143.0.1/24"


class Linux:
    """A made-up server: `ip` works on ``cards`` {name: {"up", "addresses":
    [[cidr, label]]}}, /proc and /sys are folders."""

    def __init__(self, home: Path):
        self.home, self.cards, self.more_routes = home, {}, []
        self.gone_text = "RTNETLINK answers: Cannot assign requested address"
        self.commands = []
        self.boot(1)
        self.add("all", rp_filter=0, card=False)

    def add(self, name, *cidrs, up=True, rdma="", rp_filter=2, card=True):
        folder = self.home / "conf" / name
        folder.mkdir(parents=True)
        (folder / "rp_filter").write_text(str(rp_filter))
        if card:
            (self.home / "net" / name).mkdir(parents=True)
            self.cards[name] = {"up": up, "addresses": [[c, name] for c in cidrs]}
        if rdma:
            (self.home / "ib" / rdma / "device/net" / name).mkdir(parents=True)

    def boot(self, number):
        """A reboot: what was set by hand is gone."""
        (self.home / "boot").write_text(f"boot-{number}\n")
        for name, card in self.cards.items():
            card["addresses"] = [a for a in card["addresses"] if a[1] == name]

    def rp_filter(self, card):
        return int((self.home / "conf" / card / "rp_filter").read_text())

    def on(self, card):
        return [cidr for cidr, _label in self.cards[card]["addresses"]]

    def run(self, cmd, check=False):
        self.commands.append(cmd)
        said, error = "", ""
        if cmd[:3] == ["ip", "-j", "addr"]:
            said = json.dumps([{
                "ifname": name, "flags": ["BROADCAST"] + ["UP"] * card["up"],
                "addr_info": [{"local": c.split("/")[0], "prefixlen": int(c.split("/")[1]),
                               "label": label} for c, label in card["addresses"]],
            } for name, card in self.cards.items() if "dev" not in cmd or name == cmd[-1]])
        elif cmd[:3] == ["ip", "-j", "route"]:
            said = json.dumps(self.more_routes + [
                {"dst": str(test_ips._network_for_cidr(c)), "dev": name}
                for name, card in self.cards.items() if card["up"]
                for c in self.on(name) if ":" not in c])
        elif cmd[:3] == ["ip", "addr", "add"]:
            card = self.cards[cmd[5]]
            if cmd[3] in self.on(cmd[5]):
                error = "RTNETLINK answers: File exists"
            else:
                card["addresses"].append([cmd[3], cmd[7] if "label" in cmd else cmd[5]])
        elif cmd[:3] == ["ip", "addr", "del"]:
            card = self.cards[cmd[5]]
            if cmd[3] not in self.on(cmd[5]):
                error = self.gone_text
            card["addresses"] = [a for a in card["addresses"] if a[0] != cmd[3]]
        elif cmd[:3] == ["ip", "link", "set"]:
            self.cards[cmd[4]]["up"] = cmd[5] == "up"
        else:
            raise AssertionError(cmd)
        return subprocess.CompletedProcess(cmd, 2 if error else 0, said, error)


@pytest.fixture
def linux(tmp_path, monkeypatch):
    linux = Linux(tmp_path)
    linux.add("lo", "127.0.0.1/8")
    linux.add("eno1", "192.0.2.10/24")
    linux.add("docker0", "172.17.0.1/16")
    linux.add(A, rdma="mlx5_0")
    linux.add(B, rdma="mlx5_1", up=False)
    linux.more_routes = [{"dst": "default", "dev": "eno1", "gateway": "192.0.2.1"}]
    monkeypatch.setattr(test_ips, "_run", linux.run)
    monkeypatch.setattr(test_ips, "_NET_SYSFS", str(tmp_path / "net"))
    monkeypatch.setattr(test_ips, "_IPV4_CONF", str(tmp_path / "conf"))
    monkeypatch.setattr(test_ips, "_BOOT_ID", str(tmp_path / "boot"))
    monkeypatch.setattr(test_ips, "STATE_PATH", str(tmp_path / "etc/state.json"))
    monkeypatch.setattr(rdma_perf, "_IB_SYSFS_ROOT", str(tmp_path / "ib"))
    return linux


def check(card, cidr):
    said = test_ips.validate_user_ips([{"name": card, "cidr": cidr}])
    return " ".join(i["message"] for i in said["issues"] if i["severity"] == "error")


def put(*pairs, **more):
    return test_ips.apply_test_config([{"name": c, "cidr": a} for c, a in pairs], **more)


def records():
    return test_ips._read_state()["records"]


# ---- what is refused

@pytest.mark.parametrize("card", ["eno1", "docker0", "lo"])
def test_only_cards_of_rdma_devices(linux, card):
    assert "is not the card of an RDMA device" in check(card, FIRST)
    assert check(A, FIRST) == ""


def test_not_the_card_with_the_default_route(linux):
    linux.more_routes = [{"dst": "default", "nexthops": [{"dev": A}, {"dev": "eno1"}]}]
    assert "default route" in check(A, FIRST) and check(B, FIRST) == ""


@pytest.mark.parametrize("cidr, why", [
    ("10.0.0.1/0", "too large"), ("10.0.0.1/7", "too large"), ("10.142.0.1", "length is missing"),
    ("0.0.0.5/8", "not an address"), ("224.0.0.5/24", "not an address"),
    ("127.0.0.9/24", "not an address"), ("255.1.1.1/24", "not an address"),
    ("10.142.0.0/24", "first or last"), ("10.142.0.255/24", "first or last"),
    ("10.142.0.0/31", "")])
def test_addresses_that_no_card_can_have(linux, cidr, why):
    assert why in check(A, cidr) and bool(check(A, cidr)) == bool(why)


def test_not_into_a_network_that_the_server_uses(linux):
    linux.add("cni0", "10.42.0.1/24", up=False)      # it is down now, and has no route
    linux.more_routes += [{"dst": "10.43.0.0/16", "type": "blackhole"},
                          {"dst": "10.50.1.7", "dev": "eno1"}, {"dst": "192.0.2.1", "dev": "eno1"}]
    for cidr, name in (("10.42.0.9/24", "10.42.0.0/24 on cni0"), ("10.43.7.1/24", "10.43.0.0/16"),
                       ("10.50.1.1/24", "10.50.1.7/32 on eno1"), ("192.0.2.77/24", "192.0.2.0/24 on eno1")):
        # Once, however many routes there are.
        assert check(A, cidr).count("overlaps route ") == 1 and f"overlaps route {name}" in check(A, cidr)
    # The network of the card itself is no other one.
    linux.cards[A]["addresses"] = [["10.60.0.5/24", A]]
    assert check(A, "10.60.0.6/24") == "" and "on " + A in check(B, "10.60.0.6/24")


def test_the_server_offers_networks_that_are_free(linux):
    linux.more_routes += [{"dst": "10.42.0.0/16", "dev": "cni0"}, {"dst": "10.142.0.0/16", "dev": "x"}]
    offered = [a for pair in test_ips.auto_pick_subnets(3) for a in pair]
    assert len(set(offered)) == 6
    assert not [a for a in offered if a.startswith(("10.42.", "10.43.", "10.142."))]
    assert {check(A, a) for a in offered} == {""}


# ---- set and put back

def test_all_is_as_before_after_the_test(linux):
    record = put((A, FIRST), (B, SECOND))
    assert record["errors"] == [] and linux.on(A) == [FIRST] and linux.on(B) == [SECOND]
    assert linux.cards[B]["up"] and linux.rp_filter(A) == linux.rp_filter(B) == 0
    said = test_ips.cleanup_test_config(record["state_id"])
    assert said["ok"] and len(said["removed"]) == 2
    assert linux.on(A) == linux.on(B) == [] and records() == []
    # The second card was down before.
    assert linux.cards[A]["up"] and not linux.cards[B]["up"]
    assert linux.rp_filter(A) == linux.rp_filter(B) == 2


@pytest.mark.parametrize("why", ["address", "stream"])
def test_a_card_that_is_used_now_stays_up(linux, why):
    record = put((B, SECOND))
    if why == "address":
        linux.cards[B]["addresses"].append(["198.51.100.4/24", B])
    test_ips.cleanup_test_config(record["state_id"], in_use={B} if why == "stream" else ())
    assert linux.cards[B]["up"] and SECOND not in linux.on(B)


def test_two_tests_share_an_address(linux):
    """The first one to end took it from the other one."""
    first, second = put((B, SECOND)), put((B, SECOND))
    assert second["errors"] == [] and len(second["applied"]) == 1
    said = test_ips.cleanup_test_config(first["state_id"])
    assert said["ok"] and said["removed"] == [] and said["kept"] == [{"iface": B, "cidr": SECOND}]
    assert linux.on(B) == [SECOND] and linux.rp_filter(B) == 0 and linux.cards[B]["up"]
    said = test_ips.cleanup_test_config(second["state_id"])
    assert said["removed"] == [{"iface": B, "cidr": SECOND}]
    assert linux.on(B) == [] and linux.rp_filter(B) == 2 and not linux.cards[B]["up"]


def test_all_records_at_once(linux):
    put((A, FIRST)), put((A, FIRST)), put((A, "10.144.0.1/24"))
    assert test_ips.cleanup_test_config()["ok"]
    assert linux.on(A) == [] and linux.rp_filter(A) == 2 and records() == []


def test_the_owners_address_is_never_ours(linux):
    linux.cards[A]["addresses"] = [[FIRST, A]]
    record = put((A, FIRST))
    assert record["applied"] == [] and "netgen has not set it" in record["errors"][0]["message"]
    assert records() == []
    test_ips.cleanup_test_config()
    assert linux.on(A) == [FIRST]


def test_an_address_that_can_not_be_removed_is_tried_again(linux, monkeypatch):
    record = put((A, FIRST))
    linux.gone_text = "RTNETLINK answers: Operation not permitted"
    run = linux.run
    monkeypatch.setattr(test_ips, "_run", lambda cmd: run(
        cmd if cmd[2] != "del" else ["ip", "addr", "del", "203.0.113.1/24", "dev", A]))
    said = test_ips.cleanup_test_config(record["state_id"])
    assert not said["ok"] and "not permitted" in said["errors"][0]["message"]
    monkeypatch.setattr(test_ips, "_run", run)
    assert test_ips.cleanup_test_config(record["state_id"])["ok"] and linux.on(A) == []


# ---- a reboot

@pytest.mark.parametrize("gone", ["RTNETLINK answers: Cannot assign requested address",
                                  "Error: ipv4: Address not found."])
def test_after_a_reboot_nothing_is_left_to_do(linux, gone):
    """Each remove ended in an error, and the note stayed for ever."""
    linux.gone_text = gone
    record = put((A, FIRST))
    linux.boot(2)
    (linux.home / "conf" / A / "rp_filter").write_text("1")
    said = test_ips.cleanup_test_config(record["state_id"])
    assert said["ok"] and records() == [] and linux.rp_filter(A) == 1


def test_the_note_from_before_a_reboot_goes_with_the_next_one(linux):
    put((A, FIRST))
    linux.boot(2)
    new = put((B, SECOND))
    noted = json.loads(Path(test_ips.STATE_PATH).read_text())["records"]
    assert [r["state_id"] for r in noted] == [new["state_id"]]


@pytest.mark.parametrize("card", [A, "enp193s0f0np0v7"])
def test_an_address_that_the_owner_set_later_stays(linux, card):
    """The next remove took it. A long name leaves no room for the label."""
    if card != A:
        linux.add(card, rdma="mlx5_7")
    record = put((card, FIRST))
    linux.boot(2)
    linux.cards[card]["addresses"] = [[FIRST, card]]
    said = test_ips.cleanup_test_config(record["state_id"])
    assert said["ok"] and said["removed"] == [] and linux.on(card) == [FIRST]


def test_a_record_of_an_older_server(linux):
    """It has not noted the boot. The label proves that the address is ours."""
    record = put((A, FIRST))
    data = {"records": [{k: v for k, v in record.items() if k != "boot_id"}]}
    test_ips._write_state(data)
    assert test_ips.cleanup_test_config(record["state_id"])["removed"]
    assert linux.on(A) == [] and linux.rp_filter(A) == 2 and records() == []


def test_a_race_with_the_kernel_is_no_error():
    from utils.rdma_test_ifaces import address_is_gone
    for text in ("RTNETLINK answers: Cannot assign requested address",
                 "Error: ipv4: Address not found."):
        assert address_is_gone(subprocess.CompletedProcess([], 2, "", text))
    assert not address_is_gone(subprocess.CompletedProcess([], 2, "", "Operation not permitted"))


# ---- what a crash leaves behind

def test_a_crash_after_the_first_address_leaves_a_record_of_both(linux, monkeypatch):
    run = linux.run

    def crash(cmd):
        if cmd[:3] == ["ip", "addr", "add"] and cmd[5] == B:
            raise KeyboardInterrupt
        return run(cmd)
    monkeypatch.setattr(test_ips, "_run", crash)
    with pytest.raises(KeyboardInterrupt):
        put((A, FIRST), (B, SECOND))
    monkeypatch.setattr(test_ips, "_run", run)
    assert [e["cidr"] for e in records()[0]["applied"]] == [FIRST, SECOND]
    found, = test_ips.list_test_ips()
    assert (found["iface"], found["cidr"]) == (A, FIRST) and found["applied_at"]
    assert test_ips.cleanup_test_config(found["state_id"])["ok"]
    assert linux.on(A) == [] and linux.rp_filter(A) == 2


def test_an_address_without_a_record_is_found_and_removed(linux):
    linux.cards[A]["addresses"] = [["198.51.100.7/24", A]]
    put((A, FIRST))
    other = put((A, "10.144.0.1/24"))
    test_ips._write_state({"records": [other]})
    assert test_ips.find_orphan_test_ips() == [{"iface": A, "cidr": FIRST}]
    assert [(x["cidr"], x["state_id"]) for x in test_ips.list_test_ips()] == [
        ("10.144.0.1/24", other["state_id"]), (FIRST, None)]
    said = test_ips.cleanup_test_config(orphans=True)
    assert said["removed"] == [{"iface": A, "cidr": FIRST}]
    assert linux.on(A) == ["198.51.100.7/24", "10.144.0.1/24"]


# ---- rp_filter

def test_the_filter_of_all_cards_counts(linux):
    """The kernel uses the larger one, and the window showed 0."""
    (linux.home / "conf/all/rp_filter").write_text("1")
    record = put((A, FIRST))
    assert len(record["applied"]) == 1 and "all.rp_filter" in record["errors"][0]["message"]
    assert linux.rp_filter(A) == 0 and linux.rp_filter("all") == 1
    assert test_ips.probe_device("mlx5_0")["rp_filter"] == 1


def test_a_card_with_a_dot_in_its_name(linux):
    """sysctl takes the dot for a slash."""
    linux.add("ens1.100", rdma="mlx5_9", rp_filter=1)
    record = put(("ens1.100", FIRST))
    assert record["errors"] == [] and linux.rp_filter("ens1.100") == 0
    test_ips.cleanup_test_config(record["state_id"])
    assert linux.rp_filter("ens1.100") == 1


def test_a_filter_that_can_not_be_written_is_told(linux):
    (linux.home / "conf" / A / "rp_filter").chmod(0o444)
    record = put((A, FIRST))
    assert len(record["applied"]) == 1 and "rp_filter: " in record["errors"][0]["message"]
    assert put((B, SECOND), disable_rp_filter=False)["errors"] == [] and linux.rp_filter(B) == 2


# ---- the answers of the server

@pytest.fixture
def ask(linux):
    pytest.importorskip("flask")
    from tests.test_stream_dpdk_receiver_end import server

    def ask(path, body=None):
        with server.app.test_client() as client:
            answer = client.post(f"/api/rdma/test_ifaces/{path}", json=body) if body is not None \
                else client.get(f"/api/rdma/test_ifaces/{path}")
        return answer.status_code, answer.get_json()
    return ask


def test_the_answers(linux, ask):
    one = {"ifaces": [{"name": A, "cidr": FIRST}]}
    status, said = ask("configure", {"ifaces": [{"name": "eno1", "cidr": FIRST}]})
    assert status == 400 and "not the card of an RDMA device" in said["issues"][0]["message"]
    linux.cards[A]["addresses"] = [[FIRST, A]]
    status, said = ask("configure", one)
    assert status == 200 and said["ok"] is False and "netgen has not set it" in said["error"]
    linux.cards[A]["addresses"] = []
    first = ask("configure", one)[1]
    second = ask("configure", one)[1]
    assert first["ok"] and second["ok"]
    left = ask("orphans")[1]
    assert left["orphans"] == [] and [x["state_id"] for x in left["addresses"]] == [
        first["state_id"], second["state_id"]]
    assert ask("cleanup", {"state_id": first["state_id"]})[1]["kept"]
    assert ask("cleanup", {"orphans": True})[1]["removed"] == [] and linux.on(A) == [FIRST]
    assert ask("cleanup", {})[1]["ok"] and linux.on(A) == []
