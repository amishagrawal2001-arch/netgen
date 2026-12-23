"""v0.5.428 — VRF table-id assignments leaked.

Each FRRDockerManager instance kept its own in-memory {device_id:
table_id} map, loaded once at __init__. Allocation happens on throwaway
instances (/api/device/apply → start_frr_container → _create_vrf →
_vrf_table, which persists the file), while release goes through the
lazy global singleton (stop_frr_container → _release_vrf_table). If the
singleton loaded before the device existed, release was a no-op and
never persisted; the singleton's full-dict dump could also wipe other
instances' entries, and two instances could hand out the SAME table id.
Nothing pruned the map, so after ~3000 leaked slots allocation fell back
to collision-prone hash-only picks. Observed on srv01: after removing
both test devices /var/lib/netgen-server/vrf_table_map.json still held
both ids.

Fix contract pinned here: one shared allocator state (class-level map +
lock), the file is re-read under the lock before each allocate/release
and written atomically, release persists, and a prune helper (called at
server startup with the device-DB ids) drops dead entries.
"""
from __future__ import annotations

import hashlib
import importlib
import inspect
import json
import os
import sqlite3
import sys
import tempfile
import threading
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


@pytest.fixture
def alloc(monkeypatch, tmp_path):
    fd = importlib.import_module("utils.frr_docker")
    state = tmp_path / "vrf_table_map.json"
    monkeypatch.setattr(
        fd.FRRDockerManager, "_resolve_vrf_state_path", lambda self: str(state)
    )
    # Fresh shared allocator state for this test.
    if hasattr(fd.FRRDockerManager, "_VRF_ALLOCATED"):
        monkeypatch.setattr(fd.FRRDockerManager, "_VRF_ALLOCATED", {})
    if hasattr(fd.FRRDockerManager, "_VRF_PERSIST_FAILED"):
        monkeypatch.setattr(fd.FRRDockerManager, "_VRF_PERSIST_FAILED", False)
    monkeypatch.setenv("NETGEN_FRR_IMAGE", "netgen-frr:latest")
    client = types.SimpleNamespace(
        ping=lambda: True,
        containers=types.SimpleNamespace(get=lambda n: None, list=lambda **kw: []),
        images=types.SimpleNamespace(get=lambda n: None),
    )
    monkeypatch.setattr(fd.docker, "from_env", lambda *a, **k: client)
    # Deterministic kernel view: no VRFs unless a test adds some to
    # `kernel` ({table_id: ifname}). Without this, a Linux host's real
    # VRFs would leak into the allocator under test, and on macOS (no
    # `ip`) the kernel view is None, which makes prune skip on purpose.
    kernel = {}
    if hasattr(fd, "_read_kernel_vrf_tables"):
        monkeypatch.setattr(fd, "_read_kernel_vrf_tables", lambda: dict(kernel))

    def read_file():
        return json.loads(state.read_text()) if state.exists() else {}

    return types.SimpleNamespace(
        fd=fd, state=state, new=lambda: fd.FRRDockerManager(), read_file=read_file,
        kernel=kernel,
    )


def _hash_initial(fd, key):
    lo = fd.FRRDockerManager._VRF_TABLE_RANGE_LO
    hi = fd.FRRDockerManager._VRF_TABLE_RANGE_HI
    h = hashlib.md5(key.encode()).hexdigest()[:8]
    return lo + (int(h, 16) % (hi - lo + 1))


def _colliding_pair(fd):
    seen = {}
    for i in range(200000):
        key = f"dev-{i}"
        t = _hash_initial(fd, key)
        if t in seen:
            return seen[t], key
        seen[t] = key
    raise AssertionError("no md5 collision found")  # pragma: no cover


def test_release_via_singleton_persists_allocation_made_elsewhere(alloc):
    singleton = alloc.new()          # loaded before the device existed
    apply_instance = alloc.new()     # /api/device/apply's throwaway
    apply_instance._vrf_table("dev-X")
    assert "dev-X" in alloc.read_file()

    singleton._release_vrf_table("dev-X")

    assert "dev-X" not in alloc.read_file()
    assert "dev-X" not in apply_instance._vrf_allocated
    assert "dev-X" not in singleton._vrf_allocated


def test_one_instance_does_not_wipe_another_instances_entries(alloc):
    a = alloc.new()
    b = alloc.new()
    b._vrf_table("dev-X")
    a._vrf_table("dev-Y")
    assert set(alloc.read_file()) == {"dev-X", "dev-Y"}


def test_two_instances_never_hand_out_the_same_table_id(alloc):
    k1, k2 = _colliding_pair(alloc.fd)
    a = alloc.new()
    b = alloc.new()
    t1 = a._vrf_table(k1)
    t2 = b._vrf_table(k2)
    assert t1 != t2, f"{k1} and {k2} both got table {t1}"


def test_allocate_rereads_file_written_by_another_process(alloc):
    m = alloc.new()
    other = _hash_initial(alloc.fd, "dev-Z") + 1
    if other > alloc.fd.FRRDockerManager._VRF_TABLE_RANGE_HI:
        other = alloc.fd.FRRDockerManager._VRF_TABLE_RANGE_LO
    alloc.state.write_text(json.dumps({"dev-Z": other}))

    assert m._vrf_table("dev-Z") == other


def test_concurrent_allocations_from_many_instances_all_persist(alloc):
    ids = {}
    errors = []

    def worker(n):
        try:
            inst = alloc.new()
            for j in range(25):
                key = f"w{n}-d{j}"
                ids[key] = inst._vrf_table(key)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(ids) == 200
    assert len(set(ids.values())) == 200, "duplicate table ids handed out"
    assert alloc.read_file() == ids


def test_persist_is_atomic_and_leaves_no_temp_files(alloc):
    m = alloc.new()
    for j in range(5):
        m._vrf_table(f"dev-{j}")
    m._release_vrf_table("dev-0")
    assert sorted(p.name for p in alloc.state.parent.iterdir()) == ["vrf_table_map.json"]
    assert set(alloc.read_file()) == {"dev-1", "dev-2", "dev-3", "dev-4"}


def test_prune_drops_entries_not_in_live_set(alloc, monkeypatch):
    alloc.state.write_text(json.dumps({"live": 1001, "dead1": 1002, "dead2": 1003}))

    # Startup prune must not need a docker daemon.
    def _no_docker(*a, **k):
        raise RuntimeError("docker unavailable")

    monkeypatch.setattr(alloc.fd.docker, "from_env", _no_docker)
    pruned = alloc.fd.prune_vrf_table_allocations({"live"})

    assert sorted(pruned) == ["dead1", "dead2"]
    assert alloc.read_file() == {"live": 1001}


def test_prune_keeps_live_ids_and_is_noop_when_nothing_dead(alloc):
    alloc.state.write_text(json.dumps({"a": 1001, "b": 1002}))
    before = alloc.state.stat().st_mtime_ns
    assert alloc.fd.prune_vrf_table_allocations({"a", "b", "c"}) == []
    assert alloc.read_file() == {"a": 1001, "b": 1002}
    assert alloc.state.stat().st_mtime_ns == before
    m = alloc.new()
    assert m._vrf_table("a") == 1001


def _make_device_db(path, ids):
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE devices (device_id TEXT PRIMARY KEY)")
        conn.executemany("INSERT INTO devices VALUES (?)", [(i,) for i in ids])


def test_server_startup_prunes_with_device_db_ids(alloc, monkeypatch, tmp_path):
    import run_tgen_server as srv

    db_file = tmp_path / "devices.db"
    _make_device_db(db_file, ["live-1", "live-2"])
    monkeypatch.setattr(srv, "device_db", types.SimpleNamespace(db_path=str(db_file)))
    alloc.state.write_text(json.dumps({"live-1": 1001, "live-2": 1002, "gone": 1003}))

    srv._prune_vrf_table_map_at_startup()

    assert alloc.read_file() == {"live-1": 1001, "live-2": 1002}
    # Wired into server startup.
    assert "_prune_vrf_table_map_at_startup()" in inspect.getsource(srv.main)


def test_server_startup_prune_skips_when_db_unreadable(alloc, monkeypatch, tmp_path):
    """If the device ids can't be read, pruning with an empty set would
    drop LIVE devices' table ids — must skip instead."""
    import run_tgen_server as srv

    db_file = tmp_path / "empty.db"
    sqlite3.connect(db_file).close()  # no devices table
    monkeypatch.setattr(srv, "device_db", types.SimpleNamespace(db_path=str(db_file)))
    alloc.state.write_text(json.dumps({"live-1": 1001}))

    srv._prune_vrf_table_map_at_startup()

    assert alloc.read_file() == {"live-1": 1001}


# ─────────── review follow-up: cross-process and defensive paths (were untested)


def _free_ids(fd, taken, n):
    lo = fd.FRRDockerManager._VRF_TABLE_RANGE_LO
    out = []
    t = lo
    while len(out) < n:
        if t not in taken:
            out.append(t)
        t += 1
    return out


def test_release_rereads_file_written_by_another_process(alloc):
    """Release must re-read the file: another process may have allocated
    ids since our last read. Without the re-read, releasing our own id
    dumped our stale map and wiped theirs, and releasing an id we never
    saw in memory was a no-op that left it in the file."""
    m = alloc.new()
    t_a = m._vrf_table("dev-A")
    t_b, t_c = _free_ids(alloc.fd, {t_a}, 2)
    alloc.state.write_text(json.dumps({"dev-A": t_a, "dev-B": t_b, "dev-C": t_c}))

    m._release_vrf_table("dev-A")
    assert alloc.read_file() == {"dev-B": t_b, "dev-C": t_c}

    m._release_vrf_table("dev-C")  # allocated by the other process only
    assert alloc.read_file() == {"dev-B": t_b}


def test_deleted_state_file_does_not_forget_live_assignments(alloc):
    """A missing file must not clear the in-memory map: the live ids are
    still in use in the kernel, so forgetting them could hand the same
    table id to a second device."""
    k1, k2 = _colliding_pair(alloc.fd)
    m = alloc.new()
    t1 = m._vrf_table(k1)
    alloc.state.unlink()

    t2 = m._vrf_table(k2)

    assert t2 != t1, f"{k1} and {k2} both got table {t1}"
    assert alloc.read_file() == {k1: t1, k2: t2}


def test_failed_persist_keeps_memory_ahead_of_stale_file(alloc, monkeypatch):
    """After a failed write the file is stale; re-reading it would drop
    the id we just handed out and allow a duplicate. Re-reads stay
    suspended until a write succeeds, which then carries both ids."""
    k1, k2 = _colliding_pair(alloc.fd)
    alloc.state.write_text(json.dumps({}))
    m = alloc.new()

    real_mkstemp = tempfile.mkstemp

    def _disk_full(*a, **k):
        raise OSError("No space left on device")

    monkeypatch.setattr(tempfile, "mkstemp", _disk_full)
    t1 = m._vrf_table(k1)
    assert alloc.read_file() == {}  # the write really failed

    monkeypatch.setattr(tempfile, "mkstemp", real_mkstemp)
    t2 = m._vrf_table(k2)

    assert t2 != t1, f"{k1} and {k2} both got table {t1}"
    assert alloc.read_file() == {k1: t1, k2: t2}


# ─────────────── v0.5.428 integration review: table ids follow the kernel


def test_prune_keeps_entry_whose_table_is_bound_to_a_live_vrf(alloc):
    alloc.state.write_text(json.dumps({"live": 1001, "orphan": 1002, "gone": 1003}))
    alloc.kernel[1002] = "vrf-orphan00000"

    assert alloc.fd.prune_vrf_table_allocations({"live"}) == ["gone"]
    assert alloc.read_file() == {"live": 1001, "orphan": 1002}


def test_prune_skips_without_a_kernel_view(alloc, monkeypatch):
    alloc.state.write_text(json.dumps({"live": 1001, "dead": 1002}))
    before = alloc.state.stat().st_mtime_ns
    monkeypatch.setattr(alloc.fd, "_read_kernel_vrf_tables", lambda: None)

    assert alloc.fd.prune_vrf_table_allocations({"live"}) == []
    assert alloc.read_file() == {"live": 1001, "dead": 1002}
    assert alloc.state.stat().st_mtime_ns == before


def test_release_keeps_table_while_its_vrf_exists(alloc):
    m = alloc.new()
    tid = m._vrf_table("dev-a")
    alloc.kernel[tid] = m._vrf_name("dev-a")

    m._release_vrf_table("dev-a")
    assert alloc.read_file() == {"dev-a": tid}

    del alloc.kernel[tid]                      # VRF finally deleted
    m._release_vrf_table("dev-a")
    assert alloc.read_file() == {}


def test_release_without_kernel_view_still_releases(alloc, monkeypatch):
    m = alloc.new()
    m._vrf_table("dev-a")
    monkeypatch.setattr(alloc.fd, "_read_kernel_vrf_tables", lambda: None)
    m._release_vrf_table("dev-a")
    assert alloc.read_file() == {}


def test_allocate_skips_table_bound_to_unmapped_kernel_vrf(alloc):
    initial = _hash_initial(alloc.fd, "dev-new")
    alloc.kernel[initial] = "vrf-someorphan0"   # orphan the map forgot

    tid = alloc.new()._vrf_table("dev-new")

    assert tid != initial
    assert tid not in alloc.kernel


def test_allocate_adopts_the_devices_own_existing_vrf_table(alloc):
    m = alloc.new()
    alloc.kernel[2081] = m._vrf_name("dev-x")   # map lost, VRF survived

    assert m._vrf_table("dev-x") == 2081
    assert alloc.read_file() == {"dev-x": 2081}


def test_adopt_never_takes_a_table_mapped_to_another_device(alloc):
    alloc.state.write_text(json.dumps({"dev-y": 2081}))
    m = alloc.new()
    alloc.kernel[2081] = m._vrf_name("dev-x")   # stale same-name VRF on y's table

    tid = m._vrf_table("dev-x")

    assert tid != 2081
    assert alloc.read_file()["dev-y"] == 2081


IP_VRF_JSON = json.dumps([
    {"ifindex": 41, "ifname": "vrf-b403cccccbe", "flags": ["NOARP", "MASTER", "UP"],
     "linkinfo": {"info_kind": "vrf", "info_data": {"table": 3982}}},
    {"ifindex": 42, "ifname": "vrf-5716eeca7dd",
     "linkinfo": {"info_kind": "vrf", "info_data": {"table": 2081}}},
    {"ifindex": 43, "ifname": "weird", "linkinfo": {"info_kind": "vrf"}},
])


@pytest.mark.parametrize("result, expected", [
    ((0, IP_VRF_JSON), {3982: "vrf-b403cccccbe", 2081: "vrf-5716eeca7dd"}),
    ((0, "[]"), {}),
    ((0, ""), {}),
    ((1, ""), None),
    ((0, "not json"), None),
    ((0, "{}"), None),
])
def test_read_kernel_vrf_tables_parses_ip_json(monkeypatch, result, expected):
    fd = importlib.import_module("utils.frr_docker")
    rc, out = result
    seen = []

    def fake_run(argv, *a, **k):
        seen.append(list(argv))
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr="")

    monkeypatch.setattr(fd.subprocess, "run", fake_run)
    assert fd._read_kernel_vrf_tables() == expected
    assert seen == [["ip", "-d", "-j", "link", "show", "type", "vrf"]]


def test_read_kernel_vrf_tables_none_when_ip_missing(monkeypatch):
    fd = importlib.import_module("utils.frr_docker")

    def boom(*a, **k):
        raise FileNotFoundError("ip")

    monkeypatch.setattr(fd.subprocess, "run", boom)
    assert fd._read_kernel_vrf_tables() is None
