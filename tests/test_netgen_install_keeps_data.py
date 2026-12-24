"""An upgrade with the full package keeps devices, streams and settings.

The server keeps them in its own folder, and an installation replaces that
folder: the new server started empty. The old data was in <folder>.bak, which
the next installation removed."""
import os
import sqlite3
import stat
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
    con.execute("create table devices (device_name text)")
    con.executemany("insert into devices values (?)", [(n,) for n in names])
    con.commit()
    return con


def devices(path: Path):
    con = sqlite3.connect(path)
    try:
        return [r[0] for r in con.execute("select device_name from devices order by 1")]
    finally:
        con.close()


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
    before = install.old / "database.db.before-restore.20261224"
    before.write_bytes(b"x")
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
    assert (install.root / before.name).read_bytes() == b"x"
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
        con.execute("insert into devices values ('r3')")
        con.commit()
        con.close()
    monkeypatch.setattr(install.mod, "_setup_frr_image", change)
    assert install() == 0
    assert devices(install.root / "database.db") == ["r1", "r2", "r3"]


def test_devices_that_are_there_already_are_not_replaced(install):
    database(install.old / "database.db", ["older"]).close()
    database(install.root / "database.db", ["today"]).close()
    assert install() == 0
    assert devices(install.root / "database.db") == ["today"]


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
    monkeypatch.setattr(install.mod, "_copy_database", full)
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
                con.execute("insert into devices values (?)", (f"w{n}",))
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
    assert not faults and {"r1", "r2"} <= set(devices(install.root / "database.db"))


# ── with the commands that the client really runs on the server ─────


_KEEPS = f"""#!/bin/sh
exec {sys.executable} - "$(cd "$(dirname "$0")/.." && pwd)" <<'PY'
import importlib.machinery, importlib.util, pathlib, sys
loader = importlib.machinery.SourceFileLoader("ni", {str(SCRIPT)!r})
mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("ni", loader))
loader.exec_module(mod)
mod._keep_data(pathlib.Path(sys.argv[1]))
PY
"""


def test_two_upgrades_in_a_row_through_the_client(lab):  # noqa: F811
    root = lab.root / "opt/netgen-server"
    (root / "netgen-venv").mkdir(parents=True)
    database(root / "database.db").close()
    for _ in range(2):
        got = lab.run(**_package(lab, _KEEPS))
        assert got.ok == [True], got.log
        assert devices(root / "database.db") == ["r1", "r2"], got.log
        (root / "netgen-venv").mkdir(exist_ok=True)


def test_an_upgrade_after_one_that_stopped_halfway(lab):  # noqa: F811
    """The first one stopped before it took anything over: <folder>.bak was
    the only place with the devices, and the second one removed it."""
    root = lab.root / "opt/netgen-server"
    (root / "netgen-venv").mkdir(parents=True)
    database(root / "database.db").close()
    got = lab.run(**_package(lab, "#!/bin/sh\nexit 9\n"))
    assert got.ok == [False] and not (root / "database.db").exists()
    (root / "database.db").touch()      # made by the old server, which still runs
    got = lab.run(**_package(lab, _KEEPS))
    assert got.ok == [True], got.log
    assert devices(root / "database.db") == ["r1", "r2"], got.log


def test_the_list_has_every_file_that_the_server_keeps_in_its_folder():
    """A new file below /opt/netgen or /opt/OSTG needs a line in the
    installer, or an upgrade loses it."""
    import re
    mod, repo = load("netgen_install_names"), Path(__file__).resolve().parents[1]
    known = {os.path.basename(n) for n in mod.DATABASES + mod.DATA_FILES + mod.DATA_FOLDERS}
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
