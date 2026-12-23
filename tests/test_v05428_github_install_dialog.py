"""v0.5.428 — Fresh install tab: pick where the server package comes from.

Three options: the server downloads the newest release from GitHub
(default), this computer downloads it and copies it over (server without
internet access), or a file on this computer (as before).

Dialog tests run in a subprocess with an offscreen QApplication, like the
other install-dialog tests (constructing QDialogs inside pytest aborts on
macOS + Python 3.14). GitHub, SSH and message boxes are all faked.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

_PRELUDE = r"""
import os, sys, threading, time
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
sys.path.insert(0, %r)
from types import SimpleNamespace
from PyQt5.QtCore import QEvent, Qt, QThread
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialogButtonBox, QMessageBox
app = QApplication(sys.argv)
import paramiko
import utils.license_online as lo
lo._app_version = lambda: '0.5.427'
import widgets.install_server_dialog as isd
from widgets.install_server_dialog import InstallServerDialog
from utils import server_release as sr

def no_ssh():
    raise AssertionError('SSH used')
paramiko.SSHClient = no_ssh

REL = sr.ServerRelease(
    version='0.5.428', name='netgen-server-0.5.428-linux-x86_64.tar.gz',
    size=205520896, sha256='a' * 64, url='https://github.com/x')

# GitHub: each lookup takes the next answer (the last one repeats).
lookups, answers, gate = [], [REL], threading.Event()
gate.set()
def fetch_latest(*a, **k):
    lookups.append(threading.current_thread() is threading.main_thread())
    a = answers.pop(0) if len(answers) > 1 else answers[0]
    gate.wait()
    if isinstance(a, Exception):
        raise a
    return a
sr.fetch_latest = fetch_latest

# Message boxes: recorded, answered with `reply`.
boxes, reply = [], [QMessageBox.Yes]
def box(kind):
    def show(parent, title, text, *a, **k):
        boxes.append((kind, title, text))
        return reply[0]
    return staticmethod(show)
for kind in ('information', 'warning', 'critical', 'question'):
    setattr(QMessageBox, kind, box(kind))

def spin(until=lambda: False, seconds=0.1):
    end = time.time() + seconds
    while not until() and time.time() < end:
        app.processEvents()
        time.sleep(0.005)
    return until()

def settle(dlg):
    assert spin(lambda: dlg._release_lookup is None, 5), 'lookup never finished'

def open_fresh(height=780):
    dlg = InstallServerDialog(default_server_url='http://x:5050')
    dlg.resize(900, height)
    dlg.show()
    dlg.tabs.setCurrentIndex(1)
    app.processEvents()
    return dlg

def fill(dlg, host='lab-1'):
    dlg.ssh_host.setEditText(host)
    dlg.ssh_password.setText('pw')
    dlg._probe_existing_install = lambda *a, **k: running[0]
running = [None]

# A worker that records its arguments and never runs unless told to.
workers = []
class FakeWorker(QThread):
    from PyQt5.QtCore import pyqtSignal
    log_chunk = pyqtSignal(str)
    status = pyqtSignal(str)
    finished_ok = pyqtSignal(bool)
    def __init__(self, **kw):
        super().__init__()
        self.args, self.host = kw, kw['host']
        self.failure_reason, self.fetching, self.spawned = '', False, False
        self.stopped = False
        workers.append(self)
    def start(self):
        pass
    def stop(self):
        self.stopped = True

def line(dlg):
    import re, html
    return html.unescape(re.sub('<[^>]*>', '', dlg._fresh_info_lbl.text())).replace('\xa0', ' ')
""" % str(REPO)


def _run(body: str) -> None:
    proc = subprocess.run([sys.executable, "-c", _PRELUDE + body],
                          capture_output=True, text=True, timeout=90)
    assert proc.returncode == 0 and "OK" in proc.stdout, (
        f"rc={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}")


# ─────────────────────────────────────────────────────── the lookup


def test_lookup_starts_when_the_tab_is_first_shown_and_only_then():
    _run(r"""
dlg = InstallServerDialog(default_server_url='http://x:5050')
spin()
dlg.tabs.setCurrentIndex(1)       # still not on screen
spin()
assert lookups == []
dlg.tabs.setCurrentIndex(0)
dlg.show()
spin()
assert lookups == [], 'Upgrade tab does not need it'
gate.clear()
dlg.tabs.setCurrentIndex(1)
spin()
assert line(dlg) == 'Checking the newest release...'
gate.set()
settle(dlg)
assert lookups == [False], ('must not run on the UI thread', lookups)
assert line(dlg) == 'v0.5.428, 196 MB', line(dlg)
dlg.tabs.setCurrentIndex(0); dlg.tabs.setCurrentIndex(1)
dlg.hide(); dlg.show()
spin()
assert len(lookups) == 1

# Opened with the tab already picked.
dlg2 = InstallServerDialog()
dlg2.tabs.setCurrentIndex(1)
dlg2.show()
settle(dlg2)
assert len(lookups) == 2
print('OK')
""")


def test_problems_and_old_versions_are_shown_next_to_install():
    _run(r"""
for problem, text in (
    (sr.NoServerPackage('0.5.427'), 'v0.5.427 has no server package yet. Choose a file instead.'),
    (sr.GitHubUnreachable('x'), "Can't reach GitHub from this computer. Check its internet connection, or choose a file instead."),
    (sr.GitHubRateLimited(), 'GitHub is refusing more requests from this network for now. Try again in an hour, or choose a file instead.'),
    (ValueError('surprise'), "GitHub's answer about the newest release can't be used. Choose a file instead."),
):
    answers[:] = [problem]
    dlg = open_fresh()
    settle(dlg)
    assert line(dlg) == text, line(dlg)
    assert dlg._fresh_info_lbl.isVisibleTo(dlg)
    dlg.close()
old = sr.ServerRelease(version='0.5.400', name=REL.name.replace('428', '400'),
                       size=REL.size, sha256=REL.sha256, url=REL.url)
answers[:] = [old]
dlg = open_fresh()
settle(dlg)
assert line(dlg).startswith('v0.5.400, 196 MB'), line(dlg)
assert 'v0.5.400 is older than this client (v0.5.427)' in line(dlg)
assert boxes == []
print('OK')
""")


def test_closing_during_a_lookup_is_safe():
    """Also when the dialog is destroyed and when the client exits while
    the lookup is still waiting (no "QThread: Destroyed" abort)."""
    _run(r"""
import gc
gate.clear()
for how in ('close', 'reject', 'delete'):
    dlg = open_fresh()
    assert dlg._release_lookup is not None
    if how == 'close':
        dlg.close()
    elif how == 'reject':
        dlg.reject()
    else:
        from PyQt5 import sip
        sip.delete(dlg)
    if how != 'delete':
        assert not dlg.isVisible()
    del dlg
    gc.collect()
    spin()
gate.set()                 # answers for dialogs that are gone
spin(seconds=0.3)
gate.clear()
open_fresh()               # exit with one still running
print('OK')
""")


# ─────────────────────────────────────────────────────── the options


def test_options_defaults_and_switching():
    _run(r"""
for h in (780, 980):
    dlg = open_fresh(h)
    settle(dlg)
    assert dlg.pkg_server_rb.isChecked()
    texts = [b.text() for b in (dlg.pkg_server_rb, dlg.pkg_client_rb, dlg.pkg_file_rb)]
    assert texts[0] == 'Latest release: server downloads it from GitHub'
    assert 'server has no internet' in texts[1]
    file_rows = (dlg.ssh_wheel, dlg.ssh_installer, dlg.flag_no_dpdk,
                 dlg.flag_skip_dpdk_build, dlg._fresh_install_mode_label)
    form = dlg._fresh_scroll.widget()
    heights = {}
    for rb, from_file in ((dlg.pkg_client_rb, False), (dlg.pkg_file_rb, True),
                          (dlg.pkg_server_rb, False)):
        rb.click()
        spin()
        assert [w.isVisibleTo(dlg) for w in file_rows] == [from_file] * 5, rb.text()
        heights[from_file] = form.sizeHint().height()
        assert (line(dlg) == 'v0.5.428, 196 MB') != from_file, line(dlg)
        # All three choices readable without scrolling, at any size.
        assert dlg._fresh_scroll.horizontalScrollBar().maximum() == 0
        view = dlg._fresh_scroll.viewport()
        for b in (dlg.pkg_server_rb, dlg.pkg_client_rb, dlg.pkg_file_rb):
            top = b.mapTo(view, b.rect().topLeft()).y()
            assert 0 <= top and top + b.height() <= view.height(), (h, b.text())
        assert dlg._fresh_more_hint.isVisible() == from_file
    assert heights[False] < heights[True] - 150
    dlg.close()
assert len(lookups) == 2, 'switching must not look up again'
print('OK')
""")


def test_file_option_is_todays_form_with_the_wheel_filled_in():
    _run(r"""
InstallServerDialog._guess_wheel_path = lambda self: '/x/ostg_trafficgen-0.5.427-py3-none-any.whl'
dlg = open_fresh()
settle(dlg)
dlg.pkg_file_rb.click()
assert dlg.ssh_wheel.text() == '/x/ostg_trafficgen-0.5.427-py3-none-any.whl'
assert 'Legacy wheel install' in dlg._fresh_install_mode_label.text()
assert dlg.ssh_installer.isEnabled()
assert '/tmp/netgen_install/' in line(dlg)
dlg.ssh_wheel.setText('/x/netgen-server-0.5.428-linux-x86_64.tar.gz')
assert not dlg.ssh_installer.isEnabled() and not dlg.flag_no_dpdk.isEnabled()
print('OK')
""")


# ─────────────────────────────────────────────────────── clicking Install


def test_install_passes_the_release_and_the_choice():
    _run(r"""
isd.SshInstallWorker = FakeWorker
for option, server_downloads in (('pkg_server_rb', True), ('pkg_client_rb', False)):
    dlg = open_fresh()
    settle(dlg)
    getattr(dlg, option).click()
    # Whatever is in the hidden file fields plays no role.
    dlg.ssh_wheel.setText('/nowhere/x.whl')
    dlg.flag_no_dpdk.setChecked(True)
    fill(dlg)
    dlg.ssh_btn.click()
    assert workers.pop().args == dict(
        host='lab-1', user='root', port=22, password='pw', key_path=None,
        wheel_path='', installer_path='', tarball_path=None, extra_flags=[],
        resume_mode=False, release=REL, server_downloads=server_downloads)
    assert not dlg.ssh_btn.isEnabled()
    dlg.close()
assert len(lookups) == 2 and boxes == []
print('OK')
""")


def test_file_option_passes_the_same_arguments_as_before():
    _run(r"""
import tempfile
isd.SshInstallWorker = FakeWorker
d = tempfile.mkdtemp()
wheel, tarball, installer = (os.path.join(d, n) for n in (
    'ostg_trafficgen-0.5.427-py3-none-any.whl',
    'netgen-server-0.5.428-linux-x86_64.tar.gz', 'install_ostg_complete.py'))
for p in (wheel, tarball, installer):
    open(p, 'w').close()
answers[:] = [sr.GitHubUnreachable()]      # the way out when GitHub is not there
dlg = open_fresh()
settle(dlg)
dlg.pkg_file_rb.click()
fill(dlg)
dlg.ssh_installer.setText(installer)
base = dict(host='lab-1', user='root', port=22, password='pw', key_path=None, resume_mode=False)
dlg.ssh_wheel.setText(wheel)
dlg.flag_skip_dpdk_build.setChecked(True)
dlg.ssh_btn.click()
assert workers.pop().args == dict(base, wheel_path=wheel, installer_path=installer,
                                  tarball_path=None, extra_flags=['--skip-dpdk-build'])
dlg.ssh_btn.setEnabled(True)
dlg.flag_skip_dpdk_build.setChecked(False)
dlg.ssh_wheel.setText(tarball)
dlg.ssh_btn.click()
assert workers.pop().args == dict(base, wheel_path='', installer_path='',
                                  tarball_path=tarball, extra_flags=[])
dlg.ssh_btn.setEnabled(True)
dlg.ssh_wheel.setText('/nowhere.whl')
dlg.ssh_btn.click()
assert workers == [] and boxes[-1][:2] == ('warning', 'Missing')
assert len(lookups) == 1
print('OK')
""")


def test_flags_ticked_before_picking_a_tarball_do_not_crash():
    """The boxes are greyed out for a tarball but stay ticked. Install
    then called QPlainTextEdit.append, which does not exist: the client
    aborted."""
    _run(r"""
import tempfile
isd.SshInstallWorker = FakeWorker
tarball = os.path.join(tempfile.mkdtemp(), 'netgen-server-0.5.428-linux-x86_64.tar.gz')
open(tarball, 'w').close()
dlg = open_fresh()
settle(dlg)
dlg.pkg_file_rb.click()
fill(dlg)
dlg.ssh_wheel.setText('/x/a.whl')
dlg.flag_no_dpdk.setChecked(True)
dlg.flag_skip_dpdk_build.setChecked(True)
dlg.ssh_wheel.setText(tarball)
dlg.ssh_btn.click()
assert workers[0].args['tarball_path'] == tarball and workers[0].args['extra_flags'] == []
log = dlg.log_view.toPlainText()
assert '--no-dpdk: ignored' in log and '--skip-dpdk-build: ignored' in log
print('OK')
""")


def test_install_looks_again_after_a_failed_lookup():
    _run(r"""
isd.SshInstallWorker = FakeWorker
answers[:] = [sr.GitHubUnreachable('dns'), sr.NoServerPackage('0.5.427'), REL]
dlg = open_fresh()
settle(dlg)
fill(dlg)
gate.clear()
dlg.ssh_btn.click()
spin()
assert not dlg.ssh_btn.isEnabled() and not dlg.ssh_test_btn.isEnabled()
assert dlg.status_lbl.text() == 'Checking the newest release...'
assert workers == [] and boxes == []
gate.set()
settle(dlg)
# Second answer: a different problem. Say so, and let the user try again.
assert boxes == [('warning', 'Install not started',
                  'v0.5.427 has no server package yet. Choose a file instead.')], boxes
assert workers == [] and dlg.ssh_btn.isEnabled() and dlg.ssh_test_btn.isEnabled()
dlg.ssh_btn.click()
settle(dlg)
assert len(lookups) == 3
assert workers[0].args['release'] == REL and workers[0].args['host'] == 'lab-1'
assert line(dlg) == 'v0.5.428, 196 MB'
print('OK')
""")


def test_install_waits_for_the_first_lookup_instead_of_starting_another():
    _run(r"""
isd.SshInstallWorker = FakeWorker
gate.clear()
dlg = open_fresh()
fill(dlg)
dlg.ssh_btn.click()
assert workers == []
gate.set()
settle(dlg)
assert len(lookups) == 1 and len(workers) == 1
print('OK')
""")


def test_changing_the_option_or_closing_calls_a_waiting_install_off():
    _run(r"""
isd.SshInstallWorker = FakeWorker
gate.clear()
dlg = open_fresh()
fill(dlg)
dlg.ssh_btn.click()
dlg.pkg_file_rb.click()
assert dlg.ssh_btn.isEnabled() and dlg.ssh_test_btn.isEnabled()
gate.set()
settle(dlg)
assert workers == [] and boxes == []

gate.clear()
answers[:] = [sr.GitHubUnreachable()]
dlg = open_fresh()
fill(dlg)
dlg.ssh_btn.click()
dlg.close()
gate.set()
settle(dlg)
assert workers == [] and boxes == [], 'message box after closing'
print('OK')
""")


def test_resume_needs_no_lookup_in_any_mode():
    _run(r"""
isd.SshInstallWorker = FakeWorker
running[0] = '4242'
answers[:] = [sr.GitHubUnreachable()]
for option in ('pkg_server_rb', 'pkg_client_rb', 'pkg_file_rb'):
    dlg = open_fresh()
    settle(dlg)
    n = len(lookups)
    getattr(dlg, option).click()
    dlg.ssh_wheel.setText('')
    fill(dlg)
    dlg.ssh_btn.click()
    assert boxes.pop()[1] == 'Install already running'
    assert workers.pop().args['resume_mode'] is True, option
    assert len(lookups) == n
    dlg.close()
assert boxes == []
print('OK')
""")


# ───────────────────────────────────────────────────── the end of an install


def test_end_messages():
    _run(r"""
isd.SshInstallWorker = FakeWorker
def finish(host, ok, reason=''):
    dlg = open_fresh(); settle(dlg); fill(dlg, host); dlg.ssh_btn.click()
    workers[-1].failure_reason = reason
    workers[-1].log_chunk.emit('[client] [ERROR] ' + (reason or 'from the log') + '\n')
    workers[-1].finished_ok.emit(ok)
    assert dlg.ssh_btn.isEnabled()
    return dlg, boxes.pop()
_, (kind, _t, text) = finish('10.0.0.5', True)
assert kind == 'information' and 'http://10.0.0.5:5050' in text and '<host>' not in text
assert 'Server → Add TGEN Chassis' in text
assert 'http://[fd00::5]:5050' in finish('fd00::5', True)[1][2]
dlg, b = finish('lab-1', False, 'The server and this computer both failed.')
assert b == ('critical', 'Install failed', 'The server and this computer both failed.')
# The release may be gone by now: ask GitHub again next time.
n = len(lookups); dlg.ssh_btn.click(); settle(dlg)
assert len(lookups) == n + 1
assert 'from the log' in finish('lab-1', False)[1][2]
print('OK')
""")


def test_closing_during_the_download_stops_it():
    _run(r"""
class Busy(FakeWorker):
    def start(self):
        self.alive = True
    def isRunning(self):
        return self.alive
    def wait(self, ms):
        waits.append((ms, any(d.isVisible() for d in dialogs)))
        self.alive = not self.stopped
        return not self.alive
isd.SshInstallWorker = Busy
dialogs, waits = [], []

def started(fetching):
    dlg = open_fresh(); settle(dlg); fill(dlg); dlg.ssh_btn.click()
    dialogs[:] = [dlg]
    workers[-1].fetching = fetching
    return dlg, workers[-1]

ways = {
    'x': lambda d: d.close(),
    'Close button': lambda d: d.findChild(QDialogButtonBox).button(QDialogButtonBox.Close).click(),
    'Esc': lambda d: QTest.keyClick(d, Qt.Key_Escape),
}
for name, close in ways.items():
    dlg, w = started(True)
    reply[0] = QMessageBox.No
    close(dlg)
    assert dlg.isVisible() and not w.stopped, name
    reply[0] = QMessageBox.Yes
    close(dlg)
    assert not dlg.isVisible() and w.stopped, name
    assert len(boxes) == 2, (name, boxes)
    assert 'nothing gets installed' in boxes[0][2], boxes[0]
    boxes.clear()
    # The wait blocks the client's main window: short, and only when the
    # dialog is off the screen.
    (ms, dialog_shown), = waits
    assert ms <= 2000 and not dialog_shown, (name, waits)
    waits.clear()
    w.finished_ok.emit(False)          # late news for a closed dialog
    assert boxes == [], name

dlg, w = started(False)                # the install itself is running
dlg.close()
assert 'install itself will continue' in boxes.pop()[2] and w.stopped

# The download ended while the question was on screen.
dlg, w = started(True)
w.stop = lambda: (setattr(w, 'stopped', True), setattr(w, 'spawned', True))
dlg.close()
assert boxes[-1][1] == 'Install already started', boxes
assert not dlg.isVisible()
# ... and the server is slow to start the install.
dlg, w = started(True)
w.stop = lambda: setattr(w, 'fetching', False)
w.wait = lambda ms: False
dlg.close()
assert boxes[-1][1] == 'Install already started', boxes
# Still busy with cleaning up: nothing to say.
boxes.clear()
dlg, w = started(True)
w.wait = lambda ms: False
dlg.close()
assert len(boxes) == 1 and not dlg.isVisible(), boxes
print('OK')
""")


def test_closing_does_not_wait_for_a_worker_that_hangs():
    """A dead connection: the worker needs longer to give up. It is kept
    until it does; the client goes on."""
    _run(r"""
from utils.qthread_keepalive import _KEEP
class Hanging(FakeWorker):
    fetching = True
    def __init__(self, **kw):
        super().__init__(**kw)
        self.fetching, self.go = True, threading.Event()
    def start(self):
        QThread.start(self)
    def run(self):
        self.go.wait(20)
        self.log_chunk.emit('late'); self.finished_ok.emit(False)
isd.SshInstallWorker = Hanging
import gc
for how in ('close', 'reject'):
    dlg = open_fresh(); settle(dlg); fill(dlg); dlg.ssh_btn.click()
    assert spin(lambda: workers[-1].isRunning(), 5)
    start = time.time()
    getattr(dlg, how)()
    assert time.time() - start < 4.5, time.time() - start
    assert not dlg.isVisible() and workers[-1].stopped and workers[-1].isRunning()
    w = workers.pop()
    assert any(k is w for k in _KEEP)
    from PyQt5 import sip
    sip.delete(dlg)
    go, w = w.go, None
    del dlg
    gc.collect()
    go.set()
    spin(seconds=0.3)
assert [b[1] for b in boxes] == ['Operation in progress'] * 2, boxes
print('OK')
""")


# ───────────────────────────────────────────────────── Test Connection


_TEST_SSH = r"""
sent, says = [], dict(docker='yes', github='yes')
class Out:
    def __init__(self, text): self.text = text; self.channel = self
    def read(self): return self.text.encode()
    def recv_exit_status(self): return 0
class Ssh:
    open = 0
    slow = None              # the server's GitHub check waits for this
    def set_missing_host_key_policy(self, p): pass
    def connect(self, **k): Ssh.open += 1
    def close(self): Ssh.open -= 1
    def exec_command(self, cmd, timeout=None):
        sent.append(cmd)
        for word, text in (('python3', 'Python 3.10.12'), ('df ', '50'),
                           ('systemctl', 'inactive'), ('docker', says['docker']),
                           ('modprobe', says.get('vrf', 'ok')),
                           ('github', says['github'])):
            if word in cmd:
                if word == 'github':
                    assert threading.current_thread() is not threading.main_thread()
                    if Ssh.slow: Ssh.slow.wait(20)
                return None, Out(text), None
        raise AssertionError(cmd)
paramiko.SSHClient = Ssh

def test(option, docker='yes', github='yes', dlg=None):
    says.update(docker=docker, github=github)
    del sent[:]
    if dlg is None:
        dlg = open_fresh(); settle(dlg); fill(dlg)
    getattr(dlg, option).click()
    dlg.ssh_test_btn.click()
    assert spin(lambda: boxes, 5), 'no result'
    assert dlg.ssh_test_btn.isEnabled() and dlg.ssh_btn.isEnabled()
    assert Ssh.open == 0, 'connection left open'
    (kind, title, text), = boxes
    boxes.clear()
    return kind, text, dlg.log_view.toPlainText(), any('github' in c for c in sent)
"""


def test_test_connection_shows_the_service_state_on_one_line():
    _run(_TEST_SSH.replace("('systemctl', 'inactive')", "('systemctl', says.get('unit', 'inactive\\nmissing'))") + r"""
kind, text, log, asked = test('pkg_file_rb')
assert 'netgen-server=not running' in text and 'missing' not in text + log
says['unit'] = 'active\n'
kind, text, log, asked = test('pkg_file_rb')
assert 'netgen-server=active' in text and 'already active' in log
print('OK')
""")


def test_test_connection_reports_a_kernel_without_vrf():
    _run(_TEST_SSH + r"""
kind, text, log, asked = test('pkg_server_rb')
assert 'VRF' not in text + log
says['vrf'] = 'no-vrf 6.8.0-155-generic\n'
kind, text, log, asked = test('pkg_server_rb')
assert kind == 'information' and 'Safe to click Install' in text, 'a warning, not a failure'
for t in (text, log):
    assert 'no VRF module: BGP, OSPF and IS-IS need it' in t
    assert 'sudo apt install linux-modules-extra-6.8.0-155-generic' in t
print('OK')
""")


@pytest.mark.parametrize("modprobe,want", [
    ("exit 0", "ok"), ("exit 1", "no-vrf"), (None, "ok")])
def test_vrf_probe_runs_in_a_plain_shell(tmp_path, modprobe, want):
    """The real command, with the server's modprobe replaced."""
    from widgets.install_server_dialog import _VRF_PROBE
    if os.path.isdir("/sys/module/vrf"):
        pytest.skip("this machine has VRF loaded")
    for tool in ("sh", "uname"):
        os.symlink(shutil.which(tool), tmp_path / tool)
    if modprobe:
        (tmp_path / "modprobe").write_text(f"#!/bin/sh\n{modprobe}\n")
        (tmp_path / "modprobe").chmod(0o755)
    elif shutil.which("modprobe", path="/sbin:/usr/sbin"):
        pytest.skip("this machine has a modprobe")
    out = subprocess.run(_VRF_PROBE, shell=True, capture_output=True, text=True,
                         env={"PATH": str(tmp_path)}).stdout.split()
    assert out[0] == want
    assert len(out) == (2 if want == "no-vrf" else 1)


def test_test_connection_reports_docker_and_github():
    _run(_TEST_SSH + r"""
kind, text, log, asked = test('pkg_server_rb')
assert asked and 'Docker not found' not in text + log and "can't reach" not in text
assert kind == 'information' and 'Safe to click Install' in text
kind, text, log, asked = test('pkg_server_rb', 'no', 'no')
assert asked and kind == 'information', 'neither is a failure'
for t in (text, log):
    assert 'Docker not found: BGP, OSPF and IS-IS need it' in t
    assert "The server can't reach GitHub" in t and 'this computer will download' in t
for option in ('pkg_client_rb', 'pkg_file_rb'):
    kind, text, log, asked = test(option, 'no', 'no')
    assert kind == 'information' and not asked and 'GitHub' not in text + log
    assert 'Docker not found' in text
print('OK')
""")


def test_test_connection_agrees_with_what_install_will_do():
    """No usable release: Install refuses to start, so the test must not
    say "Safe to click Install", nor promise a download."""
    _run(_TEST_SSH + r"""
for problem in (sr.NoServerPackage('0.5.427'), sr.GitHubUnreachable('x'), sr.GitHubRateLimited()):
    answers[:] = [problem]
    for option in ('pkg_server_rb', 'pkg_client_rb'):
        for github in ('yes', 'no'):
            kind, text, log, asked = test(option, github=github)
            assert kind == 'warning' and '• ' + str(problem) in text, text
            assert str(problem) in log
            assert 'Safe to click' not in text and "That's fine" not in text + log
            unreachable = option == 'pkg_server_rb' and github == 'no'
            assert ("The server can't reach GitHub." in text) == unreachable, text
    # A file on this computer needs no release.
    kind, text, log, asked = test('pkg_file_rb')
    assert kind == 'information' and 'Safe to click Install' in text

# The problem may be over by now: asked again, as Install does.
answers[:] = [sr.GitHubUnreachable('x'), REL]
dlg = open_fresh(); settle(dlg); fill(dlg)
assert "Can't reach GitHub" in line(dlg)
kind, text, log, asked = test('pkg_server_rb', dlg=dlg)
assert kind == 'information' and 'Safe to click Install' in text, text
assert line(dlg) == 'v0.5.428, 196 MB'
n = len(lookups)
test('pkg_server_rb', dlg=dlg)
assert len(lookups) == n, 'a good answer is kept'
# ... except after an install that failed: Install looks again as well.
dlg._release_recheck = True
answers[:] = [sr.NoServerPackage('0.5.429')]
kind, text, log, asked = test('pkg_client_rb', dlg=dlg)
assert kind == 'warning' and 'v0.5.429 has no server package' in text

# Lookup still on its way when the test ends: it waits for the answer.
answers[:] = [sr.NoServerPackage('0.5.427')]
gate.clear()
dlg = open_fresh(); fill(dlg)
dlg.pkg_client_rb.click()
dlg.ssh_test_btn.click()
spin()
assert boxes == [] and not dlg.ssh_btn.isEnabled()
gate.set()
assert spin(lambda: boxes, 5) and boxes[0][0] == 'warning'
print('OK')
""")


def test_test_connection_does_not_freeze_on_a_silent_firewall():
    _run(_TEST_SSH + r"""
Ssh.slow = threading.Event()
says['github'] = 'no'
dlg = open_fresh(); settle(dlg); fill(dlg)
start = time.time()
dlg.ssh_test_btn.click()
assert time.time() - start < 3, 'waited for the server on the UI thread'
spin()
assert boxes == [] and dlg.status_lbl.text() == 'Checking GitHub...'
assert not dlg.ssh_test_btn.isEnabled() and not dlg.ssh_btn.isEnabled()
Ssh.slow.set()
assert spin(lambda: boxes, 5) and "The server can't reach GitHub" in boxes.pop()[2]
assert dlg.ssh_test_btn.isEnabled() and dlg.ssh_btn.isEnabled() and Ssh.open == 0

# Another option picked meanwhile: the answer is of no interest any more.
Ssh.slow.clear()
dlg.ssh_test_btn.click()
dlg.pkg_file_rb.click()
Ssh.slow.set()
assert spin(lambda: boxes, 5)
kind, title, text = boxes.pop()
assert kind == 'information' and 'GitHub' not in text

# Closed or deleted meanwhile: no question, no message, no crash.
from PyQt5 import sip
for end in (lambda d: d.close(), lambda d: d.reject(), sip.delete):
    Ssh.slow.clear()
    dlg = open_fresh(); settle(dlg); fill(dlg)
    dlg.ssh_test_btn.click()
    end(dlg)
    Ssh.slow.set()
    spin(lambda: Ssh.open == 0, 5); spin()
    assert boxes == [], boxes
Ssh.slow.clear()
dlg = open_fresh(); settle(dlg); fill(dlg)
dlg.ssh_test_btn.click()     # the client exits while the check runs
print('OK')
""")


def test_test_connection_gives_install_back_when_the_login_fails():
    _run(r"""
class Ssh:
    def set_missing_host_key_policy(self, p): pass
    def connect(self, **k): raise OSError('refused')
    def close(self): pass
paramiko.SSHClient = Ssh
dlg = open_fresh(); settle(dlg); fill(dlg)
dlg.ssh_test_btn.click()
assert boxes.pop()[1] == 'Test failed'
assert dlg.ssh_btn.isEnabled() and dlg.ssh_test_btn.isEnabled()
print('OK')
""")


def test_github_check_command(tmp_path):
    """Run the check itself with a fake curl / wget."""
    sys.path.insert(0, str(REPO))
    from widgets.install_server_dialog import _GITHUB_CHECK_CMD

    def ask(**tools):
        d = tmp_path / str(len(list(tmp_path.iterdir())))
        d.mkdir()
        (d / "sh").symlink_to("/bin/sh")
        for name, script in tools.items():
            (d / name).write_text("#!/bin/sh\n" + script)
            (d / name).chmod(0o755)
        return subprocess.run(["/bin/sh", "-c", _GITHUB_CHECK_CMD], env={"PATH": str(d)},
                              capture_output=True, text=True, timeout=20).stdout.strip()

    assert ask() == "no"
    assert ask(curl="exit 0") == "yes"
    assert ask(curl="exit 28") == "no"
    # github.com answers, the host with the files does not.
    assert ask(curl='case "$*" in *release-assets*) exit 7;; esac') == "no"
    assert ask(wget="exit 8") == "yes"      # any answer will do
    assert ask(wget="exit 4") == "no"
