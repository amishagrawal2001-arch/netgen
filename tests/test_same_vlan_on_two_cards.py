"""VLAN 30 on ens2f0 and VLAN 30 on ens3f0 are two interfaces.

Apply makes ``vlan30`` for the first device and ``vlan30-ens3f0`` for the
second one. The container, the routing table (VRF), Stop, Remove and the
monitors took ``vlan30`` for both: the second device pulled the VLAN of the
first one into its own table, and ran on the wrong card.
"""
import importlib
import ipaddress
import subprocess
import threading
import types

import pytest

from tests._frr_ospf_model import join_threads
from utils import dhcp, vlan_names

D1, D2 = "d1000000001", "d2000000002"
FIRST, SECOND = "vlan30", "vlan30-ens3f0"
CARDS = {D1: "ens2f0", D2: "ens3f0"}
OWN = {D1: "192.0.2.1", D2: "198.51.100.1"}


class Kernel:
    """The links of a server, as `ip` shows and changes them."""

    def __init__(self):
        self.links = {name: {"below": "", "vlan": "", "master": "", "addresses": []}
                      for name in ("lo", "eno1", "ens2f0", "ens3f0")}
        self.commands, self.default = [], "eno1"

    def run(self, cmd, *_a, **_kw):
        cmd = [str(c) for c in cmd]
        self.commands.append(" ".join(cmd))
        code, out = self._ip([c for c in cmd[1:] if c[0] != "-"]) if cmd[0] == "ip" else (0, "")
        return subprocess.CompletedProcess(
            cmd, code, "" if code else out, out if code else "")

    def _ip(self, words):
        if words[:2] == ["link", "add"]:
            if words[2] == "link":
                card, name, vlan = words[3], words[5], words[9]
                if card not in self.links:
                    return 1, f"Cannot find device '{card}'"
                if name in self.links or any((link["below"], link["vlan"]) == (card, vlan)
                                             for link in self.links.values()):
                    return 2, "Error: 8021q: VLAN device already exists."
            else:
                card, name, vlan = "", words[2], ""
                if name in self.links:
                    return 2, "RTNETLINK answers: File exists"
            self.links[name] = {"below": card, "vlan": vlan, "master": "", "addresses": []}
            return 0, ""
        if words[0] == "route":
            return 0, f"default via 10.0.0.1 dev {self.default}\n" if words[1:] == ["show", "default"] else ""
        if words[0] not in ("link", "addr") or words[1:] == ["show"]:
            return 0, ""
        if words[1:3] == ["show", "to"]:
            return 0, "".join(f"7: {name}    inet {a}\n" for name, link in self.links.items()
                              for a in link["addresses"] if a.split("/")[0] == words[3].split("/")[0])
        name = words[words.index("dev") + 1] if "dev" in words else words[2]
        if name not in self.links:
            return 1, f'Device "{name}" does not exist.'
        link = self.links[name]
        if words[:2] == ["link", "del"]:
            del self.links[name]
            for other in self.links.values():
                other["master"] = other["master"].replace(name, "")
        elif words[:2] == ["link", "set"]:
            if words[3] == "master":
                link["master"] = words[4]
            elif words[3] == "nomaster":
                link["master"] = ""
        elif words[:2] == ["link", "show"]:
            return 0, (f"7: {name}{'@' + link['below'] if link['below'] else ''}: <UP> mtu 1500"
                       f"{' master ' + link['master'] if link['master'] else ''} state UP\n")
        elif words[:2] == ["addr", "show"]:
            return 0, "".join(f"7: {name}    inet{6 if ':' in address else ''} {address} scope global {name}\n"
                              for address in link["addresses"])
        elif words[1] == "flush":
            link["addresses"].clear()
        elif words[1] in ("add", "replace") and words[2] not in link["addresses"]:
            link["addresses"].append(words[2])
        elif words[1] == "del":
            if words[2] not in link["addresses"]:
                return 2, "RTNETLINK answers: Cannot assign requested address"
            network = ipaddress.ip_interface(words[2]).network
            same = [a for a in link["addresses"] if ipaddress.ip_interface(a).network == network]
            link["addresses"].remove(words[2])
            if same[0] == words[2] and network.version == 4:    # the others were secondary addresses
                link["addresses"] = [a for a in link["addresses"] if a not in same]
        return 0, ""

    def vrfs(self):
        return {name: link["master"] for name, link in self.links.items() if link["below"]}


class Docker:
    def __init__(self, errors):
        self.there, self.errors = {}, errors
        self.containers = types.SimpleNamespace(
            get=self._get, run=self._run, list=lambda **_kw: list(self.there.values()))
        self.images = types.SimpleNamespace(get=lambda name: types.SimpleNamespace(tags=[name]))

    def ping(self):
        return True

    def _get(self, name):
        if name not in self.there:
            raise self.errors.NotFound(f"No such container: {name}")
        return self.there[name]

    def _run(self, _image, name, environment, **_kw):
        container = types.SimpleNamespace(
            name=name, status="running", environment=environment, ran=[],
            attrs={"Config": {"Env": [f"{k}={v}" for k, v in environment.items()]}},
            stop=lambda **_k: setattr(container, "status", "exited"),
            start=lambda: setattr(container, "status", "running"),
            remove=lambda **_k: self.there.pop(name, None))

        def exec_run(cmd, *_a, **_k):
            container.ran.append(cmd if isinstance(cmd, str) else " ".join(cmd))
            return types.SimpleNamespace(exit_code=0, output=b"running")
        container.exec_run = exec_run
        self.there[name] = container
        return container


@pytest.fixture
def lab(tmp_path, monkeypatch):
    import run_tgen_server as srv
    from utils import device_database
    frr_docker = importlib.import_module("utils.frr_docker")    # other tests load it again
    db = device_database.DeviceDatabase(str(tmp_path / "devices.db"))
    kernel, client = Kernel(), Docker(frr_docker.docker.errors)
    manager = frr_docker.FRRDockerManager
    monkeypatch.setattr(manager, "_resolve_vrf_state_path", lambda self: str(tmp_path / "vrf.json"))
    monkeypatch.setattr(manager, "_VRF_ALLOCATED", {})
    monkeypatch.setenv("NETGEN_FRR_IMAGE", "netgen-frr:latest")
    monkeypatch.setattr(frr_docker.docker, "from_env", lambda *_a, **_k: client)
    monkeypatch.setattr(subprocess, "run", kernel.run)
    monkeypatch.setattr(subprocess, "check_output",
                        lambda cmd, **_k: kernel.run([c for c in cmd if c != "-o"]).stdout.replace(
                            "    inet", "\n    inet"))
    monkeypatch.setattr("time.sleep", lambda *_a: None)
    monkeypatch.setattr(srv, "device_db", db)
    monkeypatch.setattr("utils.host_state.FILE", str(tmp_path / "host-state.json"))
    monkeypatch.setattr("utils.host_state.FORWARDING", str(tmp_path / "forwarding-{}"))
    monkeypatch.setattr(device_database, "DeviceDatabase", type(
        "Database", (type(db),), {"__new__": lambda *_a, **_k: db}))
    monkeypatch.setattr(srv, "_configure_routing_protocols", lambda **_kw: {})
    monkeypatch.setattr(frr_docker._LazyFRRManager, "_real", manager())
    dhcp_on = []
    for name in ("ensure_dhcp_services", "stop_dhcp_services"):
        monkeypatch.setattr(srv, name, lambda _db, _id, interface, *_a, _n=name, **_k: (
            dhcp_on.append((_n.split("_")[0], interface.split("@")[0])) or {"success": True}))
    yield types.SimpleNamespace(srv=srv, db=db, kernel=kernel, docker=client.there, dhcp=dhcp_on)
    join_threads()


def body(device_id, **more):
    return {"device_id": device_id, "device_name": device_id, "interface": CARDS[device_id],
            "vlan": "30", "ipv4": OWN[device_id], "ipv4_mask": "24", "protocols": ["BGP"],
            "bgp_config": {"bgp_asn": 65001, "bgp_remote_asn": 65002, "ipv4_enabled": True,
                           "bgp_neighbor_ipv4": OWN[device_id][:-1] + "2"}, **more}


def post(lab, path, sent):
    answer = lab.srv.app.test_client().post(path, json=sent)
    join_threads()
    assert answer.status_code == 200, answer.get_json()
    return answer.get_json()


def apply(lab, *devices, **more):
    for device_id in devices:
        post(lab, "/api/device/apply", body(device_id, **more))


def server_of(kind):
    return {"mode": kind, "interface": FIRST, "pool_start": "198.51.100.50",
            "pool_end": "198.51.100.60", "ipv6_enabled": False}


RIGHT = {FIRST: f"vrf-{D1}", SECOND: f"vrf-{D2}"}


def is_right(lab):
    assert lab.kernel.vrfs() == RIGHT
    assert lab.kernel.links[FIRST]["addresses"] == ["192.0.2.1/24"]
    assert lab.kernel.links[SECOND]["addresses"] == ["198.51.100.1/24"]


# ---- Apply ----

def test_each_device_gets_the_vlan_of_its_own_card(lab):
    apply(lab, D1, D2)
    is_right(lab)
    for device_id, name, other in ((D1, FIRST, SECOND), (D2, SECOND, FIRST)):
        container = lab.docker[f"ostg-frr-{device_id}"]
        assert container.environment["INTERFACE"] == name
        scripts = [c for c in container.ran if f"ip address {OWN[device_id]}/24" in c]
        assert scripts and all(f"interface {name}\n" in c for c in scripts)
        assert not [c for c in container.ran if f"interface {other}\n" in c]


@pytest.mark.parametrize("when", (
    "link add link ens2f0",         # both find that there is no vlan30 yet
    "addr add 192.0.2.1"))          # the row of the first one is not written yet
def test_two_devices_at_once_get_their_own_vlan(lab, monkeypatch, when):
    """The client applies all chosen devices side by side. The second one got
    "File exists", and then its MAC went onto the VLAN of the first one."""
    run, second = lab.kernel.run, []

    def both(cmd, *a, **kw):
        if when in " ".join(map(str, cmd)) and not second:
            second.append(threading.Thread(target=apply, args=(lab, D2)))
            second[0].start()
            second[0].join(.5)      # it waits for the first one, or is through
        return run(cmd, *a, **kw)
    monkeypatch.setattr(subprocess, "run", both)
    apply(lab, D1)
    second[0].join(20)
    join_threads()
    is_right(lab)
    assert not lab.srv._VLANS_IN_APPLY


def test_the_vlan_of_another_card_is_never_taken(lab, monkeypatch):
    """Its own one could not be made: it went on with the other device's."""
    apply(lab, D1)
    before, run = dict(lab.kernel.links[FIRST]), lab.kernel.run

    def slow(cmd, *a, **kw):
        if " ".join(map(str, cmd)) == f"ip link show {FIRST}":
            raise subprocess.TimeoutExpired(cmd, 5)
        return run(cmd, *a, **kw)
    monkeypatch.setattr(subprocess, "run", slow)
    answer = lab.srv.app.test_client().post("/api/device/apply", json=body(D2))
    assert answer.status_code == 400
    assert answer.get_json()["error"] == (
        "VLAN 30 could not be created on ens3f0: the server did not answer in time.")
    assert lab.kernel.links[FIRST] == before and SECOND not in lab.kernel.links


@pytest.mark.parametrize("receiver", [True, False])
def test_a_vlan_that_the_card_has_under_another_name(lab, monkeypatch, tmp_path, receiver):
    """"Applied with Warnings: Cannot find device vlan30", and nothing worked."""
    import multithreaded_traffic_gen as gen
    lab.kernel.run(["ip", "link", "add", "link", "ens2f0", "name", "ens2f0.30", "type", "vlan", "id", "30"])
    (tmp_path / "config").write_text("VLAN Dev name    | VLAN ID\nens2f0.30       | 30  | ens2f0\n")
    monkeypatch.setattr(gen, "_VLAN_CONFIG", str(tmp_path / "config"))
    if receiver:
        (tmp_path / "ens2f0.30").mkdir()
        (tmp_path / "ens2f0.30" / "ifalias").write_text("netgen receiver\n")
    monkeypatch.setattr(gen, "_NET", str(tmp_path))
    answer = lab.srv.app.test_client().post("/api/device/apply", json=body(D1))
    assert answer.status_code == 400
    assert answer.get_json()["error"] == "VLAN 30 could not be created on ens2f0: " + (
        "a running stream is received on that VLAN. Stop the stream and apply again." if receiver else
        "the server has it already as ens2f0.30. Choose another VLAN, or remove that one on the server.")
    assert FIRST not in lab.kernel.links and "ens2f0.30" in lab.kernel.links


def test_the_vlan_of_a_receiver_is_not_offered_as_a_port(lab, monkeypatch):
    """The user could put a device on it, and it goes with the stream."""
    from types import SimpleNamespace
    monkeypatch.setattr(lab.srv.psutil, "net_if_stats", lambda: {
        name: SimpleNamespace(isup=True, mtu=1500, speed=100) for name in ("ens2f0", "ens2f0.30", "ens2f0.40")})
    monkeypatch.setattr(lab.srv, "is_receiver_vlan", lambda name: name == "ens2f0.30")
    shown = lab.srv.app.test_client().get("/api/interfaces").get_json()
    assert {"ens2f0", "ens2f0.40"} <= {one["name"] for one in shown} and "ens2f0.30" not in str(shown)


@pytest.mark.parametrize("again", [D1, D2])
def test_a_second_apply_changes_nothing(lab, again):
    """The one of the second device ended with "VLAN interface vlan30 exists
    but is linked to a different parent interface"."""
    apply(lab, D1, D2)
    lab.kernel.commands.clear()
    apply(lab, again)
    is_right(lab)
    assert not [c for c in lab.kernel.commands if " master " in c]


@pytest.mark.parametrize("again", [D1, D2])
def test_a_new_container_takes_the_same_vlan(lab, again):
    apply(lab, D1, D2)
    lab.docker.clear()
    apply(lab, again)
    is_right(lab)
    assert lab.docker[f"ostg-frr-{again}"].environment["INTERFACE"] == (
        FIRST if again == D1 else SECOND)


def test_the_second_device_keeps_its_vlan_when_the_first_one_is_gone(lab):
    apply(lab, D1, D2)
    post(lab, "/api/device/remove", {"device_id": D1})
    assert lab.kernel.vrfs() == {SECOND: f"vrf-{D2}"}
    apply(lab, D2)
    assert lab.kernel.vrfs() == {SECOND: f"vrf-{D2}"}
    assert lab.kernel.links[SECOND]["addresses"] == ["198.51.100.1/24"]


@pytest.mark.parametrize("path", ["apply", "start"])
def test_after_a_reboot_the_cards_can_change_their_names(lab, path):
    """The containers start by themselves, with the names from before. FRR of
    the first device then put its address on the VLAN of the second one."""
    apply(lab, D1, D2)
    lab.kernel.links = Kernel().links
    apply(lab, D2, D1)
    assert lab.kernel.vrfs() == {"vlan30": f"vrf-{D2}", "vlan30-ens2f0": f"vrf-{D1}"}
    lab.docker[f"ostg-frr-{D1}"].attrs["Config"]["Env"].insert(0, "INTERFACE=vlan30")
    post(lab, f"/api/device/{path}", body(D1))
    assert {name: c.environment["INTERFACE"] for name, c in lab.docker.items()} == {
        f"ostg-frr-{D1}": "vlan30-ens2f0", f"ostg-frr-{D2}": "vlan30"}


def test_a_server_that_an_older_version_mixed_up_gets_well(lab):
    apply(lab, D1, D2)
    links = lab.kernel.links
    links[FIRST]["master"], links[SECOND]["master"] = f"vrf-{D2}", ""
    lab.docker[f"ostg-frr-{D2}"].attrs["Config"]["Env"].insert(0, "INTERFACE=vlan30")
    old = dict(lab.docker)
    apply(lab, D2, D1)
    is_right(lab)
    assert lab.docker[f"ostg-frr-{D2}"].environment["INTERFACE"] == SECOND
    # The one that was right runs on.
    assert lab.docker[f"ostg-frr-{D1}"] is old[f"ostg-frr-{D1}"]


@pytest.mark.parametrize("made_for", [FIRST, ""])
def test_a_container_of_one_card_is_never_made_again(lab, made_for):
    """(One for another interface is, see test_former_place.py.)"""
    apply(lab, D1)
    container = lab.docker[f"ostg-frr-{D1}"]
    container.attrs["Config"]["Env"][:] = [f"INTERFACE={made_for}"] if made_for else []
    apply(lab, D1)
    post(lab, "/api/device/start", body(D1))
    assert lab.docker[f"ostg-frr-{D1}"] is container


def test_no_device_gets_the_second_vlan_when_the_server_needs_it(lab):
    apply(lab, D1)
    lab.kernel.run("ip link add link ens3f0 name vlan30-ens3f0 type vlan id 30".split())
    lab.kernel.default = SECOND
    lab.kernel.commands.clear()
    for path in ("apply", "start"):
        answer = lab.srv.app.test_client().post(f"/api/device/{path}", json=body(D2))
        assert (answer.status_code, answer.get_json()["type_to_confirm"]) == (409, SECOND)
    assert not [c for c in lab.kernel.commands if SECOND in c and "show" not in c]


# ---- Start, Stop, Remove ----

def test_start_sets_the_table_of_the_second_device_up_again(lab):
    apply(lab, D1, D2)
    lab.kernel.run(["ip", "link", "del", f"vrf-{D2}"])
    post(lab, "/api/device/start", body(D2))
    is_right(lab)


def test_start_sets_the_addresses_of_a_vlan(lab):
    """It said "Cannot find device vlan30@ens2f0" and went on without them."""
    apply(lab, D1, D2)
    for name in (FIRST, SECOND):
        lab.kernel.links[name]["addresses"].clear()
    lab.kernel.commands.clear()
    for device_id in (D1, D2):
        post(lab, "/api/device/start", body(device_id, ipv6="2001:db8::7", ipv6_mask="64"))
    assert [lab.kernel.links[name]["addresses"] for name in (FIRST, SECOND)] == [
        [f"{OWN[D1]}/24", "2001:db8::7/64"], [f"{OWN[D2]}/24", "2001:db8::7/64"]]
    assert not [c for c in lab.kernel.commands if f"{FIRST}@" in c or f"{SECOND}@" in c]
    # A device that runs keeps its sessions: nothing is taken away first.
    assert not [c for c in lab.kernel.commands if "addr del" in c]


def test_start_makes_the_vlan_again_after_a_reboot(lab):
    """Only Apply made one. Start said "started", and nothing worked."""
    apply(lab, D1, mac_address="02:00:00:00:00:0A", mtu="1400")
    apply(lab, D2)
    for name in (FIRST, SECOND, f"vrf-{D1}", f"vrf-{D2}"):
        lab.kernel.links.pop(name, None)
    lab.kernel.commands.clear()
    # The cards get their VLANs in another order this time.
    post(lab, "/api/device/start", body(D2))
    post(lab, "/api/device/start", body(D1))
    second = "vlan30-ens2f0"
    assert {name: link["below"] for name, link in lab.kernel.links.items() if link["below"]} == {
        FIRST: "ens3f0", second: "ens2f0"}
    assert lab.kernel.vrfs() == {FIRST: f"vrf-{D2}", second: f"vrf-{D1}"}
    assert lab.kernel.links[second]["addresses"] == [f"{OWN[D1]}/24"]
    assert f"ip link set {second} address 02:00:00:00:00:0a" in lab.kernel.commands
    assert f"ip link set {second} mtu 1400" in lab.kernel.commands


def test_start_says_why_there_is_no_vlan(lab):
    apply(lab, D1)
    lab.db.update_device_status(D1, "Stopped")
    del lab.kernel.links[FIRST], lab.kernel.links["ens2f0"]     # the card was taken out
    answer = lab.srv.app.test_client().post("/api/device/start", json=body(D1))
    assert (answer.status_code, answer.get_json()["error"]) == (
        400, "VLAN 30 could not be created on ens2f0: Cannot find device 'ens2f0'.")
    assert lab.db.get_device(D1)["status"] == "Stopped"


@pytest.mark.parametrize("path", ["stop", "remove", "start"])
@pytest.mark.parametrize("mode", ["client", "server"])
def test_dhcp_goes_to_the_second_vlan(lab, path, mode):
    apply(lab, D1)
    apply(lab, D2, dhcp_config=server_of(mode), dhcp_mode=mode, protocols=["DHCP"], bgp_config={})
    assert lab.dhcp == [("ensure", SECOND)]
    post(lab, f"/api/device/{path}", body(D2, dhcp_config=server_of(mode), protocols=["DHCP"]))
    assert len(lab.dhcp) > 1 and {name for _what, name in lab.dhcp} == {SECOND}
    assert lab.kernel.links[FIRST] == {
        "below": "ens2f0", "vlan": "30", "master": f"vrf-{D1}", "addresses": ["192.0.2.1/24"]}


def test_remove_takes_only_the_second_device(lab):
    apply(lab, D1, D2)
    done = post(lab, "/api/device/remove", {"device_id": D2})
    assert done["vlan_teardown"]["deleted"] == [SECOND]
    assert done["details"]["ip_removed"]["ipv4"] is True
    assert lab.kernel.vrfs() == {FIRST: f"vrf-{D1}"}
    assert lab.kernel.links[FIRST]["addresses"] == ["192.0.2.1/24"]


def test_remove_leaves_another_device_on_the_card_itself_alone(lab):
    """It took the card below the VLAN out of its table, whoever's that was:
    the other device then lost its neighbours."""
    lab.kernel.links[CARDS[D1]] = {"below": "", "vlan": "", "master": "vrf-other", "addresses": []}
    apply(lab, D1)
    post(lab, "/api/device/remove", {"device_id": D1})
    assert FIRST not in lab.kernel.links and f"vrf-{D1}" not in lab.kernel.links
    assert lab.kernel.links[CARDS[D1]]["master"] == "vrf-other"


def test_remove_takes_the_card_of_a_device_without_a_vlan_out_of_its_table(lab):
    lab.kernel.links[CARDS[D1]] = {"below": "", "vlan": "", "master": "", "addresses": []}
    apply(lab, D1, vlan="0")
    assert lab.kernel.links[CARDS[D1]]["master"] == f"vrf-{D1}"
    post(lab, "/api/device/remove", {"device_id": D1})
    assert lab.kernel.links[CARDS[D1]]["master"] == ""


def test_dhcp_that_is_switched_off_is_stopped_on_the_second_vlan(lab):
    apply(lab, D1)
    apply(lab, D2, dhcp_config=server_of("client"), dhcp_mode="client", protocols=["DHCP"], bgp_config={})
    lab.dhcp.clear()
    apply(lab, D2, dhcp_config={}, dhcp_mode="")
    assert lab.dhcp == [("stop", SECOND)]


# ---- the other requests ----

@pytest.mark.parametrize("vlan_too", [False, True])
def test_a_cleanup_cleans_the_vlan_of_that_card(lab, vlan_too):
    apply(lab, D1, D2)
    done = post(lab, "/api/device/cleanup", {
        "interface": "ens3f0", "vlan": "30", "cleanup_only": True, "remove_vlan": vlan_too})
    assert done["interface"] == SECOND and done["success"]
    assert lab.kernel.links[FIRST]["addresses"] == ["192.0.2.1/24"]
    assert (SECOND in lab.kernel.links) is not vlan_too


def test_a_cleanup_leaves_the_vlan_of_the_other_card(lab):
    """There is no VLAN 30 on ens3f0 yet. Its old one can have gone."""
    apply(lab, D1)
    post(lab, "/api/device/cleanup", {
        "interface": "ens3f0", "vlan": "30", "cleanup_only": True, "remove_vlan": True})
    assert lab.kernel.links[FIRST]["addresses"] == ["192.0.2.1/24"]


def test_the_check_and_arp_look_at_the_vlan_of_that_card(lab):
    apply(lab, D1, D2)
    where = {"interface": "ens3f0", "vlan": "30"}
    assert post(lab, "/api/device/check", where)["interface"] == SECOND
    lab.kernel.commands.clear()
    post(lab, "/api/device/arp/check", {**where, "ip_address": "198.51.100.2"})
    post(lab, "/api/device/arp/request", {**where, "ip_address": "198.51.100.2"})
    used = [c for c in lab.kernel.commands if "198.51.100.2" in c and ("dev" in c or "-I" in c)]
    assert used and all(SECOND in c for c in used)


@pytest.mark.parametrize("request_", ["pool", "attach", "detach"])
def test_a_dhcp_pool_is_served_on_the_second_vlan(lab, monkeypatch, request_):
    apply(lab, D1)
    apply(lab, D2, dhcp_config=server_of("server"), dhcp_mode="server", protocols=["DHCP"], bgp_config={})
    lab.dhcp.clear()
    monkeypatch.setattr(dhcp, "_get_dhcp_container", lambda *_a, **_k: None)
    monkeypatch.setattr(dhcp, "stop_dhcp_server", lambda _db, _id, interface, **_k: (
        lab.dhcp.append(("stop", interface)) or {"success": True}))
    lab.db.add_dhcp_pool({"pool_name": "p", "pool_start": "198.51.100.50", "pool_end": "198.51.100.60"})
    if request_ == "pool":
        post(lab, "/api/device/dhcp/server/pool", {
            "device_id": D2, "pool_start": "198.51.100.70", "pool_end": "198.51.100.80"})
    else:
        post(lab, "/api/device/dhcp/server/attach_pools", {
            "device_id": D2, **({"primary_pool": "p"} if request_ == "attach" else {"detach_all": True})})
    assert lab.dhcp and {name for _what, name in lab.dhcp} == {SECOND}
    # The row keeps what the client wrote: after a reboot the name can change.
    assert lab.db.get_device(D2)["dhcp_config"].get("interface", FIRST) == FIRST


# ---- the monitors, OSPF and IS-IS ----

def test_ospf_and_isis_run_on_the_second_vlan(lab):
    from utils.isis import resolve_isis_interface
    from utils.ospf import resolve_ospf_interface
    apply(lab, D1, D2)
    for device_id, name in ((D1, FIRST), (D2, SECOND)):
        row = lab.db.get_device(device_id)
        assert resolve_isis_interface({"interface": FIRST}, row) == name
        assert resolve_ospf_interface({"interface": FIRST}, row) == name


@pytest.mark.parametrize("mode", ["client", "server"])
def test_the_dhcp_monitor_looks_at_the_second_vlan(lab, monkeypatch, mode):
    from utils import dhcp_monitor
    apply(lab, D1)
    apply(lab, D2, dhcp_config=server_of(mode), dhcp_mode=mode, protocols=["DHCP"], bgp_config={})
    seen = []
    monkeypatch.setattr(dhcp, "get_dhcp_client_snapshot", lambda _db, _id, interface, _c: seen.append(interface))
    monitor = dhcp_monitor.DHCPClientMonitor(lab.db)
    monkeypatch.setattr(monitor, "_check_server_device", lambda _d, interface, _c: seen.append(interface))
    monkeypatch.setattr(dhcp_monitor, "ensure_dhcp_services",
                        lambda _db, _id, interface, *_a, **_k: seen.append(interface) or {"success": True})
    monitor._check_clients()
    assert seen and set(seen) == {SECOND}


def test_the_arp_monitor_puts_the_server_address_on_the_second_vlan(lab, monkeypatch):
    from utils.arp_monitor import ARPStatusMonitor
    apply(lab, D1)
    apply(lab, D2, dhcp_config=server_of("server"), dhcp_mode="server", protocols=["DHCP"], bgp_config={})
    lab.db.update_device(D2, {"dhcp_running": True, "dhcp_state": "Running"})
    seen = []
    monkeypatch.setattr(dhcp, "_ensure_ipv4_address", lambda interface, *_a, **_k: seen.append(interface))
    monkeypatch.setattr(dhcp, "_list_iface_ipv4s", lambda interface, *_a, **_k: seen.append(interface) or [],
                        raising=False)
    monitor = ARPStatusMonitor.__new__(ARPStatusMonitor)
    monitor.device_db = lab.db
    monitor._replay_dhcp_anchor_setup()
    assert seen and set(seen) == {SECOND}


# ---- the name ----

@pytest.fixture
def links(monkeypatch):
    kernel = Kernel()
    monkeypatch.setattr(subprocess, "run", kernel.run)
    return kernel.links


def vlan_on(links, name, card):
    links[name] = {"below": card, "vlan": "30", "master": "", "addresses": []}


@pytest.mark.parametrize("there", [
    {}, {"vlan30": "ens3f0"}, {"vlan30": "ens3f0", "vlan30-ens2f0": "ens2f0"},
    {"vlan30": ""}, {"vlan30-ens2f0": "ens2f0"}])
def test_the_name_of_the_first_card_is_the_plain_one(links, there):
    for name, card in there.items():
        vlan_on(links, name, card)
    for card in ("ens3f0", "TG 0 - Port: ens3f0", ' "ens3f0",'):
        assert vlan_names.vlan_interface("30", card) == "vlan30"
        assert vlan_names.second_vlan_name(30, card) == ""


@pytest.mark.parametrize("there", [
    {"vlan30": "ens2f0"}, {"vlan30": "ens2f0", "vlan30-ens3f0": "ens3f0"}, {"vlan30-ens3f0": "ens3f0"}])
def test_the_name_of_the_second_card_has_the_card_in_it(links, there):
    for name, card in there.items():
        vlan_on(links, name, card)
    for card in ("ens3f0", "TG 0 - Port: ens3f0"):
        assert vlan_names.vlan_interface("30", card) == "vlan30-ens3f0"
        assert vlan_names.own_name("vlan30", {"interface": card, "vlan": 30}) == "vlan30-ens3f0"


@pytest.mark.parametrize("card", ["", None, "nosuch0"])
def test_the_plain_name_when_the_card_is_not_known(links, card):
    vlan_on(links, "vlan30", "ens2f0")
    assert vlan_names.vlan_interface("30", card) == "vlan30"


def test_another_name_of_the_same_card_is_no_second_card(links, monkeypatch):
    """`ip` takes enp43s0f0 for ens2f0, and shows the VLAN on ens2f0."""
    vlan_on(links, "vlan30", "ens2f0")
    monkeypatch.setattr("utils.dpdk_bind_safety.main_name", lambda name, run=None: "ens2f0")
    assert vlan_names.vlan_interface("30", "enp43s0f0") == "vlan30"


@pytest.mark.parametrize("error", [FileNotFoundError("ip"), subprocess.TimeoutExpired("ip", 5)])
def test_the_plain_name_when_linux_does_not_answer(monkeypatch, error):
    def run(*_a, **_k):
        raise error
    monkeypatch.setattr(subprocess, "run", run)
    assert vlan_names.vlan_interface("30", "ens3f0") == "vlan30"


def test_no_vlan_no_name():
    assert vlan_names.second_vlan_name("0", "ens3f0") == vlan_names.second_vlan_name(None, "ens3f0") == ""
    assert vlan_names.interface_of_device({"interface": "TG 0 - Port: ens3f0", "vlan": 0}) == "ens3f0"
