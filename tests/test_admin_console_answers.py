"""The admin console says what is true, also when something can't be read."""
import io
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
    assert "does not answer" in d["results"][0]["error"]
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


# ---- hugepages ----

GB = 1024 * 1024        # in kB


@pytest.fixture
def pages(server, tmp_path, monkeypatch):
    """A pretend server with 250 GB free of 256 GB."""
    from utils import hugepages

    class Pages:
        std, total, free = 2048, 256 * GB, 250 * GB
        sysctl, tmpfiles = tmp_path / "sysctl.conf", tmp_path / "tmpfiles.conf"

        def meminfo(self):
            (tmp_path / "meminfo").write_text(
                f"MemTotal: {self.total} kB\nMemAvailable: {self.free} kB\n"
                f"Hugepagesize: {self.std} kB\n")

        def file(self, size_kb):
            return tmp_path / f"hugepages-{size_kb}kB" / "nr_hugepages"

        def now(self, size_kb):
            return int(self.file(size_kb).read_text())

        def set(self, number, size=None, **more):
            self.meminfo()
            return server.client.post("/api/dpdk/hugepages", json={
                "num_pages": number, **more,
                **({"page_size": size} if size else {})})

    pages = Pages()
    for size in (2048, GB):
        pages.file(size).parent.mkdir()
        pages.file(size).write_text("0")
    monkeypatch.setattr(hugepages, "MEMINFO", str(tmp_path / "meminfo"))
    monkeypatch.setattr(hugepages, "SYS_DIR", str(tmp_path))
    monkeypatch.setattr(hugepages, "SYSCTL_FILE", str(pages.sysctl))
    monkeypatch.setattr(hugepages, "TMPFILES_FILE", str(pages.tmpfiles))
    server.host.answer("mountpoint")
    pages.meminfo()
    return pages


def test_pages_of_the_standard_size_come_back_at_the_next_start(pages):
    d = pages.set(1024).get_json()
    assert (d["success"], d["actual_allocated"], d["persisted"]) == (
        True, 1024, True)
    assert d["persist_path"] == str(pages.sysctl)
    assert "vm.nr_hugepages = 1024\n" in pages.sysctl.read_text()
    assert not pages.tmpfiles.exists()


def test_small_pages_are_not_saved_as_1gb_pages(pages):
    """vm.nr_hugepages counts in the standard size. 1024 of 2 MB became
    1,024 GB at the next start of a server whose standard size is 1 GB."""
    pages.std = GB
    d = pages.set(1024).get_json()
    assert d["success"] and d["persist_path"] == str(pages.tmpfiles)
    assert not pages.sysctl.exists()
    line = pages.tmpfiles.read_text().splitlines()[-1]
    assert line == f"w {pages.file(2048)} - - - - 1024"
    # Pages of the other size are saved next to them.
    assert pages.set(4, "1GB").get_json()["persist_path"] == str(pages.sysctl)
    assert "vm.nr_hugepages = 4\n" in pages.sysctl.read_text()
    assert pages.set(512).status_code == 200
    assert "vm.nr_hugepages = 4\n" in pages.sysctl.read_text()
    assert pages.tmpfiles.read_text().splitlines()[-1].endswith(" 512")


def test_1gb_pages_on_a_server_with_2mb_pages(pages):
    pages.sysctl.write_text("vm.nr_hugepages = 1024\n")
    assert pages.set(8, "1GB").get_json()["persist_path"] == str(pages.tmpfiles)
    assert pages.sysctl.read_text() == "vm.nr_hugepages = 1024\n"


def test_the_wrong_number_of_an_older_netgen_goes(pages):
    from utils import hugepages
    pages.std = GB
    pages.meminfo()
    pages.sysctl.write_text("# Written by netgen\nvm.nr_hugepages = 1024\n")
    assert "1,024 GB" in hugepages.why_next_start_fails()
    assert pages.set(1024).status_code == 200
    assert not pages.sysctl.exists()
    assert hugepages.why_next_start_fails() == ""


@pytest.mark.parametrize("was, stays", [(2048, False), (GB, True)])
def test_the_number_from_before_a_new_standard_size_goes(pages, was, stays):
    """The file says which size it was written for. 1024 pages of 2 MB there
    became 1,024 GB after default_hugepagesz=1G, and the advice of the page,
    "Set the hugepages again", did not help."""
    from utils import hugepages
    pages.std = was
    assert pages.set(1024 if was == 2048 else 4,
                     "2MB" if was == 2048 else "1GB").status_code == 200
    pages.std = GB
    assert pages.set(1024).status_code == 200
    assert pages.sysctl.exists() is stays
    assert hugepages.why_next_start_fails() == ""


@pytest.mark.parametrize("small, giant, missing", [
    (0, 0, True), (0, 16, False), (1024, 0, False)])
def test_pages_of_every_size_count_in_the_health_answer(
        server, tmp_path, monkeypatch, small, giant, missing):
    """The numbers in /proc/meminfo are those of the standard size only. The
    light of a server that DPDK can use was yellow."""
    files = {"/proc/mounts": "none /mnt/huge hugetlbfs rw 0 0\n",
             "/proc/meminfo": "HugePages_Total: 0\nHugePages_Free: 0\n",
             "/sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages": f"{small}\n",
             "/sys/kernel/mm/hugepages/hugepages-1048576kB/nr_hugepages": f"{giant}\n"}

    def fake(path, *a, **k):
        if str(path) not in files:
            return open(path, *a, **k)
        copy = tmp_path / "file"
        copy.write_text(files[str(path)])
        return open(copy, *a, **k)
    monkeypatch.setattr(server.srv, "open", fake, raising=False)
    server.host.answer("pkg-config", out="24.11.1\n")
    health = server.client.get("/api/admin/health").get_json()
    assert health["hugepages"]["per_size"] == {"2MB": small, "1GB": giant}
    assert ("DPDK installed but no hugepages allocated" in health["issues"]) is missing


def test_pages_that_leave_no_memory_are_refused(server, pages):
    r = pages.set(300, "1GB")
    d = r.get_json()
    assert (r.status_code, d["code"], d["can_force"]) == (
        409, "NOT_ENOUGH_MEMORY", False)
    assert "250 GB free" in d["error"]
    assert "Set at most 246." in d["error"]     # 4 GB stay free
    # More than there is stays impossible, whoever insists.
    assert pages.set(300, "1GB", force=True).status_code == 409
    assert pages.now(GB) == 0 and not pages.tmpfiles.exists()
    assert pages.set(246, "1GB").status_code == 200
    # What is set aside already does not count as free, nor twice.
    pages.free = 4 * GB
    assert pages.set(246, "1GB").status_code == 200
    assert pages.set(100, "1GB").status_code == 200
    pages.free = 1 * GB
    assert "Set at most 100." in pages.set(101, "1GB").get_json()["error"]


def test_a_large_server_may_give_most_of_its_memory_away(server, pages):
    """5 % of 1.5 TB is 77 GB: 64 GB of 100 free GB were refused."""
    pages.total, pages.free = 1536 * GB, 100 * GB
    assert pages.set(64, "1GB").status_code == 200


def test_the_last_free_memory_can_be_had_after_a_question(server, pages):
    pages.free = 12 * GB
    r = pages.set(10, "1GB")
    d = r.get_json()
    assert (r.status_code, d["code"], d["can_force"]) == (
        409, "NOT_ENOUGH_MEMORY", True)
    assert "leaves only 2.0 GB free" in d["error"]
    assert "Set at most 8." in d["error"]
    assert pages.now(GB) == 0
    assert pages.set(10, "1GB", force="true").status_code == 409
    assert pages.set(10, "1GB", force=True).status_code == 200
    assert pages.now(GB) == 10
    last = server.client.get("/api/admin/actions").get_json()["actions"][0]
    assert (last["action"], last["forced"]) == ("hugepages", True)


def test_fewer_pages_than_asked_for_are_not_called_done(
        server, pages, monkeypatch):
    """The kernel gives what it finds in one piece."""
    real_open = open

    def kernel(given):
        def open_(path, mode="r", *a, **kw):
            if str(path) == str(pages.file(2048)) and "w" in mode:
                pages.file(2048).write_bytes(given.encode())
                return io.StringIO()        # what was asked for is lost
            return real_open(path, mode, *a, **kw)
        return open_
    monkeypatch.setattr("builtins.open", kernel("100"))
    d = pages.set(1024).get_json()
    assert d["actual_allocated"] == 100
    assert "Only 100 of 1024" in d["message"]
    monkeypatch.setattr("builtins.open", kernel("0"))
    r = pages.set(1024)
    assert r.status_code == 500 and r.get_json()["success"] is False


def test_a_failed_mount_gives_back_only_the_new_pages(server, pages):
    pages.file(2048).write_text("512")
    server.host.answer("mountpoint", code=1)
    server.host.answer("mkdir")

    def fails(cmd, **_kw):
        if "hugetlbfs" in cmd:
            raise subprocess.CalledProcessError(32, cmd)
        return server.host.run(cmd)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(subprocess, "run", fails)
        patch.setattr(server.srv, "_systemd_run_available", lambda: None)
        assert pages.set(1024).status_code == 500
    assert pages.now(2048) == 512


# ---- the report ----

@pytest.fixture
def report(server, monkeypatch):
    """Export Report on a server whose own answers are given here."""
    answers = {
        "/api/admin/health": {
            "hostname": "lab", "vfio": {"vfio_pci_loaded": True},
            "problems": [{"level": "bad", "text": "Docker is <down>."}]},
        "/api/interfaces": [{"name": "ens2f0", "operstate": "up", "mtu": 1500,
                             "ip_addresses": [[2, "10.0.0.6", "255.0.0.0"]]}],
        "/api/dpdk/interfaces": {"interfaces": [
            {"name": "ens2f0", "driver": "ice", "card_model": "E810"},
            {"name": "0000:2c:00.0 (no interface)", "driver": "vfio-pci"}]},
        "/api/rdma/devices": {"devices": []},
        "/api/streams/orphans": {"orphans": []},
    }
    for path, answer in answers.items():
        rule = next(r for r in server.srv.app.url_map.iter_rules()
                    if r.rule == path and "GET" in r.methods)
        monkeypatch.setitem(
            server.srv.app.view_functions, rule.endpoint,
            server.srv.require_role("viewer")(
                lambda path=path: server.srv.jsonify(answers[path])
                if answers[path] is not None else ("no", 500)))
    return answers


def test_the_report_works_after_a_bind(server, report):
    server.client.post("/api/admin/bind_history", json={
        "pci": "0000:2b:00.0", "name": "ens2f0", "kernel_driver": "ice"})
    r = get(server, "/api/admin/report.html")
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and html.startswith("<!DOCTYPE html>")
    for text in ("0000:2b:00.0", "E810", "10.0.0.6", "(no interface)",
                 "Docker is &lt;down&gt;."):
        assert text in html
    assert "could not be read" not in html.lower()


def test_the_report_names_what_it_could_not_read(server, report):
    report["/api/rdma/devices"] = report["/api/admin/health"] = None
    html = get(server, "/api/admin/report.html").get_data(as_text=True)
    assert "Could not be read: server health, RDMA cards." in html
    assert "MISSING" not in html        # unknown is not missing


def test_the_report_is_complete_with_a_login(server, report, monkeypatch):
    monkeypatch.setattr(server.srv, "_AUTH_TOKEN_MAP", {"t0k": "viewer"})
    assert get(server, "/api/admin/report.html").status_code == 401
    r = get(server, "/api/admin/report.html",
            headers={"Authorization": "Bearer t0k"})
    html = r.get_data(as_text=True)
    assert "E810" in html and "Could not be read" not in html


# ---- what a card was called before DPDK took it ----

def test_an_empty_value_does_not_replace_what_unbind_needs(server):
    def post(**row):
        r = server.client.post("/api/admin/bind_history",
                               json={"pci": "0000:2b:00.0", **row})
        assert r.get_json()["recorded"] is True
        history = get(server, "/api/admin/bind_history").get_json()["history"]
        row = history["0000:2b:00.0"]
        return row["name"], row["kernel_driver"]
    assert post(name="ens2f0", kernel_driver="ice") == ("ens2f0", "ice")
    assert post(name="", kernel_driver="") == ("ens2f0", "ice")
    assert post(name="ens2f0", kernel_driver="igb_uio") == ("ens2f0", "ice")
    assert post(name="ens9", kernel_driver="mlx5_core") == (
        "ens9", "mlx5_core")


def test_bind_history_keeps_what_an_unwritable_folder_put_in_tmp(server):
    (server.state / "bind_fallback.json").write_text(
        '{"0000:01:00.0": {"name": "eno1", "kernel_driver": "tg3"}}')
    server.client.post("/api/admin/bind_history",
                       json={"pci": "0000:2b:00.0", "name": "ens2f0"})
    history = get(server, "/api/admin/bind_history").get_json()["history"]
    assert set(history) == {"0000:01:00.0", "0000:2b:00.0"}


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
