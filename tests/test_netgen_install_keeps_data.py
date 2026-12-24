"""An upgrade with the full package keeps devices, streams and settings.

The server keeps them in its own folder, and an installation replaces that
folder: the new server started empty. The old data was in <folder>.bak, which
the next installation removed."""
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.test_install_window_dpdk import _package
from tests.test_netgen_install_dpdk_option import OK, SCRIPT, Installer, load
from tests.test_v05428_github_install_worker import lab  # noqa: F401

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Linux servers only")


def database(path: Path, names=("r1", "r2")):
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("pragma journal_mode=wal")
    con.execute("create table if not exists devices (device_id text primary key, device_name text)")
    con.execute("create table if not exists device_events "
                "(id integer primary key autoincrement, event text)")
    con.executemany("insert into devices values (?, ?)", [(n, n) for n in names])
    con.executemany("insert into device_events (event) values (?)", [(f"{n} added",) for n in names])
    con.commit()
    return con


def devices(path: Path, column="device_name", table="devices"):
    if not path.exists():
        return None
    con = sqlite3.connect(path)
    try:
        return [r[0] for r in con.execute(f"select {column} from {table} order by 1")]
    finally:
        con.close()


def events(path: Path):
    return devices(path, "event", "device_events")


@pytest.fixture
def install(tmp_path, monkeypatch):
    it = Installer(tmp_path, monkeypatch)
    it.old = tmp_path / "netgen-server.bak"
    (it.old / "netgen-venv").mkdir(parents=True)
    it.dpdk(OK)
    return it


def test_devices_streams_and_settings_are_kept(install):
    # The old server still has its database open: the newest rows are only
    # in the -wal file.
    con = database(install.old / "database.db")
    assert (install.old / "database.db-wal").stat().st_size
    secret = install.old / ".netgen_ai_server_settings.env"
    secret.write_text("OSTG_AI_API_KEY=x\n")
    secret.chmod(0o600)
    copies = [install.old / f"database.db.{n}" for n in (
        "before-restore.20261224", "backup", "backup.20261201120000")]
    for copy in copies:
        copy.write_bytes(b"x")
    script = install.old / "share/netgen/pytest_scripts/mine/test_1.py"
    script.parent.mkdir(parents=True)
    script.write_text("pass\n")
    try:
        assert install() == 0
    finally:
        con.close()
    assert devices(install.root / "database.db") == ["r1", "r2"]
    kept = install.root / secret.name
    assert kept.read_text() == secret.read_text()
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert (install.root / "share/netgen/pytest_scripts/mine/test_1.py").read_text() == "pass\n"
    assert all((install.root / c.name).read_bytes() == b"x" for c in copies)
    assert any("[DATA]" in l and "2 device(s)" in l for l in install.lines)
    assert devices(install.old / "database.db") == ["r1", "r2"], "the way back is gone"
    assert not list(install.root.rglob(".taking-over-*"))


def test_it_comes_before_everything_that_can_stop_the_installation(install, monkeypatch):
    database(install.old / "database.db").close()

    def stop(*_a, **_k):
        sys.exit(2)
    monkeypatch.setattr(install.mod, "_preflight", stop)
    assert install() == 2
    assert devices(install.root / "database.db") == ["r1", "r2"]


@pytest.mark.parametrize("wal", [False, True])
def test_the_empty_database_that_the_old_server_makes_in_the_new_folder(install, wal):
    database(install.old / "database.db").close()
    new = install.root / "database.db"
    con = sqlite3.connect(new)
    if wal:
        con.execute("pragma journal_mode=wal")
    con.close()
    Path(f"{new}-wal").write_bytes(b"\0" * 64)
    assert install() == 0
    assert devices(new) == ["r1", "r2"]


def test_what_the_old_server_writes_afterwards_stays(install, monkeypatch):
    """It opens the database by its path for every change, so from the first
    copy on it writes into the new folder."""
    database(install.old / "database.db").close()

    def change(*_a, **_k):
        con = sqlite3.connect(install.root / "database.db")
        con.execute("insert into devices values ('r3', 'r3')")
        con.commit()
        con.close()
    monkeypatch.setattr(install.mod, "_setup_frr_image", change)
    assert install() == 0
    assert devices(install.root / "database.db") == ["r1", "r2", "r3"]


def test_what_the_new_folder_has_already_is_newer_and_stays(install):
    """The old server, which still runs, stored a device there first."""
    database(install.old / "database.db", ["r1", "r2"]).close()
    con = database(install.root / "database.db", ["r3"])
    con.execute("insert into devices values ('r1', 'r1 with a new name')")
    con.commit()
    assert install() == 0
    con.close()
    path = install.root / "database.db"
    assert devices(path) == ["r1 with a new name", "r2", "r3"]
    # Its running numbers are the same as those of other entries before.
    assert events(path) == ["r1 added", "r2 added", "r3 added"]
    assert install() == 0
    assert events(path) == ["r1 added", "r2 added", "r3 added"], "taken over twice"


def test_an_old_folder_from_long_ago_is_not_used(install, monkeypatch):
    database(install.old / "database.db").close()
    now = time.time()
    monkeypatch.setattr(install.mod.time, "time", lambda: now + 7200)
    assert install() == 0
    assert not (install.root / "database.db").exists()
    assert any("from an earlier installation" in l for l in install.lines)


def test_a_first_installation(tmp_path, monkeypatch):
    it = Installer(tmp_path, monkeypatch)
    it.dpdk(OK)
    assert it() == 0
    assert not (it.root / "database.db").exists()
    assert not any("[DATA]" in l for l in it.lines)


def test_data_that_can_not_be_copied_is_put_away_safely(install, monkeypatch):
    database(install.old / "database.db").close()

    def full(*_a, **_k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(install.mod, "_merge_database", full)
    assert install() == 0
    safe = list(install.tmp.glob("netgen-server.data-*"))
    assert len(safe) == 1 and devices(safe[0] / "database.db") == ["r1", "r2"]
    assert not install.old.exists() and not list(install.root.rglob(".taking-over-*"))
    assert any(l.startswith("[ERROR] [DATA]") and str(safe[0]) in l and "No space left" in l
               for l in install.lines)


def test_a_damaged_database_is_not_taken_over(install):
    path = install.old / "database.db"
    database(path, [f"device-{i:05}" * 20 for i in range(2000)]).close()
    raw = bytearray(path.read_bytes())
    raw[len(raw) // 2:len(raw) // 2 + 8192] = b"\xff" * 8192
    path.write_bytes(raw)
    assert install() == 0
    assert not (install.root / "database.db").exists()
    assert list(install.tmp.glob("netgen-server.data-*"))


def test_while_the_old_server_writes(install):
    database(install.old / "database.db").close()
    stop, faults = threading.Event(), []

    def write():
        n = 0
        while not stop.is_set():
            try:
                con = sqlite3.connect(install.old / "database.db", timeout=5)
                con.execute("insert into devices values (?, '')", (f"w{n}",))
                con.commit()
                con.close()
                n += 1
            except sqlite3.Error as exc:
                faults.append(exc)
    thread = threading.Thread(target=write)
    thread.start()
    try:
        time.sleep(0.1)
        assert install() == 0
    finally:
        stop.set()
        thread.join()
    assert not faults and {"r1", "r2"} <= set(devices(install.root / "database.db", "device_id"))


def test_while_the_old_server_uses_the_new_folder(install):
    """From the renaming on, the old server opens the database of the new
    folder: it makes its tables, and what it stores must survive."""
    database(install.old / "database.db", [f"r{i:03}" for i in range(300)]).close()
    new, stop, stored = install.root / "database.db", threading.Event(), []

    def serve(k):
        n = 0
        while not stop.is_set():
            try:
                con = sqlite3.connect(new, timeout=20)
                con.execute("pragma journal_mode=wal")
                con.execute("create table if not exists devices "
                            "(device_id text primary key, device_name text)")
                con.execute("insert into devices values (?, 'new')", (f"n{k}-{n}",))
                con.commit()
                con.close()
                stored.append(f"n{k}-{n}")
                n += 1
            except sqlite3.OperationalError:
                pass        # it says so to its user, who tries again
    threads = [threading.Thread(target=serve, args=(k,)) for k in range(3)]
    for t in threads:
        t.start()
    try:
        assert install() == 0
        time.sleep(0.2)
    finally:
        stop.set()
        for t in threads:
            t.join()
    there = set(devices(new, "device_id"))
    assert stored
    assert not set(stored) - there, "the old server's changes were lost"
    assert not {f"r{i:03}" for i in range(300)} - there


def test_a_link_stays_a_link(install, tmp_path):
    """People keep their scripts in a checkout somewhere else."""
    database(install.old / "database.db").close()
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "a.py").write_text("a\n")
    folder = install.old / "share/netgen/pytest_scripts"
    folder.mkdir(parents=True)
    (folder / "linked").symlink_to(checkout)
    (install.old / "pytest_scripts").symlink_to(checkout)
    (install.root / "pytest_scripts").mkdir()       # the package's, empty
    assert install() == 0
    for link in (install.root / "pytest_scripts",
                 install.root / "share/netgen/pytest_scripts/linked"):
        assert link.is_symlink() and os.readlink(link) == str(checkout)


def test_a_server_with_its_devices_in_another_folder(install):
    """Where /opt/netgen is a real folder, the devices stay in it: "0
    device(s)" looked as if they were lost."""
    (install.old / "share/netgen/ai_models").mkdir(parents=True)
    (install.old / "share/netgen/ai_models/m.bin").write_bytes(b"m")
    assert install() == 0
    assert (install.root / "share/netgen/ai_models/m.bin").exists()
    said = [l for l in install.lines if "[DATA]" in l]
    assert len(said) == 1 and "device" not in said[0]


def test_one_damaged_part_does_not_stop_the_others(install):
    database(install.old / "database.db").close()
    (install.old / ".netgen_ai_server_settings.env").write_text("K=1\n")
    reports = install.old / "share/netgen/test_reports.db"
    reports.parent.mkdir(parents=True)
    reports.write_bytes(b"SQLite format 3\0" + b"\xff" * 5000)
    assert install() == 0
    assert devices(install.root / "database.db") == ["r1", "r2"]
    assert (install.root / ".netgen_ai_server_settings.env").exists()
    error = next(l for l in install.lines if l.startswith("[ERROR] [DATA]"))
    assert "share/netgen/test_reports.db" in error and ".env" not in error
    assert len(list(install.tmp.glob("netgen-server.data-*"))) == 1


def test_the_order_of_events_stays(install):
    """The server takes the entry with the highest number for the newest. One
    entry that the old server stored in the new folder was enough to sort
    those from before by their text."""
    old, new = install.old / "database.db", install.root / "database.db"
    con = database(old, [])
    con.executemany("insert into device_events (event) values (?)",
                    [("Idle",), ("Connect",), ("Up",), ("Active",), ("Up",)])
    con.commit()
    con.close()
    con = database(new, [])
    con.executemany("insert into device_events (event) values (?)", [("Down",), ("Again",)])
    con.commit()
    con.close()

    def by_number():
        con = sqlite3.connect(new)
        try:
            return [r[0] for r in con.execute("select event from device_events order by id")]
        finally:
            con.close()
    everything_there = ["Idle", "Connect", "Up", "Active", "Up", "Down", "Again"]
    assert install() == 0
    assert by_number() == everything_there
    (install.old / ".data-taken-over").unlink()         # once more
    assert install() == 0
    assert by_number() == everything_there
    con = sqlite3.connect(new)
    con.execute("insert into device_events (event) values ('last')")
    con.commit()
    con.close()
    assert by_number() == [*everything_there, "last"]


def test_a_column_that_comes_along_keeps_its_default(install):
    """The new server doesn't look at a column that is there already, so
    devices added later had no type and counted as somebody else's."""
    con = database(install.old / "database.db")
    con.execute("alter table devices add column device_type text default 'frr_container'")
    con.execute("alter table devices add column running integer not null default 0")
    con.commit()
    con.close()
    con = sqlite3.connect(install.old / "database.db")
    con.execute("create table made (name text primary key, at text not null default current_timestamp, "
                "must text not null)")
    con.execute("insert into made (name, must) values ('a', 'b')")
    con.commit()
    con.close()
    con = database(install.root / "database.db", ["r3"])
    con.execute("create table made (name text primary key)")
    con.execute("insert into made values ('c')")
    con.commit()
    con.close()
    assert install() == 0
    con = sqlite3.connect(install.root / "database.db")
    con.execute("insert into devices (device_id) values ('r4')")
    rows = con.execute("select device_id, device_type, running from devices order by 1").fetchall()
    made = con.execute("select name, must from made order by 1").fetchall()
    con.close()
    assert rows == [(n, "frr_container", 0) for n in ("r1", "r2", "r3", "r4")]
    assert made == [("a", "b"), ("c", None)]


def test_a_file_with_a_name_from_another_system(install, monkeypatch):
    """Its name could not be written into the list of what is still to do,
    and nothing was taken over, at every upgrade again."""
    database(install.old / "database.db").close()
    # macOS doesn't store such a name, so it is only in the listing.
    odd, real = os.fsdecode(b"share/netgen/pytest_scripts/pr\xfcfung\n1.py"), install.mod._data_files
    monkeypatch.setattr(install.mod, "_data_files",
                        lambda f: real(f) + ([f / odd] if f != install.root else []))
    assert install() == 0
    assert devices(install.root / "database.db") == ["r1", "r2"]
    aside, = install.tmp.glob("netgen-server.data-*")
    assert install.mod._still_missing(aside) == [odd]
    assert any(l.startswith("[ERROR] [DATA]") and "pr?fung" in l for l in install.lines)


def test_a_folder_that_others_may_write_into(install):
    old, new = (r / "share/netgen/pytest_scripts" for r in (install.old, install.root))
    (old / "mine").mkdir(parents=True)
    (old / "mine/a.py").write_text("a\n")
    (old / "empty").mkdir()
    new.mkdir(parents=True)             # the package's
    for path, mode in ((old, 0o2777), (old / "mine", 0o775), (old / "empty", 0o770)):
        path.chmod(mode)
    assert install() == 0
    assert [stat.S_IMODE(p.stat().st_mode) for p in (new, new / "mine", new / "empty")] == \
        [stat.S_IMODE(p.stat().st_mode) for p in (old, old / "mine", old / "empty")]
    assert stat.S_IMODE((new / "mine").stat().st_mode) == 0o775


# ── with the commands that the client really runs on the server ─────


def keeps(first=""):
    """A package whose netgen-install only takes the data over. `first`:
    Python that runs before that, with `mod` and `root`."""
    return f"""#!/bin/sh
# data-taken-over
exec {sys.executable} - "$(cd "$(dirname "$0")/.." && pwd)" <<'PY'
import importlib.machinery, importlib.util, os, pathlib, sqlite3, sys, time
loader = importlib.machinery.SourceFileLoader("ni", {str(SCRIPT)!r})
mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("ni", loader))
loader.exec_module(mod)
root = pathlib.Path(sys.argv[1])
(root / "netgen-venv").mkdir(exist_ok=True)
{first}
mod._keep_data(root)
PY
"""


TAKES_NOTHING = "#!/bin/sh\nmkdir -p \"$(dirname \"$0\")/../netgen-venv\"\nexit %d\n"
OWN = {"user_test_cases.db": None, ".netgen_ai_server_settings.env": "K=1\n",
       "share/netgen/pytest_scripts/mine/test_1.py": "pass\n",
       "share/netgen/ai_models/m.bin": "m"}


@pytest.fixture
def server(lab):  # noqa: F811
    """A server with devices r1 and r2 and everything else that is kept."""
    root = lab.root / "opt/netgen-server"
    (root / "netgen-venv").mkdir(parents=True)
    database(root / "database.db").close()
    for name, text in OWN.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            database(path, ["case"]).close()
        else:
            path.write_text(text)
    lab.server = root
    lab.folders = lambda: sorted(p.name for p in root.parent.iterdir()
                                 if p.name.startswith("netgen-server"))

    def install(script, ok=True):
        got = lab.run(**_package(lab, script))
        assert got.ok == [ok], got.log
        return got.log
    lab.install = install
    return lab


def everything(root: Path):
    return [n for n in OWN if not (root / n).exists()] == [] and \
        devices(root / "user_test_cases.db") == ["case"]


def old_server_opens(root: Path, names=()):
    """It runs until the end of the installation and makes all its tables."""
    database(root / "database.db", names).close()


def test_upgrades_in_a_row_leave_one_folder_behind(server):
    for _ in range(3):
        server.install(keeps())
        assert devices(server.server / "database.db") == ["r1", "r2"] and everything(server.server)
        assert server.folders() == ["netgen-server", "netgen-server.bak"]


@pytest.mark.parametrize("names", [(), ("r3",)])
def test_the_old_server_uses_the_new_folder_during_the_swap(server, names):
    """It answers a status request in the moment between the renaming and
    the first step of the installation. All devices were gone then."""
    log = server.install(keeps(f"""
con = sqlite3.connect(root / "database.db")
con.execute("create table devices (device_id text primary key, device_name text)")
con.executemany("insert into devices values (?, ?)", {[(n, n) for n in names]!r})
con.commit(); con.close()"""))
    assert devices(server.server / "database.db") == ["r1", "r2", *names], log
    assert everything(server.server)


@pytest.mark.parametrize("names", [None, (), ("r3",)])
@pytest.mark.parametrize("code", [9, 0])
def test_an_upgrade_after_one_that_took_nothing_over(server, code, names):
    """It stopped before that, or it was an older version. <folder>.bak was
    then the only place with the devices, and the next upgrade removed it."""
    log = server.install(TAKES_NOTHING % code, ok=not code)
    assert "[WARNING] This version can not take the devices" in log
    if names is not None:
        old_server_opens(server.server, names)
    log = server.install(keeps())
    assert devices(server.server / "database.db") == ["r1", "r2", *(names or ())], log
    assert everything(server.server)
    server.install(keeps())
    assert server.folders() == ["netgen-server", "netgen-server.bak"], "never cleaned up"
    assert devices(server.server / "database.db") == ["r1", "r2", *(names or ())]


def remove(server, name):
    con = sqlite3.connect(server.server / "database.db")
    con.execute("delete from devices where device_id = ?", (name,))
    con.commit()
    con.close()


def test_killed_and_then_started_again_by_hand(server):
    """The devices were there already, so the user went on with them."""
    server.install(keeps("mod._copy_whole = lambda *a: os._exit(137)"), ok=False)
    assert devices(server.server / "database.db") == ["r1", "r2"]
    remove(server, "r1")
    script = server.server / "bin/netgen-install"
    script.write_text(keeps())
    subprocess.run(["sh", str(script)], check=True, capture_output=True)
    assert devices(server.server / "database.db") == ["r2"], "it came back"
    assert everything(server.server)
    server.install(keeps())
    assert server.folders() == ["netgen-server", "netgen-server.bak"]
    assert devices(server.server / "database.db") == ["r2"]


def test_a_disk_without_room_for_the_mark(server):
    """Everything was over, only that could not be written down."""
    server.install(keeps("""
good = pathlib.Path.write_text
def write_text(self, *a, **k):
    if self.name == mod.TAKEN_FROM:
        self.touch()
        raise OSError(28, "No space left on device")
    return good(self, *a, **k)
pathlib.Path.write_text = write_text"""))
    assert devices(server.server / "database.db") == ["r1", "r2"] and everything(server.server)
    remove(server, "r1")
    server.install(keeps())
    assert devices(server.server / "database.db") == ["r2"], "it came back"
    server.install(keeps())
    assert server.folders() == ["netgen-server", "netgen-server.bak"]


def test_two_failed_upgrades_in_a_row(server):
    for _ in range(2):
        server.install(TAKES_NOTHING % 9, ok=False)
        old_server_opens(server.server)
        time.sleep(1.1)         # the names go by the second
    server.install(keeps())
    assert devices(server.server / "database.db") == ["r1", "r2"] and everything(server.server)


@pytest.mark.parametrize("step", range(1, 8))
def test_killed_at_any_step(server, step):
    log = server.install(keeps(f"""
left = [{step}]
def dies(work):
    def run(*args, **kw):
        left[0] -= 1
        if not left[0]:
            os._exit(137)
        return work(*args, **kw)
    return run
for name in ("_merge_database", "_copy_whole", "_new_file"):
    setattr(mod, name, dies(getattr(mod, name)))"""), ok=False)
    if step > 2:        # the devices come first; the user removes one now
        assert devices(server.server / "database.db") == ["r1", "r2"]
        con = sqlite3.connect(server.server / "database.db")
        con.execute("delete from devices where device_id = 'r1'")
        con.commit()
        con.close()
    else:
        old_server_opens(server.server)
    log = server.install(keeps("mod.SHORT_LIVED_S = 0"))        # some days later
    assert devices(server.server / "database.db") == (["r2"] if step > 2 else ["r1", "r2"]), log
    assert everything(server.server), log
    assert not list(server.server.rglob(".taking-over-*"))


def test_killed_between_the_two_renames(server):
    """There is no server folder at all then, only the unpacked new one."""
    server.server.rename(server.server.with_name("netgen-server.bak"))
    server.server.with_name("netgen-server.new").mkdir()
    log = server.install(keeps())
    assert devices(server.server / "database.db") == ["r1", "r2"], log
    assert everything(server.server)
    assert server.folders() == ["netgen-server", "netgen-server.bak"]


def test_a_full_disk_and_then_again(server):
    log = server.install(keeps("""
def full(*_a): raise OSError(28, "No space left on device")
mod._merge_database = mod._copy_whole = full"""))
    assert "No space left on device" in log and "the next installation tries again" in log
    old_server_opens(server.server, ["r3"])
    log = server.install(keeps("mod.SHORT_LIVED_S = 0"))       # many days later
    assert devices(server.server / "database.db") == ["r1", "r2", "r3"], log
    assert everything(server.server)


def test_only_what_failed_is_tried_again(server):
    """r1 was taken over and removed by the user afterwards."""
    server.install(keeps("""
good = mod._merge_database
def one_fails(src, dst):
    if src.name == "user_test_cases.db": raise OSError("locked")
    good(src, dst)
mod._merge_database = one_fails"""))
    assert devices(server.server / "database.db") == ["r1", "r2"]
    con = sqlite3.connect(server.server / "database.db")
    con.execute("delete from devices where device_id = 'r1'")
    con.commit()
    con.close()
    log = server.install(keeps())
    assert devices(server.server / "database.db") == ["r2"], log
    assert everything(server.server)


def test_devices_from_long_ago_do_not_come_back(server):
    """An older version took nothing over, and people went on with new
    devices for weeks."""
    server.install(TAKES_NOTHING % 0)
    old_server_opens(server.server, ["new"])
    log = server.install(keeps("mod.SHORT_LIVED_S = 0"))
    assert devices(server.server / "database.db") == ["new"]
    assert "still has devices or settings from" in log
    aside = [n for n in server.folders() if ".data-" in n]
    assert len(aside) == 1
    assert devices(server.server.with_name(aside[0]) / "database.db") == ["r1", "r2"]
    con = sqlite3.connect(server.server / "database.db")
    con.execute("delete from devices")
    con.commit()
    con.close()
    log = server.install(keeps())
    assert devices(server.server / "database.db") == [], "they came back"
    assert "still has devices or settings from" in log


def test_after_going_back_to_the_version_before(server):
    server.install(keeps())
    con = sqlite3.connect(server.server.with_name("netgen-server.bak") / "database.db")
    con.execute("insert into devices values ('back', 'back')")
    con.commit()
    con.close()
    server.server.rename(server.server.with_name("broken"))
    server.server.with_name("netgen-server.bak").rename(server.server)
    server.install(TAKES_NOTHING % 9, ok=False)
    log = server.install(keeps())
    assert devices(server.server / "database.db") == ["back", "r1", "r2"], log


def test_a_clean_start_after_the_server_was_removed(server):
    """The version before is still there. Its devices must not come back, not
    now and not with the upgrades that follow."""
    server.install(keeps())
    shutil.rmtree(server.server)
    server.install(keeps("now = time.time; mod.time.time = lambda: now() + 7200"))
    assert not devices(server.server / "database.db")
    for _ in range(2):
        old_server_opens(server.server)
        log = server.install(keeps())
        assert devices(server.server / "database.db") == [], log
        assert "still has devices or settings from" in log
        time.sleep(1.1)


def test_an_older_client_with_the_new_package(install):
    """Its commands know nothing of the marks and always remove .bak."""
    database(install.old / "database.db").close()
    (install.old / ".data-taken-over").write_text("from an earlier upgrade\n")
    assert install() == 0
    assert devices(install.root / "database.db") == ["r1", "r2"]


def test_purge_removes_the_devices_everywhere(tmp_path, monkeypatch):
    import importlib.machinery
    import importlib.util
    script = SCRIPT.with_name("netgen-uninstall")
    loader = importlib.machinery.SourceFileLoader("netgen_uninstall", str(script))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("netgen_uninstall", loader))
    loader.exec_module(mod)
    root = tmp_path / "netgen-server"
    for end in ("", ".bak", ".data-20261224-010203"):
        (tmp_path / f"netgen-server{end}").mkdir()
    (tmp_path / "netgen-server-mine").mkdir()
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(mod.os, "geteuid", lambda: 0)
    monkeypatch.setattr(sys, "argv", ["netgen-uninstall", "--purge", "--install-root", str(root)])
    monkeypatch.setattr(mod, "Path", lambda p: tmp_path / "x" / str(p).strip("/") if str(p).startswith(
        ("/etc", "/var", "/usr")) else Path(p))
    mod.main()
    assert [p.name for p in tmp_path.iterdir()] == ["netgen-server-mine"]


def test_the_list_has_every_file_that_the_server_keeps_in_its_folder():
    """A new file below /opt/netgen or /opt/OSTG needs a line in the
    installer, or an upgrade loses it."""
    import re
    mod, repo = load("netgen_install_names"), Path(__file__).resolve().parents[1]
    known = {os.path.basename(n) for n in (mod.DEVICES, *mod.DATABASES) + mod.DATA_FILES + mod.DATA_FOLDERS}
    known |= {"source_ai_settings.sh",      # only deleted
              "Dockerfile.frr", "frr.conf.template", "start-frr.sh", "resources",
              "ostg_docker", "bin", "VERSION", "netgen-venv", "share"}     # from the package
    found = set()
    for path in [repo / "run_tgen_server.py", *(repo / "utils").rglob("*.py")]:
        for name in re.findall(r"""["']/opt/(?:netgen|OSTG)/([^"'/{]+)""", path.read_text("utf-8")):
            found.add(name)
    found.discard("...")        # in comments
    assert "database.db" in found
    assert found <= known, f"not kept by an upgrade: {sorted(found - known)}"
