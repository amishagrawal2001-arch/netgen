"""Cancel a running install. "why there no cancel install option in the client,
pls provide": an install that stood still could only be waited for. It ends at
once, but never in the middle of the package system's work or while files are
put in their place. The buttons are in test_ui_install_cancel.py."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from tests._admin_page import health, run_page
from tests.admin_console_host import server as console  # noqa: F401
from tests.test_admin_console_guards import install_running, post
from tests.test_install_docker_ollama import installs, log_of  # noqa: F401
from utils import install_cancel as ic

HTTP = "/usr/lib/apt/methods/http"
SCRIPTS = Path(__file__).parents[1] / "resources/dpdk"


# ─── when it does no harm ────────────────────────────────────────────────────

@pytest.mark.parametrize("programs, waits", [
    (["sh", "bash", "curl"], False),
    (["bash", "/usr/bin/ninja", "cc"], False),
    (["bash", "apt-get", HTTP], False),                     # it downloads
    (["bash", "apt-get"], True),                            # between two calls of dpkg
    (["bash", "/usr/bin/apt-get", "/usr/bin/dpkg"], True),
    (["bash", "apt-get", HTTP, "dpkg"], True),
    (["dpkg-preconfigure"], True), ([], False)])
def test_packages_that_are_set_up_come_first(programs, waits):
    assert ic.sets_up_packages([ic.Process(n, p) for n, p in enumerate(programs)]) is waits


@pytest.fixture
def pretend(monkeypatch):
    """Processes, and what is sent to them"""
    class Host:
        looks, now, sent, ended = [], [], [], []

        def end(self):
            self.ended.append(list(self.sent))
    host = Host()
    host.looks, host.sent, host.ended = [], [], []

    def pids():
        host.now = host.looks.pop(0) if len(host.looks) > 1 else host.looks[0]
        return list(range(100, 100 + len(host.now)))
    host.pids = pids
    monkeypatch.setattr(ic, "_program", lambda pid: host.now[pid - 100])
    monkeypatch.setattr(ic.os, "kill", lambda pid, number: host.sent.append((pid, number)))
    return host


def test_it_ends_during_a_download(pretend, tmp_path):
    turn = tmp_path / "turn"
    pretend.looks = [["bash", "apt-get", HTTP]]
    assert ic.end_when_harmless(pretend.pids, str(turn), pretend.end) == ""
    # apt stood still, so it could not begin to set up packages in between.
    assert pretend.ended == [[(101, signal.SIGSTOP)]] and turn.read_text() == "cancel"
    # Where its processes are not known, apt can be somebody else's.
    assert pretend.sent[-1] == (101, signal.SIGCONT)


def test_apt_goes_on_when_it_began_to_set_up_packages_right_then(pretend):
    pretend.looks = [["bash", "apt-get", HTTP], ["bash", "apt-get", HTTP], ["bash", "apt-get", "dpkg"]]
    assert ic.end_when_harmless(pretend.pids, None, pretend.end) == ic.PACKAGES
    assert pretend.ended == [] and pretend.sent == [(101, signal.SIGSTOP), (101, signal.SIGCONT)]


def test_files_that_are_put_in_their_place_come_first(pretend, tmp_path):
    turn = tmp_path / "turn"
    turn.write_text("held")
    pretend.looks = [["bash", "mv"]]
    assert ic.end_when_harmless(pretend.pids, str(turn), pretend.end) == ic.FILES
    turn.unlink()
    assert ic.end_when_harmless(pretend.pids, str(turn), pretend.end) == "" and len(pretend.ended) == 1
    # Asked again, after a restart of the server
    assert ic.end_when_harmless(pretend.pids, str(turn), pretend.end) == ""


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs /proc")
def test_the_processes_of_an_install():
    leader = subprocess.Popen(["bash", "-c", "sleep 30 & wait"], start_new_session=True)
    try:
        until = time.monotonic() + 5
        while len(ic.in_group(leader.pid)) < 2 and time.monotonic() < until:
            time.sleep(.05)
        assert sorted(ic._program(p) for p in ic.in_group(leader.pid)) == ["bash", "sleep"]
        assert os.getpid() in ic.everyone()
    finally:
        os.killpg(leader.pid, signal.SIGKILL)
        leader.wait()


# ─── the scripts ─────────────────────────────────────────────────────────────

def bash(code, **env):
    return subprocess.run(["bash", "-c", f"set -euo pipefail; source '{SCRIPTS}/apt_wait.sh'\n{code}"],
                          capture_output=True, text=True, timeout=30, env={**os.environ, **env})


def test_a_script_takes_its_turn_and_gives_it_back(tmp_path):
    turn = tmp_path / "turn"
    out = bash('hold_cancel; cat "$NETGEN_INSTALL_TURN"; hold_cancel; allow_cancel; ls "$NETGEN_INSTALL_TURN" || echo gone',
               NETGEN_INSTALL_TURN=str(turn))
    assert out.returncode == 0 and out.stdout == "heldgone\n", out
    # One that another script started leaves the turn of that one alone.
    turn.write_text("held")
    assert bash("hold_cancel; allow_cancel; echo on", NETGEN_INSTALL_TURN=str(turn)).stdout == "on\n"
    assert turn.read_text() == "held"
    # Without a server, or where the file can't be written, it goes on too.
    assert bash("hold_cancel; allow_cancel; echo on", NETGEN_INSTALL_TURN="").stdout == "on\n"
    assert bash("hold_cancel; allow_cancel; echo on", NETGEN_INSTALL_TURN=str(tmp_path / "no/turn")).stdout == "on\n"


def test_a_script_that_is_being_cancelled_does_not_begin(tmp_path):
    turn = tmp_path / "turn"
    assert ic.take_turn(str(turn))
    out = bash("sleep() { echo waits; exit 7; }; hold_cancel; echo began", NETGEN_INSTALL_TURN=str(turn))
    assert out.returncode == 7 and out.stdout == "waits\n"


def test_what_the_scripts_do_not_let_be_cut():
    """Ollama's program and its service, telemetry, DPDK and the programs for it"""
    def between(name, start, end):
        text = (SCRIPTS / name).read_text()
        part = text[text.index(start):]
        return part[:part.index(end)]
    tool = "install_tool.sh"
    for what, last in (("rm -rf /usr/local/lib/ollama", "allow_cancel"), ('} > "$unit"', "allow_cancel"),
                       ('} > "$extra"', "allow_cancel")):
        text = (SCRIPTS / tool).read_text()
        before, after = text[:text.index(what)], text[text.index(what):]
        assert before.rindex("hold_cancel") > max(before.rfind("allow_cancel"), before.rfind("\n}\n")), what
        assert last in after[:after.index("\n}\n")], what
    assert "hold_cancel" in between(tool, 'versions="$versions', 'mkdir -p "$TELEMETRY/bin"')
    dpdk = "install_dpdk.sh"
    assert "hold_cancel" in between(dpdk, "Installing DPDK to $prefix", "ninja -C build install")
    assert "hold_cancel" in between(dpdk, "\nbuild_worker() {", 'rm -rf "$src/build"')


# ─── the server ──────────────────────────────────────────────────────────────

class Install:
    """A process that ends when it is told to"""
    pid = 4711
    code = None

    def poll(self):
        return self.code


@pytest.fixture
def running(installs, monkeypatch):  # noqa: F811
    """running(kind): an install; .harm: why it can't end now; .stops: what was ended"""
    srv = installs.srv
    installs.harm, installs.stops = [], []

    def when_harmless(pids, turn, end):
        if installs.harm:
            return installs.harm[0]
        end()
        return ""

    def stop(kind, seconds=0):
        installs.stops.append(kind)
        srv._job_states()[kind]["process"].code = 143
    monkeypatch.setattr(ic, "end_when_harmless", when_harmless)
    monkeypatch.setattr(srv, "_stop_install", stop)
    monkeypatch.setattr(srv._cancel_install, "__defaults__", (.01, 100))

    def start(kind):
        assert post(installs, f"/api/admin/install_tool/{kind}").status_code == 200
        srv._job_states()[kind]["process"] = Install()
        return srv._job_states()[kind]
    installs.start = start
    return installs


def cancel(server, kind):
    return post(server, f"/api/admin/install/{kind}/cancel")


def until(condition, seconds=5):
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(.01)
    return condition()


@pytest.mark.parametrize("kind", ["docker", "telemetry", "model"])
def test_a_running_install_is_cancelled(running, kind):
    running.start(kind)
    before = log_of(running, kind)
    assert (before["can_cancel"], before["cancelling"], before["cancelled"]) == (True, False, False)
    r = cancel(running, kind)
    assert r.status_code == 200 and r.get_json() == {"cancelling": [kind]}
    assert until(lambda: not log_of(running, kind)["running"])
    end = log_of(running, kind)
    assert end["cancelled"] is True and end["return_code"] == 130 and end["can_cancel"] is False
    assert running.stops == [kind]
    # Not a failure, and it stays that way.
    last = running.srv._ended_installs()[kind]
    assert last["ok"] is None and last["cancelled"] and last["text"].endswith(" was cancelled.")
    assert last["reason"] == ""
    assert post(running, f"/api/admin/install_tool/{kind}").status_code == 200
    assert log_of(running, kind)["cancelled"] is False


@pytest.mark.parametrize("kind, log", [("dpdk", "/api/admin/install_dpdk/log"), ("rdma", "/api/admin/install_rdma/log")])
def test_dpdk_and_rdma_too(running, tmp_path, kind, log):
    install_running(running, kind)
    (tmp_path / "log").write_text("Step 5\n")
    running.srv._job_states()[kind].update(process=Install(), log_path=str(tmp_path / "log"))
    assert running.client.get(log).get_json()["can_cancel"] is True
    assert cancel(running, kind).status_code == 200
    assert until(lambda: running.client.get(log).get_json()["cancelled"]) and running.stops == [kind]


def test_it_waits_and_says_for_what(running):
    running.harm.append(ic.PACKAGES)
    running.start("docker")
    cancel(running, "docker")
    assert until(lambda: log_of(running, "docker")["cancel_text"])
    said = log_of(running, "docker")
    assert said["running"] and said["cancelling"] and not said["can_cancel"] and said["cancel_text"] == ic.PACKAGES
    # Asked twice is asked once, and nothing else can start meanwhile.
    assert cancel(running, "docker").status_code == 200
    assert post(running, "/api/admin/install_tool/telemetry").status_code == 409 and running.stops == []
    running.harm.clear()
    assert until(lambda: log_of(running, "docker")["cancelled"]) and running.stops == ["docker"]


def test_one_that_was_finished_first_is_not_called_cancelled(running):
    running.harm.append(ic.FILES)
    state = running.start("telemetry")
    cancel(running, "telemetry")
    until(lambda: state["cancel_waits"])
    Path(state["exit_code_path"]).write_text("0\n")
    state["process"].code = 0
    end = log_of(running, "telemetry")
    assert (end["running"], end["return_code"], end["cancelled"]) == (False, 0, False)
    assert running.srv._ended_installs()["telemetry"]["ok"] is True and running.stops == []


@pytest.mark.parametrize("left", [None, "143"])
def test_a_stopped_unit_is_no_success(running, monkeypatch, left):
    """Seen on new machines: systemd-run says 0 for a unit that was stopped, and
    the client said that everything is installed."""
    state = running.start("ollama")

    def stop(kind, seconds=0):
        if left:
            Path(state["exit_code_path"]).write_text(left)
        state["process"].code = 0
    monkeypatch.setattr(running.srv, "_stop_install", stop)
    assert cancel(running, "ollama").status_code == 200
    assert until(lambda: not log_of(running, "ollama")["running"])
    end = log_of(running, "ollama")
    assert end["cancelled"] is True and end["return_code"] == 130 and end["then"] == ""
    assert running.srv._ended_installs()["ollama"]["ok"] is None


@pytest.mark.parametrize("script", ["install_tool.sh", "install_rdma.sh"])
def test_a_stop_while_the_script_ends_by_itself(tmp_path, script):
    """It came right when a command had failed, and what was to be deleted
    stayed: with a language model that can be many GB."""
    text = (SCRIPTS / script).read_text()
    end = "trap 'on_exit 130' INT\n"
    work = Path(tempfile.mkdtemp(prefix="netgen-ollama.", dir="/var/tmp"))
    inner = tmp_path / "inner.sh"
    inner.write_text("set -euo pipefail\nTOOL=ollama\nMODEL_FILE=\n" + text[text.index(
        "# Whatever happens, the last line says how it ended."):text.index(end) + len(end)] + f"""
SAY_RESULT=1
WORK={work}
set -o functrace
trap 'if [[ "${{FUNCNAME[0]:-}}" == on_exit && -z "${{SENT:-}}" ]]; then SENT=1; kill -TERM $$; fi' DEBUG
false
""")
    run = subprocess.run(["bash", str(inner)], capture_output=True, text=True, timeout=20)
    there = work.exists()
    if there:
        work.rmdir()
    assert run.returncode == 143 and run.stdout.count("-RESULT failed reason=") == 1 and not there, run


@pytest.mark.parametrize("script", ["install_tool.sh", "install_rdma.sh"])
@pytest.mark.parametrize("times", [1, 2])
def test_a_script_that_is_stopped_cleans_up_and_says_so(tmp_path, script, times):
    """All of its processes are told to end, as systemd does it, also twice"""
    import run_tgen_server as srv
    text = (SCRIPTS / script).read_text()
    begin = text.index("# Whatever happens, the last line says how it ended.")
    end = text.index("trap 'on_exit 130' INT\n") + len("trap 'on_exit 130' INT\n")
    work = Path(tempfile.mkdtemp(prefix="netgen-ollama.", dir="/var/tmp"))
    code, inner = tmp_path / "code", tmp_path / "inner.sh"
    # "rm" takes a moment here, and the last command before the end was fine.
    inner.write_text("set -euo pipefail\nTOOL=ollama\nMODEL_FILE=\n" + text[begin:end] + f"""
SAY_RESULT=1
WORK={work}
APT_PART={tmp_path}/apt-said
touch "$APT_PART"
rm() {{ sleep .6; command rm "$@"; }}
true; echo begins; sleep 20 || true; sleep .5; echo goes on
""")
    p = subprocess.Popen(srv._keep_exit_code(["bash", str(inner)], str(code)),
                         start_new_session=True, stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline() == "begins\n"
        time.sleep(.2)
        for _ in range(times):
            os.killpg(p.pid, signal.SIGTERM)
            time.sleep(.2)
        said = p.communicate(timeout=15)[0]
        assert p.returncode == 143 and code.read_text().strip() == "143", said
        assert "goes on" not in said and "-RESULT failed reason=" in said and "stopped before its end" in said
        assert not work.exists() and not (tmp_path / "apt-said").exists()
    finally:
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
        shutil.rmtree(work, ignore_errors=True)


def test_without_ollama_no_language_model(running, monkeypatch):
    """Cancelled in the first part: the server must not start the second."""
    running.start("ollama")
    cancel(running, "ollama")
    assert until(lambda: log_of(running, "ollama")["cancelled"])
    count = len(running.host.ran("install_tool.sh"))
    running.srv._OLLAMA_THEN_MODEL.set()
    running.then(poll=.01)
    assert len(running.host.ran("install_tool.sh")) == count
    assert log_of(running, "ollama")["then"] == ""


@pytest.mark.parametrize("asked", ["ollama", "model"])
def test_cancelled_between_ollama_and_its_model(running, asked):
    state = running.start("ollama")
    state["process"].code = 0
    running.srv._OLLAMA_THEN_MODEL.set()
    assert log_of(running, "model")["running"] and log_of(running, "model")["can_cancel"]
    assert cancel(running, asked).get_json() == {"cancelling": ["model"]}
    count = len(running.host.ran("install_tool.sh"))
    running.then(poll=.01)
    assert len(running.host.ran("install_tool.sh")) == count
    for kind in ("ollama", "model"):
        end = log_of(running, kind)
        assert end["cancelled"] is True and not end["running"] and end["then"] == "", kind


def test_the_model_that_started_in_that_moment_is_cancelled_too(running, monkeypatch):
    srv, state = running.srv, running.start("ollama")
    state["process"].code = 0
    start = srv._start_install_tool

    def slow(kind, force=False):
        state["no_model"] = True        # the user cancels right now
        answer = start(kind, force)
        srv._job_states()[kind]["process"] = Install()
        return answer
    monkeypatch.setattr(srv, "_start_install_tool", slow)
    monkeypatch.setattr(srv, "_local_ollama", lambda *_a: {"models": []})
    running.then(poll=.01)
    assert until(lambda: log_of(running, "model")["cancelled"]) and running.stops == ["model"]


@pytest.mark.parametrize("name, there, here", [
    ("", ["llama3.2:latest"], True), ("", ["llama3.2:1b"], False), ("llama3.2:1b", ["llama3.2:1b"], True),
    ("", None, None)], ids=["here", "another", "its-name", "ollama-is-off"])
def test_the_server_says_whether_the_model_had_come(running, monkeypatch, name, there, here):
    """Not the log: Ollama can have it all a moment before the script says so."""
    from utils import ollama_models as om

    def ask(_url, what, *_a, **_k):
        asked.append(what)
        if there is None:
            raise om.Wrong("Ollama does not answer.")
        return {"models": [{"name": n} for n in there]}
    asked = []
    monkeypatch.setattr(om, "_ask", ask)
    running.start("model")["model"] = name
    assert "model_here" not in log_of(running, "model") and asked == []     # not while it runs
    assert cancel(running, "model").status_code == 200
    assert until(lambda: log_of(running, "model")["cancelled"])
    end = log_of(running, "model")
    assert end["model_here"] is here and end["model"] == name


def test_what_can_not_be_cancelled(running):
    r = cancel(running, "docker")
    assert r.status_code == 409 and r.get_json()["code"] == "NOT_RUNNING"
    assert cancel(running, "upgrade").status_code == 404 and cancel(running, "package").status_code == 404


def test_it_can_be_asked_again_when_it_did_not_work(running, monkeypatch):
    def broken(*_a):
        raise OSError("no")
    monkeypatch.setattr(ic, "end_when_harmless", broken)
    running.start("docker")
    cancel(running, "docker")
    assert until(lambda: log_of(running, "docker")["can_cancel"])


def test_after_a_restart_the_server_goes_on_with_it(running, monkeypatch):
    srv, seen = running.srv, []
    state = running.start("ollama")
    monkeypatch.setattr(srv, "_start_cancel", lambda kind: seen.append(f"cancel {kind}"))
    monkeypatch.setattr(srv, "_let_model_follow", lambda: seen.append("model"))
    srv._install_state_go_on()
    state["cancel_asked"] = "now"
    srv._install_state_go_on()
    state.update(cancel_asked=None, no_model=True)
    srv._install_state_go_on()
    state["process"].code = 0
    srv._install_state_go_on()
    assert seen == ["model", "cancel ollama"]


@pytest.mark.parametrize("path, state", [("install_tool/docker", "docker"), ("install_dpdk", "dpdk"), ("install_rdma", "rdma")])
def test_each_script_gets_its_turn(installs, monkeypatch, tmp_path, path, state):  # noqa: F811
    srv = installs.srv
    monkeypatch.setattr(srv, "_ADMIN_INSTALL_STATE_FILE", str(tmp_path / "install-state.json"))
    is_file = os.path.isfile
    monkeypatch.setattr(os.path, "isfile", lambda p: str(p).startswith("/opt/netgen/resources/dpdk/") or is_file(p))
    r = post(installs, f"/api/admin/{path}")
    assert r.status_code == 200, r.get_json()
    turn = srv._job_states()[state]["turn_path"]
    assert os.path.dirname(turn) == str(tmp_path)
    cmd = installs.host.commands[-1] if not installs.host.ran("systemd-run") else installs.host.ran("systemd-run")[-1]
    assert f"--setenv=NETGEN_INSTALL_TURN={turn}" in cmd
    Path(srv._job_states()[state]["log_path"]).unlink()


# ─── the console ─────────────────────────────────────────────────────────────

LOG = "/api/admin/install_tool/ollama/log"
RUNS = {"running": True, "log": "one\n", "can_cancel": True, "cancelling": False, "cancelled": False}


def console_page(test, runs=RUNS):
    return run_page("const row = t.$('#cancel-row'), b = t.$('#btn-cancel-install'), seen = {};\n"
                    "await t.advance(100);\n" + test + "\nreturn seen;",
                    health_answer=health(ollama_install_running=True), extra={
        f"GET {LOG}": {"json": runs},
        "POST /api/admin/install/ollama/cancel": {"json": {"cancelling": ["ollama"]}}})


def test_the_console_cancels_after_a_question():
    out = console_page(f"""
        seen.there = [row.hidden, b.disabled, b.textContent];
        await t.click('#btn-cancel-install'); seen.q = t.question(); seen.no = t.text('#ask-cancel');
        seen.early = t.posts('/api/admin/install/ollama/cancel').length;
        t.routes['GET {LOG}'] = {{json: {{running: true, log: 'one\\n', can_cancel: false, cancelling: true, cancel_text: 'It sets up packages.'}}}};
        await t.click('#ask-ok');
        seen.sent = t.posts('/api/admin/install/ollama/cancel').length;
        seen.going = [row.hidden, b.disabled, b.textContent, t.text('#install-status')];
        t.routes['GET {LOG}'] = {{json: {{running: false, return_code: 130, cancelled: true, log: 'one\\nOLLAMA-RESULT failed reason=Stopped.\\n'}}}};
        await t.advance(2000);
        seen.end = [row.hidden, t.text('#install-status')];
    """)
    assert out["there"] == [False, False, "Cancel install"] and out["no"] == "Let it go on"
    assert "Cancel the Ollama install?" in out["q"] and out["early"] == 0 and out["sent"] == 1
    assert out["going"] == [False, True, "Cancelling…", "Ollama install is being cancelled. It sets up packages."]
    assert out["end"] == [True, "Ollama install was cancelled."]


def test_the_console_has_no_button_for_an_upgrade_or_without_an_answer_to_it():
    out = console_page("seen.row = row.hidden;", {"running": True, "log": "one\n"})
    assert out["row"] is True
