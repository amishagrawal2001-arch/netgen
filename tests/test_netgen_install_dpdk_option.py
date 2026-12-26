"""netgen-install --with-dpdk / --no-dpdk / --dpdk-only.

The package installer never installed DPDK, although its help said so, and
nothing told the user. Now it runs install_dpdk.sh when asked, shows its
output while it runs and ends with two lines that a program can read:

  NETGEN-RESULT server=ok|failed
  NETGEN-RESULT dpdk=ok|failed|skipped|no-internet  reason=...
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "tarball" / "netgen-install"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not Path("/bin/bash").exists(), reason="needs bash")


def load(name="netgen_install_dpdk"):
    loader = importlib.machinery.SourceFileLoader(name, str(SCRIPT))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


class Installer:
    """netgen-install with everything outside the DPDK part switched off."""

    def __init__(self, tmp: Path, monkeypatch):
        self.mod, self.tmp, self.mp = load(), tmp, monkeypatch
        self.root = tmp / "netgen-server"
        self.script = self.root / "share/netgen/resources/dpdk/install_dpdk.sh"
        self.script.parent.mkdir(parents=True)
        self.steps: list[str] = []
        self.runs: list[list[str]] = []
        self.dpdk_status = {"dpdk_installed": True, "tx_worker_exists": True}
        self.lines: list[str] = []
        mod = self.mod
        for name in ("_preflight", "_setup_lldpd", "_setup_arping", "_setup_frr_image",
                     "_write_systemd_unit", "_create_path_symlinks",
                     "_create_ostg_compat_symlink", "_create_netgen_compat_symlink"):
            monkeypatch.setattr(mod, name, lambda *a, _n=name, **k: self.steps.append(_n))
        monkeypatch.setattr(mod, "_require_root", lambda: None)
        monkeypatch.setattr(mod, "_verify_running", lambda *a, **k: True)
        monkeypatch.setattr(mod, "_ask_server", lambda path, timeout_s=10: (
            dict(self.dpdk_status) if "dpdk" in path else {"netgen_version": "1"}))
        monkeypatch.setattr(mod, "_run", self._run)
        monkeypatch.setattr(mod, "DPDK_LOG_PATH", tmp / "dpdk.log")
        monkeypatch.setattr(mod, "TX_WORKER_BIN", tmp / "no-tx-worker")
        monkeypatch.setattr(mod, "_setup_logging", lambda: None)
        handler = logging.Handler()
        handler.emit = lambda r: self.lines.append(f"[{r.levelname}] {r.getMessage()}")
        monkeypatch.setattr(mod.logger, "handlers", [handler])
        mod.logger.setLevel(logging.INFO)

    def _run(self, cmd, **kw):
        self.runs.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, self.ldd if cmd[0] == "ldd" else "", "")

    ldd = ""

    def dpdk(self, body: str):
        self.script.write_text("#!/bin/bash\n" + body + "\n", encoding="utf-8")

    def __call__(self, *args: str) -> int:
        self.lines.clear()
        self.mp.setattr(sys, "argv", ["netgen-install", "--install-root", str(self.root), *args])
        try:
            return self.mod.main()
        except SystemExit as exc:
            return exc.code

    @property
    def results(self) -> list[str]:
        """The last two lines; there are no others of this kind."""
        assert [l for l in self.lines if "NETGEN-RESULT" in l] == self.lines[-2:], self.lines
        return [l.replace("[INFO] NETGEN-RESULT ", "") for l in self.lines[-2:]]


@pytest.fixture
def install(tmp_path, monkeypatch):
    return Installer(tmp_path, monkeypatch)


OK = "echo 'DPDK-RESULT ok reason='"


# ── the contract with the client ────────────────────────────────────


def test_with_dpdk(install):
    install.dpdk(f'echo "args=$*"; {OK}')
    assert install("--with-dpdk") == 0
    assert install.results == ["server=ok", "dpdk=ok  reason="]
    # RDMA too, when a card needs it: who ticks DPDK should not have to know.
    assert "[INFO] args=--auto --with-rdma" in install.lines
    # The server first: the user can work with it while DPDK is built.
    assert (install.lines.index("[INFO] netgen-server installation complete.")
            < install.lines.index("[INFO] args=--auto --with-rdma"))


@pytest.mark.parametrize("state, rc", [("failed", 1), ("no-internet", 3)])
def test_a_dpdk_failure_does_not_fail_netgen(install, state, rc):
    install.dpdk(f"echo 'DPDK-RESULT {state} reason=This server has no internet access.'; exit {rc}")
    assert install("--with-dpdk") == 0
    assert install.results == ["server=ok", f"dpdk={state}  reason=This server has no internet access."]
    assert any("sudo netgen-install --dpdk-only" in l for l in install.lines)


@pytest.mark.parametrize("args", [(), ("--no-dpdk",)], ids=["neither option", "--no-dpdk"])
def test_without_the_option_dpdk_is_not_installed(install, args):
    install.dpdk("touch ran; echo RAN")
    assert install(*args) == 0
    assert install.results == ["server=ok", "dpdk=skipped  reason="]
    assert not any("RAN" in l for l in install.lines)


def test_no_dpdk_when_the_server_does_not_come_up(install):
    install.dpdk("echo RAN")
    install.mp.setattr(install.mod, "_verify_running", lambda: False)
    assert install("--with-dpdk") == 1
    assert install.results == [
        "server=failed  reason=The new netgen server stops while it starts. "
        "(All of its log, on the server: journalctl -u netgen-server)",
        "dpdk=skipped  reason=The netgen server was not installed, so DPDK was not tried."]
    assert not any("RAN" in l for l in install.lines)


def test_a_failed_check_still_gives_the_results(install):
    install.mp.setattr(install.mod, "_preflight", lambda *a, **k: install.mod._stop(4, "No\nroom."))
    assert install() == 4
    assert install.results == ["server=failed  reason=No room.", "dpdk=skipped  reason="]


def test_an_unexpected_error_still_gives_the_results(install):
    def broken(_root):
        raise subprocess.CalledProcessError(1, ["systemctl", "enable"])
    install.mp.setattr(install.mod, "_write_systemd_unit", broken)
    assert install("--with-dpdk") == 1
    assert install.results[0] == ("server=failed  reason=This command ended with code 1: "
                                  "systemctl enable")
    assert any("The installation stopped" in l for l in install.lines)


def test_dpdk_only_touches_nothing_else(install):
    install.dpdk(OK)
    assert install("--dpdk-only") == 0
    assert install.results == ["server=ok", "dpdk=ok  reason="]
    assert install.steps == [] and install.runs == [], "no service restart either"


@pytest.mark.parametrize("state, rc", [("failed", 1), ("no-internet", 3)])
def test_dpdk_only_fails_when_dpdk_fails(install, state, rc):
    install.dpdk(f"echo 'DPDK-RESULT {state} reason=Why.'; exit {rc}")
    assert install("--dpdk-only") == 1
    assert install.results == ["server=ok", f"dpdk={state}  reason=Why."]


def test_dpdk_only_without_netgen(install):
    assert install("--dpdk-only") == 1
    assert install.results[1].startswith("dpdk=failed  reason=netgen is not completely installed")


@pytest.mark.parametrize("other", ["--with-dpdk", "--dpdk-only"])
def test_options_that_exclude_each_other(install, other):
    assert install("--no-dpdk", other) == 1
    assert install.steps == []


# ── the output of the DPDK script ───────────────────────────────────


def test_the_output_is_shown_while_the_script_runs(install, tmp_path):
    """The script goes on only after its first line was seen."""
    go = tmp_path / "go"
    install.dpdk(f'echo "Step 5: Building DPDK"; n=0; while [ ! -e "{go}" ] && [ $((n+=1)) -lt 2400 ]; do sleep 0.05; done; {OK}')

    def watch():
        end = time.monotonic() + 20
        while time.monotonic() < end:
            if "[INFO] Step 5: Building DPDK" in list(install.lines):
                break
            time.sleep(0.02)
        else:
            install.lines.append("NEVER SEEN")
        go.touch()
    watcher = threading.Thread(target=watch)
    watcher.start()
    assert install("--with-dpdk") == 0
    watcher.join()
    assert "NEVER SEEN" not in install.lines


def test_lines_keep_their_meaning_and_the_full_output_is_kept(install, tmp_path):
    install.dpdk("""echo '[INFO] info'; echo '[✓] good'; echo '[!] careful'
echo '[✗] broken' >&2; echo; echo '[12/3719] Compiling C object'; """ + OK)
    install("--with-dpdk")
    for line in ("[INFO] info", "[INFO] ✓ good", "[WARNING] careful", "[ERROR] broken",
                 "[INFO] [12/3719] Compiling C object"):
        assert line in install.lines
    assert not any("DPDK-RESULT" in l for l in install.lines)
    full = (tmp_path / "dpdk.log").read_text(encoding="utf-8")
    assert "[✗] broken" in full and "[12/3719] Compiling" in full and "DPDK-RESULT ok" in full


def test_the_script_gets_no_input_and_no_python_settings(install, monkeypatch):
    monkeypatch.setenv("PYTHONHOME", "/opt/netgen-server/python-runtime")
    monkeypatch.delenv("HOME")
    install.dpdk('read -r x || echo "no input"; echo "home=$HOME term=$TERM py=${PYTHONHOME-none}"; ' + OK)
    install("--with-dpdk")
    assert "[INFO] no input" in install.lines
    assert "[INFO] home=/root term=dumb py=none" in install.lines


def test_a_script_that_ends_without_a_word(install):
    """What the first version did: 'clear' failed and that was all."""
    install.dpdk("exit 1")
    assert install("--with-dpdk") == 0
    assert install.results[1].startswith("dpdk=failed  reason=The DPDK installation ended with code 1")


def test_a_card_that_dpdk_can_not_use_is_named_with_ok(install):
    install.dpdk("echo 'DPDK-RESULT ok reason=Set up RDMA first.'")
    assert install("--dpdk-only") == 0
    assert install.results[1] == "dpdk=ok  reason=Set up RDMA first."


def test_only_the_packages_is_not_a_success(install):
    install.dpdk("echo 'DPDK-RESULT skipped reason=DPDK was not built, as asked.'; exit 4")
    assert install("--dpdk-only") == 1
    assert install.results[1] == "dpdk=skipped  reason=DPDK was not built, as asked."


def test_ok_needs_exit_code_0(install):
    install.dpdk(OK + "; exit 5")
    install("--with-dpdk")
    assert install.results[1].startswith("dpdk=failed")


def test_it_does_not_wait_for_ever(install, tmp_path):
    install.mp.setattr(install.mod, "DPDK_TIME_LIMIT_S", 0.6)
    pid = tmp_path / "pid"
    install.dpdk(f'sleep 60 & echo $! > "{pid}"; wait')
    start = time.monotonic()
    assert install("--with-dpdk") == 0
    assert time.monotonic() - start < 20
    assert "was stopped" in install.results[1]
    assert not alive(int(pid.read_text())), "what the script started has to end too"


def alive(pid: int) -> bool:
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        time.sleep(0.05)
    return True


def test_a_service_that_keeps_the_output_open_does_not_block(install, tmp_path):
    pid = tmp_path / "pid"
    install.dpdk(f'sleep 30 & echo $! > "{pid}"; {OK}')
    start = time.monotonic()
    try:
        assert install("--with-dpdk") == 0
        assert time.monotonic() - start < 20
        assert install.results[1] == "dpdk=ok  reason="
    finally:
        os.kill(int(pid.read_text()), signal.SIGKILL)


# ── the running server ──────────────────────────────────────────────


def test_a_server_that_does_not_see_dpdk_is_restarted_once(install):
    install.dpdk(OK)
    install.dpdk_status = {"dpdk_installed": True, "tx_worker_exists": False}

    def restarted():
        install.dpdk_status["tx_worker_exists"] = True
        return True
    install.mp.setattr(install.mod, "_verify_running", restarted)
    assert install("--dpdk-only") == 0
    assert install.runs == [["systemctl", "restart", "netgen-server.service"]]


def test_dpdk_that_the_server_never_finds_is_a_failure(install):
    install.dpdk(OK)
    install.dpdk_status = {"dpdk_installed": False, "tx_worker_exists": True}
    assert install("--with-dpdk") == 0
    assert install.results[1] == "dpdk=failed  reason=The netgen server doesn't find the DPDK that was installed."


# ── a server that already has DPDK ──────────────────────────────────


def test_reinstall_keeps_dpdk_and_updates_the_sender(install, tmp_path):
    install.mp.setattr(install.mod, "TX_WORKER_BIN", tmp_path)
    install.dpdk(f'echo "args=$*"; {OK}')
    assert install() == 0
    assert "[INFO] args=--workers-only" in install.lines
    assert install.results[1] == "dpdk=skipped  reason=The DPDK that was already on this server was kept."


def test_a_sender_that_can_not_be_updated_is_named(install, tmp_path):
    install.mp.setattr(install.mod, "TX_WORKER_BIN", tmp_path)
    install.dpdk("echo 'DPDK-RESULT failed reason=It could not be compiled.'; exit 1")
    assert install("--no-dpdk") == 0
    assert install.results == ["server=ok", "dpdk=skipped  reason=The DPDK that was already on "
                               "this server was kept, but: It could not be compiled."]


def test_a_sender_without_dpdk_is_no_dpdk_that_was_kept(install, tmp_path):
    """"The DPDK that was already on this server was kept, but: DPDK is not
    installed on this server." """
    install.mp.setattr(install.mod, "TX_WORKER_BIN", tmp_path)
    install.dpdk("echo 'DPDK-RESULT skipped reason=The libraries are not here.'; exit 1")
    assert install() == 0
    assert install.results == ["server=ok", "dpdk=skipped  reason=The libraries are not here."]


@pytest.mark.parametrize("ldd, kept", [("librte_eal.so.22 => not found", False),
                                       ("librte_eal.so.24 => /usr/local/lib", True)])
def test_a_sender_from_another_computer_is_removed(install, ldd, kept):
    """With it the server said 'tx_worker is there' on a server without DPDK."""
    sender = install.script.parent / "tx_worker/build/tx_worker"
    sender.parent.mkdir(parents=True)
    sender.write_text("x")
    install.ldd = ldd
    install()
    assert sender.exists() is kept


def test_after_an_upgrade_the_new_script_runs(install):
    """netgen-upgrade only updates the files inside the bundled Python."""
    install.dpdk("echo old script; exit 1")
    new = install.root / "netgen-venv/lib/python3.10/site-packages/resources/dpdk"
    (new / "tx_worker/build").mkdir(parents=True)
    (new / "tx_worker/build/tx_worker").write_text("built elsewhere")
    (new / "tx_worker/tx_worker.c").write_text("new source")
    (new / "install_dpdk.sh").write_text(f"echo new script; {OK}\n")
    assert install("--dpdk-only") == 0
    assert "[INFO] new script" in install.lines
    assert (install.script.parent / "tx_worker/tx_worker.c").read_text() == "new source"
    assert not (install.script.parent / "tx_worker/build").exists()


# ── as a program ────────────────────────────────────────────────────

RUNNER = """
import importlib.machinery, importlib.util, sys
from pathlib import Path
loader = importlib.machinery.SourceFileLoader("ni", {script!r})
mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("ni", loader))
loader.exec_module(mod)
tmp = Path({tmp!r})
mod.LOG_PATH, mod.DPDK_LOG_PATH = tmp / "install.log", tmp / "dpdk.log"
mod._require_root = lambda: None
mod._ask_server = lambda *a, **k: {{"dpdk_installed": True, "tx_worker_exists": True}}
sys.argv = ["netgen-install", "--dpdk-only", "--install-root", {root!r}]
sys.exit(mod.main())
"""


def program(install, tmp_path) -> list[str]:
    return [sys.executable, "-c", RUNNER.format(script=str(SCRIPT), tmp=str(tmp_path),
                                                root=str(install.root))]


def test_the_log_is_written_once(install, tmp_path):
    """The client sends the output into the same file that the script writes
    itself: lines came twice and over each other."""
    install.dpdk(f'for i in 1 2 3; do echo "line $i"; done; {OK}')
    log = tmp_path / "install.log"
    log.write_text("from the client\n")
    with open(log, "a") as out:
        assert subprocess.run(program(install, tmp_path), stdout=out, stderr=out, timeout=60).returncode == 0
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "from the client"
    assert [l for l in lines if "line " in l] == [f"[INFO] line {i}" for i in (1, 2, 3)]
    assert lines[-2:] == ["[INFO] NETGEN-RESULT server=ok", "[INFO] NETGEN-RESULT dpdk=ok  reason="]


def test_by_hand_the_log_is_still_written(install, tmp_path):
    install.dpdk(OK)
    proc = subprocess.run(program(install, tmp_path), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert "NETGEN-RESULT dpdk=ok" in proc.stdout
    assert "NETGEN-RESULT dpdk=ok" in (tmp_path / "install.log").read_text(encoding="utf-8")


def test_a_stopped_installer_ends_the_dpdk_build_and_says_so(install, tmp_path):
    pid = tmp_path / "pid"
    install.dpdk(f'sleep 60 & echo $! > "{pid}.new"; mv "{pid}.new" "{pid}"; wait')
    proc = subprocess.Popen(program(install, tmp_path), stdout=subprocess.PIPE, text=True)
    for _ in range(400):
        if pid.exists():
            break
        time.sleep(0.05)
    proc.terminate()
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 143
    assert out.splitlines()[-1] == "[INFO] NETGEN-RESULT dpdk=failed  reason=The DPDK installation was stopped."
    assert not alive(int(pid.read_text()))


@pytest.mark.parametrize("output", ["pipe", "terminal"])
def test_a_dropped_connection_does_not_end_the_install(install, tmp_path, output):
    """'sudo netgen-install --dpdk-only' typed over SSH takes up to 40 minutes.
    When the connection dropped, both logs ended in the middle of a step."""
    import fcntl
    import pty
    import termios
    started, go = tmp_path / "started", tmp_path / "go"
    install.dpdk(f"""echo 'Setting up package 1'; touch "{started}"
n=0; while [ ! -e "{go}" ] && [ $((n+=1)) -lt 2400 ]; do sleep 0.05; done
for i in 2 3 4 5; do echo "Setting up package $i"; sleep 0.05; done; {OK}""")
    ours, theirs = pty.openpty() if output == "terminal" else os.pipe()
    proc = subprocess.Popen(
        program(install, tmp_path), stdin=subprocess.DEVNULL, stdout=theirs, stderr=theirs,
        start_new_session=True,
        # As in a login: the kernel sends the signal when the terminal goes away.
        preexec_fn=(lambda: fcntl.ioctl(1, termios.TIOCSCTTY, 0)) if output == "terminal" else None)
    os.close(theirs)
    try:
        for _ in range(400):
            if started.exists():
                break
            time.sleep(0.05)
        time.sleep(0.3)
        os.close(ours)
        if output == "pipe":
            os.killpg(proc.pid, signal.SIGHUP)
        time.sleep(0.5)
        go.touch()
        assert proc.wait(timeout=60) == 0
    finally:
        go.touch()
        proc.kill()
    log = (tmp_path / "install.log").read_text(encoding="utf-8")
    assert "Setting up package 5" in log
    assert log.rstrip().endswith("NETGEN-RESULT dpdk=ok  reason=")
    assert "The connection to the terminal is gone. The installation goes on." in log
    full = (tmp_path / "dpdk.log").read_text(encoding="utf-8")
    assert full.rstrip().endswith("DPDK-RESULT ok reason=")


def test_help_says_what_the_script_does(install, capsys, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["netgen-install", "--help"])
    monkeypatch.setattr(install.mod, "__doc__", 'exec" "$(dirname ...)" "$@"\n' + install.mod.__doc__)
    assert install.mod.main() == 0
    out = capsys.readouterr().out
    assert out.startswith("netgen-install — set up")
    for option in ("--with-dpdk", "--no-dpdk", "--dpdk-only"):
        assert option in out


# ── with the real DPDK script ───────────────────────────────────────


@pytest.mark.parametrize("online", [True, False], ids=["internet", "no internet"])
def test_the_real_script_from_end_to_end(install, tmp_path, monkeypatch, online):
    from tests.test_install_dpdk_unattended import Server, write_stubs

    for folder in ("stubs", "server"):
        (tmp_path / folder).mkdir()
    server = Server(tmp_path / "server", write_stubs(tmp_path / "stubs"))
    if not online:
        server.online()
    install.root = server.root / "opt/netgen-server"
    for name, value in {"PATH": f"{server.bin}:{server.basic}", "ROOT": server.root,
                        "STATE": server.state, "BIN": server.bin, "CALLS": server.calls_file,
                        "TMPDIR": server.root / "tmp"}.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.delenv("TERM", raising=False)
    code = install("--dpdk-only")
    if online:
        assert (code, install.results[1]) == (0, "dpdk=ok  reason="), install.lines
        assert (server.root / "usr/local/bin/tx_worker").exists()
    else:
        assert code == 1
        assert install.results[1].startswith("dpdk=no-internet  reason=This server has no internet access")
