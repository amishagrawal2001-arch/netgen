"""v0.5.428: /api/isis/status/<id> and /api/isis/cleanup always 404'd.

Both handlers gated on ``device["container_id"]``, a column nothing
ever writes (the only reference is an ALTER TABLE in
utils/device_database.py). So every call answered
``404 {"error": "Device container not found"}`` -- even on srv01
while the server's own isis_monitor logged "Established, 1
neighbors". Users hit it via ``netgen-cli status <id>`` (isis is
always HTTP 404) and the GUI IS-IS delete (posts /api/isis/cleanup).

Fix: resolve the FRR container from the device id exactly like the
IS-IS stop handler / isis_monitor do
(``FRRDockerManager()._get_container_name(device_id, name)``),
verify it exists, and pass the container name on. 404 only when the
device or its container really does not exist.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

os.environ.setdefault(
    "NETGEN_DB_PATH",
    str(Path(tempfile.gettempdir()) / f"netgen_v05428_isis_ctr_{os.getpid()}.db"),
)


def _device_row(device_id="dev-1"):
    # Shape of a real DeviceDatabase.get_device() row: no
    # `container_id` value (nothing ever writes it).
    return {
        "device_id": device_id,
        "device_name": "isis-dev",
        "interface": "ens4np0",
        "vlan": "0",
        "isis_config": {"area_id": "49.0001.1921.6800.1001.00",
                        "system_id": "1921.6800.1001"},
    }


def _frr_manager(missing=False, error=None):
    mgr = MagicMock()
    mgr._get_container_name.side_effect = (
        lambda device_id, device_name=None, dhcp_mode=None: f"ostg-frr-{device_id}"
    )
    if missing:
        # Resolve NotFound at call time, exactly as the handler does:
        # other test modules (test_v05418/v05419/test_bulk_edit...)
        # swap sys.modules["docker"] / ["docker.errors"] for stubs, so
        # a module-level import here held a different class than the
        # one the handler catches -> 500 instead of 404 in full runs.
        import docker.errors
        mgr.client.containers.get.side_effect = docker.errors.NotFound("no such container")
    elif error is not None:
        mgr.client.containers.get.side_effect = error
    else:
        container = MagicMock()
        container.status = "running"
        mgr.client.containers.get.return_value = container
    return mgr


_UP_STATUS = {
    "isis_running": True,
    "isis_established": True,
    "isis_state": "Established",
    "neighbors": [{"state": "Up", "system_id": "1921.6800.1002"}],
    "areas": [],
    "system_id": "1921.6800.1001",
    "net": "49.0001.1921.6800.1001.00",
    "uptime": "00:01:00",
}


# ─── /api/isis/status/<device_id> ────────────────────────────────────


def test_isis_status_resolves_container_from_device_id():
    import run_tgen_server as srv

    mgr = _frr_manager()
    calls = []

    def _fake_status(device_id, device_name, container_id):
        calls.append((device_id, device_name, container_id))
        return dict(_UP_STATUS)

    with patch.object(srv, "device_db") as db, \
         patch("utils.frr_docker.FRRDockerManager", return_value=mgr), \
         patch("utils.isis.get_isis_status", side_effect=_fake_status):
        db.get_device.return_value = _device_row("dev-1")
        with srv.app.test_client() as client:
            resp = client.get("/api/isis/status/dev-1")

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["status"] == "success"
    assert body["device_id"] == "dev-1"
    assert body["isis_status"]["isis_state"] == "Established"
    # Container name derived from the device id (same as the stop
    # handler and utils/isis_monitor.py) and verified to exist.
    mgr._get_container_name.assert_called_with("dev-1", "isis-dev")
    mgr.client.containers.get.assert_called_with("ostg-frr-dev-1")
    # get_isis_status gets the container *name* (docker exec takes it).
    assert calls == [("dev-1", "isis-dev", "ostg-frr-dev-1")]


def test_isis_status_404_when_container_really_missing():
    import run_tgen_server as srv

    mgr = _frr_manager(missing=True)
    with patch.object(srv, "device_db") as db, \
         patch("utils.frr_docker.FRRDockerManager", return_value=mgr), \
         patch("utils.isis.get_isis_status") as status_mock:
        db.get_device.return_value = _device_row("dev-2")
        with srv.app.test_client() as client:
            resp = client.get("/api/isis/status/dev-2")

    assert resp.status_code == 404
    assert "ostg-frr-dev-2" in resp.get_json()["error"]
    status_mock.assert_not_called()


def test_isis_status_404_when_device_missing():
    import run_tgen_server as srv

    mgr = _frr_manager()
    with patch.object(srv, "device_db") as db, \
         patch("utils.frr_docker.FRRDockerManager", return_value=mgr), \
         patch("utils.isis.get_isis_status") as status_mock:
        db.get_device.return_value = None
        with srv.app.test_client() as client:
            resp = client.get("/api/isis/status/nope")

    assert resp.status_code == 404
    assert resp.get_json()["error"] == "Device not found"
    status_mock.assert_not_called()


def test_isis_status_docker_outage_is_not_reported_as_404():
    """A Docker API failure is not "container does not exist" --
    answer 500 with the reason instead of a misleading 404."""
    import run_tgen_server as srv

    mgr = _frr_manager(error=RuntimeError("docker daemon unreachable"))
    with patch.object(srv, "device_db") as db, \
         patch("utils.frr_docker.FRRDockerManager", return_value=mgr), \
         patch("utils.isis.get_isis_status") as status_mock:
        db.get_device.return_value = _device_row("dev-3")
        with srv.app.test_client() as client:
            resp = client.get("/api/isis/status/dev-3")

    assert resp.status_code == 500
    assert "docker daemon unreachable" in resp.get_json()["error"]
    status_mock.assert_not_called()


# ─── /api/isis/cleanup ───────────────────────────────────────────────


def test_isis_cleanup_resolves_container_and_stops_isis():
    import run_tgen_server as srv

    mgr = _frr_manager()
    with patch.object(srv, "device_db") as db, \
         patch("utils.frr_docker.FRRDockerManager", return_value=mgr), \
         patch("utils.isis._stop_isis_neighbor_locked", return_value=True) as stop_mock:
        row = _device_row("dev-4")
        db.get_device.return_value = row
        with srv.app.test_client() as client:
            resp = client.post("/api/isis/cleanup", json={"device_id": "dev-4"})

    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()["status"] == "success"
    mgr.client.containers.get.assert_called_with("ostg-frr-dev-4")
    stop_mock.assert_called_once()
    args = stop_mock.call_args.args
    assert args[0] == "dev-4"
    assert args[1] == "isis-dev"
    assert args[2] == "ostg-frr-dev-4"
    assert args[3] == row["isis_config"]


def test_isis_cleanup_404_when_container_really_missing():
    import run_tgen_server as srv

    mgr = _frr_manager(missing=True)
    with patch.object(srv, "device_db") as db, \
         patch("utils.frr_docker.FRRDockerManager", return_value=mgr), \
         patch("utils.frr_docker._exec_run_with_timeout") as exec_mock:
        db.get_device.return_value = _device_row("dev-5")
        with srv.app.test_client() as client:
            resp = client.post("/api/isis/cleanup", json={"device_id": "dev-5"})

    assert resp.status_code == 404
    assert "ostg-frr-dev-5" in resp.get_json()["error"]
    exec_mock.assert_not_called()


@pytest.mark.parametrize("container", [False, True], ids=["no-container", "container"])
def test_isis_cleanup_404_when_device_missing(container):
    """A container without a row (Apply IS-IS makes one) may run IS-IS."""
    import run_tgen_server as srv

    mgr = _frr_manager(missing=not container)
    exec_run = mgr.client.containers.get.return_value.exec_run
    exec_run.return_value = MagicMock(exit_code=0, output=b"")
    with patch.object(srv, "device_db") as db, \
         patch("utils.frr_docker.FRRDockerManager", return_value=mgr), \
         patch("utils.device_database.DeviceDatabase"), \
         patch("utils.isis._isis_vrf_suffix", return_value=""), \
         patch("utils.frr_docker._exec_run_with_timeout", return_value=None):
        db.get_device.return_value = None
        with srv.app.test_client() as client:
            resp = client.post("/api/isis/cleanup", json={"device_id": "nope"})

    assert resp.status_code == 404
    assert resp.get_json()["error"] == "Device not found"
    assert ("no router isis CORE" in str(exec_run.call_args_list)) is container
