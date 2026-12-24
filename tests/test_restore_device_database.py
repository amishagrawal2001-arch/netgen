"""Restore the device database while the server uses it.

It used to say "successful", and then every read failed with a disk I/O
error and the restored devices were gone: the files that SQLite keeps next to
an open database were deleted by name.
"""
import contextlib
import os
import sqlite3
import threading
import time

import pytest

from tests.admin_console_host import server  # noqa: F401
from utils.device_database import DeviceDatabase


def add(db, *names):
    for name in names:
        assert db.add_device({"device_id": name, "device_name": name,
                              "interface": "ens2f0", "vlan": "10",
                              "ipv4_address": "192.0.2.1"})


def ids(db):
    """Read by a connection of its own, as after a restart of the server."""
    with contextlib.closing(sqlite3.connect(db.db_path)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return {row[0] for row in conn.execute("SELECT device_id FROM devices")}


@pytest.fixture
def db(tmp_path):
    """Twenty devices in the backup, five of them and a new one now."""
    db = DeviceDatabase(str(tmp_path / "database.db"))
    db.twenty = {f"d{n}" for n in range(20)}
    add(db, *db.twenty)
    assert db.backup_database()
    for n in range(5, 20):
        assert db.remove_device(f"d{n}")
    add(db, "new")
    return db


def kept(db):
    folder, name = os.path.split(db.db_path)
    return [os.path.join(folder, f) for f in sorted(os.listdir(folder))
            if f.startswith(name + ".before-restore.")]


def test_restore_brings_the_devices_back(db):
    assert db.restore_database() is True
    assert ids(db) == db.twenty
    assert {d["device_id"] for d in db.get_all_devices()} == db.twenty
    add(db, "later")
    # Nothing is lost for good.
    path, = kept(db)
    assert path in db.restore_note
    assert ids(DeviceDatabase(path)) == {"d0", "d1", "d2", "d3", "d4", "new"}
    assert not [f for f in os.listdir(os.path.dirname(db.db_path))
                if f.startswith(".restore-")]


def test_restore_while_the_server_reads_and_writes(db):
    """As the monitors and the requests of the clients do all the time."""
    stop, faults, done = threading.Event(), [], {"read": 0, "write": 0}
    idle = sqlite3.connect(db.db_path)      # one that somebody left open
    idle.execute("SELECT count(*) FROM devices").fetchone()

    def work(kind, step):
        while not stop.is_set():
            try:
                step()
                done[kind] += 1
            except Exception as exc:
                faults.append(f"{kind}: {exc}")
            time.sleep(0.001)

    def read():
        with contextlib.closing(sqlite3.connect(db.db_path)) as conn:
            count, = conn.execute("SELECT count(*) FROM devices").fetchone()
        assert count in (6, 20), count      # never half of it

    def write():
        with contextlib.closing(sqlite3.connect(db.db_path)) as conn, conn:
            conn.execute("UPDATE devices SET status='Running' "
                         "WHERE device_id='d1'")
    threads = [threading.Thread(target=work, args=a, daemon=True)
               for a in (("read", read), ("read", read), ("write", write))]
    for t in threads:
        t.start()
    try:
        for _ in range(5):
            assert db.restore_database() is True, db.restore_note
            assert ids(db) == db.twenty
            before = dict(done)
            deadline = time.monotonic() + 10
            while any(done[k] < before[k] + 5 for k in done):
                assert time.monotonic() < deadline, faults[:3]
                time.sleep(0.005)
    finally:
        stop.set()
        for t in threads:
            t.join(10)
        idle.close()
    assert faults == []
    assert ids(db) == db.twenty


def test_restore_of_a_backup_from_an_older_release(db):
    """It lacks what was added since; the server must not get to see that."""
    newer = {"dhcp_left", "dhcp_last_error", "bgp_ipv4_established",
             "bgp_ipv6_established", "bgp_ipv4_state", "bgp_ipv6_state"}
    with contextlib.closing(sqlite3.connect(db.backup_path)) as conn:
        had = {row[1] for row in conn.execute("PRAGMA table_info(devices)")}
        assert newer <= had
        for name in sorted(newer):
            conn.execute(f"ALTER TABLE devices DROP COLUMN {name}")
        conn.execute("DROP TABLE IF EXISTS streams")
        conn.commit()
    assert db.restore_database() is True, db.restore_note
    with contextlib.closing(sqlite3.connect(db.db_path)) as conn:
        assert had <= {row[1] for row in
                       conn.execute("PRAGMA table_info(devices)")}
        assert conn.execute("SELECT count(*) FROM streams").fetchone() == (0,)
    assert ids(db) == db.twenty
    add(db, "later")


def damaged(path):
    size = os.path.getsize(path)
    with open(path, "r+b") as f:
        f.seek(4096)
        f.write(b"\xff" * (size - 8192))


def other(path):
    os.unlink(path)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE notes (text)")
        conn.commit()


@pytest.mark.parametrize("change, says", [
    (damaged, ""), (other, "no list of devices"),
    (lambda path: open(path, "wb").write(b"not a database" * 99), ""),
    (os.unlink, "no backup yet")])
def test_a_backup_that_is_no_good_changes_nothing(db, change, says):
    change(db.backup_path)
    assert db.restore_database() is False
    assert says in db.restore_note and db.restore_note
    assert ids(db) == {"d0", "d1", "d2", "d3", "d4", "new"}
    assert kept(db) == []


def test_success_is_said_only_when_the_devices_are_there(db, monkeypatch):
    copy = DeviceDatabase._copy_database
    monkeypatch.setattr(DeviceDatabase, "_copy_database", staticmethod(
        lambda source, target: None if target == db.db_path
        else copy(source, target)))
    assert db.restore_database() is False
    assert "15 of 20 devices" in db.restore_note


def test_the_answer_says_what_happened(server, db, monkeypatch):
    monkeypatch.setattr(server.srv, "device_db", db)
    ask = lambda: server.client.post(  # noqa: E731
        "/api/device/database/restore",
        environ_base={"REMOTE_ADDR": "10.9.9.9"})
    r = ask()
    assert (r.status_code, r.get_json()["status"]) == (200, "success")
    assert kept(db)[0] in r.get_json()["message"]
    os.unlink(db.backup_path)
    r = ask()
    assert r.status_code == 500
    assert r.get_json()["error"] == \
        "Failed to restore database. There is no backup yet."
