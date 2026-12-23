"""v0.5.428 — removing a device left its IPs on the test port when the
request body omitted them.

`remove_device` passed only the raw request body to
`DeviceManager.remove_device_protocols(data)`, not the DB row it had
already loaded. `remove_device_protocols` reads the interface only from
the body and ipv4/ipv6 from ACTIVE_DEVICES (never filled in production)
or the body. With no interface/IPs in the body the address removal was
skipped and `ip_removed` stayed false.

Tools > Clear All Devices hits this every time: the server's clear_all
posts only {device_id, device_name}, so on srv01 198.18.2.1/30 and
198.18.2.2/30 stayed on ngt0/ngt1 after both devices were cleared.

Fix contract pinned here: remove_device merges the DB row (interface,
vlan, ipv4, ipv4_mask, ipv6, ipv6_mask, protocols) into the payload,
non-empty body values win, and only the removed device's exact
addresses go away.
"""
from __future__ import annotations

import importlib
import os
import subprocess
import sys
import tempfile
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

os.environ.setdefault(
    "NETGEN_DB_PATH",
    str(Path(tempfile.gettempdir()) / f"netgen_v05428_g2_{os.getpid()}.db"),
)

DEV_A = "9be1dcb8-7fcd-4a71-91c0-ace271e17744"
DEV_B = "47dce96a-348a-43ec-9eed-8223c67378b1"


class FakeDB:
    def __init__(self, rows):
        self.rows = {r["device_id"]: dict(r) for r in rows}
        self.removed = []

    def get_device(self, device_id):
        row = self.rows.get(device_id)
        return dict(row) if row else None

    def remove_device(self, device_id):
        self.removed.append(device_id)
        self.rows.pop(device_id, None)
        return True

    def get_all_devices(self, *args, **kwargs):
        return [dict(r) for r in self.rows.values()]


class FakeKernel:
    """Models links and per-interface addresses for `ip` argv."""

    def __init__(self, links=(), addrs=None):
        self.links = set(links)
        self.addrs = {k: {"v4": list(v.get("v4", [])), "v6": list(v.get("v6", []))}
                      for k, v in (addrs or {}).items()}
        self.calls = []

    def list_addrs(self, iface):
        a = self.addrs.get(iface, {"v4": [], "v6": []})
        return list(a["v4"]), list(a["v6"])

    def run(self, argv, *args, **kwargs):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        rc, err = 0, ""
        if argv[:3] == ["ip", "link", "del"]:
            if argv[3] in self.links:
                self.links.discard(argv[3])
            else:
                rc, err = 1, f'Cannot find device "{argv[3]}"'
        elif argv[:3] == ["ip", "link", "show"]:
            rc = 0 if argv[3] in self.links else 1
        elif "addr" in argv and "del" in argv:
            fam = "v6" if "-6" in argv else "v4"
            cidr = argv[argv.index("del") + 1]
            iface = argv[argv.index("dev") + 1]
            lst = self.addrs.get(iface, {}).get(fam, [])
            if cidr in lst:
                lst.remove(cidr)
            else:
                rc, err = 2, "RTNETLINK answers: Cannot assign requested address"
        if kwargs.get("check") and rc:
            raise subprocess.CalledProcessError(rc, argv, "", err)
        return subprocess.CompletedProcess(argv, rc, stdout="", stderr=err)


def _fake_docker_client(fd):
    def _get(name):
        raise fd.docker.errors.NotFound(f"No such container: {name}")

    return types.SimpleNamespace(
        ping=lambda: True,
        containers=types.SimpleNamespace(get=_get, list=lambda **kw: []),
        images=types.SimpleNamespace(get=lambda name: types.SimpleNamespace(tags=[name])),
    )


@pytest.fixture
def env(monkeypatch, tmp_path):
    import run_tgen_server as srv

    fd = importlib.import_module("utils.frr_docker")
    ddb = importlib.import_module("utils.device_database")
    dm = importlib.import_module("utils.device_manager")

    monkeypatch.setattr(
        fd.FRRDockerManager, "_resolve_vrf_state_path",
        lambda self: str(tmp_path / "vrf_table_map.json"),
    )
    if hasattr(fd.FRRDockerManager, "_VRF_ALLOCATED"):
        monkeypatch.setattr(fd.FRRDockerManager, "_VRF_ALLOCATED", {})
    monkeypatch.setenv("NETGEN_FRR_IMAGE", "netgen-frr:latest")

    ns = types.SimpleNamespace(srv=srv, fd=fd, dm=dm)

    def setup(rows=(), links=(), addrs=None):
        ns.db = FakeDB(rows)
        ns.kernel = FakeKernel(links, addrs)
        client = _fake_docker_client(fd)
        monkeypatch.setattr(srv, "device_db", ns.db)
        monkeypatch.setattr(ddb, "DeviceDatabase", lambda *a, **k: ns.db)
        monkeypatch.setattr(fd.docker, "from_env", lambda *a, **k: client)
        monkeypatch.setattr(subprocess, "run", ns.kernel.run)
        monkeypatch.setattr(dm, "_list_iface_addrs", ns.kernel.list_addrs)
        monkeypatch.setattr(fd._LazyFRRManager, "_real", fd.FRRDockerManager())
        return ns

    ns.setup = setup
    return ns


def _row(device_id, name, iface, ipv4="", ipv4_mask="24", ipv6="", ipv6_mask="64",
         vlan=0, protocols=None):
    return {
        "device_id": device_id,
        "device_name": name,
        "interface": iface,
        "vlan": vlan,  # INTEGER column → int from sqlite
        "ipv4_address": ipv4,
        "ipv4_mask": ipv4_mask,
        "ipv6_address": ipv6,
        "ipv6_mask": ipv6_mask,
        "protocols": protocols or [],
        "dhcp_config": {},
        "dhcp_mode": "",
        "vxlan_config": {},
    }


def _post(srv, path, payload=None):
    with srv.app.test_client() as client:
        return client.post(path, json=payload)


def test_remove_without_body_ips_uses_db_row(env):
    env.setup(
        rows=[_row(DEV_A, "devA", "ngt0", ipv4="198.18.2.1", ipv4_mask="30",
                   ipv6="2001:db8:2::1", ipv6_mask="64")],
        links=["ngt0"],
        addrs={"ngt0": {"v4": ["198.18.2.1/30", "198.18.2.2/30"],
                        "v6": ["2001:db8:2::1/64", "2001:db8:2::2/64"]}},
    )

    resp = _post(env.srv, "/api/device/remove", {"device_id": DEV_A, "device_name": "devA"})

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["details"]["ip_removed"] == {"ipv4": True, "ipv6": True}, body["details"]
    assert body["details"]["interface"] == "ngt0"
    # Only devA's exact addresses are gone; the neighbour's stay.
    assert env.kernel.addrs["ngt0"]["v4"] == ["198.18.2.2/30"]
    assert env.kernel.addrs["ngt0"]["v6"] == ["2001:db8:2::2/64"]


def test_clear_all_removes_each_devices_static_ips(env):
    """The srv01 repro: Clear All left 198.18.2.1/30 on ngt0 and
    198.18.2.2/30 on ngt1."""
    env.setup(
        rows=[
            _row(DEV_A, "t2-devA", "ngt0", ipv4="198.18.2.1", ipv4_mask="30"),
            _row(DEV_B, "t2-devB", "ngt1", ipv4="198.18.2.2", ipv4_mask="30"),
        ],
        links=["ngt0", "ngt1"],
        addrs={
            "ngt0": {"v4": ["198.18.2.1/30", "10.9.9.9/24"]},  # 10.9.9.9 is nobody's
            "ngt1": {"v4": ["198.18.2.2/30"]},
        },
    )

    resp = _post(env.srv, "/api/devices/clear_all")

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["removed"] == 2 and body["failed"] == 0
    assert env.kernel.addrs["ngt0"]["v4"] == ["10.9.9.9/24"]
    assert env.kernel.addrs["ngt1"]["v4"] == []


def test_vlan_device_from_db_row_uses_vlan_subinterface(env):
    """The DB vlan column is an INTEGER; the merged value must work with
    remove_device_protocols' string handling and pick the vlan subif."""
    env.setup(
        rows=[_row(DEV_A, "devA", "ngt0", ipv4="198.18.20.1", vlan=20)],
        links=["ngt0", "vlan20"],
        addrs={"vlan20": {"v4": ["198.18.20.1/24", "198.18.20.2/24"]},
               "ngt0": {"v4": ["198.18.20.1/24"]}},
    )

    resp = _post(env.srv, "/api/device/remove", {"device_id": DEV_A})

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["details"]["interface"] == "vlan20"
    assert body["details"]["ip_removed"]["ipv4"] is True
    assert env.kernel.addrs["vlan20"]["v4"] == ["198.18.20.2/24"]
    # Same IP on the untagged parent is not this device's — untouched.
    assert env.kernel.addrs["ngt0"]["v4"] == ["198.18.20.1/24"]


def test_client_body_values_still_win(env, monkeypatch):
    """Per-row client Delete already sends interface/vlan/ipv4/ipv6/
    protocols (devices_tab.py); those values must be what
    remove_device_protocols sees, even if the DB row disagrees."""
    env.setup(
        rows=[_row(DEV_A, "devA", "ngt0", ipv4="198.18.9.9", ipv4_mask="30",
                   protocols=["OSPF"])],
        links=["ngt0", "ngt3"],
        addrs={"ngt3": {"v4": ["198.18.2.1/30"]}, "ngt0": {"v4": ["198.18.9.9/30"]}},
    )
    seen = []
    orig = env.dm.DeviceManager.remove_device_protocols

    def _spy(device_data):
        seen.append(dict(device_data))
        return orig(device_data)

    monkeypatch.setattr(env.dm.DeviceManager, "remove_device_protocols", staticmethod(_spy))

    client_body = {
        "device_id": DEV_A,
        "device_name": "devA",
        "interface": "ngt3",
        "vlan": "0",
        "ipv4": "198.18.2.1",
        "ipv6": "",
        "protocols": ["BGP"],
    }
    resp = _post(env.srv, "/api/device/remove", client_body)

    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert len(seen) == 1
    for key in ("device_id", "device_name", "interface", "vlan", "ipv4", "protocols"):
        assert seen[0][key] == client_body[key], key
    assert env.kernel.addrs["ngt3"]["v4"] == []
    assert env.kernel.addrs["ngt0"]["v4"] == ["198.18.9.9/30"]


def test_db_ipv4_with_prefix_is_stripped(env):
    """Defensive: if a row's ipv4_address carries "a.b.c.d/nn", the
    exact-IP removal still needs the bare address."""
    env.setup(
        rows=[_row(DEV_A, "devA", "ngt0", ipv4="198.18.2.1/30", ipv4_mask="30")],
        links=["ngt0"],
        addrs={"ngt0": {"v4": ["198.18.2.1/30"]}},
    )

    resp = _post(env.srv, "/api/device/remove", {"device_id": DEV_A})

    assert resp.status_code == 200
    assert env.kernel.addrs["ngt0"]["v4"] == []


def test_unknown_device_without_body_ips_removes_nothing(env):
    env.setup(
        rows=[_row(DEV_B, "devB", "ngt0", ipv4="198.18.2.2", ipv4_mask="30")],
        links=["ngt0"],
        addrs={"ngt0": {"v4": ["198.18.2.2/30"]}},
    )

    resp = _post(env.srv, "/api/device/remove", {"device_id": DEV_A})

    assert resp.status_code == 200
    assert env.kernel.addrs["ngt0"]["v4"] == ["198.18.2.2/30"]


def test_clear_all_removes_ips_of_row_whose_id_is_outside_the_charset(env):
    """Review follow-up: /api/device/apply accepts any non-empty
    device_id, so a row like "lab dev 1" can exist. The remove-side id
    check used to 400 it, so Clear All reported failed=1 forever and
    198.18.2.1/30 stayed on ngt0. An exact DB row must stay removable."""
    env.setup(
        rows=[
            _row("lab dev 1", "lab-dev-1", "ngt0", ipv4="198.18.2.1", ipv4_mask="30"),
            _row(DEV_B, "t2-devB", "ngt1", ipv4="198.18.2.2", ipv4_mask="30"),
        ],
        links=["ngt0", "ngt1"],
        addrs={
            "ngt0": {"v4": ["198.18.2.1/30", "10.9.9.9/24"]},
            "ngt1": {"v4": ["198.18.2.2/30"]},
        },
    )

    resp = _post(env.srv, "/api/devices/clear_all")

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["removed"] == 2 and body["failed"] == 0, body
    assert env.db.rows == {}
    assert env.kernel.addrs["ngt0"]["v4"] == ["10.9.9.9/24"]
    assert env.kernel.addrs["ngt1"]["v4"] == []
