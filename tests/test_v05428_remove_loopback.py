"""v0.5.428: removing a device takes its loopback addresses off the host.

The client stops the container and then removes the device. FRR in the
stopped container was asked to drop them; Docker answered 409 ("container is
not running") and 192.255.0.11/32 stayed on srv01's `lo` for hours."""
from subprocess import CompletedProcess
from unittest.mock import MagicMock, patch

import docker
import pytest

from utils import frr_docker

A = {"device_id": "dev-a", "loopback_ipv4": "192.255.0.11", "loopback_ipv6": "2001:db8:ff::1/128"}
B = {"device_id": "dev-b", "loopback_ipv4": "192.255.0.12", "loopback_ipv6": ""}


@pytest.fixture
def host():
    """stop_frr_container on a host whose `lo` has the addresses in `.lo`."""
    manager = frr_docker.FRRDockerManager.__new__(frr_docker.FRRDockerManager)
    manager.container_prefix, manager.client = "ostg-frr", MagicMock()
    host = MagicMock(manager=manager, lo={"192.255.0.11/32", "2001:db8:ff::1/128", "192.255.0.12/32"}, rows=[A, B])
    host.container.status = "exited"
    host.container.exec_run.side_effect = docker.errors.APIError("409: container is not running")

    def _run(cmd, **_kw):
        if cmd[:3] == ["ip", "addr", "del"]:
            assert cmd[4:] == ["dev", "lo"]
            if cmd[3] not in host.lo:
                return CompletedProcess(cmd, 2, "", "RTNETLINK answers: Cannot assign requested address")
            host.lo.remove(cmd[3])
        return CompletedProcess(cmd, 0, "", "")

    db = MagicMock()
    db.get_all_devices.side_effect = lambda *a, **k: [dict(r) for r in host.rows]
    db.get_device.side_effect = lambda i: next((dict(r) for r in host.rows if r["device_id"] == i), None)
    with patch.object(manager, "_ensure_client"), patch.object(manager, "_release_vrf_table"), \
         patch.object(manager, "_remove_vrf"), \
         patch.object(manager, "_find_existing_container", side_effect=lambda *a: (host.container, "c")), \
         patch("utils.device_database.DeviceDatabase", return_value=db), \
         patch.object(frr_docker.subprocess, "run", side_effect=_run):
        yield host


def test_stopped_container(host):
    assert host.manager.stop_frr_container("dev-a", remove=True)
    assert host.lo == {"192.255.0.12/32"}


def test_no_container(host):
    host.container = None
    host.manager.stop_frr_container("dev-a", remove=True)
    assert host.lo == {"192.255.0.12/32"}


def test_stop_without_remove_keeps_them(host):
    host.manager.stop_frr_container("dev-a", remove=False)
    assert len(host.lo) == 3


def test_address_of_another_device_stays(host):
    host.rows = [A, dict(B, loopback_ipv4="192.255.0.11/32")]
    host.manager.stop_frr_container("dev-a", remove=True)
    assert host.lo == {"192.255.0.11/32", "192.255.0.12/32"}


def test_already_gone_is_no_warning(host, caplog):
    host.lo.clear()
    host.manager.stop_frr_container("dev-a", remove=True)
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


@pytest.mark.parametrize("value", ["127.0.0.1", "::1", "0.0.0.0", "", None, "1.1.1.1; reboot"])
def test_never_the_hosts_own_or_garbage(host, value):
    host.lo |= {"127.0.0.1/32", "::1/128"}
    host.rows = [{"device_id": "dev-a", "loopback_ipv4": value, "loopback_ipv6": value}]
    before = set(host.lo)
    host.manager.stop_frr_container("dev-a", remove=True)
    assert host.lo == before


def test_unknown_device_changes_nothing(host):
    host.manager.stop_frr_container("dev-x", remove=True)
    assert len(host.lo) == 3
