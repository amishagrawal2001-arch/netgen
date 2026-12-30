"""v0.5.428 — Fresh install tab: pick where the server package comes from.

Three options: automatic (default: the server downloads the newest release
from GitHub if it can, else this computer does and copies it over), always
copy it over (server without internet access), or a file on this computer.

Dialog tests run in a subprocess with an offscreen QApplication, like the
other install-dialog tests (constructing QDialogs inside pytest aborts on
macOS + Python 3.14). GitHub, SSH, the check of the server and message
boxes are all faked. What happens between the click on Install and the
worker is in test_install_window_flow.py.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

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
# The same for the wheel of the Upgrade tab. By default there is none.
wheel_lookups, wheel_answers = [], [sr.NoWheel('0.5.428')]
def fetch_latest_wheel(*a, **k):
    wheel_lookups.append(threading.current_thread() is threading.main_thread())
    a = wheel_answers.pop(0) if len(wheel_answers) > 1 else wheel_answers[0]
    if isinstance(a, Exception):
        raise a
    return a
sr.fetch_latest_wheel = fetch_latest_wheel

# Message boxes: recorded, answered with `reply`.
boxes, reply = [], [QMessageBox.Yes]
def box(kind):
    def show(parent, title, text, *a, **k):
        boxes.append((kind, title, text))
        return reply[0]
    return staticmethod(show)
for kind in ('information', 'warning', 'critical', 'question'):
    setattr(QMessageBox, kind, box(kind))
real_tell, real_ask = InstallServerDialog._tell, InstallServerDialog._ask
InstallServerDialog._tell = lambda self, kind, title, text: boxes.append((kind, title, text))
# The question on closing: recorded, answered with `choice`.
asked, choice = [], ['background']
def ask(self, title, text, buttons, default, stay):
    asked.append((title, text, [b[1] for b in buttons], default))
    return choice[0]
InstallServerDialog._ask = ask

# The server: answers with `server[0]` as soon as `probe_gate` lets it.
from dataclasses import replace
from utils import server_probe as sp
EMPTY = sp.ServerState(
    complete=True, sudo=True, arch='x86_64', python='3.12.3', docker='running',
    docker_version='29.6.1', vrf=True, dpdk_libs='no', worker='no', hugepages=0,
    ollama='missing', internet=True, can_download=True, space={'/opt': 60 << 20})
server, checks, probe_gate = [EMPTY], [], threading.Event()
probe_gate.set()
def check(host, user, port, password, key_path):
    checks.append(threading.current_thread() is threading.main_thread())
    probe_gate.wait()
    if isinstance(server[0], Exception):
        raise server[0]
    return replace(server[0], host=host, user=user)
sp.check = check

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

def install(dlg, button='install_btn'):
    # Click Install and answer the box that says what will be done.
    dlg.ssh_btn.click()
    assert spin(lambda: dlg._question is not None, 5), (boxes, dlg.log_view.toPlainText())
    getattr(dlg._question, button).click()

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
        self.starting, self.results = False, None
        self.dpdk_only = kw.get('dpdk_only', False)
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
    assert dlg.pkg_auto_rb.isChecked()
    texts = [b.text() for b in (dlg.pkg_auto_rb, dlg.pkg_copy_rb, dlg.pkg_file_rb)]
    assert texts == [
        'Automatic (recommended): newest version from GitHub',
        'Copy from this computer (server has no internet): full package from GitHub',
        'File on this computer']
    # What the package holds, next to the options.
    about = dlg._pkg_about_lbl.text()
    for part in ('netgen server', 'Python', 'FRR', 'No internet needed on the server'):
        assert part in about, about
    dlg.ssh_wheel.setText('/x/a.whl')
    file_rows = (dlg.ssh_wheel, dlg.ssh_installer,
                 dlg.flag_skip_dpdk_build, dlg._fresh_install_mode_label)
    form = dlg._fresh_scroll.widget()
    heights = {}
    for rb, from_file in ((dlg.pkg_copy_rb, False), (dlg.pkg_file_rb, True),
                          (dlg.pkg_auto_rb, False)):
        rb.click()
        spin()
        assert [w.isVisibleTo(dlg) for w in file_rows] == [from_file] * 4, rb.text()
        assert dlg.dpdk_cb.isVisibleTo(dlg), 'DPDK is a choice for every package'
        heights[from_file] = form.sizeHint().height()
        assert (line(dlg) == 'v0.5.428, 196 MB') != from_file, line(dlg)
        # All three choices readable without scrolling, at any size.
        assert dlg._fresh_scroll.horizontalScrollBar().maximum() == 0
        view = dlg._fresh_scroll.viewport()
        for b in (dlg.pkg_auto_rb, dlg.pkg_copy_rb, dlg.pkg_file_rb):
            top = b.mapTo(view, b.rect().topLeft()).y()
            assert 0 <= top and top + b.height() <= view.height(), (h, b.text())
        bar = dlg._fresh_scroll.verticalScrollBar()
        hidden = bar.maximum() - bar.value() > 12
        assert dlg._fresh_more_hint.isVisible() == hidden, (h, from_file)
        assert hidden or not from_file or h == 980, (h, from_file)
        assert h == 780 or from_file or bar.maximum() == 0, 'the short form fits'
    assert heights[False] < heights[True] - 100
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
assert 'copied to the server' in line(dlg)
dlg.ssh_wheel.setText('/x/netgen-server-0.5.428-linux-x86_64.tar.gz')
assert not dlg.ssh_installer.isEnabled()
# Only the older wheel can leave the build of DPDK out.
assert not dlg.flag_skip_dpdk_build.isVisibleTo(dlg) and dlg.dpdk_cb.isVisibleTo(dlg)
print('OK')
""")


# ─────────────────────────────────────────────────────── clicking Install


def test_install_passes_the_release_and_the_choice():
    _run(r"""
isd.SshInstallWorker = FakeWorker
for option, server_downloads in (('pkg_auto_rb', True), ('pkg_copy_rb', False)):
    dlg = open_fresh()
    settle(dlg)
    getattr(dlg, option).click()
    # Whatever is in the hidden file fields plays no role.
    dlg.ssh_wheel.setText('/nowhere/x.whl')
    dlg.flag_skip_dpdk_build.setChecked(True)
    fill(dlg)
    install(dlg)
    assert workers.pop().args == dict(
        host='lab-1', user='root', port=22, password='pw', key_path=None,
        wheel_path='', installer_path='', tarball_path=None, extra_flags=[],
        resume_mode=False, dpdk_only=False, dpdk=True,
        release=REL, server_downloads=server_downloads)
    assert not dlg.ssh_btn.isEnabled()
    dlg.close()
assert len(lookups) == 2 and boxes == [] and checks == [False, False]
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
base = dict(host='lab-1', user='root', port=22, password='pw', key_path=None,
            resume_mode=False, dpdk_only=False)
dlg.ssh_wheel.setText(wheel)
for dpdk, skip, flags in ((True, False, []), (True, True, ['--skip-dpdk-build']),
                          (False, True, ['--no-dpdk'])):
    dlg.dpdk_cb.setChecked(dpdk)
    dlg.flag_skip_dpdk_build.setChecked(skip)
    install(dlg)
    assert workers.pop().args == dict(base, wheel_path=wheel, installer_path=installer,
                                      tarball_path=None, extra_flags=flags, dpdk=None)
    dlg.ssh_btn.setEnabled(True)
dlg.ssh_wheel.setText(tarball)
for dpdk in (True, False):
    dlg.dpdk_cb.setChecked(dpdk)
    install(dlg)
    assert workers.pop().args == dict(base, wheel_path='', installer_path='',
                                      tarball_path=tarball, extra_flags=[], dpdk=dpdk)
    dlg.ssh_btn.setEnabled(True)
dlg.ssh_wheel.setText('/nowhere.whl')
dlg.ssh_btn.click()
assert spin(lambda: boxes, 5)
assert workers == [] and boxes[-1][:2] == ('warning', 'Missing')
assert dlg.ssh_btn.isEnabled() and dlg.ssh_test_btn.isEnabled()
assert len(lookups) == 1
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
assert workers == [] and boxes == [] and dlg._question is None
gate.set()
settle(dlg)
spin(lambda: boxes, 5)
# Second answer: a different problem. Say so, and let the user try again.
assert boxes == [('warning', 'Install not started',
                  'v0.5.427 has no server package yet. Choose a file instead.')], boxes
assert workers == [] and dlg.ssh_btn.isEnabled() and dlg.ssh_test_btn.isEnabled()
install(dlg)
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
spin()
assert workers == [] and dlg._question is None
gate.set()
assert spin(lambda: dlg._question is not None, 5)
dlg._question.install_btn.click()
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
spin()
assert workers == [] and boxes == [] and dlg._question is None

gate.clear()
answers[:] = [sr.GitHubUnreachable()]
dlg = open_fresh()
fill(dlg)
dlg.ssh_btn.click()
dlg.close()
gate.set()
settle(dlg)
spin()
assert workers == [] and boxes == [] and dlg._question is None, 'message box after closing'
print('OK')
""")


def test_resume_needs_no_release_in_any_mode():
    _run(r"""
isd.SshInstallWorker = FakeWorker
server[0] = replace(EMPTY, install_pid='4242')
answers[:] = [sr.GitHubUnreachable()]
for option in ('pkg_auto_rb', 'pkg_copy_rb', 'pkg_file_rb'):
    dlg = open_fresh()
    settle(dlg)
    getattr(dlg, option).click()
    dlg.ssh_wheel.setText('')
    fill(dlg)
    dlg.ssh_btn.click()
    assert spin(lambda: dlg._question is not None, 5)
    settle(dlg)
    box = dlg._question
    # (macOS shows no title on such a box, so the text has to say it.)
    assert 'An install is still running on lab-1' in box.text() and '4242' in box.text()
    assert box.defaultButton() is box.button(QMessageBox.Yes)
    box.button(QMessageBox.Yes).click()
    assert workers.pop().args['resume_mode'] is True, option
    dlg.close()
    # "No" starts nothing.
    dlg = open_fresh(); settle(dlg); fill(dlg); dlg.ssh_btn.click()
    assert spin(lambda: dlg._question is not None, 5)
    dlg._question.button(QMessageBox.No).click()
    spin()
    assert workers == [] and dlg.ssh_btn.isEnabled() and dlg._question is None
    dlg.close()
assert boxes == []
print('OK')
""")


# ───────────────────────────────────────────────────── the end of an install


def test_end_messages():
    _run(r"""
isd.SshInstallWorker = FakeWorker
def finish(host, ok, reason=''):
    dlg = open_fresh(); settle(dlg); fill(dlg, host); install(dlg)
    workers[-1].failure_reason = reason
    workers[-1].log_chunk.emit('[client] [ERROR] ' + (reason or 'from the log') + '\n')
    workers[-1].finished_ok.emit(ok)
    assert dlg.ssh_btn.isEnabled()
    return dlg, boxes.pop()
_, (kind, _t, text) = finish('10.0.0.5', True)
assert 'http://10.0.0.5:5050' in text and '<host>' not in text
assert 'Server → Add TGEN Chassis' in text
assert 'http://[fd00::5]:5050' in finish('fd00::5', True)[1][2]
dlg, b = finish('lab-1', False, 'The server and this computer both failed.')
assert b == ('critical', 'Install failed', 'The server and this computer both failed.')
# The release may be gone by now: ask GitHub again next time.
n = len(lookups); install(dlg); settle(dlg)
assert len(lookups) == n + 1
assert 'from the log' in finish('lab-1', False)[1][2]
print('OK')
""")


_BUSY = r"""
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
    dlg = open_fresh(); settle(dlg); fill(dlg); install(dlg)
    dialogs[:] = [dlg]
    workers[-1].fetching = fetching
    return dlg, workers[-1]

ways = {
    'x': lambda d: d.close(),
    'Close button': lambda d: d.findChild(QDialogButtonBox).button(QDialogButtonBox.Close).click(),
    'Esc': lambda d: QTest.keyClick(d, Qt.Key_Escape),
}
"""


def test_closing_during_the_download_asks():
    """Go on in the background (default), stop, or stay."""
    _run(_BUSY + r"""
for name, close in ways.items():
    dlg, w = started(True)
    choice[0] = 'stay'
    close(dlg)
    assert dlg.isVisible() and not w.stopped, name
    assert asked.pop()[2:] == (['Keep going in the background', 'Stop the install', 'Stay'],
                               'background'), name
    choice[0] = 'background'
    close(dlg)
    assert not dlg.isVisible() and not w.stopped and w.isRunning(), name
    assert waits == [], 'nothing to wait for'
    dlg.show()
    spin()
    choice[0] = 'stop'
    close(dlg)
    assert not dlg.isVisible() and w.stopped, name
    assert len(asked) == 2, (name, asked)
    asked.clear()
    # The wait blocks the client's main window: short, and only when the
    # window is off the screen.
    (ms, dialog_shown), = waits
    assert ms <= 2000 and not dialog_shown, (name, waits)
    waits.clear()
    w.finished_ok.emit(False)          # late news from a stopped install
    assert boxes == [], name
    # The window is ready for the next one.
    dlg.show()
    assert dlg.ssh_btn.isEnabled() and dlg.ssh_test_btn.isEnabled()

choice[0] = 'stop'
# The download ended while the question was on screen.
dlg, w = started(True)
w.stop = lambda: (setattr(w, 'stopped', True), setattr(w, 'spawned', True))
dlg.close()
assert boxes[-1][1] == 'Install already started', boxes
assert not dlg.isVisible()
# ... and the server is slow to start the install.
dlg, w = started(True)
w.stop = lambda: setattr(w, 'starting', True)
w.wait = lambda ms: False
dlg.close()
assert boxes[-1][1] == 'Install already started', boxes
# Still busy with cleaning up: nothing to say.
boxes.clear()
dlg, w = started(True)
w.wait = lambda ms: False
dlg.close()
assert boxes == [] and not dlg.isVisible(), boxes
print('OK')
""")


def test_closing_while_the_server_installs_asks_nothing():
    _run(_BUSY + r"""
for name, close in ways.items():
    dlg, w = started(False)
    close(dlg)
    assert not dlg.isVisible() and not w.stopped and w.isRunning(), name
    assert asked == boxes == waits == [], name
    w.alive = False
print('OK')
""")


def test_closing_does_not_wait_for_a_worker_that_hangs():
    """A dead connection: the worker needs longer to give up. It is kept
    until it does; the client goes on."""
    _run(r"""
from utils.qthread_keepalive import _KEEP
class Hanging(FakeWorker):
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
choice[0] = 'stop'
for how in ('close', 'reject'):
    dlg = open_fresh(); settle(dlg); fill(dlg); install(dlg)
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
assert boxes == [] and len(asked) == 2, (boxes, asked)
print('OK')
""")


# ───────────────────────────────────────────────────── Test Connection


_TEST = r"""
def test(option, dlg=None, **known):
    server[0] = replace(EMPTY, **known)
    if dlg is None:
        dlg = open_fresh(); settle(dlg); fill(dlg)
    getattr(dlg, option).click()
    dlg.ssh_test_btn.click()
    assert spin(lambda: boxes, 5), 'no result'
    assert dlg.ssh_test_btn.isEnabled() and dlg.ssh_btn.isEnabled()
    (kind, title, text), = boxes
    boxes.clear()
    assert title == 'Test Connection' and dlg._question is None and workers == []
    return kind, text, dlg.log_view.toPlainText()
"""


def test_test_connection_shows_the_same_list_as_install():
    _run(_TEST + r"""
isd.SshInstallWorker = FakeWorker
dlg = open_fresh(); settle(dlg); fill(dlg)
kind, text, log = test('pkg_auto_rb', dlg)
assert kind == 'information' and 'You can click Install' in text
found = [c for c in log.splitlines() if c.startswith('[check] ')]
for name in ('netgen server: not installed', 'Docker: running (29.6.1)',
             'VRF kernel module: found', 'DPDK: not installed',
             'Ollama (AI assistant): not installed (optional)',
             'Internet: the server can reach GitHub', 'Free space: 60 GB in /opt'):
    assert name in text, (name, text)
    assert any(name in f for f in found), (name, found)
dlg.ssh_btn.click()
assert spin(lambda: dlg._question is not None, 5)
assert [f for f in dlg.log_view.toPlainText().splitlines()
        if f.startswith('[check] ')][:len(found)] == found
print('OK')
""")


def test_test_connection_reports_what_is_missing():
    """Warnings, not failures: Install can go on."""
    _run(_TEST + r"""
kind, text, log = test('pkg_auto_rb', docker='missing', vrf=False,
                       kernel='6.8.0-155-generic', internet=False, can_download=False)
assert kind == 'information' and 'You can click Install' in text
for t in (text, log):
    assert 'Docker: not installed. BGP, OSPF, IS-IS and DHCP need it' in t
    assert 'sudo apt install linux-modules-extra-6.8.0-155-generic' in t
    assert "the server can't reach GitHub" in t
    assert 'DPDK will not be installed: it needs internet' in t or t is log
kind, text, log = test('pkg_auto_rb', unit='netgen-server', service='active', version='0.5.427')
assert 'netgen server: v0.5.427, running' in text
assert 'Upgrade netgen on lab-1 from v0.5.427 to v0.5.428' in text
kind, text, log = test('pkg_auto_rb', install_pid='77')
assert 'An install is running on this server right now' in text
kind, text, log = test('pkg_auto_rb', sudo=False)
assert kind == 'warning' and "Install can't start yet" in text and 'sudo without a password' in text
print('OK')
""")


def test_test_connection_agrees_with_what_install_will_do():
    """No usable release: Install refuses to start, so the test must not
    say that you can click Install."""
    _run(_TEST + r"""
for problem in (sr.NoServerPackage('0.5.427'), sr.GitHubUnreachable('x'), sr.GitHubRateLimited()):
    answers[:] = [problem]
    for option in ('pkg_auto_rb', 'pkg_copy_rb'):
        kind, text, log = test(option)
        assert kind == 'warning' and '• ' + str(problem) in text, text
        assert str(problem) in log and 'You can click Install' not in text
    # A file on this computer needs no release.
    kind, text, log = test('pkg_file_rb')
    assert kind == 'information' and 'You can click Install' in text

# The problem may be over by now: asked again, as Install does.
answers[:] = [sr.GitHubUnreachable('x'), REL]
dlg = open_fresh(); settle(dlg); fill(dlg)
assert "Can't reach GitHub" in line(dlg)
kind, text, log = test('pkg_auto_rb', dlg)
assert kind == 'information', text
assert line(dlg) == 'v0.5.428, 196 MB'
n = len(lookups)
test('pkg_auto_rb', dlg)
assert len(lookups) == n, 'a good answer is kept'
# ... except after an install that failed: Install looks again as well.
dlg._release_recheck = True
answers[:] = [sr.NoServerPackage('0.5.429')]
kind, text, log = test('pkg_copy_rb', dlg)
assert kind == 'warning' and 'v0.5.429 has no server package' in text

# Lookup still on its way when the test ends: it waits for the answer.
answers[:] = [sr.NoServerPackage('0.5.427')]
gate.clear()
dlg = open_fresh(); fill(dlg)
dlg.pkg_copy_rb.click()
dlg.ssh_test_btn.click()
spin()
assert boxes == [] and not dlg.ssh_btn.isEnabled()
gate.set()
assert spin(lambda: boxes, 5) and boxes[0][0] == 'warning'
print('OK')
""")


def test_test_connection_does_not_freeze_on_a_silent_firewall():
    _run(_TEST + r"""
from PyQt5 import sip
probe_gate.clear()
dlg = open_fresh(); settle(dlg); fill(dlg)
start = time.time()
dlg.ssh_test_btn.click()
assert time.time() - start < 1, 'waited for the server on the UI thread'
spin()
assert boxes == [] and dlg.status_lbl.text() == 'Checking lab-1...'
assert not dlg.ssh_test_btn.isEnabled() and not dlg.ssh_btn.isEnabled()
probe_gate.set()
assert spin(lambda: boxes, 5) and checks == [False]
boxes.clear()
assert dlg.ssh_test_btn.isEnabled() and dlg.ssh_btn.isEnabled()

# Closed or deleted meanwhile: no question, no message, no crash.
for button in ('ssh_test_btn', 'ssh_btn'):
    for end in (lambda d: d.close(), lambda d: d.reject(), sip.delete):
        probe_gate.clear()
        dlg = open_fresh(); settle(dlg); fill(dlg)
        getattr(dlg, button).click()
        end(dlg)
        probe_gate.set()
        spin()
        assert boxes == [] and app.activeModalWidget() is None, boxes
        if not sip.isdeleted(dlg):
            # Opened again, it is ready.
            dlg.show()
            assert dlg.ssh_btn.isEnabled() and dlg.ssh_test_btn.isEnabled()
            assert dlg._question is None
            dlg.close()
probe_gate.clear()
dlg = open_fresh(); settle(dlg); fill(dlg)
dlg.ssh_test_btn.click()     # the client exits while the check runs
print('OK')
""")


def test_a_login_that_fails_gives_the_buttons_back():
    _run(r"""
server[0] = sp.ProbeError("Can't log in to root@lab-1:22: Authentication failed.")
dlg = open_fresh(); settle(dlg); fill(dlg)
for button, title in (('ssh_test_btn', 'Test failed'), ('ssh_btn', 'Install not started')):
    getattr(dlg, button).click()
    assert spin(lambda: boxes, 5)
    kind, shown, text = boxes.pop()
    assert (kind, shown) == ('warning', title) and 'Authentication failed' in text
    assert dlg.ssh_btn.isEnabled() and dlg.ssh_test_btn.isEnabled()
    assert '[ERROR]' in dlg.log_view.toPlainText()
print('OK')
""")
