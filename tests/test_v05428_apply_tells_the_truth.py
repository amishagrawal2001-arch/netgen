"""v0.5.428: what the server answers when a device does not come up as asked.

Seen on 23 Dec: containerd was away for some seconds, Docker answered 503 to
the start of the device's container, Device Apply answered "applied", and BGP,
OSPF and IS-IS never came up. The same silence for a kernel without VRF, a
container that did not stop, DHCP and VXLAN that failed, and for a protocol
that was unticked but ran on.
"""
from __future__ import annotations

import logging
import subprocess
import threading
from unittest.mock import MagicMock, patch

import docker.errors
import pytest

from tests._frr_ospf_model import DEVICE_ID, DEVICE_NAME, V4, V6, join_threads, make_rig, ui_config
from utils import frr_docker

CREATE_VRF = frr_docker.FRRDockerManager._create_vrf    # the rig replaces the class
ISIS = {"area_id": "49.0001.1922.5500.0011.00", "interface": "ngt0", "ipv4_enabled": True}
BGP = {"bgp_asn": 65001, "bgp_remote_asn": 65002, "bgp_neighbor_ipv4": "10.77.0.2", "ipv4_enabled": True}
STATIC, CLIENT = f"ostg-frr-{DEVICE_ID}", f"dhcp-frr-{DEVICE_ID}"


def api_error(status, text):
    response = MagicMock(status_code=status, url="http+docker://localhost/v1.44/containers/x/start", reason=text)
    return docker.errors.APIError(f"{status} Server Error: {text}", response=response, explanation=text)


AWAY = api_error(503, "connection error: desc = dial unix:///run/containerd/containerd.sock: connect: refused")
REFUSED = docker.errors.DockerException(
    "Error while fetching server API version: ('Connection aborted.', ConnectionRefusedError(111, 'Connection refused'))")
NO_DOCKER = docker.errors.DockerException(
    "Error while fetching server API version: ('Connection aborted.', FileNotFoundError(2, 'No such file or directory'))")
NAME_TAKEN = api_error(409, "Conflict. The container name is already in use")


@pytest.fixture
def clock(monkeypatch):
    """time.sleep that takes no time, and adds up what it would have."""
    import time
    clock = MagicMock(slept=0.0)
    monkeypatch.setattr(time, "sleep", lambda s: setattr(clock, "slept", clock.slept + s))
    monkeypatch.setattr(time, "monotonic", lambda: clock.slept)
    return clock


# ── start_frr_container: a passing Docker outage ───────────────────


@pytest.fixture
def manager(clock):
    manager = frr_docker.FRRDockerManager.__new__(frr_docker.FRRDockerManager)
    manager.container_prefix, manager.client = "ostg-frr", MagicMock()
    lock = threading.Lock()
    with patch.object(manager, "_ensure_client"), patch.object(manager, "_configure_global_router_id"), \
         patch.object(manager, "_create_vrf"), patch.object(manager, "_start_lock_for", return_value=lock):
        yield manager


def _container(status="running"):
    container = MagicMock(status=status)
    container.name = STATIC
    return container


@pytest.mark.parametrize("error", [AWAY, REFUSED], ids=["503", "refused"])
def test_a_passing_docker_outage_is_waited_for(manager, clock, error):
    manager.client.containers.get.side_effect = [error, error, _container()]
    assert manager.start_frr_container(DEVICE_ID, {"interface": "ngt0"}) == STATIC
    assert 0 < clock.slept < 15


def test_a_long_docker_outage_ends_with_the_reason(manager, clock):
    manager.client.containers.get.side_effect = AWAY
    config = {"interface": "ngt0"}
    assert manager.start_frr_container(DEVICE_ID, config) is None
    assert 10 <= clock.slept <= 15
    assert config["container_error"] == "Docker on the server does not answer"


@pytest.mark.parametrize("error,reason", [
    (NAME_TAKEN, "Conflict. The container name is already in use"),
    (NO_DOCKER, "Docker is not running on the server"),
], ids=["409", "no-docker"])
def test_a_real_docker_error_is_not_tried_again(manager, clock, error, reason):
    manager.client.containers.get.side_effect = error
    config = {"interface": "ngt0"}
    assert manager.start_frr_container(DEVICE_ID, config) is None
    assert manager.client.containers.get.call_count == 1 and clock.slept == 0
    assert config["container_error"] == reason


@pytest.mark.parametrize("error", [
    docker.errors.ImageNotFound("No such image: ostg-frr:latest"),
    docker.errors.APIError("404 Client Error", explanation="No such image: ostg-frr:latest")])
def test_a_missing_image_is_named(manager, error):
    manager.client.containers.get.side_effect = docker.errors.NotFound("No such container")
    manager.image_name = "ostg-frr:latest"
    config = {"interface": "ngt0"}
    with patch.object(manager, "_get_router_id", side_effect=error):     # any step before the container
        assert manager.start_frr_container(DEVICE_ID, config) is None
    assert config["container_error"] == "the FRR image is missing on the server"


# ── The endpoints ──────────────────────────────────────────────────


@pytest.fixture
def rig(tmp_path, monkeypatch):
    import run_tgen_server as srv
    for rig in make_rig(tmp_path, monkeypatch):
        rig.set_up = []         # the protocols that Device Apply / Start configured
        monkeypatch.setattr(srv, "_configure_routing_protocols", lambda **kw: rig.set_up.append(
            [k[:-7] for k in ("bgp_config", "ospf_config", "isis_config") if kw.get(k)]) or {})
        monkeypatch.setattr(srv, "_BGP_BEING_APPLIED", {})
        srv._NOT_IN_CONTAINER.pop(DEVICE_ID, None)
        getattr(frr_docker, "_VRF_ERRORS", {}).pop(DEVICE_ID, None)
        # Docker: {name: container | exception}
        rig.docker = {STATIC: rig.container}

        def _get(name):
            found = rig.docker.get(name, docker.errors.NotFound(f"No such container: {name}"))
            if isinstance(found, Exception):
                raise found
            return found

        rig.mgr.client.containers.get.side_effect = _get
        rig.mgr.client.containers.list.side_effect = lambda **_kw: []
        rig.mgr._get_container_name.side_effect = lambda device_id, _name=None, dhcp_mode=None: (
            f"dhcp-frr-{device_id}" if (dhcp_mode or (rig.row() or {}).get("dhcp_mode")) == "client"
            else f"ostg-frr-{device_id}")
        rig.container.remove.side_effect = lambda **_kw: rig.docker.pop(STATIC)
        rig.container.start.side_effect = lambda: setattr(rig.container, "status", "running")
        rig.add_device(bgp_config=BGP, ospf_config=ui_config("ngt0"), isis_config=ISIS)
        yield rig
        join_threads()
        getattr(frr_docker, "_VRF_ERRORS", {}).pop(DEVICE_ID, None)


def _body(**over):
    return {
        "device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0", "vlan": "0",
        "ipv4": "10.77.0.1", "ipv6": "2001:db8:77::1", "protocols": ["OSPF", "BGP", "IS-IS"],
        "bgp_config": BGP, "ospf_config": ui_config("ngt0"), "isis_config": ISIS,
        "dhcp_config": {}, "dhcp_mode": "", **over}


def _apply(rig, **over):
    """Device Apply: ({code: message} of its warnings, the answer)."""
    answer = rig.post("/api/device/apply", _body(**over))
    join_threads()
    body = answer.get_json()
    assert answer.status_code == 200, body
    return {w["code"]: w["message"] for w in body.get("warnings") or ()}, body


def _start(rig, **over):
    answer = rig.post("/api/device/start", {**_body(), **over})
    join_threads()
    assert answer.status_code == 200, answer.get_json()
    return answer.get_json()["details"]


def _cannot_start(rig, reason="Docker on the server does not answer"):
    rig.docker.clear()

    def start(_device_id, config):
        config["container_error"] = reason

    rig.mgr.start_frr_container.side_effect = start


def test_device_apply_names_the_container_that_did_not_start(rig):
    _cannot_start(rig)
    warnings, body = _apply(rig)
    assert body["status"] == "applied"          # as before, for older clients
    assert warnings == {"container_not_started": (
        "Its container could not be started, so BGP, OSPF and IS-IS do not run: "
        "Docker on the server does not answer. Apply the device again to retry.")}
    assert rig.set_up == []


def test_device_apply_when_docker_stays_away(rig, clock):
    with patch("utils.frr_docker.FRRDockerManager", side_effect=REFUSED):
        warnings, _body_ = _apply(rig)
    assert "Docker on the server does not answer" in warnings["container_not_started"]


def test_device_apply_waits_for_docker(rig, clock):
    with patch("utils.frr_docker.FRRDockerManager", side_effect=[REFUSED, *[rig.mgr] * 20]):
        warnings, _body_ = _apply(rig)
    assert not warnings and rig.set_up == [["bgp", "ospf", "isis"]]


def test_device_apply_that_worked_has_no_warnings(rig):
    warnings, body = _apply(rig)
    assert not warnings and "warnings" not in body


def test_device_apply_on_a_kernel_without_vrf(rig):
    """OSPF and IS-IS do not run there; the answer was a plain success."""
    rig.docker.clear()

    def start(device_id, _config):
        manager = MagicMock(**{"_vrf_name.return_value": "vrf-x", "_vrf_table.return_value": 1000})
        refused = subprocess.CompletedProcess([], 2, "", "Error: Unknown device type.")
        with patch.object(frr_docker.subprocess, "run", return_value=refused):
            assert CREATE_VRF(manager, device_id, "ngt0") is None
        rig.docker[STATIC] = rig.container
        return STATIC

    rig.mgr.start_frr_container.side_effect = start
    warnings, _body_ = _apply(rig)
    assert warnings == {"no_vrf": "OSPF and IS-IS cannot run: this server's kernel has no VRF support"}


def test_device_start_names_the_reason_in_plain_words(rig):
    _cannot_start(rig)
    errors = _start(rig)["protocol_errors"]
    assert errors == dict.fromkeys(("BGP", "OSPF", "IS-IS"), "Docker on the server does not answer")


def test_device_start_waits_for_docker(rig, clock):
    rig.container.status = "exited"
    tries = [AWAY, AWAY, None]

    def start():
        error = tries.pop(0)
        if error:
            raise error
        rig.container.status = "running"

    rig.container.start.side_effect = start
    details = _start(rig)
    assert rig.container.status == "running" and "protocol_errors" not in details


@pytest.mark.parametrize("vlan,interface", [("0", "")])
def test_a_refused_device_start_does_not_leave_it_starting(rig, vlan, interface):
    rig.db.update_device_status(DEVICE_ID, "Stopped")
    assert rig.post("/api/device/start", _body(interface=interface)).status_code == 400
    assert rig.row()["status"] == "Stopped"


# ── IS-IS Start and Apply on a device that is stopped or has no container ──


@pytest.fixture
def isis(rig, monkeypatch):
    for name in ("configure_isis_neighbor", "start_isis_neighbor", "stop_isis_neighbor"):
        monkeypatch.setattr(f"utils.isis.{name}", lambda *_a, **_k: True)
    monkeypatch.setattr("utils.isis.wait_for_isisd", lambda *_a, **_k: True)
    return rig


@pytest.mark.parametrize("action", ["start", "configure"])
def test_isis_on_a_stopped_device_starts_it(isis, action):
    isis.db.update_device_status(DEVICE_ID, "Stopped")
    isis.container.status = "exited"
    answer = isis.post(f"/api/device/isis/{action}", _body())
    assert answer.status_code == 200, answer.get_json()
    assert isis.container.status == "running" and isis.row()["status"] == "Running"


@pytest.mark.parametrize("action", ["start", "configure"])
def test_isis_when_the_container_cannot_be_started(isis, action):
    _cannot_start(isis)
    answer = isis.post(f"/api/device/isis/{action}", _body())
    what = {"start": "Failed to start ISIS", "configure": "Failed to configure ISIS"}[action]
    assert answer.status_code == 500
    assert answer.get_json()["error"] == (
        f"{what}: the device's container could not be started: Docker on the server does not answer")


def test_isis_start_does_not_sleep_through_the_clients_timeout(isis, clock):
    """5 s for a new container, on top of the wait for isisd: the client
    gave up after 10 s and showed a Start that worked as failed."""
    isis.docker.clear()

    def start(*_a):
        isis.docker[STATIC] = isis.container
        return STATIC

    isis.mgr.start_frr_container.side_effect = start
    clock.slept = 0.0
    assert isis.post("/api/device/isis/start", _body()).status_code == 200
    assert clock.slept < 3


# ── The other container, after DHCP was switched ───────────────────


@pytest.fixture
def dhcp(rig, monkeypatch):
    """The DHCP services, which are not under test: what was asked of them."""
    rig.dhcp = []
    monkeypatch.setattr(rig.srv, "ensure_dhcp_services", lambda _db, _id, _iface, config, **_kw: (
        rig.dhcp.append(("start", config["mode"])) or {"success": True}))
    monkeypatch.setattr(rig.srv, "stop_dhcp_services", lambda _db, _id, iface, mode, remove_container=False: (
        rig.dhcp.append(("stop", mode, iface, remove_container)) or {"success": True}))

    def start(device_id, config):
        name = rig.mgr._get_container_name(device_id, None, dhcp_mode=config.get("dhcp_mode") or "static")
        rig.docker[name] = MagicMock(status="running", exec_run=rig.container.exec_run)
        rig.docker[name].remove.side_effect = lambda **_kw: rig.docker.pop(name)
        return name

    rig.mgr.start_frr_container.side_effect = start
    return rig


CLIENT_DHCP = {"dhcp_config": {"mode": "client", "ipv4_enabled": True}, "dhcp_mode": "client",
               "protocols": ["OSPF", "IS-IS", "DHCP"], "bgp_config": {}, "ipv4": ""}


def test_switching_dhcp_on_moves_the_device_to_its_new_container(dhcp):
    """BGP and OSPF ran on in the old one until the next Device Start."""
    assert not _apply(dhcp, **CLIENT_DHCP)[0]
    assert list(dhcp.docker) == [CLIENT]
    assert not _apply(dhcp)[0]
    assert list(dhcp.docker) == [STATIC]


def test_the_old_container_that_cannot_be_removed_is_named(dhcp):
    dhcp.container.remove.side_effect = api_error(500, "removal is already in progress")
    warnings, _ = _apply(dhcp, **CLIENT_DHCP)
    assert "may still be running: removal is already in progress" in warnings["former_container_left"]


@pytest.mark.parametrize("mode", ["client", "server"])
def test_unticked_dhcp_is_stopped(dhcp, mode):
    """Apply looked for it in the row it had just overwritten: dhclient or
    dnsmasq ran on, and the row said there is no DHCP."""
    config = {"mode": mode, "ipv4_enabled": True, "pool_start": "10.77.0.10", "pool_end": "10.77.0.20"}
    dhcp.db.update_device(DEVICE_ID, {
        "dhcp_config": config, "dhcp_mode": mode, "dhcp_state": "Leased", "dhcp_running": True,
        "dhcp_lease_ip": "10.77.0.10", "protocols": ["OSPF", "BGP", "IS-IS", "DHCP"]})
    assert not _apply(dhcp)[0]
    assert dhcp.dhcp == [("stop", mode, "ngt0", True)]
    row = dhcp.row()
    assert not row["dhcp_mode"] and not row["dhcp_config"] and not row["dhcp_running"]
    assert not row["dhcp_lease_ip"] and row["dhcp_state"] == "Disabled"
    assert row["ipv4_address"] == "10.77.0.1"
    # Once: there is nothing to stop any more.
    assert not _apply(dhcp)[0] and len(dhcp.dhcp) == 1


def test_a_request_without_dhcp_does_not_stop_it(dhcp):
    """A script that sends the addresses only."""
    dhcp.db.update_device(DEVICE_ID, {"dhcp_config": {"mode": "server"}, "dhcp_mode": "server"})
    body = {k: v for k, v in _body().items() if not k.startswith("dhcp")}
    assert dhcp.post("/api/device/apply", body).status_code == 200
    assert not [call for call in dhcp.dhcp if call[0] == "stop"]


@pytest.mark.parametrize("how", ["apply", "start"])
def test_dhcp_that_fails_is_named(dhcp, monkeypatch, how):
    monkeypatch.setattr(dhcp.srv, "ensure_dhcp_services", lambda *_a, **_kw: {
        "success": False, "ipv4": {"success": False, "error": "Lease timeout"},
        "ipv6": {"success": False, "error": "IPv6 skipped"}})
    reason = "no address yet (IPv4: Lease timeout)"
    if how == "apply":
        assert _apply(dhcp, **CLIENT_DHCP)[0] == {"dhcp_failed": f"DHCP does not work: {reason}"}
    else:
        assert _start(dhcp, **CLIENT_DHCP)["protocol_errors"]["DHCP"] == reason


def test_vxlan_that_fails_is_named(rig, monkeypatch):
    monkeypatch.setattr(rig.srv.vxlan_utils, "ensure_vxlan_interface",
                        lambda *_a, **_kw: {"success": False, "error": "no route to 10.9.9.9"})
    warnings, _ = _apply(rig, protocols=["VXLAN"], bgp_config={}, ospf_config={}, isis_config={}, vxlan_config={
        "vni": 100, "remote_peers": ["10.9.9.9"], "local_ip": "10.77.0.1", "underlay_interface": "ngt0"})
    assert "no route to 10.9.9.9" in warnings["vxlan_failed"]


@pytest.mark.parametrize("mac,warned", [("00:11:22:33:44:AA", False), ("banana", True)])
def test_the_mac_address_of_the_request_is_the_devices(rig, mac, warned):
    warnings, _ = _apply(rig, mac=mac)
    assert ("mac_not_set" in warnings) is warned
    assert (rig.row()["mac_address"] == mac) is not warned


# ── BGP and OSPF unticked in Edit Device ───────────────────────────


def test_unticked_ospf_leaves_frr_and_the_row(rig):
    assert rig.configure(ui_config("ngt0")).status_code == 200
    assert V4 in rig.frr.routers and V6 in rig.frr.routers
    assert not _apply(rig, protocols=["BGP", "IS-IS"], ospf_config={})[0]
    assert V4 not in rig.frr.routers and V6 not in rig.frr.routers
    assert not rig.row()["ospf_config"] and "OSPF" not in rig.row()["protocols"]


def test_unticked_bgp_is_deleted(rig, monkeypatch):
    asked = []
    monkeypatch.setattr(rig.srv, "_bgp_delete_from_device",
                        lambda device_id, _row, *_a, **_k: asked.append(device_id) or ({}, 200))
    assert not _apply(rig, protocols=["OSPF", "IS-IS"], bgp_config={})[0]
    assert asked == [DEVICE_ID] and "BGP" not in rig.row()["protocols"]


def test_a_request_that_does_not_mention_bgp_keeps_it(rig, monkeypatch):
    monkeypatch.setattr(rig.srv, "_bgp_delete_from_device", lambda *_a, **_k: pytest.fail("deleted"))
    body = _body()
    del body["bgp_config"]
    assert rig.post("/api/device/apply", body).status_code == 200
    join_threads()
    assert rig.row()["bgp_config"]["bgp_asn"] == 65001


# ── Device Stop ────────────────────────────────────────────────────


def _stop(rig, **over):
    return rig.post("/api/device/stop", {k: v for k, v in _body(**over).items() if not k.endswith("_config")})


def _stops_with(rig, error):
    def stop(_device_id, _name=None, report=None, **_kw):
        if report is not None:
            report.update(container_found=error is not None, error=error)
        return True
    rig.mgr.stop_frr_container.side_effect = stop


def test_device_stop_that_failed_is_no_success(rig, clock):
    """It answered "stopped", and the protocols ran on without a trace."""
    _stops_with(rig, AWAY)
    answer = _stop(rig)
    assert answer.status_code == 500
    assert answer.get_json()["error"] == (
        "Failed to stop the device, its protocols may still run: Docker on the server does not answer")
    assert rig.row()["status"] == "Running"
    assert 10 <= clock.slept <= 15


def test_device_stop_that_worked(rig):
    _stops_with(rig, None)
    assert _stop(rig).status_code == 200
    assert rig.row()["status"] == "Stopped"


def test_a_device_without_protocols_stops_without_docker(rig, clock):
    rig.db.update_device(DEVICE_ID, {"protocols": []})
    with patch("utils.frr_docker.FRRDockerManager", side_effect=NO_DOCKER):
        assert _stop(rig, protocols=[]).status_code == 200
    assert rig.row()["status"] == "Stopped"


def test_the_report_of_a_stop_has_the_error(manager):
    container = _container()
    container.stop.side_effect = AWAY
    manager.client.containers.get.return_value = container
    report = {}
    with patch.object(manager, "_get_container_name", return_value=STATIC):
        manager.stop_frr_container(DEVICE_ID, report=report)
        assert report["error"] is AWAY and report["container_stopped"] is False
        manager.client.containers.get.side_effect = REFUSED
        manager.stop_frr_container(DEVICE_ID, report=report)
        assert report["error"] is REFUSED
        manager.client.containers.get.side_effect = docker.errors.NotFound("gone")
        manager.stop_frr_container(DEVICE_ID, report=report)
        assert report["error"] is None and report["container_found"] is False


def test_dhcp_that_did_not_stop_is_named(dhcp, monkeypatch):
    _stops_with(dhcp, None)
    dhcp.db.update_device(DEVICE_ID, {"dhcp_config": {"mode": "server"}, "dhcp_mode": "server"})
    monkeypatch.setattr(dhcp.srv, "stop_dhcp_services", lambda *_a, **_k: {
        "success": False, "failures": ["dnsmasq still runs"]})
    warning, = _stop(dhcp).get_json()["warnings"]
    assert warning["message"] == "DHCP may still run: dnsmasq still runs"


# ── Work on route pools that a Device Stop has overtaken ───────────


@pytest.mark.parametrize("error", [
    api_error(409, "container 8f2 is not running"), docker.errors.NotFound("No such container: x")],
    ids=["stopped", "removed"])
@pytest.mark.parametrize("name,args", [
    ("cleanup_bgp_route_advertisement", (65001, "10.77.0.2")),
    ("configure_bgp_route_advertisement", (65001, "10.77.0.2", ["p"], [
        {"name": "p", "subnet": "192.0.2.0/30", "count": 1}])),
])
def test_route_pool_work_on_a_stopped_device_ends_quietly(rig, caplog, name, args, error):
    rig.docker[STATIC] = error
    with caplog.at_level(logging.INFO):
        assert getattr(rig.srv, name)(DEVICE_ID, DEVICE_NAME, *args) is False
    bad = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert not bad and "Traceback" not in caplog.text and "Nothing to do" in caplog.text


def test_a_real_failure_of_route_pool_work_is_still_logged(rig, caplog):
    rig.docker[STATIC] = RuntimeError("disk full")
    assert rig.srv.cleanup_bgp_route_advertisement(DEVICE_ID, DEVICE_NAME, 65001, "10.77.0.2") is False
    assert [r for r in caplog.records if r.levelno == logging.ERROR and "disk full" in r.message and r.exc_info]
