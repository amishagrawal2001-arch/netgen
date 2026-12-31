"""Docker and Ollama from the "Basic tools" of the admin console.

"Basic tools 1 missing: Ollama": the table named it and offered nothing. The
install is install_tool.sh (test_install_tool_script.py). Here are the checks
before it, the server and the page.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from resources.dpdk import install_checks as ic
from tests._admin_page import health, run_page
from tests.admin_console_host import server as console  # noqa: F401
from tests.test_admin_console_guards import install_running, post
from tests.test_install_checks import UBUNTU, rows, server as pretend  # noqa: F401


# ─── the checks before it ────────────────────────────────────────────────────

SITES = {s for s in ic.OLLAMA_SITES}


@pytest.fixture
def host(pretend, monkeypatch):  # noqa: F811
    pretend.offers.update({"docker.io": UBUNTU, "zstd": UBUNTU, "curl": UBUNTU})
    pretend.answers |= SITES
    pretend.has = set()
    monkeypatch.setattr(ic.shutil, "which", lambda name: (
        f"/usr/bin/{name}" if name in pretend.has else None))
    monkeypatch.setattr(ic.os, "uname", lambda: os.uname_result(
        ("Linux", "h", "6.8", "", pretend.machine)))
    pretend.machine = "x86_64"
    return pretend


def test_a_fresh_server_can_get_docker(host):
    answer = ic.check("docker")
    assert answer["can_start"], answer
    assert "1 package to install" in rows(answer)["packages"]["text"]
    assert "kubernetes" not in rows(answer)


DOCKER = "https://download.docker.com/linux/ubuntu"


@pytest.fixture
def cluster(host):
    """A server of a Kubernetes cluster: containerd.io without Docker. It
    can't be there together with docker.io."""
    host.installed["containerd.io"] = "2.4.3-1"
    host.offers.update({"docker-ce": DOCKER, "docker-ce-cli": DOCKER})
    host.has = {"kubelet"}
    return host


def test_docker_comes_from_where_the_containerd_is_from(cluster, capsys):
    answer = ic.check("docker")
    row = rows(answer)["packages"]
    assert answer["can_start"], answer
    assert "2 packages to install" in row["text"]
    assert "Docker's own package source, like containerd.io 2.4.3-1" in \
        row["text"]
    assert rows(answer)["kubernetes"]["state"] == "warn"
    # The script holds that version, so apt can't take another one.
    ic.main(["docker-packages"])
    assert capsys.readouterr().out == \
        "docker-ce docker-ce-cli containerd.io=2.4.3-1\n"
    del cluster.installed["containerd.io"]
    ic.main(["docker-packages"])
    assert capsys.readouterr().out == "docker.io\n"


def test_the_containerd_that_is_here_is_never_replaced(cluster):
    cluster.effects["docker-ce"] = (
        "The following packages will be upgraded:\n  containerd.io\n")
    answer = ic.check("docker")
    row = rows(answer)["packages"]
    assert not answer["can_start"] and "replace containerd.io" in row["text"]
    assert "newer containerd.io than 2.4.3-1" in row["fix"]


def test_a_containerd_without_its_package_source(cluster):
    del cluster.offers["docker-ce"], cluster.offers["docker-ce-cli"]
    answer = ic.check("docker")
    row = rows(answer)["packages"]
    assert not answer["can_start"] and "no package source" in row["text"]
    assert "docs.docker.com/engine/install" in row["fix"]


def test_docker_without_internet(host):
    host.answers = set()
    answer = ic.check("docker")
    assert not answer["can_start"]
    assert rows(answer)["internet"]["state"] == "stop"


def test_a_fresh_server_can_get_ollama(host):
    answer = ic.check("ollama")
    assert answer["can_start"], answer
    found = rows(answer)
    assert "2 packages to install" in found["packages"]["text"]
    assert found["disk"]["text"].endswith("8.0 GB needed.")
    assert found["gpu"]["state"] == "note"
    host.card("0000:41:00.0", "0x10de", "0x030200", "nvidia")
    assert rows(ic.check("ollama"))["gpu"]["state"] == "ok"


def test_ollama_needs_all_of_its_sites(host):
    """A company network can allow GitHub, but not where its files are."""
    host.answers -= {"release-assets.githubusercontent.com:443"}
    answer = ic.check("ollama")
    assert not answer["can_start"]
    row = rows(answer)["internet"]
    assert "release-assets.githubusercontent.com" in row["text"]
    assert row["fix"].startswith("Allow this site in the firewall")
    host.answers = set()
    assert rows(ic.check("ollama"))["internet"]["fix"].startswith(
        "Give the server internet access, allow these sites")


def test_with_a_proxy_only_the_proxy_has_to_answer(host):
    host.apt_config = 'Acquire::http::Proxy "http://proxy.example:3128/";\n'
    host.answers = {"proxy.example:3128"}
    answer = ic.check("ollama")
    assert rows(answer)["internet"]["state"] == "ok", answer
    host.answers = set()
    answer = ic.check("ollama")
    assert "The proxy of this server (proxy.example)" in \
        rows(answer)["internet"]["text"]


def test_ollama_that_only_needs_its_model(host):
    host.has = {"ollama"}
    host.answers = {"registry.ollama.ai:443"}
    answer = ic.check("ollama")
    assert answer["can_start"], answer
    assert "packages" not in rows(answer) and "busy" not in rows(answer)
    assert rows(answer)["disk"]["text"].endswith("3.0 GB needed.")


@pytest.mark.parametrize("change, id", [
    (lambda h: setattr(h, "free", 5000), "disk"),
    (lambda h: setattr(h, "machine", "riscv64"), "processor"),
])
def test_what_stops_ollama(host, change, id):
    change(host)
    answer = ic.check("ollama")
    assert not answer["can_start"] and rows(answer)[id]["state"] == "stop"


def test_the_proxy_for_the_script(host, capsys):
    host.apt_config = 'Acquire::http::Proxy "http://proxy.example:3128/";\n'
    ic.main(["proxy"])
    assert capsys.readouterr().out == "http://proxy.example:3128/\n"


# ─── the server ──────────────────────────────────────────────────────────────

@pytest.fixture
def installs(console, monkeypatch, tmp_path):  # noqa: F811
    srv = console.srv
    script = "/opt/netgen/resources/dpdk/install_tool.sh"
    is_file = os.path.isfile
    monkeypatch.setattr(os.path, "isfile", lambda p: p == script or is_file(p))
    monkeypatch.setattr(srv, "_ensure_dpdk_tree_deployed", lambda: None)
    monkeypatch.setattr(srv, "_systemd_run_available", lambda: "systemd-run")
    console.then = srv._model_after_ollama
    monkeypatch.setattr(srv, "_model_after_ollama", srv._OLLAMA_THEN_MODEL.clear)
    yield console
    for state in srv._ADMIN_INSTALL_TOOL_STATES.values():
        if state["log_path"] and is_file(state["log_path"]):
            Path(state["log_path"]).unlink()


@pytest.mark.parametrize("kind", ["docker", "ollama"])
def test_the_server_starts_the_script(installs, kind):
    r = post(installs, f"/api/admin/install_tool/{kind}")
    assert r.status_code == 200 and r.get_json()["started"], r.get_json()
    cmd = installs.host.ran("install_tool.sh")[-1]
    assert cmd[0] == "systemd-run" and cmd[-2:] == [kind, "--auto"]
    # Its log, and what the page asks for all the time.
    log = Path(r.get_json()["log_path"])
    log.write_text(f"part 1\n{kind.upper()}-RESULT failed reason=No disk space.\n")
    answer = installs.client.get(f"/api/admin/install_tool/{kind}/log").get_json()
    assert answer["running"] is True and answer["log"].startswith("part 1")
    assert installs.srv._jobs_now()[kind] is True
    assert installs.srv._busy()["kind"] == kind
    # Nothing else starts meanwhile, and only force starts it again.
    for path in ("install_dpdk", f"install_tool/{kind}", "deps/install"):
        r = post(installs, f"/api/admin/{path}", {"name": "lldpd"})
        assert (r.status_code, r.get_json()["code"]) == (409, "BUSY"), path
    # The end: the last line says why.
    installs.srv._job_states()[kind]["process"].poll = lambda: 1
    done = installs.srv._ended_installs()[kind]
    assert done["ok"] is False
    assert done["text"] == f"{kind.capitalize()} install failed: No disk space."


def test_how_it_ended_is_still_known_after_a_restart(installs):
    srv = installs.srv
    post(installs, "/api/admin/install_tool/ollama")
    srv._job_states()["ollama"]["process"].poll = lambda: 0
    srv._install_result("ollama")
    srv._job_states()["ollama"].update(process=None, return_code=None)
    srv._install_state_load()
    assert srv._job_states()["ollama"]["return_code"] == 0


def log_of(installs, kind):
    return installs.client.get(f"/api/admin/install_tool/{kind}/log").get_json()


def test_after_ollama_the_server_gets_the_model_by_itself(installs, monkeypatch):
    """The user waited for both in one window, and nothing else could be installed."""
    srv, seen = installs.srv, []
    monkeypatch.setattr(srv, "_model_after_ollama", lambda: seen.append(srv._OLLAMA_THEN_MODEL.is_set()))
    assert post(installs, "/api/admin/install_tool/ollama").status_code == 200
    for _ in range(100):
        if seen:
            break
        time.sleep(.01)
    assert seen == [True]
    # Who follows it, goes on with the model, also in the moment before it starts, and not earlier.
    assert log_of(installs, "ollama")["then"] == "model" and log_of(installs, "model")["running"] is False
    srv._job_states()["ollama"]["process"].poll = lambda: 0
    assert log_of(installs, "ollama")["then"] == "model" and log_of(installs, "model")["running"] is True
    installs.then()
    assert installs.host.ran("install_tool.sh")[-1][-2:] == ["model", "--auto"]
    assert not srv._OLLAMA_THEN_MODEL.is_set()
    model = log_of(installs, "model")
    assert model["running"] is True and log_of(installs, "ollama")["then"] == "model"
    Path(model["log_path"]).write_text("[INFO]   35% of 2019 MB\n")
    # Nothing waits for it, only another install of Ollama.
    assert srv._busy()["kind"] == "" and srv._jobs_now()["model"] is True
    monkeypatch.setattr(srv, "_local_ollama", lambda: {"version": "1", "models": 0})
    monkeypatch.setattr(srv._host_packages, "where_from", lambda _deps: {})
    row, = [r for r in installs.client.get("/api/admin/deps").get_json()["packages"] if r["name"] == "Ollama"]
    assert "is being downloaded: 35 %. Nothing has to wait" in row["note"] and row["install"] == ""
    assert post(installs, "/api/admin/install_tool/ollama").status_code == 409
    assert post(installs, "/api/admin/install_tool/telemetry").status_code == 200


@pytest.mark.parametrize("code, models", [(1, 0), (0, 1)])
def test_no_model_after_a_failed_install_or_when_one_is_here(installs, monkeypatch, code, models):
    srv = installs.srv
    post(installs, "/api/admin/install_tool/ollama")
    srv._job_states()["ollama"]["process"].poll = lambda: code
    monkeypatch.setattr(srv, "_local_ollama", lambda: {"version": "1", "models": models})
    srv._OLLAMA_THEN_MODEL.set()
    installs.then()
    assert installs.host.ran("install_tool.sh")[-1][-2:] == ["ollama", "--auto"]
    assert not srv._OLLAMA_THEN_MODEL.is_set() and log_of(installs, "ollama")["then"] == ""


def test_the_model_can_come_beside_another_install(installs):
    install_running(installs, "rdma")
    assert post(installs, "/api/admin/install_tool/model").status_code == 200
    assert installs.srv._busy()["kind"] == "rdma"


def test_other_installs_come_first(installs):
    install_running(installs, "rdma")
    r = post(installs, "/api/admin/install_tool/docker", {"force": True})
    assert (r.status_code, r.get_json()["code"]) == (409, "BUSY")
    assert not installs.host.ran("install_tool.sh")


def test_there_is_no_other_tool(installs):
    assert post(installs, "/api/admin/install_tool/vim").status_code == 404
    assert installs.client.get(
        "/api/admin/install_tool/vim/log").status_code == 404
    log = installs.client.get("/api/admin/install_tool/docker/log").get_json()
    assert (log["running"], log["log"], log["log_path"]) == (False, "", None)


@pytest.mark.parametrize("tag", ["netgen-frr:latest", None])
def test_the_image_can_be_made_before_the_first_device(
        installs, monkeypatch, tag):
    import docker
    from utils import frr_docker
    during = []

    def build(client, reason=""):
        frr_docker.logger.warning("Loading from the package")
        other = threading.Thread(target=frr_docker.logger.warning, args=("else",))
        other.start(), other.join()
        during.append((client, installs.srv._busy()["kind"]))
        return tag
    monkeypatch.setattr(docker, "from_env", lambda: "client")
    monkeypatch.setattr(frr_docker, "_build_frr_image_now", build)
    r = post(installs, "/api/admin/deps/install", {"name": "FRR image"})
    assert during == [("client", "package")]
    assert installs.srv._busy()["kind"] == ""
    assert (r.status_code, r.get_json()["success"]) == (
        (200, True) if tag else (500, False))
    assert r.get_json()["stdout"] == "Loading from the package"


def test_no_image_without_docker(installs, monkeypatch):
    import docker

    def none():
        raise ConnectionError("no socket")
    monkeypatch.setattr(docker, "from_env", none)
    r = post(installs, "/api/admin/deps/install", {"name": "FRR image"})
    assert r.status_code == 500
    assert r.get_json()["error"] == "Docker does not answer: no socket"
    install_running(installs)
    r = post(installs, "/api/admin/deps/install", {"name": "FRR image"})
    assert r.get_json()["code"] == "BUSY"


@pytest.mark.parametrize("body, more", [
    ({}, []), ({"reinstall": True}, ["--reinstall"]),
    ({"reinstall": "yes"}, [])])
def test_the_rdma_tools_can_be_installed_again(installs, monkeypatch, body, more):
    script = "/opt/netgen/resources/dpdk/install_rdma.sh"
    is_file = os.path.isfile
    monkeypatch.setattr(os.path, "isfile", lambda p: p == script or is_file(p))
    r = post(installs, "/api/admin/install_rdma", body)
    assert r.status_code == 200, r.get_json()
    Path(r.get_json()["log_path"]).unlink()
    cmd = installs.host.ran("install_rdma.sh")[-1]
    assert cmd[cmd.index("--auto"):] == ["--auto", *more]


# ─── the page ────────────────────────────────────────────────────────────────

def tool_row(name, install, **more):
    return {"name": name, "purpose": "x", "criticality": "optional",
            "installed": False, "known": True, "installable": False,
            "install": install, **more}


def page_with(test, *tools, answer=None, **extra):
    return run_page(test, health_answer=answer or health(), extra={
        "GET /api/admin/deps": {"json": {"packages": list(tools)}}, **extra})


READY = {"json": {"can_start": True, "checks": [], "summary": "Fine."}}


def test_every_missing_tool_has_a_button():
    out = page_with("""
        return [t.text('#deps-summary'), t.$('#deps-summary').innerHTML,
                t.all('.btn-dep-install').map(b => b.textContent),
                t.all('.btn-dep-install').map(b => b.getAttribute('aria-label'))];
    """, tool_row("Docker", "docker", criticality="critical"),
        tool_row("FRR image", "image"), tool_row("DPDK", "dpdk"),
        tool_row("RDMA tools", "rdma"), tool_row("lldpd", "package"),
        tool_row("Ollama", "model", installed=True),
        tool_row("ethtool", "", installed=True))
    assert out[2] == ["Install", "Make it now", "Install", "Install", "Install",
                      "Get its language model"]
    assert out[3][1] == "Make it now: FRR image"
    out = page_with("return t.$('#deps-summary').innerHTML",
                    tool_row("Ollama", "ollama"))
    # Nothing is wrong with a server that has no Ollama.
    assert "1 missing: Ollama" in out and "t-warn" not in out


@pytest.mark.parametrize("kind, words", [
    ("docker", ["docker.io", "firewall rules", "needs no restart"]),
    ("ollama", ["1.8 GB", "llama3.2 (2 GB)", "Drivers stay as they are"])])
def test_the_install_is_asked_for_and_followed(kind, words):
    name, log = kind.capitalize(), f"/api/admin/install_tool/{kind}/log"
    out = page_with(f"""
        const tab = t.$('.log-tab[data-source="{kind}"]'), seen = {{before: tab.hidden}};
        await t.click('.btn-dep-install'); seen.q = t.question();
        await t.click('#ask-ok');
        seen.sent = t.posts('/api/admin/install_tool/{kind}').length;
        seen.tab = tab.hidden; seen.log = t.text('#log'); seen.says = t.text('#install-status');
        t.routes['GET {log}'] = {{json: {{running: false, return_code: 1, log: 'one\\n{kind.upper()}-RESULT failed reason=No disk space.\\n'}}}};
        const asked = () => t.calls.filter(c => c.path === '/api/admin/deps').length, n = asked();
        await t.advance(2000);
        seen.end = t.text('#install-status'); seen.again = asked() - n;
        // This health answer doesn't know about it yet.
        seen.still = [tab.hidden, t.$('#last-install').hidden];
        return seen;
    """, tool_row(name, kind), **{
        f"GET /api/admin/install_checks/{kind}": READY,
        f"POST /api/admin/install_tool/{kind}": {"json": {"started": True}},
        f"GET {log}": {"json": {"running": True, "log": "one\n"}}})
    assert f"Install {name} on this server?" in out["q"], out
    for word in words:
        assert word in out["q"]
    assert out["sent"] == 1 and out["before"] is True and out["tab"] is False
    assert out["log"] == "one" and f"{name} install is running." in out["says"]
    assert out["end"] == f"{name} install failed. No disk space."
    assert out["again"] == 1, "the table shows the new state"
    assert out["still"] == [False, True]


@pytest.mark.parametrize("flag, waits", [("model_install_running", False), ("telemetry_install_running", True)])
def test_nothing_waits_for_the_language_model(flag, waits):
    kind = flag.split("_")[0]
    out = page_with("""
        await t.advance(100);
        const b = t.$('.btn-dep-install');
        return {off: b.disabled, why: b.title, tab: t.$('.log-tab[data-source="KIND"]').hidden, log: t.text('#log')};
    """.replace("KIND", kind), tool_row("Docker", "docker"), answer=health(**{flag: True}), **{
        f"GET /api/admin/install_tool/{kind}/log": {"json": {"running": True, "log": "[INFO]   35% of 2019 MB\n"}}})
    assert out["off"] is waits and out["tab"] is False and "35% of 2019 MB" in out["log"], out
    assert ("is running" in out["why"]) is waits


def test_dpdk_and_rdma_use_the_buttons_of_their_cards():
    for kind in ("dpdk", "rdma"):
        out = page_with("""
            await t.click('.btn-dep-install'); return t.question();
        """, tool_row("x", kind), answer=health(
            dpdk={"installed": False, "ready": False},
            rdma={"perftest_installed": False}), **{
            f"GET /api/admin/install_checks/{kind}": READY})
        assert f"Install {'DPDK' if kind == 'dpdk' else 'RDMA tools'} on " in out


def test_the_image_is_made_from_the_table():
    out = page_with("""
        await t.click('.btn-dep-install'); const q = t.question();
        await t.click('#ask-ok'); const during = t.text('#deps-install-log');
        await t.advance(400000);
        return [q, during, t.posts('/api/admin/deps/install')[0].body, t.text('#deps-install-log')];
    """, tool_row("FRR image", "image"), **{
        # A slow line: longer than a package may take.
        "POST /api/admin/deps/install": {"delay": 390000, "json": {
            "success": True, "installed": True}}})
    assert "Make the image for devices now?" in out[0]
    assert "Making the image" in out[1] and out[2] == {"name": "FRR image"}
    assert out[3] == "The image is there. Devices can use it."


def test_the_last_failed_install_stays_in_view():
    ended = "2026-12-26T11:00:00Z"
    out = page_with("""
        return [t.$('#tools-last').hidden, t.text('#tools-last'), t.$('.log-tab[data-source="docker"]').hidden,
                t.$('.log-tab[data-source="ollama"]').hidden];
    """, answer=health(last_installs={"ollama": {
        "kind": "ollama", "ok": False, "ended": ended, "started": ended,
        "text": "Ollama install failed: No disk space.", "reason": ""}}))
    assert out[0] is False and out[2:] == [True, False]
    assert out[1].startswith("Ollama install failed: No disk space.")
    assert "Show its log" in out[1]
