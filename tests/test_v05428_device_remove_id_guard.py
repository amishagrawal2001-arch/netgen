"""v0.5.428 — /api/device/remove trusted an unknown/malformed device_id.

Observed on svl-d-ai-srv01: a remove for
``"b403cccc-cbe9-44b4-913a-36b4a3e25750 t2-devA"`` (a real id plus junk)
answered ``container_removed=true, database_removed=true`` although no
such device existed. ``device_db.get_device`` returned None, but
``stop_frr_container`` still ran ``_remove_vrf`` keyed by the DERIVED VRF
name — ``_vrf_name`` strips hyphens and keeps 11 chars, so the junk id
mapped to the REAL device's ``vrf-b403cccccbe`` and deleted it. The real
container and DB row stayed, and OSPF/IS-IS status for the real device
errored on every poll. ``_remove_vrf`` also logged "removed" and
returned True without checking the ``ip link del`` return code.

Fix contract pinned here:
  * malformed ids (whitespace/control chars, chars outside
    ``[A-Za-z0-9._:-]``, > 128 chars, non-strings) get a 400 before any
    lookup or teardown;
  * a well-formed id with no DB row and no container never tears down
    the derived VRF (it may belong to another device);
  * ``container_removed`` is False when no container was found, and the
    response carries ``already_absent=true`` while staying a 200 with
    ``status=removed`` / ``database_removed=true`` so the client still
    drops its stale row;
  * ``_remove_vrf`` returns False for an absent VRF (debug log) and for
    any other ``ip link del`` failure (warning).
"""
from __future__ import annotations

import importlib
import logging
import json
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

# Redirect the SQLite DB before run_tgen_server builds device_db at import.
os.environ.setdefault(
    "NETGEN_DB_PATH",
    str(Path(tempfile.gettempdir()) / f"netgen_v05428_g2_{os.getpid()}.db"),
)

REAL_ID = "b403cccc-cbe9-44b4-913a-36b4a3e25750"
REAL_VRF = "vrf-b403cccccbe"
REAL_CONTAINER = f"ostg-frr-{REAL_ID}"


# ─────────────────────────────────────────────────────────── fakes


class FakeDB:
    """Stand-in for DeviceDatabase used by both the server module and
    the `DeviceDatabase()` instances frr_docker builds inline."""

    def __init__(self, rows):
        self.rows = {r["device_id"]: dict(r) for r in rows}
        self.get_calls = []
        self.removed = []

    def get_device(self, device_id):
        self.get_calls.append(device_id)
        row = self.rows.get(device_id)
        return dict(row) if row else None

    def remove_device(self, device_id):
        self.removed.append(device_id)
        self.rows.pop(device_id, None)
        return True  # real DB is idempotent for a missing row

    def get_all_devices(self, *args, **kwargs):
        return [dict(r) for r in self.rows.values()]


class FakeKernel:
    """Records `ip ...` argv and models link existence."""

    def __init__(self, links=(), del_errors=None, vrf_tables=None):
        self.links = set(links)
        self.del_errors = dict(del_errors or {})
        self.vrf_tables = dict(vrf_tables or {})  # {vrf ifname: table id}
        self.calls = []

    def run(self, argv, *args, **kwargs):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        rc, err = 0, ""
        if argv[:3] == ["ip", "link", "del"]:
            name = argv[3]
            if name in self.del_errors:
                rc, err = self.del_errors[name]
            elif name in self.links:
                self.links.discard(name)
            else:
                rc, err = 1, f'Cannot find device "{name}"'
        elif argv[:3] == ["ip", "link", "show"]:
            rc = 0 if argv[3] in self.links else 1
        elif argv == ["ip", "-d", "-j", "link", "show", "type", "vrf"]:
            out = json.dumps([
                {"ifname": n, "linkinfo": {"info_kind": "vrf", "info_data": {"table": t}}}
                for n, t in self.vrf_tables.items() if n in self.links
            ])
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
        if kwargs.get("check") and rc:
            raise subprocess.CalledProcessError(rc, argv, "", err)
        return subprocess.CompletedProcess(argv, rc, stdout="", stderr=err)

    def deleted_links(self):
        return [c[3] for c in self.calls if c[:3] == ["ip", "link", "del"]]


class FakeContainer:
    def __init__(self, name, registry):
        self.name = name
        self._registry = registry
        self.stopped = False
        self.removed = False

    def stop(self, timeout=10):
        self.stopped = True

    def remove(self, force=False):
        self.removed = True
        self._registry.pop(self.name, None)

    def exec_run(self, *args, **kwargs):
        return types.SimpleNamespace(exit_code=0, output=b"")


def _fake_docker_client(fd, container_names):
    registry = {}
    for n in container_names:
        registry[n] = FakeContainer(n, registry)

    def _get(name):
        if name in registry:
            return registry[name]
        raise fd.docker.errors.NotFound(f"No such container: {name}")

    client = types.SimpleNamespace(
        ping=lambda: True,
        containers=types.SimpleNamespace(get=_get, list=lambda **kw: list(registry.values())),
        images=types.SimpleNamespace(get=lambda name: types.SimpleNamespace(tags=[name])),
    )
    return client, registry


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Wire run_tgen_server.remove_device to fakes: DB, docker, kernel.

    Returns a namespace the test can tweak (`setup(rows, containers, links)`)
    and then drive through `srv.app.test_client()`.
    """
    import run_tgen_server as srv

    fd = importlib.import_module("utils.frr_docker")
    ddb = importlib.import_module("utils.device_database")
    dm = importlib.import_module("utils.device_manager")

    # Never touch the operator's real VRF map file.
    monkeypatch.setattr(
        fd.FRRDockerManager, "_resolve_vrf_state_path",
        lambda self: str(tmp_path / "vrf_table_map.json"),
    )
    if hasattr(fd.FRRDockerManager, "_VRF_ALLOCATED"):
        monkeypatch.setattr(fd.FRRDockerManager, "_VRF_ALLOCATED", {})
    monkeypatch.setenv("NETGEN_FRR_IMAGE", "netgen-frr:latest")
    monkeypatch.setattr(dm, "_list_iface_addrs", lambda iface: ([], []))

    ns = types.SimpleNamespace(srv=srv, fd=fd)

    def setup(rows=(), containers=(), links=(), del_errors=None, vrf_tables=None):
        ns.db = FakeDB(rows)
        ns.kernel = FakeKernel(links, del_errors, vrf_tables)
        client, registry = _fake_docker_client(fd, containers)
        ns.containers = registry
        ns.all_containers = dict(registry)
        monkeypatch.setattr(srv, "device_db", ns.db)
        monkeypatch.setattr(ddb, "DeviceDatabase", lambda *a, **k: ns.db)
        monkeypatch.setattr(fd.docker, "from_env", lambda *a, **k: client)
        monkeypatch.setattr(subprocess, "run", ns.kernel.run)
        monkeypatch.setattr(fd._LazyFRRManager, "_real", fd.FRRDockerManager())
        return ns

    ns.setup = setup
    return ns


def _real_row():
    return {
        "device_id": REAL_ID,
        "device_name": "t2-devA",
        "interface": "ngt0",
        "vlan": 0,
        "ipv4_address": "",
        "ipv4_mask": "30",
        "ipv6_address": "",
        "ipv6_mask": "64",
        "protocols": [],
        "dhcp_config": {},
        "dhcp_mode": "",
        "vxlan_config": {},
    }


def _post_remove(srv, payload):
    with srv.app.test_client() as client:
        return client.post("/api/device/remove", json=payload)


# ─────────────────────────────────────────── (a) id format validation


@pytest.mark.parametrize(
    "bad_id",
    [
        f"{REAL_ID} t2-devA",          # the observed request
        f"{REAL_ID}\tx",
        f"{REAL_ID}\n",
        "abc\x00def",
        " " + REAL_ID,
        "dev/../../etc",
        "dev;rm -rf",
        "a" * 129,
        12345,
        ["d1"],
    ],
)
def test_malformed_device_id_rejected_before_any_teardown(env, monkeypatch, bad_id):
    env.setup(rows=[_real_row()], containers=[REAL_CONTAINER], links=[REAL_VRF, "ngt0"])
    stop_calls = []
    monkeypatch.setattr(
        env.fd, "stop_frr_container",
        lambda *a, **k: stop_calls.append((a, k)) or True,
    )

    resp = _post_remove(env.srv, {"device_id": bad_id, "device_name": "t2-devA"})

    assert resp.status_code == 400, resp.get_data(as_text=True)
    assert "device_id" in (resp.get_json() or {}).get("error", "")
    assert stop_calls == []
    # Review follow-up: a malformed-looking STRING id gets exactly one
    # exact-match DB lookup (a row with that very id must stay
    # removable, see test_malformed_looking_id_with_exact_db_row_*).
    # No row here, so nothing else runs. Non-strings are never looked up.
    assert env.db.get_calls == ([bad_id] if isinstance(bad_id, str) else [])
    assert env.db.removed == []
    assert env.kernel.calls == []
    assert REAL_VRF in env.kernel.links


@pytest.mark.parametrize(
    "good_id",
    [
        "9be1dcb8-7fcd-4a71-91c0-ace271e17744",  # client uuid4
        "sim-bgp-0001",                          # simulator ids
        "d1",
        "dev.1:a_B-2",
        "a" * 128,
    ],
)
def test_well_formed_ids_still_accepted(env, good_id):
    env.setup()
    resp = _post_remove(env.srv, {"device_id": good_id})
    assert resp.status_code == 200, resp.get_data(as_text=True)


def test_missing_device_id_still_400(env):
    env.setup()
    resp = _post_remove(env.srv, {"device_name": "x"})
    assert resp.status_code == 400


# ─────────────────────── (b)+(c)+(d) unknown id must not touch real device


def test_unknown_id_sharing_vrf_prefix_leaves_real_device_alone(env):
    """A well-formed id that is NOT in the DB and has no container, but
    whose derived VRF name equals a real device's, must not delete that
    VRF — and the response must say nothing was there."""
    env.setup(rows=[_real_row()], containers=[REAL_CONTAINER], links=[REAL_VRF, "ngt0"])
    junk = f"{REAL_ID}-t2"
    assert env.fd.FRRDockerManager._vrf_name(None, junk) == REAL_VRF

    resp = _post_remove(env.srv, {"device_id": junk, "device_name": "t2-devA"})

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert REAL_VRF not in env.kernel.deleted_links(), env.kernel.calls
    assert REAL_VRF in env.kernel.links
    assert REAL_CONTAINER in env.containers
    assert REAL_ID in env.db.rows
    assert body["container_removed"] is False
    assert body.get("already_absent") is True
    # Still a success for the client (it drops its stale row).
    assert body["status"] == "removed"
    assert body["database_removed"] is True


def test_real_device_remove_still_tears_everything_down(env):
    env.setup(rows=[_real_row()], containers=[REAL_CONTAINER], links=[REAL_VRF, "ngt0"])

    resp = _post_remove(env.srv, {"device_id": REAL_ID, "device_name": "t2-devA"})

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["status"] == "removed"
    assert body["database_removed"] is True
    assert body["container_removed"] is True
    assert not body.get("already_absent")
    assert REAL_VRF in env.kernel.deleted_links()
    assert REAL_VRF not in env.kernel.links
    assert env.all_containers[REAL_CONTAINER].removed is True
    assert env.db.removed and env.db.removed[-1] == REAL_ID


def test_orphan_container_without_db_row_is_still_removed(env):
    """Exact-name container exists but the DB row is gone: the container
    and its VRF must still be torn down (not reported as absent)."""
    env.setup(rows=[], containers=[REAL_CONTAINER], links=[REAL_VRF])

    resp = _post_remove(env.srv, {"device_id": REAL_ID})

    body = resp.get_json()
    assert resp.status_code == 200
    assert body["container_removed"] is True
    assert not body.get("already_absent")
    assert REAL_VRF in env.kernel.deleted_links()


def test_db_row_without_container_reports_container_not_removed(env):
    env.setup(rows=[_real_row()], containers=[], links=[REAL_VRF])

    resp = _post_remove(env.srv, {"device_id": REAL_ID})

    body = resp.get_json()
    assert resp.status_code == 200
    assert body["status"] == "removed"
    assert body["container_removed"] is False
    assert not body.get("already_absent")
    # Device is known (DB row) → its VRF is legitimately torn down.
    assert REAL_VRF in env.kernel.deleted_links()


# ─────────────────────────────────── stop_frr_container gate (unit level)


def test_stop_frr_container_skips_derived_vrf_for_unknown_device(env):
    env.setup(rows=[_real_row()], containers=[REAL_CONTAINER], links=[REAL_VRF])
    mgr = env.fd._LazyFRRManager._real
    mgr.stop_frr_container(f"{REAL_ID}-zz", None, remove=True)
    assert REAL_VRF not in env.kernel.deleted_links()
    assert REAL_VRF in env.kernel.links


# ───────────────────────────────────────────── _remove_vrf honesty


def test_remove_vrf_checks_ip_link_del_result(env, caplog):
    env.setup(
        links=[REAL_VRF],
        del_errors={"vrf-deadbeef000": (2, "RTNETLINK answers: Operation not permitted")},
    )
    mgr = env.fd._LazyFRRManager._real

    with caplog.at_level(logging.DEBUG):
        assert mgr._remove_vrf(REAL_ID) is True
        caplog.clear()
        # Absent VRF: not "removed", no warning.
        assert mgr._remove_vrf(REAL_ID) is False
        assert not any("removed" in r.getMessage() for r in caplog.records
                       if r.levelno >= logging.INFO)
        assert not any(r.levelno >= logging.WARNING for r in caplog.records)
        caplog.clear()
        # Any other failure: False + warning.
        assert mgr._remove_vrf("deadbeef-0000-1111") is False
        assert any(r.levelno >= logging.WARNING and "vrf-deadbeef000" in r.getMessage()
                   for r in caplog.records)


# ─────────────────────── client contract: already-absent is a clean success


def test_devices_tab_treats_already_absent_response_as_success(env, monkeypatch, qapp):
    """Feed the server's real already-absent response into the client's
    per-row Delete handler: it must not pop a Partial/Failed dialog."""
    env.setup(rows=[], containers=[], links=[])
    server_resp = _post_remove(env.srv, {"device_id": REAL_ID, "device_name": "t2-devA"})
    assert server_resp.status_code == 200
    server_body = server_resp.get_json()

    from widgets import devices_tab as dt_mod
    from PyQt5.QtWidgets import QMessageBox

    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warnings.append(a))

    class _Resp:
        def __init__(self, code, body):
            self.status_code = code
            self._body = body
            self.text = str(body)

        def json(self):
            return self._body

    def _fake_post(url, json=None, timeout=None):
        if url.endswith("/api/device/remove"):
            return _Resp(200, server_body)
        return _Resp(200, {"removed_ips": []})

    monkeypatch.setattr(dt_mod.requests, "post", _fake_post)

    stub = types.SimpleNamespace(
        get_server_url=lambda silent=True, device_info=None: "http://srv:5050",
        _normalize_iface_label=lambda s: s,
    )
    dt_mod.DevicesTab._remove_device_from_server(
        stub,
        {"Interface": "ngt0", "VLAN": "0", "IPv4": "", "IPv6": "", "protocols": []},
        REAL_ID,
        "t2-devA",
    )
    assert warnings == []


# ─────────────── review follow-up: details.cleanup.frr_container is truthful


@pytest.mark.parametrize(
    "rows, containers, device_id, want_state, want_removed",
    [
        # DB row + container: this request removed the container.
        ([_real_row()], [REAL_CONTAINER], REAL_ID, "removed", True),
        # Orphan container, no DB row: still removed by this request.
        ([], [REAL_CONTAINER], REAL_ID, "removed", True),
        # DB row, no container: nothing to remove.
        ([_real_row()], [], REAL_ID, "not_found", False),
        # Nothing at all (already absent).
        ([], [], REAL_ID, "not_found", False),
    ],
    ids=["row+container", "orphan-container", "row-only", "absent"],
)
def test_details_cleanup_frr_container_agrees_with_container_removed(
    env, rows, containers, device_id, want_state, want_removed
):
    """remove_device stops the container BEFORE remove_device_protocols
    calls stop_frr_container a second time, so that second call never
    finds it. details.cleanup.frr_container used to come from the second
    call and said 'not_found' on every real remove, contradicting the
    top-level container_removed=true."""
    env.setup(rows=rows, containers=containers, links=[REAL_VRF, "ngt0"])

    resp = _post_remove(env.srv, {"device_id": device_id, "device_name": "t2-devA"})

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["container_removed"] is want_removed
    assert body["details"]["cleanup"]["frr_container"] == want_state, body


@pytest.mark.parametrize(
    "containers, stop_raises, want_state",
    [
        ([REAL_CONTAINER], False, "removed"),
        ([], False, "not_found"),
        ([REAL_CONTAINER], True, "error"),
    ],
    ids=["container", "no-container", "stop-raises"],
)
def test_remove_device_protocols_reports_its_own_frr_stop_result(
    env, monkeypatch, containers, stop_raises, want_state
):
    """Unit level: remove_device_protocols reports what ITS
    stop_frr_container call did (pre-fix it always said 'removed')."""
    env.setup(rows=[_real_row()], containers=containers, links=[REAL_VRF])
    from utils.device_manager import DeviceManager

    if stop_raises:
        def _boom(*a, **k):
            raise RuntimeError("docker gone")
        monkeypatch.setattr(env.fd._LazyFRRManager._real, "stop_frr_container", _boom)

    result = DeviceManager.remove_device_protocols(
        {"device_id": REAL_ID, "device_name": "t2-devA"}
    )
    assert result["cleanup"]["frr_container"] == want_state, result


# ───── review follow-up: a DB row whose id is outside the charset is removable


ODD_ID = "lab dev 1"


def _odd_row():
    row = _real_row()
    row.update({"device_id": ODD_ID, "device_name": "lab-dev-1"})
    return row


def test_malformed_looking_id_with_exact_db_row_is_still_removable(env):
    """/api/device/apply and /api/devices/import accept any non-empty
    device_id, so such a row can exist. It must stay removable: the
    request names an exact, existing device."""
    env.setup(rows=[_real_row(), _odd_row()], containers=[REAL_CONTAINER],
              links=[REAL_VRF, "ngt0"])

    resp = _post_remove(env.srv, {"device_id": ODD_ID})

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["status"] == "removed"
    assert body["database_removed"] is True
    assert ODD_ID in env.db.removed
    assert ODD_ID not in env.db.rows
    # The other device is untouched.
    assert REAL_ID in env.db.rows
    assert REAL_CONTAINER in env.containers
    assert REAL_VRF in env.kernel.links


def test_clear_all_removes_row_with_malformed_looking_id(env):
    """Clear All re-enters /api/device/remove per DB row; a 400 for an
    existing row made every Clear All report failed=1 forever."""
    env.setup(rows=[_odd_row()], containers=[], links=["ngt0"])

    with env.srv.app.test_client() as client:
        resp = client.post("/api/devices/clear_all", json={})

    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["removed"] == 1 and body["failed"] == 0, body
    assert env.db.rows == {}


# ─────────────── v0.5.428 integration review: table ids follow the kernel


def _seed_vrf_map(env, mapping):
    path = env.fd.FRRDockerManager._resolve_vrf_state_path(None)
    Path(path).write_text(json.dumps(mapping))
    return path


def test_orphan_vrf_left_by_id_guard_keeps_its_table_allocated(env):
    """Integration-review scenario: the DB row and container are gone
    but vrf-<id> still exists on table T. The id guard (rightly) leaves
    the VRF alone; the table id must then stay allocated, or the next
    device can be given T and share routes with the orphan."""
    env.setup(rows=[], containers=[], links=[REAL_VRF, "ngt0"],
              vrf_tables={REAL_VRF: 3982})
    path = _seed_vrf_map(env, {REAL_ID: 3982})

    resp = _post_remove(env.srv, {"device_id": REAL_ID, "device_name": "t2-devA"})

    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert REAL_VRF in env.kernel.links          # guard left the VRF
    assert json.loads(Path(path).read_text()) == {REAL_ID: 3982}


def test_normal_remove_still_releases_the_table(env):
    env.setup(rows=[_real_row()], containers=[REAL_CONTAINER],
              links=[REAL_VRF, "ngt0"], vrf_tables={REAL_VRF: 3982})
    path = _seed_vrf_map(env, {REAL_ID: 3982, "other": 2081})

    resp = _post_remove(env.srv, {"device_id": REAL_ID, "device_name": "t2-devA"})

    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert REAL_VRF not in env.kernel.links
    assert json.loads(Path(path).read_text()) == {"other": 2081}


def test_failed_vrf_delete_keeps_the_table(env):
    env.setup(rows=[_real_row()], containers=[REAL_CONTAINER],
              links=[REAL_VRF, "ngt0"], vrf_tables={REAL_VRF: 3982},
              del_errors={REAL_VRF: (2, "RTNETLINK answers: Operation not permitted")})
    path = _seed_vrf_map(env, {REAL_ID: 3982})

    _post_remove(env.srv, {"device_id": REAL_ID, "device_name": "t2-devA"})

    assert REAL_VRF in env.kernel.links
    assert json.loads(Path(path).read_text()) == {REAL_ID: 3982}
