"""v0.5.428 — GET /api/device/frr/routes/<device_id> works again.

Pre-fix the endpoint did ``from utils.frr_docker import get_bgp_routes``
but utils/frr_docker.py never defined that function, so every call
returned HTTP 500 ``cannot import name 'get_bgp_routes'``. The route
also had no ``@require_role`` gate, unlike every other read-only
device-state endpoint.

Fix: ``utils.frr_docker.get_bgp_routes`` runs the device's BGP RIB
queries (``show bgp <vrf> ipv4 unicast`` + ``ipv6 unicast``) in its
container/VRF with the same timeout + error-marker helpers the
sibling ``get_bgp_neighbors`` uses, and the endpoint is gated at
``viewer`` and 404s on an unknown device.

Docker is never contacted: the lazy ``frr_manager`` proxy gets its
attributes shadowed directly (see tests/test_v05273_bgp_json_parser.py
for why ``patch.object`` can't be used on it).
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

os.environ.setdefault(
    "NETGEN_DB_PATH",
    str(Path(tempfile.gettempdir()) / f"netgen_v05428_test_{os.getpid()}.db"),
)


V4_RIB = (
    "BGP table version is 3, local router ID is 10.0.0.2, vrf id 7\n"
    "   Network          Next Hop            Metric LocPrf Weight Path\n"
    "*> 10.0.0.0/24      0.0.0.0                  0         32768 i\n"
    "*> 172.16.1.0/24    10.0.0.1                 0             0 65000 i\n"
)
V6_RIB = (
    "BGP table version is 1, local router ID is 10.0.0.2, vrf id 7\n"
    "*> 2001:db8:1::/64  2001:db8::1              0             0 65000 i\n"
)


@pytest.fixture
def stub_frr():
    """Install a fake docker client + VRF lookup on the lazy proxy and
    record every vtysh command the helper runs."""
    from utils import frr_docker as fd

    calls: list = []
    installed: list = []

    def _install(outputs=None, vrf="vrf-dev1", container_name="ostg-frr-dev1",
                 exit_code=0, raise_on_get=None):
        outputs = outputs if outputs is not None else {
            "ipv4 unicast": V4_RIB, "ipv6 unicast": V6_RIB,
        }

        def _exec(cmd):
            calls.append(cmd)
            for key, out in outputs.items():
                if key in cmd:
                    return SimpleNamespace(exit_code=exit_code, output=out.encode())
            return SimpleNamespace(exit_code=exit_code, output=b"")

        container = SimpleNamespace(exec_run=_exec)

        def _get(*_a, **_k):
            if raise_on_get:
                raise raise_on_get
            return container

        fd.frr_manager.client = SimpleNamespace(containers=SimpleNamespace(get=_get))
        fd.frr_manager._get_container_name = lambda *_a, **_k: container_name
        fd.frr_manager._ensure_client = lambda *_a, **_k: None
        fd.frr_manager.vrf_name_for_device = lambda *_a, **_k: vrf
        installed.extend(["client", "_get_container_name", "_ensure_client",
                          "vrf_name_for_device"])
        return calls

    yield _install

    for name in installed:
        try:
            delattr(fd.frr_manager, name)
        except AttributeError:
            pass


# ─── helper ──────────────────────────────────────────────────────────


def test_get_bgp_routes_helper_exists_and_runs_both_afs_in_device_vrf(stub_frr):
    from utils import frr_docker as fd

    assert hasattr(fd, "get_bgp_routes"), (
        "utils.frr_docker.get_bgp_routes is missing — "
        "/api/device/frr/routes/<id> imports it"
    )
    calls = stub_frr()
    res = fd.get_bgp_routes("dev1")

    assert res["status"] == "success", res
    assert res["container_name"] == "ostg-frr-dev1"
    assert "172.16.1.0/24" in res["ipv4"]
    assert "2001:db8:1::/64" in res["ipv6"]
    assert "172.16.1.0/24" in res["output"] and "2001:db8:1::/64" in res["output"]
    # Scoped to the device's VRF, one query per AF.
    assert any("show bgp vrf vrf-dev1 ipv4 unicast" in c for c in calls), calls
    assert any("show bgp vrf vrf-dev1 ipv6 unicast" in c for c in calls), calls


def test_get_bgp_routes_reports_vtysh_error_markers(stub_frr):
    from utils import frr_docker as fd

    stub_frr(outputs={"ipv4 unicast": "% Unknown command: show bgp\n",
                      "ipv6 unicast": ""})
    res = fd.get_bgp_routes("dev1")
    assert res["status"] == "error"
    assert res["container_name"] == "ostg-frr-dev1"


def test_get_bgp_routes_container_missing_is_error_not_exception(stub_frr):
    from utils import frr_docker as fd

    stub_frr(raise_on_get=RuntimeError("No such container"))
    res = fd.get_bgp_routes("dev1")
    assert res["status"] == "error"
    assert "No such container" in res.get("output", "") + res.get("error", "")


# ─── endpoint ────────────────────────────────────────────────────────


def test_frr_routes_endpoint_returns_200_with_rib(stub_frr):
    import run_tgen_server as srv

    stub_frr()
    with patch.object(srv, "device_db") as db:
        db.get_device.return_value = {"device_id": "dev1", "device_name": "d1"}
        with srv.app.test_client() as client:
            resp = client.get("/api/device/frr/routes/dev1")

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["device_id"] == "dev1"
    assert body["routes"]["status"] == "success"
    assert body["routes"]["container_name"] == "ostg-frr-dev1"
    assert "172.16.1.0/24" in body["routes"]["ipv4"]
    assert "2001:db8:1::/64" in body["routes"]["ipv6"]


def test_frr_routes_endpoint_404_for_unknown_device(stub_frr):
    import run_tgen_server as srv

    calls = stub_frr()
    with patch.object(srv, "device_db") as db:
        db.get_device.return_value = None
        with srv.app.test_client() as client:
            resp = client.get("/api/device/frr/routes/nope")

    assert resp.status_code == 404, resp.get_data(as_text=True)
    assert calls == [], "must not exec into a container for an unknown device"


def test_frr_routes_endpoint_is_role_gated_at_viewer(monkeypatch, stub_frr):
    """A caller with no resolvable role gets 403, the same gate the
    other read-only device-state endpoints use."""
    import run_tgen_server as srv

    stub_frr()
    monkeypatch.setattr(srv, "_role_for_request", lambda: None)
    with patch.object(srv, "device_db") as db:
        db.get_device.return_value = {"device_id": "dev1"}
        with srv.app.test_client() as client:
            resp = client.get("/api/device/frr/routes/dev1")
    assert resp.status_code == 403, resp.get_data(as_text=True)

    # And a viewer is enough.
    monkeypatch.setattr(srv, "_role_for_request", lambda: "viewer")
    with patch.object(srv, "device_db") as db:
        db.get_device.return_value = {"device_id": "dev1"}
        with srv.app.test_client() as client:
            resp = client.get("/api/device/frr/routes/dev1")
    assert resp.status_code == 200, resp.get_data(as_text=True)
