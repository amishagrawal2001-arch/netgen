"""The state of the server on the admin page: true, complete and never late."""
import os
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.admin_console_host import server  # noqa: F401
from utils import admin_status

STAT = "Id={}.service\nLoadState={}\nActiveState={}\nNRestarts={}\n" \
       "ActiveEnterTimestampMonotonic={}\nInactiveExitTimestampMonotonic={}\n"


def put(path, text=""):
    """A file where admin_status looks for it on the pretend server."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text)


def get(server, path="/api/admin/health"):
    answer = server.client.get(path)
    assert answer.status_code == 200, answer.get_data(as_text=True)[:300]
    return answer.get_json()


def texts(health, card=None):
    return [p["text"] for p in health["problems"]
            if card in (None, p["card"])]


# ---- IOMMU ----

@pytest.fixture
def grub(server, monkeypatch, tmp_path):
    """The boot settings of the pretend server, never those of this one."""
    file, real = tmp_path / "grub", os.path.exists
    file.write_text('GRUB_CMDLINE_LINUX_DEFAULT="quiet intel_iommu=on '
                    'iommu=pt"\nGRUB_CMDLINE_LINUX=""\n')
    monkeypatch.setattr(os.path, "exists", lambda p: (
        True if str(p) == "/etc/default/grub" else real(p)))
    monkeypatch.setattr(
        server.srv, "open", lambda p, *a, **k: open(
            file if str(p) == "/etc/default/grub" else p, *a, **k),
        raising=False)
    server.host.answer("cp")
    server.host.answer("update-grub")
    return file


def cpu(vendor_id):
    put(admin_status.PROC_CPUINFO, f"processor\t: 0\nvendor_id\t: {vendor_id}\n")


def iommu(server, **body):
    r = server.client.post("/api/dpdk/iommu", json=body)
    return r.status_code, r.get_json()


@pytest.mark.parametrize("vendor_id,option", [
    ("AuthenticAMD", "amd_iommu=on"), ("GenuineIntel", "intel_iommu=on")])
def test_iommu_settings_follow_the_processor_of_the_server(
        server, grub, vendor_id, option):
    cpu(vendor_id)
    grub.write_text('GRUB_CMDLINE_LINUX=""\n')
    code, answer = iommu(server, enable=True)
    assert (code, answer["success"], answer["reboot_needed"]) == (
        200, True, True)
    assert grub.read_text() == f'GRUB_CMDLINE_LINUX="{option} iommu=pt"\n'
    # The page asks for the reboot, also after it is loaded again.
    health = get(server)
    assert health["reboot_needed"] is True
    assert "IOMMU was turned on in the boot settings" in str(
        health["reboot_reasons"])
    assert get(server, "/api/admin/actions")["actions"][0]["action"] == "iommu"


def test_the_reboot_after_iommu_settings_is_in_the_list(server, grub):
    cpu("AuthenticAMD")
    grub.write_text('GRUB_CMDLINE_LINUX=""\n')
    code, answer = iommu(server, enable=True, reboot=True, confirm="REBOOT",
                         force=True)
    assert code == 200, answer
    assert [(a["action"], a["target"], a["forced"]) for a in
            get(server, "/api/admin/actions")["actions"]] == [
        ("reboot", "", True), ("iommu", "on", True)]


def test_iommu_settings_are_not_guessed(server, grub):
    before = grub.read_text()
    assert iommu(server, enable=True)[0] == 400     # no processor known
    cpu("AuthenticAMD")
    code, answer = iommu(server, enable=True, cpu_vendor="intel")
    assert code == 400 and "AMD processor, not Intel" in answer["error"]
    assert grub.read_text() == before
    assert not server.host.ran("update-grub")


def test_iommu_off_removes_the_options_of_the_dpdk_install_too(server, grub):
    cpu("GenuineIntel")
    put(admin_status.PROC_CMDLINE, "ro quiet intel_iommu=on iommu=pt\n")
    assert iommu(server, enable=False)[1]["reboot_needed"] is True
    assert grub.read_text() == ('GRUB_CMDLINE_LINUX_DEFAULT="quiet"\n'
                                'GRUB_CMDLINE_LINUX=""\n')


def test_no_reboot_is_asked_for_what_already_runs(server, grub):
    cpu("GenuineIntel")
    put(admin_status.PROC_CMDLINE, "ro intel_iommu=on iommu=pt\n")
    put(f"{admin_status.SYS_IOMMU}/dmar0")
    code, answer = iommu(server, enable=True)
    assert (answer["success"], answer["reboot_needed"]) == (True, False)
    assert "No reboot is needed" in answer["message"]
    assert get(server)["reboot_needed"] is False


def test_iommu_that_the_bios_keeps_off_is_no_success(ready, grub):
    """The options are there since the last reboot, and it is still off."""
    cpu("GenuineIntel")
    put(admin_status.PROC_CMDLINE, "ro intel_iommu=on iommu=pt\n")
    code, answer = iommu(ready, enable=True, reboot=True, confirm="REBOOT",
                         force=True)
    assert (code, answer["success"], answer["reboot_needed"]) == (
        200, False, False)
    assert "BIOS" in answer["error"] and answer["message"] == answer["error"]
    assert not ready.host.ran("reboot")     # it would change nothing
    last = get(ready, "/api/admin/actions")["actions"][0]
    assert (last["action"], last["rc"]) == ("iommu", "fail")
    # Without DPDK nothing needs it. With DPDK it is a problem.
    assert texts(get(ready), "dpdk") == []
    ready.host.answer("pkg-config", out="23.11.0\n")
    ready.srv._ADMIN_CHECKS = admin_status.Checks()
    assert any("BIOS" in text for text in texts(get(ready), "dpdk"))


def test_a_new_reboot_reason_keeps_the_old_ones(server):
    put(admin_status.REBOOT_MARKER, "# x\n#   - Hugepages need it\n")
    admin_status.set_reboot_reason("IOMMU ", "IOMMU needs it")
    admin_status.set_reboot_reason("IOMMU ", "IOMMU needs it")
    assert admin_status.reboot_reasons() == [
        "Hugepages need it", "IOMMU needs it"]


@pytest.mark.parametrize("others", ["", "#   - Hugepages need it\n"])
@pytest.mark.parametrize("asked_by", [
    "IOMMU was turned on in the boot settings",
    "IOMMU intel_iommu=on + iommu=pt added to GRUB",    # the DPDK install
])
def test_iommu_that_is_put_back_needs_no_reboot(
        server, grub, others, asked_by):
    """On, then off again before any reboot: nothing is left to apply."""
    cpu("GenuineIntel")
    put(admin_status.PROC_CMDLINE, "ro quiet\n")
    put(admin_status.REBOOT_MARKER, f"# x\n{others}#   - {asked_by}\n")
    assert iommu(server, enable=False)[1]["reboot_needed"] is False
    health = get(server)
    assert health["reboot_needed"] is bool(others)
    assert "IOMMU" not in str(health["reboot_reasons"])
    # And on again, once more.
    assert iommu(server, enable=True)[1]["reboot_needed"] is True
    assert "IOMMU was turned on" in str(get(server)["reboot_reasons"])


def test_a_reboot_request_without_a_reason_stays(server, grub):
    cpu("GenuineIntel")
    put(admin_status.PROC_CMDLINE, "ro quiet\n")
    put(admin_status.REBOOT_MARKER)
    iommu(server, enable=False)
    assert get(server)["reboot_needed"] is True


@pytest.mark.parametrize("options,in_use,enabled,words", [
    ("quiet", ["ivhd0"], True, "AMD IOMMU enabled"),    # on without an option
    ("amd_iommu=on iommu=pt", ["ivhd0"], True, "(passthrough mode)"),
    ("amd_iommu=on iommu=pt", [], False, "BIOS"),       # asked for, not there
    ("quiet", [], False, "not enabled in kernel"),
])
def test_iommu_state_comes_from_the_kernel(
        server, options, in_use, enabled, words):
    cpu("AuthenticAMD")
    put(admin_status.PROC_CMDLINE, options)
    os.makedirs(admin_status.SYS_IOMMU)
    for name in in_use:
        put(f"{admin_status.SYS_IOMMU}/{name}")
    status, health = get(server, "/api/dpdk/status"), get(server)
    assert status["iommu_active"] is health["iommu"]["enabled"] is enabled
    # A released client asks for a reboot, again and again, while this is
    # false. That helps only when the boot option is missing.
    assert status["iommu_enabled"] is (enabled or "iommu=on" in options)
    assert words in status["iommu_details"]
    assert health["iommu"]["cmdline_excerpt"] == options


@pytest.mark.parametrize("vendor_id,answer", [
    ("AuthenticAMD", "amd"), ("GenuineIntel", "intel"),
    ("0x41", "unknown")])
def test_the_processor_is_not_guessed(server, vendor_id, answer):
    cpu(vendor_id)
    assert get(server, "/api/dpdk/cpu-vendor")["vendor"] == answer


# ---- the table of tools ----

@pytest.fixture
def tools(server, monkeypatch):
    """dnsmasq and libpcap come from other packages than the table names."""
    have = {name: f"/usr/bin/{name}" for name in (
        "arping", "lldpcli", "ip", "ping", "dnsmasq", "docker", "ib_send_bw")}
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: have.get(name))
    installed = {"iputils-arping": "3:20240117", "lldpd": "1.0.18",
                 "iproute2": "6.1.0", "iputils-ping": "3:20240117",
                 "dnsmasq-base": "2.90", "libpcap0.8t64": "1.10.4",
                 "perftest": "24.01"}
    owners = {"/usr/bin/dnsmasq": "dnsmasq-base",
              "/lib/x86_64-linux-gnu/libpcap.so.0.8": "libpcap0.8t64:amd64"}
    host = server.host
    run = host.run
    states = {}

    def dpkg(cmd, **kw):
        if cmd[0] != "dpkg-query":
            return run(cmd, **kw)
        if cmd[1] == "-W":
            known = {n: installed[n] for n in cmd[4:] if n in installed}
            out = [f"{n}\t{v}\t{states.get(n, 'ii ')}\n"
                   for n, v in known.items()]
            if "dnsmasq" in cmd:    # removed, but its settings are left
                out.append("dnsmasq\t2.90\trc \n")
        else:
            known = {p: owners[p] for p in cmd[2:] if p in owners}
            out = [f"{owner}: {p}\n" for p, owner in known.items()]
        return SimpleNamespace(returncode=1, stdout="".join(out), stderr="")
    monkeypatch.setattr(admin_status.subprocess, "run", dpkg)
    host.answer("ldconfig", out=(
        "\tlibpcap.so.0.8 (libc6,x86-64) => "
        "/lib/x86_64-linux-gnu/libpcap.so.0.8\n"))
    return {"have": have, "installed": installed, "states": states,
            "owners": owners}


def table(server):
    return {row["name"]: row
            for row in get(server, "/api/admin/deps")["packages"]}


def test_the_table_names_the_real_package_and_its_version(server, tools):
    rows = table(server)
    assert (rows["lldpd"]["version"], rows["lldpd"]["package"],
            rows["lldpd"]["note"]) == ("1.0.18", "lldpd", "")
    for name, package, version, note in (
            ("dnsmasq", "dnsmasq-base", "2.90", ""),    # what netgen installs
            ("libpcap0.8", "libpcap0.8t64", "1.10.4",
             "Found, from another package (libpcap0.8t64).")):
        assert rows[name]["installed"] is True
        assert (rows[name]["package"], rows[name]["version"],
                rows[name]["note"]) == (package, version, note)
    assert rows["ethtool"]["installed"] is False
    assert rows["ethtool"]["version"] == ""


def test_the_table_has_what_netgen_needs_most(server, tools, monkeypatch):
    rows = table(server)
    assert {name: rows[name]["criticality"] for name in rows
            if not rows[name]["installable"]} == {
        "Docker": "critical", "FRR image": "recommended", "DPDK": "optional",
        "RDMA tools": "optional", "Ollama": "optional", "Telemetry": "optional"}
    # Docker is installed, but it is down.
    assert rows["Docker"]["installed"] is True
    assert rows["Docker"]["note"] == "It does not answer."
    assert "Not known" in rows["FRR image"]["note"]
    assert (rows["FRR image"]["installed"], rows["FRR image"]["known"],
            rows["DPDK"]["known"]) == (False, False, True)
    assert (rows["RDMA tools"]["installed"],
            rows["RDMA tools"]["version"]) == (True, "24.01")
    assert rows["Ollama"]["installed"] is False
    monkeypatch.setattr(admin_status, "_docker_client", DockerEngine)
    rows = table(server)
    assert (rows["Docker"]["version"], rows["FRR image"]["installed"]) == (
        "28.1", True)
    # Not there is known: no word about a Docker that does not answer.
    monkeypatch.setattr(DockerEngine, "images_there", {})
    row = table(server)["FRR image"]
    assert (row["installed"], row["known"], row["note"]) == (False, True, "")


def test_all_that_is_missing_can_be_installed(server, tools, monkeypatch):
    """"Basic tools: 1 missing: Ollama", and no button for it."""
    def install(**ollama):
        monkeypatch.setattr(server.srv, "_local_ollama", lambda: ollama)
        return {n: row["install"] for n, row in table(server).items()
                if row["install"]}
    assert install() == {"ethtool": "package", "DPDK": "dpdk",
                         "Ollama": "ollama", "Telemetry": "telemetry"}
    # It runs, but without a model it can't answer.
    assert install(version="0.40", models=0)["Ollama"] == "model"
    assert "no language model" in table(server)["Ollama"]["note"]
    assert "Ollama" not in install(version="0.40", models=2, runs_on="It runs on the GPU (NVIDIA L40S).")
    assert table(server)["Ollama"]["note"] == "It runs on the GPU (NVIDIA L40S)."
    # Only Docker can make the image.
    monkeypatch.setattr(admin_status, "_docker_client", DockerEngine)
    monkeypatch.setattr(DockerEngine, "images_there", {})
    assert install()["FRR image"] == "image"
    del tools["have"]["docker"], tools["have"]["ib_send_bw"]

    def no_docker():
        raise ConnectionError("Docker is not here")
    monkeypatch.setattr(admin_status, "_docker_client", no_docker)
    kinds = install()
    assert (kinds["Docker"], kinds["RDMA tools"]) == ("docker", "rdma")
    assert "FRR image" not in kinds
    assert table(server)["FRR image"]["note"] == "It needs Docker first."


def test_the_table_says_how_to_get_what_it_can_not_install(server, tools):
    for name in ("Docker", "DPDK", "RDMA tools", "Ollama"):
        r = server.client.post("/api/admin/deps/install", json={"name": name})
        assert r.status_code == 400
        assert "manifest" not in r.get_json()["error"]
    assert not server.host.ran("install_tool.sh")


@pytest.mark.parametrize("state", ["iF ", "iU ", "iHR"])
def test_a_tool_whose_install_failed_is_not_present(server, tools, state):
    """dnsmasq "Present" right above "Could not install dnsmasq": its program
    was there, but the package could not be set up."""
    tools["states"]["dnsmasq-base"] = state
    row = table(server)["dnsmasq"]
    assert (row["installed"], row["unfinished"], row["install"]) == (
        False, True, "package")
    assert "stopped half way" in row["note"]
    # And it can be installed again, which finishes it.

    def finish(cmd):
        if "install_tool.sh" not in " ".join(cmd):
            return False
        tools["states"].clear()
        return True
    server.host.answers.insert(0, (finish, 0, "PACKAGE-RESULT ok reason=\n"))
    r = server.client.post("/api/admin/deps/install", json={"name": "dnsmasq"})
    assert r.status_code == 200 and r.get_json()["installed"] is True
    cmd, = server.host.ran("install_tool.sh")
    # Not the package dnsmasq: that starts a name server.
    assert cmd[-2:] == ["package", "dnsmasq-base"]
    assert table(server)["dnsmasq"]["install"] == ""


def test_rdma_tools_that_are_half_installed(server, tools, monkeypatch):
    tools["owners"]["/usr/bin/ib_send_bw"] = "perftest"
    assert table(server)["RDMA tools"]["installed"] is True
    tools["states"]["perftest"] = "iU "
    row = table(server)["RDMA tools"]
    assert (row["installed"], row["unfinished"], row["install"]) == (
        False, True, "rdma")
    assert "stopped half way" in row["note"]


def test_a_package_that_waits_for_another_one_is_installed(server, tools):
    tools["states"]["dnsmasq-base"] = "it "
    assert table(server)["dnsmasq"]["installed"] is True


def test_the_reason_why_a_package_was_not_installed(server, tools):
    why = ("The package system could not install ethtool: ethtool could not "
           "be set up: no space left on device")
    server.host.answer("bash", code=1, out=(
        f"apt says a lot\n[✗] {why}\nPACKAGE-RESULT failed reason={why}\n"))
    r = server.client.post("/api/admin/deps/install", json={"name": "ethtool"})
    assert r.status_code == 500
    assert r.get_json()["error"] == why
    assert r.get_json()["stdout"].startswith("apt says a lot")
    # Nothing was said, or the program is still not there.
    server.host.answer("bash", code=1, out="")
    r = server.client.post("/api/admin/deps/install", json={"name": "ethtool"})
    assert r.get_json()["error"] == "The install stopped before its end."
    server.host.answer("bash", out="PACKAGE-RESULT ok reason=\n")
    r = server.client.post("/api/admin/deps/install", json={"name": "ethtool"})
    assert r.status_code == 500 and "is not there" in r.get_json()["error"]


def test_a_package_is_installed_outside_of_the_service(server, tools, monkeypatch):
    """The service has not all rights of root: a package that makes a user
    can't be set up there."""
    from utils import systemd_scope
    monkeypatch.setattr(systemd_scope, "outside_of_the_service",
                        lambda what, limit=0, env=None: [
                            "systemd-run", what, *sorted(env), "--"])
    server.client.post("/api/admin/deps/install", json={"name": "ethtool"})
    cmd, = server.host.ran("install_tool.sh")
    assert cmd[:5] == ["systemd-run", "netgen installs ethtool",
                       "APT_LOCK_WAIT", "HOME", "--"]


def test_an_installed_package_is_in_the_last_changes(server, tools):
    server.host.answer("bash")
    server.client.post("/api/admin/deps/install", json={"name": "ethtool"})
    last = get(server, "/api/admin/actions")["actions"][0]
    assert (last["action"], last["target"]) == ("install_package", "ethtool")


# ---- health ----

class DockerEngine:
    """Docker with an FRR image, two running devices and a stopped one."""
    images_there = {"netgen-frr:latest": 1766000000}
    asked = 0

    def __init__(self):
        type(self).asked += 1
        self.api = self

    def version(self):
        return {"Version": "28.1"}

    def info(self):
        return {"DockerRootDir": "/data/docker"}

    def containers(self, all=False):
        return [{"Names": [f"/{name}"], "State": state} for name, state in (
            ("ostg-frr-a", "running"), ("dhcp-frr-b", "running"),
            ("ostg-frr-c", "exited"), ("someone-elses", "running"))]

    def images(self, name=None):
        created = self.images_there.get(name)
        return [{"Created": created}] if created else []

    def close(self):
        pass


@pytest.fixture
def ready(server, monkeypatch):
    """A server without any problem and without DPDK."""
    monkeypatch.setattr(admin_status, "_docker_client", DockerEngine)
    up = time.monotonic()
    server.uptime = up
    server.services = {
        "containerd": ["loaded", "active", 0, int((up - 9000) * 1e6), 1],
        "docker": ["loaded", "active", 0, int((up - 9000) * 1e6), 1]}
    server.host.answers.insert(0, (
        lambda cmd: cmd[:2] == ["systemctl", "show"] and "docker" in cmd,
        0, _Live(lambda: "\n".join(
            STAT.format(name, *state)
            for name, state in server.services.items()))))
    server.host.answer("systemctl", "show", "netgen-server",
                       out="ActiveState=active\nMainPID=1\nMemoryCurrent=\n")
    server.host.answer("pkg-config", code=1)
    server.host.answer("dpkg-query", code=1)
    server.host.answer("lsblk", out='{"blockdevices": []}')
    monkeypatch.setattr(server.srv, "__file__", str(
        server.host.root / "program" / "run_tgen_server.py"))
    put(server.host.root / "program" / "utils" / "build_stamp.json",
        '{"commit": "abc1234", "date": "2026-12-23T10:00:00-08:00"}')
    server.disk = {"free": 50}
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(
        total=100 * 1024**3, free=server.disk["free"] * 1024**3))
    monkeypatch.setattr(server.srv, "_STARTUP_NETGEN_VERSION",
                        get_version())
    return server


class _Live(str):
    """The answer of a command, made again each time it is read."""

    def __new__(cls, make):
        text = super().__new__(cls, "live")
        text.make = make
        return text

    def strip(self, *_a):
        return self.make().strip()


def get_version():
    from importlib.metadata import version
    try:
        return version("ostg-trafficgen")
    except Exception:
        return "unknown"


def test_health_of_a_server_without_problems(ready):
    health = get(ready)
    assert health["problems"] == []
    assert health["summary"] == {"level": "ok",
                                 "text": "Ready. No problems found."}
    engine = health["engine"]
    assert (engine["docker_ok"], engine["docker_version"],
            engine["docker_error"]) == (True, "28.1", "")
    assert engine["frr_image"]["present"] is True
    assert engine["frr_image"]["created"].startswith("2025-12-1")
    assert engine["containers"] == {"running": 2, "stopped": 1}
    assert engine["containerd"]["active"] is True
    assert engine["containerd"]["restarting"] is False
    assert health["build"] == {"commit": "abc1234",
                               "date": "2026-12-23T10:00:00-08:00"}
    assert health["busy"] == {"kind": "", "text": "", "since": ""}
    assert (health["last_install"], health["auth_required"]) == (None, False)
    assert health["dpdk"]["ready"] is False
    assert health["dpdk"]["next_step"] == "Install DPDK."
    assert health["dpdk"]["vendor_copy"] is None
    # What released clients read is still there.
    assert health["issues"] == [] and health["health"] == "healthy"
    for field in ("disk", "rdma", "service", "system", "tools_present",
                  "netgen_version", "hugepages", "vfio", "tx_worker"):
        assert field in health


@pytest.mark.parametrize("state,restarting", [
    ([3, 120, 125], True),          # came back two minutes ago
    ([3, 7200, 7205], False),       # has been quiet for two hours
    ([0, 120, 125], False),         # started by a person
])
def test_a_service_that_restarts_by_itself_is_a_warning(
        ready, state, restarting):
    restarts, active, left = state
    ready.services["containerd"] = [
        "loaded", "active", restarts, int((ready.uptime - active) * 1e6),
        int((ready.uptime - left) * 1e6)]
    health = get(ready)
    service = health["engine"]["containerd"]
    assert (service["restarts"], service["restarting"]) == (
        restarts, restarting)
    since = time.mktime(time.strptime(service["since"][:19],
                                      "%Y-%m-%dT%H:%M:%S"))
    assert abs(time.time() - active - since) < 5
    assert bool(texts(health, "engine")) is restarting
    assert health["summary"]["level"] == ("warn" if restarting else "ok")
    assert service["affects_devices"] is restarting
    assert bool(service["note"]) is restarting


def _restarts(server, *names):
    """These services came back by themselves two minutes ago."""
    for name in names:
        server.services[name] = [
            "loaded", "active", 262, int((server.uptime - 120) * 1e6),
            int((server.uptime - 125) * 1e6)]


def _device_containers(monkeypatch, *states):
    monkeypatch.setattr(DockerEngine, "containers", lambda self, all=True: [
        {"Names": [f"/ostg-frr-device{n}"], "State": state}
        for n, state in enumerate(states)])


@pytest.mark.parametrize("name", ["containerd", "docker"])
@pytest.mark.parametrize("states", [(), ("exited",)])
def test_restarts_are_no_warning_while_no_device_runs(
        ready, monkeypatch, name, states):
    """The console said "Unstable" on a server where no protocol ran:
    Kubernetes there made containerd restart all day."""
    _restarts(ready, name)
    _device_containers(monkeypatch, *states)
    health = get(ready)
    assert health["engine"]["containers"]["running"] == 0
    assert health["problems"] == []
    assert health["summary"]["text"] == "Ready. No problems found."
    service = health["engine"][
        {"docker": "docker_service"}.get(name, name)]
    # Nothing is hidden: the number is still there, with what it means.
    assert (service["restarts"], service["affects_devices"]) == (262, False)
    assert "nothing is affected" in service["note"]


def test_restarts_with_a_device_say_what_can_happen(ready, monkeypatch):
    """Running containers are not stopped by a restart of containerd, so
    their sessions are not lost. A stop of Docker can end them."""
    _restarts(ready, "containerd", "docker")
    _device_containers(monkeypatch, "running")
    low, docker = texts(get(ready), "engine")
    assert low.startswith("containerd, which Docker needs, restarted by "
                          "itself 262 times")
    assert "Devices keep running" in low and "lose" not in low
    assert docker.startswith("Docker restarted by itself 262 times")
    assert "lose their sessions" in docker


@pytest.mark.parametrize("state,named", [("active", True),
                                         ("inactive", False)])
def test_kubernetes_is_named_only_where_it_runs(
        ready, monkeypatch, state, named):
    ready.services["kubelet"] = ["loaded", state, 0, 1, 1]
    _device_containers(monkeypatch)
    assert get(ready)["engine"]["containerd"]["note"] == ""     # no restarts
    _restarts(ready, "containerd", "docker")
    engine = get(ready)["engine"]
    assert ("Kubernetes" in engine["containerd"]["note"]) is named
    assert "Kubernetes" not in engine["docker_service"]["note"]
    assert "kubelet" not in engine


@pytest.mark.parametrize("docker_ok,late", [(False, None), (True, 45)])
def test_restarts_are_named_while_docker_does_not_answer(docker_ok, late):
    """Then nobody knows whether a device runs, and they may be the reason."""
    service = {"active": True, "restarts": 3, "since": "", "restarting": True}
    given = {"docker_ok": docker_ok, "containerd": service,
             "containers": {"running": 0 if docker_ok else None},
             "docker_service": None}
    engine = admin_status.with_restart_notes(given, late)
    assert engine["containerd"]["affects_devices"] is True
    assert "may not answer" in engine["containerd"]["note"]
    assert engine["docker_service"] is None
    assert given["containerd"] == {"active": True, "restarts": 3, "since": "",
                                   "restarting": True}      # kept as it was


def test_an_unknown_service_is_not_called_stopped(ready):
    ready.services["containerd"] = ["not-found", "inactive", 0, 0, 0]
    health = get(ready)
    assert health["engine"]["containerd"] is None
    assert health["problems"] == []


def test_docker_that_is_down_is_the_first_problem(ready, monkeypatch):
    def down():
        raise ConnectionError("connection refused\nmore")
    monkeypatch.setattr(admin_status, "_docker_client", down)
    ready.disk["free"] = 12
    health = get(ready)
    assert health["engine"]["docker_ok"] is False
    assert health["engine"]["docker_error"] == "connection refused"
    assert [p["level"] for p in health["problems"]] == ["bad", "warn"]
    assert health["summary"]["level"] == "bad"
    assert health["summary"]["text"].startswith("Not ready. Docker ")
    assert health["summary"]["text"].endswith(" And 1 more.")


@pytest.mark.parametrize("error, here, says", [
    ("Error while fetching server API version: ('Connection aborted.', "
     "FileNotFoundError(2, 'No such file or directory'))", False,
     "It is not installed on this server."),
    ("Error while fetching server API version: ('Connection aborted.', "
     "FileNotFoundError(2, 'No such file or directory'))", True,
     "Its service is not running."),
    ("Error while fetching server API version: ('Connection aborted.', "
     "ConnectionRefusedError(111, 'Connection refused'))", True,
     "Its service is not running."),
    ("Error while fetching server API version: ('Connection aborted.', "
     "PermissionError(13, 'Permission denied'))", True,
     "netgen has no permission to use it."),
    ("something else\nmore", True, "something else"),
    ("", True, "no answer"),
])
def test_the_console_says_in_words_why_docker_does_not_answer(
        ready, monkeypatch, error, here, says):
    """Seen on a fresh server without Docker: Python's own words."""
    def down():
        raise RuntimeError(error)
    monkeypatch.setattr(admin_status, "_docker_client", down)
    which = admin_status.shutil.which
    monkeypatch.setattr(admin_status.shutil, "which", lambda name, *a, **k: (
        "/usr/bin/docker" if here else None) if name == "docker" else which(name, *a, **k))
    assert get(ready)["engine"]["docker_error"] == says


@pytest.mark.parametrize("question", ["containers", "images"])
def test_docker_that_only_tells_its_version_is_not_healthy(
        ready, monkeypatch, question):
    """A fault in its containers leaves the first answer working."""
    def stuck(self, *_a, **_k):
        raise TimeoutError("Read timed out. (read timeout=2)")
    monkeypatch.setattr(DockerEngine, question, stuck)
    health = get(ready)
    engine = health["engine"]
    assert (engine["docker_ok"], engine["docker_version"]) == (False, "28.1")
    assert "timed out" in engine["docker_error"]
    assert engine["frr_image"]["present"] is None       # not known
    if question == "containers":
        assert engine["containers"] == {"running": None, "stopped": None}
    assert health["summary"]["level"] == "bad"
    assert "does not answer all questions" in texts(health, "engine")[0]
    assert "FRR image is missing" not in str(health["problems"])
    row = {r["name"]: r for r in get(ready, "/api/admin/deps")[
        "packages"]}["FRR image"]
    assert row["known"] is False and "Not known" in row["note"]


@pytest.mark.parametrize("fault", ["folder", "date"])
def test_small_faults_of_docker_do_not_stop_devices(ready, monkeypatch, fault):
    def stuck(self):
        raise TimeoutError("Read timed out. (read timeout=2)")
    if fault == "folder":
        monkeypatch.setattr(DockerEngine, "info", stuck)
    else:
        monkeypatch.setattr(DockerEngine, "images_there", {
            "netgen-frr:latest": "yesterday"})
    health = get(ready)
    assert health["engine"]["docker_ok"] is True
    assert health["engine"]["containers"] == {"running": 2, "stopped": 1}
    assert health["engine"]["frr_image"]["present"] is True
    assert health["problems"] == []


def test_a_missing_frr_image_is_named(ready, monkeypatch):
    monkeypatch.setattr(DockerEngine, "images_there", {})
    monkeypatch.delenv("NETGEN_FRR_IMAGE", raising=False)
    monkeypatch.delenv("OSTG_FRR_IMAGE", raising=False)
    health = get(ready)
    assert health["engine"]["frr_image"] == {"present": False, "created": ""}
    assert "FRR image is missing" in texts(health, "engine")[0]
    # An image under its old name is used, so it counts.
    monkeypatch.setattr(DockerEngine, "images_there",
                        {"ostg-frr:latest": 1766000000})
    assert get(ready)["engine"]["frr_image"]["present"] is True


def test_health_does_not_wait_for_what_hangs(ready, monkeypatch):
    """The client gives up after 4 seconds and calls the server offline."""
    let_go = threading.Event()

    def hangs(*_a, **_k):
        let_go.wait(60)
        raise OSError("too late")
    real = admin_status.subprocess.run
    monkeypatch.setattr(admin_status, "_docker_client", hangs)
    monkeypatch.setattr(shutil, "disk_usage", hangs)
    monkeypatch.setattr(admin_status.subprocess, "run", lambda cmd, **k: (
        hangs() if cmd[0] in ("systemctl", "lsblk") else real(cmd, **k)))
    threads = threading.active_count()
    try:
        start = time.monotonic()
        health = get(ready)
        assert time.monotonic() - start < 3.3
        assert health["engine"]["docker_ok"] is False
        assert "Docker does not answer. Devices may not start." in texts(health)
        assert {"disk", "server"} <= {p["card"] for p in health["problems"]}
        # The next one does not wait at all, and nothing piles up.
        start, hanging = time.monotonic(), threading.active_count()
        get(ready)
        assert time.monotonic() - start < 1
        assert threading.active_count() <= hanging
        assert hanging - threads < 10
    finally:
        let_go.set()


def test_health_never_fails(ready, monkeypatch):
    def broken(*_a, **_k):
        raise RuntimeError("broken")
    for name in ("_dpdk_libraries", "_jobs_now", "_netgen_service",
                 "_netgen_folders", "_netgen_disks", "_mounted_disks",
                 "_block_devices", "_rdma_state", "_netgen_build"):
        monkeypatch.setattr(ready.srv, name, broken)
    monkeypatch.setattr(admin_status, "engine_state", broken)
    monkeypatch.setattr(admin_status, "service_states", broken)
    health = get(ready)
    assert health["upgrade_running"] is False
    assert "not known whether an install" in " ".join(texts(health, "server"))
    assert health["summary"]["level"] == "bad"


# ---- the runner of the checks ----

def test_a_slow_check_gives_its_last_answer():
    checks, slow = admin_status.Checks(), threading.Event()
    slow.set()
    answers = iter("abc")

    def check():
        value = next(answers)
        slow.wait(5)
        return value
    asked = {"x": (check, 0.2)}
    assert checks.run(asked) == ({"x": "a"}, {})
    slow.clear()
    values, late = checks.run(asked)
    assert values == {"x": "a"} and late["x"] >= 0.2
    checks._kept["x"] = (time.monotonic() - 601, 0, "a")    # too old to show
    assert checks.run(asked)[0] == {"x": None}
    slow.set()
    until = time.monotonic() + 2
    while checks._running and time.monotonic() < until:
        time.sleep(0.01)
    assert checks._kept["x"][2] == "b"      # it was never started twice


def test_a_check_that_fails_keeps_the_others():
    values, late = admin_status.Checks().run({
        "bad": (lambda: 1 / 0, 1), "good": (lambda: 7, 1)})
    assert (values, late) == ({"bad": None, "good": 7}, {})


# ---- disks ----

def test_each_disk_is_named_once(monkeypatch, tmp_path):
    where = {"/opt/x": ("/dev/sda2", "/"), "/var/lib/y": ("/dev/sda2", "/"),
             "/data/docker": ("/dev/sdb1", "/data")}
    free = {"/": 12, "/data": 0.5}
    monkeypatch.setattr(admin_status, "_disk_of", where.get)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: SimpleNamespace(
        total=100 * 1024**3, free=int(free[p] * 1024**3)))
    main, data = admin_status.disks([
        ("Program", "/opt/x"), ("Data", "/var/lib/y"),
        ("Docker", "/data/docker")])
    assert main == {"name": "Main disk", "path": "/", "free_mb": 12288,
                    "total_mb": 102400, "free_percent": 12.0, "level": "warn"}
    assert (data["name"], data["level"]) == ("Docker", "bad")


@pytest.mark.parametrize("place", [
    "/tmp", "/var/lib/netgen", "/opt/netgen-server"])
@pytest.mark.parametrize("free_mb,total_mb,level", [
    (0, 4096, "bad"), (900, 4096, "bad"), (500, 512, "warn")])
def test_every_disk_that_health_calls_low_is_a_problem(
        ready, monkeypatch, place, free_mb, total_mb, level):
    """A full /tmp was in `issues`, while the page said "Ready"."""
    mb, large = 1024 * 1024, shutil.disk_usage
    monkeypatch.setattr(admin_status, "_disk_of", lambda path: (
        (place, place) if path == place else ("/dev/sda2", "/")))
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(
        total=total_mb * mb, free=free_mb * mb) if str(path) == place
        else large(path))
    health = get(ready)
    assert any("Disk " in issue for issue in health["issues"])
    assert [(p["level"], p["card"]) for p in health["problems"]] == [
        (level, "disk")]
    disk = next(d for d in health["disks"] if d["path"] == place)
    assert (disk["free_mb"], disk["level"]) == (free_mb, level)


@pytest.mark.parametrize("free_mb,percent,level", [
    (50000, 50, "ok"), (50000, 14.9, "warn"), (50000, 9.9, "bad"),
    (1000, 50, "bad"), (1000, 98, "warn")])     # small, but almost empty
def test_when_a_disk_is_too_full(free_mb, percent, level):
    assert admin_status._disk_level(free_mb, percent) == level


def test_a_folder_that_is_not_there_yet_is_on_the_disk_above(tmp_path):
    assert admin_status._disk_of(str(tmp_path / "a" / "b")) == \
        admin_status._disk_of(str(tmp_path))


# ---- DPDK ----

def dpdk(**changes):
    health = {"dpdk": {"installed": True}, "tx_worker": {"present": True},
              "hugepages": {"mounted": True, "per_size": {"2MB": 0, "1GB": 4}}}
    for key, value in changes.items():
        health[key] = value
    return admin_status.dpdk_next_step(health, None)


def test_dpdk_is_ready_only_with_all_its_parts():
    assert dpdk() == (True, "")
    assert dpdk(reboot_needed=True)[0] is True      # it works without it
    for part, words in (
            ({"dpdk": {}}, "Install DPDK"),
            ({"tx_worker": {}}, "Run Install DPDK again"),
            ({"hugepages": {"mounted": True, "per_size": {"2MB": 0}}},
             "Set aside memory"),
            ({"hugepages": {"mounted": False, "per_size": {"2MB": 8}}},
             "not mounted"),
            # A reboot helps only where the pages come back by themselves.
            ({"hugepages": {"saved": True}, "reboot_needed": True},
             "Reboot the server"),
            ({"hugepages": {"saved": False}, "reboot_needed": True},
             "Set aside memory"),
            ({"hugepages": {"saved": True}}, "Set aside memory")):
        ready, step = dpdk(**part)
        assert ready is False and words in step


def test_dpdk_from_nvidia_is_found_but_not_used(ready):
    put(f"{admin_status.VENDOR_DPDK}/lib/x86_64-linux-gnu/pkgconfig/"
        f"libdpdk.pc", "Name: DPDK\nVersion: 22.11.2404\n")
    health = get(ready)
    assert health["dpdk"]["installed"] is False
    assert health["dpdk"]["vendor_copy"]["version"] == "22.11.2404"
    assert "netgen can't use it" in health["dpdk"]["next_step"]
    assert health["problems"] == []         # not set up is no fault
    row = {r["name"]: r for r in get(ready, "/api/admin/deps")[
        "packages"]}["DPDK"]
    assert row["installed"] is False and "netgen can't use it" in row["note"]


def test_dpdk_that_is_installed_but_not_ready_is_a_problem(ready):
    ready.host.answer("pkg-config", out="23.11.0\n")
    health = get(ready)
    assert health["dpdk"]["ready"] is False
    assert texts(health, "dpdk")[0].startswith(
        "DPDK is installed but not ready.")


# ---- network cards ----

DEVBIND = """
Network devices using DPDK-compatible driver
============================================
0000:2c:00.0 'Ethernet Controller E810-C 1593' drv=vfio-pci unused=ice

Network devices using kernel driver
===================================
0000:01:00.0 'NetXtreme BCM5720 165f' if=eno1 drv=tg3 unused=vfio-pci *Active*
0000:2b:00.0 'Ethernet Controller E810-C 1593' if=ens2f0 drv=ice unused=vfio-pci
0000:3b:00.0 'MT2910 Family [ConnectX-7] 1021' if=ens3np0 drv=mlx5_core unused=

Other DMA devices
=================
0000:00:04.0 'Sky Lake-E CBDMA Registers 2021' unused=ioatdma,vfio-pci
"""


@pytest.fixture
def cards(server, monkeypatch):
    """Four cards, one of them owned by DPDK, a DMA engine, and the USB
    network port of the server's own management."""
    pci = server.host.pci
    server.host.card("ens3np0", "0000:3b:00.0", "mlx5_core")
    server.host.on_top("idrac")
    for address, kind, vendor, device, driver in (
            ("0000:01:00.0", "020000", "14e4", "165f", "tg3"),
            ("0000:2b:00.0", "020000", "8086", "1593", "ice"),
            ("0000:2c:00.0", "020000", "8086", "1593", "vfio-pci"),
            ("0000:3b:00.0", "020700", "15b3", "1021", "mlx5_core"),
            ("0000:00:04.0", "088000", "8086", "2021", "ioatdma")):
        server.host.pci_device(address, driver)
        (pci / address / "class").write_text(f"0x{kind}\n")
        (pci / address / "vendor").write_text(f"0x{vendor}\n")
        (pci / address / "device").write_text(f"0x{device}\n")
    # The first port of a card names its virtual cards; those are not its own.
    (pci / "0000:2b:00.0" / "virtfn0").symlink_to(pci / "0000:01:00.0")
    links = {"eno1": (True, 1000), "ens2f0": (False, None),
             "ens3np0": (None, None)}
    srv = server.srv
    monkeypatch.setattr(srv, "_get_link_info", lambda name: {
        "carrier": links[name][0], "speed_mbps": links[name][1],
        "duplex": None, "operstate": "down"})
    monkeypatch.setattr(srv, "_ethtool_drvinfo",
                        lambda name: {"fw_version": f"fw of {name}"})
    monkeypatch.setattr(srv, "_get_lldp_neighbor",
                        lambda name: {"port_id": f"at {name}"})
    return server


def rows(server):
    return {row["pci"]: row for row in get(
        server, "/api/dpdk/interfaces")["interfaces"]}


def test_a_card_looks_the_same_with_and_without_the_dpdk_tools(cards):
    without = rows(cards)
    cards.host.answer(cards.script, out=DEVBIND)
    assert rows(cards) == without
    assert sorted(without) == ["0000:01:00.0", "0000:2b:00.0",
                               "0000:2c:00.0", "0000:3b:00.0"]
    card = without["0000:2b:00.0"]
    assert (card["name"], card["driver"], card["status"], card["vendor"],
            card["model"]) == ("ens2f0", "ice", "kernel-bound", "Intel",
                               "E810-XXVDA4")
    assert card["drvinfo"] == {"fw_version": "fw of ens2f0"}
    assert card["lldp_neighbor"] == {"port_id": "at ens2f0"}
    # A card that DPDK owns is in the list too, without a name.
    card = without["0000:2c:00.0"]
    assert (card["has_interface"], card["status"], card["kernel_driver"],
            card["link_state"], card["usable"]) == (
        False, "dpdk-bound", "", "unknown", True)


def test_each_card_says_whether_it_is_for_tests(cards):
    found = rows(cards)
    card = found["0000:01:00.0"]
    assert (card["management"], card["usable"]) == (True, False)
    assert "default route" in card["management_reason"]
    for pci in ("0000:2b:00.0", "0000:3b:00.0"):
        assert (found[pci]["management"], found[pci]["management_reason"],
                found[pci]["usable"]) == (False, "", True)
    # The same rule as the bind that follows.
    r = cards.client.post("/api/dpdk/bind", json={"interface": "eno1"})
    assert r.get_json()["code"] == "MANAGEMENT_CARD"
    cards.host.default4 = cards.host.default4.replace("eno1", "ens2f0")
    assert rows(cards)["0000:2b:00.0"]["management"] is True


def test_cards_are_listed_when_the_management_card_is_not_known(cards):
    cards.host.ip_broken = True
    card = rows(cards)["0000:2b:00.0"]
    assert card["management"] is False
    assert "could not check" in card["management_reason"]


def test_the_link_of_a_card(cards):
    found = rows(cards)
    assert [(found[p]["link_state"], found[p]["speed_mbps"]) for p in (
        "0000:01:00.0", "0000:2b:00.0", "0000:3b:00.0")] == [
        ("up", 1000), ("down", None), ("down", None)]
    assert isinstance(found["0000:01:00.0"]["link"], dict)
    state = cards.srv._link_state
    assert state({"carrier": None, "operstate": "unknown"}) == "unknown"
    assert state({}) == "unknown"


def test_the_card_of_a_virtual_machine_has_its_name(cards):
    cards.host.bind_to_dpdk("ens3np0", "0000:3b:00.0")
    cards.host.card("ens3np0", "0000:3b:00.0", "virtio-pci", below="virtio0")
    assert rows(cards)["0000:3b:00.0"]["name"] == "ens3np0"


# ---- RDMA ----

def rdma_problems(server):
    server.srv._ADMIN_CHECKS = admin_status.Checks()
    health = get(server)
    return (health["rdma"]["usable"], health["summary"]["text"],
            health["issues"])


def test_missing_rdma_modules_matter_only_with_a_card_for_them(
        ready, monkeypatch):
    """After a good install on a server without such a card the first line
    of the page was a warning about them."""
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: f"/bin/{name}")
    monkeypatch.setattr(admin_status, "loaded_modules",
                        lambda names: {name: False for name in names})
    # ens2f0 is an Intel E810, and eno1 can't do it.
    usable, text, issues = rdma_problems(ready)
    assert usable is True and "ib_uverbs" in text
    assert "kernel modules missing" in issues[0]
    ready.host.bind_to_dpdk("ens2f0", "0000:2b:00.0")
    ready.host.card("ens3", "0000:00:03.0", "virtio-pci", below="virtio0")
    assert rdma_problems(ready) == (False, "Ready. No problems found.", [])
    # An InfiniBand card needs no name that we know.
    ready.host.pci_device("0000:5e:00.0", "other")
    (ready.host.pci / "0000:5e:00.0" / "class").write_text("0x020700\n")
    assert rdma_problems(ready)[0] is True


# ---- login ----

def test_a_list_of_logins_counts_as_a_login(server, monkeypatch):
    monkeypatch.setattr(server.srv, "_AUTH_TOKEN_MAP", {"t0k": "viewer"})
    assert get(server, "/api/health")["auth_required"] is True
    r = server.client.get("/api/admin/health",
                          headers={"Authorization": "Bearer t0k"})
    assert r.get_json()["auth_required"] is True


# ---- build ----

def test_a_checkout_knows_its_commit(server, tmp_path):
    (tmp_path / ".git").write_text("")
    server.host.answer("git", out="abc1234 2026-12-23T10:00:00-08:00\n")
    assert admin_status.build_stamp(str(tmp_path)) == {
        "commit": "abc1234", "date": "2026-12-23T10:00:00-08:00"}
    server.host.answer("git", code=128)     # git refuses another's folder
    assert admin_status.build_stamp(str(tmp_path)) is None


@pytest.mark.parametrize("changes,commit", [("", "abc1234"),
                                            (" M x.py", "abc1234+")])
def test_a_package_knows_its_commit(monkeypatch, tmp_path, changes, commit):
    """setup.py writes it down, the server reads it."""
    import runpy

    import setuptools
    from setuptools.command.build_py import build_py
    monkeypatch.setattr(setuptools, "setup", lambda **_k: None)
    monkeypatch.setattr(build_py, "run", lambda self: None)
    root = Path(__file__).resolve().parents[1]
    command = runpy.run_path(str(root / "setup.py"))["BuildPy"].__new__(
        runpy.run_path(str(root / "setup.py"))["BuildPy"])
    command.build_lib = str(tmp_path)
    git = {"log": "abc1234 2026-12-23T10:00:00-08:00\n", "status": changes}
    command.run.__globals__["_git"] = lambda what, *_a: git[what].strip()
    assert admin_status.build_stamp(str(tmp_path)) is None
    (tmp_path / "utils").mkdir()
    command.run()
    assert admin_status.build_stamp(str(tmp_path)) == {
        "commit": commit, "date": "2026-12-23T10:00:00-08:00"}
    # Without git the package is built all the same.
    command.run.__globals__["_git"] = None
    command.run()
