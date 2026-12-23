"""The admin console says what is true, also when something can't be read."""
import re
import subprocess
from types import SimpleNamespace

import pytest

from tests.admin_console_host import PAGE, server  # noqa: F401
from utils import frr_docker
from utils.device_database import DeviceDatabase


def get(server, path, **kw):
    return server.client.get(path, **kw)


# ---- containers ----

class Container:
    def __init__(self, docker, name, status="running"):
        self.docker, self.name, self.status = docker, name, status
        self.image = SimpleNamespace(tags=["netgen-frr:latest"])

    def stop(self, timeout=None):
        self.status = "exited"

    def remove(self, force=False):
        if self.docker.remove_error:
            raise RuntimeError(self.docker.remove_error)
        del self.docker.all[self.name]


class Docker:
    """The part of the Docker library that the container list uses."""

    def __init__(self):
        self.all, self.down, self.remove_error = {}, False, None
        self.containers = self

    def add(self, name, status="running"):
        self.all[name] = Container(self, name, status)

    def answer(self):
        if self.down:
            raise ConnectionError("Connection refused")

    def ping(self):
        self.answer()

    def list(self, all=False, **_kw):
        self.answer()
        return [c for c in self.all.values()]

    def get(self, name):
        self.answer()
        if name not in self.all:
            raise frr_docker.docker.errors.NotFound(f"No such container: {name}")
        return self.all[name]


@pytest.fixture
def docker(monkeypatch):
    docker = Docker()
    monkeypatch.setattr(frr_docker.docker, "from_env", lambda **_kw: docker)
    manager = frr_docker.FRRDockerManager.__new__(frr_docker.FRRDockerManager)
    manager.client, manager.container_prefix = docker, "ostg-frr"
    docker.torn_down = []
    for step in ("_remove_vrf", "_release_vrf_table",
                 "_remove_loopback_addresses"):
        monkeypatch.setattr(
            manager, step,
            lambda device, *_a, step=step: docker.torn_down.append(step))
    monkeypatch.setattr(frr_docker._LazyFRRManager, "_real", manager)
    monkeypatch.setattr(DeviceDatabase, "get_device",
                        lambda self, device_id, strict=False: None)
    return docker


@pytest.fixture
def broken_db(tmp_path):
    db = DeviceDatabase(str(tmp_path / "device.db"))
    (tmp_path / "broken.db").write_bytes(b"not a database" * 100)
    db.db_path = str(tmp_path / "broken.db")
    return db


def test_an_unreadable_device_list_is_not_an_empty_one(broken_db):
    assert broken_db.get_all_devices() == []            # as callers know it
    with pytest.raises(Exception):
        broken_db.get_all_devices(strict=True)


def test_no_container_is_called_left_over_without_the_device_list(
        server, docker, broken_db, monkeypatch):
    docker.add("ostg-frr-a")
    monkeypatch.setattr(server.srv, "device_db", broken_db)
    row, = get(server, "/api/admin/containers").get_json()["containers"]
    assert row["has_db_row"] is None


def test_a_container_past_the_first_thousand_devices_is_not_left_over(
        server, docker, monkeypatch):
    docker.add("ostg-frr-d1500")
    docker.add("ostg-frr-gone")

    def devices(limit=1000, **_kw):
        return [{"device_id": f"d{i}"} for i in range(2000)][:limit]
    monkeypatch.setattr(server.srv.device_db, "get_all_devices", devices)
    rows = get(server, "/api/admin/containers").get_json()["containers"]
    assert {r["device_id"]: r["has_db_row"] for r in rows} == {
        "d1500": True, "gone": False}


def test_the_cleanup_job_keeps_containers_when_devices_are_unreadable(
        docker, broken_db, monkeypatch):
    """The periodic cleanup took every container for a left over one."""
    docker.add("ostg-frr-a")
    monkeypatch.setattr("utils.device_database.DeviceDatabase",
                        lambda: broken_db)
    assert frr_docker.cleanup_all_containers() == 0
    assert "ostg-frr-a" in docker.all


def test_docker_that_does_not_answer_is_not_an_empty_list(server, docker):
    docker.add("ostg-frr-a")
    docker.down = True
    r = get(server, "/api/admin/containers")
    assert r.status_code == 503
    assert "Docker is not answering" in r.get_json()["error"]
    # Status endpoints keep their empty list, and say why it is empty.
    d = get(server, "/api/bgp/status").get_json()
    assert (d["docker_available"], d["docker_containers"]) == (False, [])
    docker.down = False
    d = get(server, "/api/bgp/status").get_json()
    assert d["docker_available"] and len(d["docker_containers"]) == 1


def remove(server, *names):
    r = server.client.post("/api/admin/containers/remove",
                           json={"names": list(names)}, headers=PAGE)
    return r.get_json()


def test_a_container_that_docker_kept_is_not_reported_as_removed(
        server, docker):
    docker.add("ostg-frr-a")
    docker.remove_error = "removal of container is already in progress"
    d = remove(server, "ostg-frr-a")
    assert (d["success_count"], d["failure_count"]) == (0, 1)
    assert "already in progress" in d["results"][0]["error"]


def test_removal_without_docker_or_without_the_container_fails(
        server, docker):
    d = remove(server, "ostg-frr-gone")
    assert d["failure_count"] == 1
    assert "no container with this name" in d["results"][0]["error"]
    docker.add("ostg-frr-a")
    docker.down = True
    d = remove(server, "ostg-frr-a")
    assert "Connection refused" in d["results"][0]["error"]
    assert docker.torn_down.count("_remove_vrf") == 0   # nothing was removed


def test_only_the_chosen_container_of_a_device_goes(server, docker):
    """A device whose DHCP mode changed has two; the other one is in use."""
    docker.add("ostg-frr-a")
    docker.add("dhcp-frr-a", "exited")
    assert remove(server, "dhcp-frr-a")["success_count"] == 1
    assert list(docker.all) == ["ostg-frr-a"]
    assert docker.torn_down == []           # the other one still needs it
    assert remove(server, "ostg-frr-a")["success_count"] == 1
    assert "_remove_vrf" in docker.torn_down


def test_a_restart_does_not_promise_that_no_device_runs(
        server, broken_db, monkeypatch):
    monkeypatch.setattr(server.srv, "device_db", broken_db)
    assert server.srv._running_work()["devices"] is None


# ---- the last changes ----

def test_the_last_changes_are_kept_over_a_restart(server):
    server.host.answer("ip", "link", "set")
    post = server.client.post
    assert get(server, "/api/admin/actions").get_json() == {"actions": []}
    post("/api/admin/iface/eno1/down", json={},
         environ_base={"REMOTE_ADDR": "10.9.9.9"})          # refused
    post("/api/admin/iface/ens2f0/down", json={"force": True},
         environ_base={"REMOTE_ADDR": "10.9.9.9"})
    post("/api/admin/iface/bad%20name/down", json={})       # nothing tried
    d = get(server, "/api/admin/actions?limit=20").get_json()["actions"]
    assert [(a["action"], a["target"], a["forced"], a["rc"], a["caller"])
            for a in d] == [
        ("iface_down", "ens2f0", True, "ok", "10.9.9.9"),
        ("iface_down", "eno1", False, "refused", "10.9.9.9")]
    assert re.search(r"T\d\d:\d\d:\d\d[+-]\d\d:\d\d$", d[0]["time"])
    assert (server.state / "actions.jsonl").exists()
    newest = get(server, "/api/admin/actions?limit=1").get_json()["actions"]
    assert newest == d[:1]


def test_the_list_of_changes_stays_short_and_survives_a_bad_line(server):
    file = server.state / "actions.jsonl"
    file.write_text('{"action": "bi')
    with server.srv.app.test_request_context():
        for i in range(server.srv._ADMIN_ACTIONS_KEEP + 5):
            server.srv._admin_audit("bind", f"card{i}", rc="ok")
    assert len(file.read_text().splitlines()) == server.srv._ADMIN_ACTIONS_KEEP
    d = get(server, "/api/admin/actions?limit=9999").get_json()["actions"]
    assert d[0]["target"] == f"card{server.srv._ADMIN_ACTIONS_KEEP + 4}"


# ---- the server log ----

def log(text, who="python3[7]"):
    return f"Dec 24 10:00:01 host {who}: {text}"


LOG = [     # oldest first
    log("2026-12-24 10:00:01,1 - ERROR - [BGP] old problem"),
    log("2026-12-24 10:00:02,1 - INFO - all well - WARNING - not one"),
    log("printed text"),
    log("2026-12-24 10:00:03,1 - ERROR - request failed"),
    log("Traceback (most recent call last):"),
    log('  File "x.py", line 1, in f'),
    log("ValueError: Bearer abc123"),
    log("netgen-server.service: Failed with result 'exit-code'.",
        "systemd[1]"),
    log("Started netgen-server.service - netgen.", "systemd[1]"),
    log("2026-12-24 10:00:04,1 - WARNING - [DHCP] pool is full"),
    *[log(f"2026-12-24 10:00:05,1 - INFO - GET /api/{i}")
      for i in range(1000)],
]


@pytest.fixture
def journal(monkeypatch):
    """journalctl --reverse with the lines of LOG."""
    started = []

    class Journal:
        def __init__(self, cmd, **_kw):
            assert cmd[0] == "journalctl" and "--reverse" in cmd
            started.append(cmd)
            self.stdout, self.error = iter(LOG[::-1]), ""

        def kill(self):
            pass

        def communicate(self):
            return "", self.error
    monkeypatch.setattr(subprocess, "Popen", Journal)
    Journal.started = started
    return Journal


def test_warnings_are_found_behind_a_thousand_other_lines(server, journal):
    d = get(server, "/api/admin/journal"
                    "?lines=500&level=warning&since_hours=24").get_json()
    assert journal.started[0][-2:] == ["--since", "24 hours ago"]
    assert d["complete"] and d["count"] == len(d["lines"])
    expected = [LOG[0], *LOG[3:8], LOG[9]]
    expected[4] = expected[4].replace("abc123", "[REDACTED]")
    assert d["lines"] == expected


def test_the_log_filter_by_level_and_number(server, journal):
    d = get(server, "/api/admin/journal?lines=1&level=warning").get_json()
    assert d["lines"] == [LOG[9]]
    d = get(server, "/api/admin/journal?level=error").get_json()
    assert LOG[9] not in d["lines"] and LOG[3] in d["lines"]
    for bad in ("level=loud", "since_hours=x", "since_hours=0",
                "since_hours=1%20or%20so"):
        assert get(server, f"/api/admin/journal?{bad}").status_code == 400


def test_a_log_that_is_too_long_to_search_says_so(
        server, journal, monkeypatch):
    class Endless(journal):
        killed = False

        def __init__(self, cmd, **kw):
            super().__init__(cmd, **kw)
            self.stdout = self.lines()

        def lines(self):
            while not self.killed:
                yield LOG[1]

        def kill(self):
            self.killed = True
    monkeypatch.setattr(subprocess, "Popen", Endless)
    monkeypatch.setattr(server.srv, "_JOURNAL_SEARCH_SEC", 0.05)
    d = get(server, "/api/admin/journal?level=warning").get_json()
    assert d["complete"] is False
    assert "searched back to Dec 24 10:00:01" in d["lines"][0]


def test_a_log_that_cannot_be_read_is_an_error(server, journal, monkeypatch):
    def none(self, cmd, **_kw):
        self.stdout, self.error = iter(()), "No journal files were found."
    monkeypatch.setattr(journal, "__init__", none)
    r = get(server, "/api/admin/journal?level=warning")
    assert r.status_code == 500
    assert "No journal files" in r.get_json()["error"]


def test_the_plain_log_can_be_limited_in_time(server):
    server.host.answer("journalctl", out="a\nb\n")
    d = get(server, "/api/admin/journal?lines=5&since_hours=2").get_json()
    assert d["lines"] == ["a", "b"]
    assert server.host.commands[-1][-2:] == ["--since", "2 hours ago"]
    get(server, "/api/admin/journal?lines=5")
    assert "--since" not in server.host.commands[-1]
