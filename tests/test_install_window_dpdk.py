"""DPDK in an install: asked for, passed on, and reported truthfully.

Reported: the install ran with DPDK, DPDK was not installed, and nothing
said so. The package's installer never got the option, and a failure in the
older one was a warning in the middle of the log.

The worker runs for real here; its commands are run by a local shell (see
test_v05428_github_install_worker.py).
"""
from __future__ import annotations

import io
import os
import re
import tarfile
import time
from pathlib import Path

import pytest

pytest.importorskip("PyQt5")
pytest.importorskip("paramiko")

from utils import install_log as il  # noqa: E402
from tests.test_v05428_github_install_worker import VERSION, lab  # noqa: E402,F401

NEW_INSTALLER = r"""#!/bin/sh
# knows --with-dpdk --no-dpdk --dpdk-only
here=$(dirname "$0")/..
echo "$*" >>"$here/calls"
case $* in *--dpdk-only*) only=1;; esac
echo '2026-12-23 19:44:02,481 [INFO] NETGEN-RESULT server=ok'
case $* in *-dpdk*)
  echo "2026-12-23 19:44:02,481 [INFO] NETGEN-RESULT dpdk=$(cat "$ROOT/dpdk")" ;; esac
[ -z "$only" ] || exit "$(cat "$ROOT/dpdk_rc")"
"""
OLD_INSTALLER = '#!/bin/sh\necho "$*" >>"$(dirname "$0")/../calls"\necho "[INFO] done"\n'


def _package(lab, script):  # noqa: F811
    path = lab.root / f"netgen-server-{VERSION}-linux-x86_64.tar.gz"
    with tarfile.open(path, "w:gz") as t:
        info = tarfile.TarInfo(f"netgen-server-{VERSION}/bin/netgen-install")
        info.size, info.mode = len(script), 0o755
        t.addfile(info, io.BytesIO(script.encode()))
    return dict(release=False, tarball_path=str(path))


def _calls(lab):  # noqa: F811
    return (lab.root / "opt/netgen-server/calls").read_text().splitlines()


@pytest.mark.parametrize("said,state,reason", [
    ("ok", il.DPDK_OK, ""),
    ("failed reason=The build stopped: no space left.", il.DPDK_FAILED,
     "the build stopped: no space left"),
    ("no-internet reason=", il.DPDK_FAILED, "the server has no internet connection"),
])
def test_the_option_reaches_the_package_and_the_answer_comes_back(lab, said, state, reason):  # noqa: F811
    (lab.root / "dpdk").write_text(said)
    got = lab.run(dpdk=True, **_package(lab, NEW_INSTALLER))
    assert got.ok == [True], got.log
    assert _calls(lab) == ["--with-dpdk"]
    assert got.worker.results.dpdk == il.DpdkResult(state, reason)
    # What became of DPDK is told by the window (test_install_window_flow.py):
    # it knows whether DPDK was there before.
    assert got.status[-1] == "Server installed"


def test_dpdk_not_wanted(lab):  # noqa: F811
    (lab.root / "dpdk").write_text("skipped")
    got = lab.run(dpdk=False, **_package(lab, NEW_INSTALLER))
    assert got.ok == [True] and _calls(lab) == ["--no-dpdk"]
    assert got.worker.results.dpdk == il.DpdkResult(il.DPDK_SKIPPED)
    assert il.dpdk_sentence(got.worker.results.dpdk, False)[0] == "DPDK: not installed, as chosen."


def test_a_package_that_cannot_install_dpdk_says_so(lab):  # noqa: F811
    """All packages published so far: their installer would have ignored
    the option without a word."""
    got = lab.run(dpdk=True, **_package(lab, OLD_INSTALLER))
    assert got.ok == [True] and _calls(lab) == [""]
    assert got.worker.results.dpdk == il.DpdkResult(
        il.DPDK_FAILED, "this server package can't install DPDK")
    assert "DPDK will not be installed: this server package can't install DPDK" in got.log
    # Not wanted: nothing to say.
    got = lab.run(dpdk=False, **_package(lab, OLD_INSTALLER))
    assert got.ok == [True] and _calls(lab) == [""]
    assert got.worker.results.dpdk is None and "WARN" not in got.log


def test_a_failed_install_stays_a_failed_install(lab):  # noqa: F811
    """The lines about DPDK come after the installer in the same shell and
    must not hide its exit code."""
    for script in (OLD_INSTALLER, NEW_INSTALLER):
        (lab.root / "dpdk").write_text("skipped")
        got = lab.run(dpdk=True, **_package(
            lab, script.replace("#!/bin/sh\n", "#!/bin/sh\nexit 7\n")))
        assert got.ok == [False] and "installer exit rc=7" in got.log, got.log


@pytest.mark.parametrize("rc,said,ok", [("0", "ok", True), ("1", "failed reason=No compiler.", False)])
def test_only_dpdk(lab, rc, said, ok):  # noqa: F811
    """Uses the installer that is on the server and copies nothing."""
    (lab.root / "dpdk").write_text(said)
    (lab.root / "dpdk_rc").write_text(rc)
    lab.run(dpdk=True, **_package(lab, NEW_INSTALLER))
    copied = len(lab.server.copied)
    got = lab.run(release=False, dpdk_only=True)
    assert got.ok == [ok], got.log
    assert _calls(lab)[-1] == "--dpdk-only" and len(lab.server.copied) == copied
    assert not (lab.root / "opt/netgen-server.bak").exists(), "the server was replaced"
    assert got.worker.failure_reason == (
        "" if ok else "DPDK is not ready on lab-1: no compiler.")
    # The same run, followed by a client that did not start it. The result
    # lines alone look like those of a whole install.
    got = lab.run(release=False, resume_mode=True)
    assert got.ok == [ok] and got.worker.dpdk_only


def test_only_dpdk_with_an_installer_that_cannot(lab):  # noqa: F811
    lab.run(**_package(lab, OLD_INSTALLER))
    got = lab.run(release=False, dpdk_only=True)
    assert got.ok == [False] and "can not add DPDK on its own" in got.log
    assert _calls(lab) == [""]


def test_stopping_the_copy_of_a_file(lab):  # noqa: F811
    """A file on this computer: stopping was not possible before."""
    args = _package(lab, OLD_INSTALLER)
    got = lab.make(**args)
    lab.server.on_copy = got.worker.stop
    got.worker.run()
    assert got.ok == [] and got.status[-1] == "Stopped. Nothing was installed."
    assert lab.server.untouched() and not got.worker.starting
    assert not os.path.exists(lab.server.here(lab.server.copied[0]))


def test_characters_cut_in_two_do_not_lose_lines(lab):  # noqa: F811
    """The log is read in pieces, by bytes. A piece that ended inside a "✓"
    was counted wrongly, and the next lines came garbled or twice."""
    log = lab.root / "log/netgen-install.log"
    text = "".join(f"[INFO] ✓ step {i} → done\n" for i in range(12))
    data = text.encode()
    cuts = [i for i, b in enumerate(data) if b & 0xC0 == 0x80][::9]
    log.write_bytes(b"")
    got = lab.make(release=False, resume_mode=True)
    real = lab.server.exec_command

    def exec_command(cmd, timeout=None):
        # Each look at the log finds a bit more of it.
        if cmd.startswith("tail"):
            log.write_bytes(data[:cuts.pop(0)] if cuts else data)
            if not cuts:
                (lab.root / "run/netgen-install.exit").write_text("0\n")
        return real(cmd, timeout)
    lab.server.exec_command = exec_command
    got.worker.run()
    assert got.ok == [True]
    assert "".join(x + "\n" for x in got.log.splitlines() if "step" in x) == text


# ───────────────────────────────────────────── the older wheel installer


def test_the_reported_install():
    """The user's own log: DPDK failed after 16 ms and nobody was told."""
    log = (Path(__file__).parent / "data/install_log_wheel.txt").read_text()
    result = il.parse_results(log).dpdk
    assert result == il.DpdkResult(
        il.DPDK_FAILED, "its installer stopped with error 1. Details: "
                        "/var/log/netgen-install-dpdk.log on the server")
    assert il.dpdk_sentence(result, True) == [
        f"DPDK: not ready, because {result.reason}.",
        "To get it later: Tools > DPDK > Setup DPDK."]


@pytest.mark.parametrize("line,want", [
    ("- INFO - ✓ tx_worker binary present at /opt/x", (il.DPDK_OK, "")),
    ("- INFO - DPDK install skipped (--no-dpdk).", (il.DPDK_SKIPPED, "")),
    ("- WARNING - DPDK install skipped: /x/install_dpdk.sh not deployed.",
     (il.DPDK_FAILED, "its install script is missing on the server")),
    ("NETGEN-RESULT dpdk=failed  reason=", (il.DPDK_FAILED, "the installer did not say why")),
    ("NETGEN-RESULT dpdk=skipped  reason=Not asked for.", (il.DPDK_SKIPPED, "not asked for")),
    ("- INFO - Installing DPDK runtime", None),
    # The wheel's installer, newer: its summary at the end.
    ("- INFO - 4. ✓ DPDK is installed", (il.DPDK_OK, "")),
    ("- WARNING - 4. DPDK is NOT installed: The server has no internet.",
     (il.DPDK_FAILED, "the server has no internet")),
    ("- INFO - 4. DPDK is NOT installed: The install was started with --no-dpdk.",
     (il.DPDK_SKIPPED, "the install was started with --no-dpdk")),
    ("- INFO - DPDK is slower without hugepages", None),
])
def test_what_the_log_says_about_dpdk(line, want):
    result = il.parse_results("before\n2026-12-23 12:00:00,000 " + line + "\nafter\n").dpdk
    assert result == (il.DpdkResult(*want) if want else None)


def test_never_silent_when_dpdk_was_asked_for():
    for result in (None, il.DpdkResult(il.DPDK_SKIPPED), il.DpdkResult(il.DPDK_FAILED, "x")):
        first, later = il.dpdk_sentence(result, wanted=True)
        assert re.match("DPDK: not (installed|ready), because ", first) and "Setup DPDK" in later
    assert il.dpdk_sentence(il.DpdkResult(il.DPDK_OK), True) == ["DPDK: installed."]
    assert "because the server has no internet connection" in il.dpdk_sentence(
        il.DpdkResult(il.DPDK_SKIPPED), True, "the server has no internet connection")[0]
    assert il.dpdk_sentence(None, False, already=True) == [
        "DPDK: was already installed, unchanged."]
    # Followed only, and the log says nothing: neither do we.
    assert il.dpdk_sentence(None, None) == []


def _said(line, *args, **kw):
    """(title addition, sentences) for what an installer printed."""
    result = il.parse_results(f"[INFO] NETGEN-RESULT server=ok\n[INFO] {line}\n").dpdk
    already = kw.get("already", False)
    return (il.dpdk_shortfall(result, args[0], already),
            il.dpdk_sentence(result, *args, **kw))


@pytest.mark.parametrize("why", [il.UNSUPPORTED_REASON, "The package mirror did not answer."])
def test_dpdk_that_is_there_is_never_called_not_installed(why):
    """A server with working DPDK was upgraded, and the box at the end said
    "DPDK: not installed" and sent the user to set it up again."""
    line = f"NETGEN-RESULT dpdk=failed  reason={why}"
    assert il.dpdk_sentence(il.parse_results(line).dpdk, True, already=True) == [
        "DPDK: was already installed. It was not updated, because "
        + why[0].lower() + why[1:].rstrip(".") + ".",
        "To update it later: Tools > DPDK > Setup DPDK."]
    assert _said(line, True, already=True)[0] == "DPDK not updated"
    # The old installer calls it that when it was told to leave DPDK alone.
    result = il.parse_results("2026-12-23 12:00:00,000 - INFO - 4. DPDK is NOT installed: "
                              "The install was started with --no-dpdk.").dpdk
    assert il.dpdk_shortfall(result, False, True) == ""
    assert il.dpdk_sentence(result, False, already=True) == [
        "DPDK: was already installed, unchanged (the install was started with --no-dpdk)."]


KEPT = "The DPDK that was already on this server was kept"


def test_dpdk_that_was_kept():
    """What the package's installer says when DPDK was not asked for but is
    there. It was dropped: "not installed, as chosen"."""
    line = f"NETGEN-RESULT dpdk=skipped  reason={KEPT}"
    kept = "DPDK: the DPDK that was already on this server was kept"
    # Followed after a restart of the client; not ticked, and incomplete.
    assert _said(line + ".", None) == ("", [kept + "."])
    assert _said(line + ".", False, partly=True) == ("", [kept + "."])
    # A problem with it is not hidden behind "unchanged".
    short, said = _said(line + ", but: Building the DPDK sender failed.", False, already=True)
    assert short == "DPDK not updated"
    assert said == [kept + ", but: Building the DPDK sender failed.",
                    "To complete it later: Tools > DPDK > Setup DPDK."]
    # Ticked, incomplete, and the server has no internet for the rest.
    short, said = _said(line + ".", True, il.UNSUPPORTED_REASON, partly=True)
    assert short == "DPDK not updated" and said[0] == kept + "."
    assert said[1] == "Nothing was added to it, because this server package can't install DPDK."


NO_DRIVER = ("DPDK can't use the NVIDIA/Mellanox card of this server yet. Set up RDMA first "
             "(install_rdma.sh, or 'Setup RDMA' in the client), then install DPDK again.")


@pytest.mark.parametrize("lines", [
    [f"[INFO] NETGEN-RESULT dpdk=ok  reason={NO_DRIVER}"],
    # The wheel's installer says it in the line after.
    ["2026-12-23 12:00:00,000 - INFO - 4. ✓ DPDK is installed",
     f"2026-12-23 12:00:00,000 - WARNING -    {NO_DRIVER}"]])
def test_a_card_that_dpdk_cannot_use_is_named(lines):
    """DPDK works, but not with the card that the user wants to send with."""
    # Only what the client's grep finds on the server.
    found = [x for x in lines if any(p in x for p in il.RESULT_PATTERNS)]
    result = il.parse_results("\n".join(found)).dpdk
    for already in (False, True):
        assert il.dpdk_sentence(result, True, already=already) == [
            "DPDK: installed.", f"But {NO_DRIVER}"]
        assert il.dpdk_shortfall(result, True, already) == "DPDK can't use every card"
    assert il.level_of(lines[-1]) == il.WARNING


def test_dpdk_that_is_only_partly_there():
    assert il.dpdk_sentence(None, False, partly=True)[0] == "DPDK: still incomplete, as chosen."
    assert il.dpdk_sentence(il.DpdkResult(il.DPDK_FAILED, "x"), True, partly=True) == [
        "DPDK: still incomplete, because x.", "To complete it later: Tools > DPDK > Setup DPDK."]
    # A reason is never swallowed.
    assert "because it ended with an error: x." in _said(
        "NETGEN-RESULT dpdk=skipped  reason=It ended with an error: x", False)[1][0]


REPO = Path(__file__).parent.parent


def _reasons():
    """Every reason that the installers can give, from their source, as
    (installer, state, sentence)."""
    script = (REPO / "resources/dpdk/install_dpdk.sh").read_text()
    package = (REPO / "scripts/tarball/netgen-install").read_text()
    wheel = (REPO / "install_ostg_complete.py").read_text()
    text = r'"((?:[^"\\]|\\.)+)"'
    problems = re.findall(r'\bWORKER_PROBLEM=' + text, script)
    found = re.findall(r'(?<!\w)fail (failed|no-internet|skipped) ' + text, script)
    found += [("failed", t) for t in re.findall(
        r'\b(?:USABLE_PROBLEM|FAIL_REASON|OK_NOTE)=' + text, script)]
    found += [("failed", t) for t in re.findall(r'\bno_hugepages ' + text, script)]
    why_missing = script[script.index("why_missing() {"):]
    found += [("failed", t) for t in re.findall(
        r'echo ' + text, why_missing[:why_missing.index("\n}\n")])]
    for state, reason in found:
        # Only a variable, which has its text from elsewhere here, or a build
        # that was not asked for.
        if re.fullmatch(r"\$\w+|\$\(.*", reason) or "as asked" in reason:
            continue
        for problem in problems if "$WORKER_PROBLEM" in reason else [""]:
            yield "script", state, reason.replace("$WORKER_PROBLEM", problem)
    for before in (r'"failed", \(?f?', r'results\["reason"\] = f?'):
        for reason in re.findall(before + text, package):
            if " " in reason:  # else it is the state
                yield "package", "failed", reason
    for reason in re.findall(r'_dpdk_not_installed\(f?' + text, wheel):
        yield "wheel", "failed", reason


def test_every_reason_reads_right():
    """"DPDK: not installed, because DPDK was installed, but pkg-config doesn't
    find it": each sentence was right on its own."""
    seen = {"script": 0, "package": 0, "wheel": 0}
    for source, state, reason in _reasons():
        seen[source] += 1
        line = f"[INFO] NETGEN-RESULT dpdk={state}  reason={reason}"
        if source == "wheel":
            line = f"2026-12-23 12:00:00,000 - WARNING - 4. DPDK is NOT installed: {reason}"
        kept = f"[INFO] NETGEN-RESULT dpdk=skipped  reason={KEPT}, but: {reason}"
        asked = il.dpdk_sentence(il.parse_results(line).dpdk, True)[0]
        for sentence in (
                asked, il.dpdk_sentence(il.parse_results(line).dpdk, True, already=True)[0],
                il.dpdk_sentence(il.parse_results(line).dpdk, True, partly=True)[0],
                il.dpdk_sentence(il.parse_results(kept).dpdk, False, already=True)[0]):
            # "it" is DPDK there, and not the installation.
            assert not re.search(r"(because|but:) it ", sentence, re.IGNORECASE), sentence
            assert "above" not in sentence, sentence  # nothing is, in a message box
            assert "DPDK is not installed" not in sentence, sentence
        if state != "skipped":
            assert asked.startswith("DPDK: not ready, because "), asked
    assert seen["script"] > 40 and seen["package"] >= 9 and seen["wheel"] == 3, seen


# ─────────────────────────────────────────── levels, and what gets quoted


@pytest.mark.parametrize("line,level", [
    ("2026-12-23 12:53:30,162 - WARNING - Failed to install Ollama: timed out", il.WARNING),
    ("2026-12-23 12:55:47,925 - WARNING - ✗ netgen-client.service not enabled", il.WARNING),
    ("2026-12-23 12:55:47,925 - ERROR - warning: x", il.ERROR),
    ("2026-12-23 12:42:58,268 - INFO - see 'error.log' if it failed", il.NORMAL),
    ("2026-12-23 19:43:58,466 [WARNING] [COMPAT] /opt/OSTG exists", il.WARNING),
    ("2026-12-23 19:43:58,466 [CRITICAL] gone", il.ERROR),
    ("[client] [ERROR] SSH connect failed: x", il.ERROR),
    ("[client] [warn] poll error: x (retrying)", il.WARNING),
    ("[client] spawn: tar --warning=no-timestamp || exit $rc", il.NORMAL),
    ("\x1b[0;31m[✗]\x1b[0m meson failed", il.ERROR),
    ("\x1b[1;33m[!]\x1b[0m no hugepages", il.WARNING),
    ("\x1b[0;32m[✓]\x1b[0m DPDK built", il.NORMAL),
    ("✗ no compiler", il.ERROR),
    ("E: Unable to locate package x", il.ERROR),
    ("W: GPG error: http://x", il.WARNING),
    ("ERROR: Could not find a version", il.ERROR),
    ("error: subprocess-exited-with-error", il.ERROR),
    ("Traceback (most recent call last):", il.ERROR),
    ("Setting up libgpg-error-l10n (1.47) ...", il.NORMAL),
    ("[123/456] Compiling C object error.c.o", il.NORMAL),
    ("  0 failed, 12 ok", il.NORMAL),
    ("ok: requests", il.NORMAL),
    ("[client] installer exit rc=0", il.SUCCESS),
    ("[client] installer exit rc=1", il.ERROR),
    ("2026-12-23 12:55:58,876 - INFO - Netgen installation completed successfully!", il.SUCCESS),
    ("2026-12-23 19:44:02,481 [INFO] NETGEN-RESULT dpdk=failed reason=x", il.WARNING),
    ("NETGEN-RESULT server=failed", il.ERROR),
    ("NETGEN-RESULT server=ok", il.SUCCESS),
    ("NETGEN-RESULT dpdk=skipped", il.NORMAL),
    ("", il.NORMAL),
])
def test_level_of(line, level):
    assert il.level_of(il.clean(line)) == level


def test_a_failure_quotes_the_cause():
    r = il.Reader()
    r.feed("[INFO] a\nTraceback (most recent call last):\n  File \"x.py\", line 1, in <module>\n"
           "    open()\nOSError: [Errno 28] No space left on device\n[INFO] b\n"
           "[client] installer exit rc=1\n")
    assert r.causes() == ["Traceback (most recent call last):",
                          "OSError: [Errno 28] No space left on device"]
    # No error line at all: the warnings, and how the output ended.
    r.reset()
    r.feed("2026-12-23 12:00:00,000 - WARNING - apt-get update had some issues\n"
           "[INFO] unpacking\ndpkg: disk full\n[client] installer exit rc=100\n")
    assert r.causes() == ["2026-12-23 12:00:00,000 - WARNING - apt-get update had some issues",
                          "[INFO] unpacking", "dpkg: disk full"]
    r.reset()
    assert r.causes() == []


def test_a_progress_line_that_rewrites_itself():
    r = il.Reader()
    assert r.feed("pulling 10%\rpulling 60%\rpulling 100%\n") == [("pulling 100%", il.NORMAL)]
    assert r.feed("x" * 20_000)[0][0].startswith("xxx"), "no line end in sight"


def test_time_of_feeding_a_long_log():
    start = time.monotonic()
    il.Reader().feed("2026-12-23 12:42:58,268 - INFO - [1/9] something [ " * 1 + "\n" * 50_000)
    assert time.monotonic() - start < 3
