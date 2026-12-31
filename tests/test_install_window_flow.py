"""From the click on Install to the message at the end, and around it:
closing the window, opening it again, quitting the client.

The window and the client's own menu code are the real ones. The server,
GitHub and the install itself are faked (see
test_v05428_github_install_dialog.py).
"""
from __future__ import annotations

from tests.install_window_helpers import CLIENT
from tests.test_v05428_github_install_dialog import _run

_FLOW = r"""
from PyQt5.QtWidgets import QLabel, QMainWindow, QPushButton, QDialog
from widgets.install_check_dialog import InstallCheckDialog
from utils import install_log as il

class Endless:
    # Runs until told otherwise.
    alive = False
    def start(self): self.alive = True
    def isRunning(self): return self.alive
    def wait(self, ms): return True
    def end(self, ok, results=None, reason=''):
        self.results, self.failure_reason = results, reason
        self.finished_ok.emit(ok)
        self.alive = False
        self.finished.emit()
class Running(Endless, FakeWorker):
    pass
isd.SshInstallWorker = Running

def click_install(dlg, host='lab-1'):
    fill(dlg, host)
    dlg.ssh_btn.click()
    assert spin(lambda: dlg._question is not None, 5), (boxes, dlg.log_view.toPlainText())
    return dlg._question

def words(box):
    return '\n'.join(l.text() for l in box.findChildren(QLabel))

def buttons(box):
    return [b.text() for b in box.findChildren(QPushButton)]

INSTALLED = replace(EMPTY, unit='netgen-server', service='active', files='package',
                    version='0.5.427', api=True, devices=0, streams=0, dpdk_only=True)
"""


# ────────────────────────── issues 5 and 8: look first, then ask, then act


def test_the_box_says_what_is_there_and_what_will_be_done():
    _run(_FLOW + r"""
server[0] = replace(INSTALLED, devices=12, streams=3, docker='missing')
dlg = open_fresh(); settle(dlg)
box = click_install(dlg)
assert isinstance(box, InstallCheckDialog) and box.isVisible()
text = words(box)
for part in ('Upgrade netgen on lab-1 from v0.5.427 to v0.5.428',
             'v0.5.427, running, 12 devices, 3 running streams',
             'Docker', 'not installed. BGP, OSPF, IS-IS and DHCP need it',
             'Ollama (Netgen AI)', 'Internet', 'Free space',
             'The server downloads the full package (v0.5.428, 196 MB) from GitHub.',
             'Restart the netgen server.', 'Install DPDK: 10 to 30 minutes',
             '12 devices and 3 running streams will be interrupted.'):
    assert part in text, (part, text)
assert buttons(box) == ['Cancel', 'Upgrade'] and box.install_btn.isDefault()
# Nothing has happened yet, and only this window waits for the answer.
assert workers == [] and box.windowModality() == Qt.WindowModal
box.cancel_btn.click()
assert workers == [] and dlg.status_lbl.text() == 'Cancelled. Nothing was changed.'
assert dlg.ssh_btn.isEnabled() and dlg.ssh_test_btn.isEnabled() and dlg._question is None
# Everything is in the log as well.
log = dlg.log_view.toPlainText()
assert '[check] ✓ netgen server: v0.5.427, running, 12 devices' in log
assert '[check] [warn] 12 devices and 3 running streams will be interrupted.' in log
assert 'The server can reach GitHub: it downloads the package itself.' in log
# Closing the box is a "no" too.
box = click_install(dlg)
QTest.keyClick(box, Qt.Key_Escape)
assert workers == [] and dlg._question is None and dlg.isVisible()
click_install(dlg).install_btn.click()
assert workers[0].args['server_downloads'] is True and workers[0].args['dpdk'] is True
print('OK')
""")


def test_enter_does_not_replace_a_newer_server():
    _run(_FLOW + r"""
for version, what in (('0.5.500', 'has a newer netgen'), ('0.5.428', 'is already on')):
    server[0] = replace(INSTALLED, version=version, dpdk_libs='24.11', worker='ok', hugepages=99)
    dlg = open_fresh(); settle(dlg)
    box = click_install(dlg)
    assert what in words(box) and box.cancel_btn.isDefault()
    QTest.keyClick(box, Qt.Key_Return)
    assert workers == [] and dlg._question is None, version
    dlg.close()
print('OK')
""")


def test_only_install_dpdk():
    _run(_FLOW + r"""
server[0] = replace(INSTALLED, version='0.5.428')
dlg = open_fresh(); settle(dlg)
box = click_install(dlg)
assert buttons(box) == ['Cancel', 'Only install DPDK', 'Reinstall']
assert box.dpdk_btn.isDefault() and 'netgen stays as it is' in words(box)
box.dpdk_btn.click()
w = workers[0]
assert w.args['dpdk_only'] is True and w.args['resume_mode'] is False
assert not w.args['wheel_path'] and 'release' not in w.args
w.end(True, il.Results(dpdk=il.DpdkResult(il.DPDK_OK), only_dpdk=True))
assert boxes == [('information', 'DPDK installed',
                  'DPDK is installed on lab-1. netgen itself was not changed.')]
print('OK')
""")


def test_a_server_without_internet_gets_the_package_from_here():
    """The choice is automatic; the user is told, before the start, also
    that DPDK can't be had."""
    _run(_FLOW + r"""
server[0] = replace(EMPTY, internet=False, can_download=False)
dlg = open_fresh(); settle(dlg)
assert dlg.pkg_auto_rb.isChecked() and dlg.dpdk_cb.isChecked()
box = click_install(dlg)
said = "The server can't download from GitHub: this computer downloads the package and copies it over."
assert said in dlg.log_view.toPlainText() and dlg.status_lbl.text() == said
text = words(box)
assert "This computer downloads the full package (v0.5.428, 196 MB) from GitHub and copies it over, " \
       "because the server can't reach GitHub." in text
assert 'DPDK will not be installed: it needs internet on the server.' in text
box.install_btn.click()
w = workers[0]
assert w.args['server_downloads'] is False and w.args['dpdk'] is False
w.end(True, il.Results(dpdk=il.DpdkResult(il.DPDK_SKIPPED)))
(kind, title, text), = boxes
assert kind == 'warning' and title == 'Server installed, without DPDK'
assert 'DPDK: not installed, because the server has no internet connection.' in text
assert 'Tools > DPDK > Setup DPDK' in text
print('OK')
""")


def test_neither_side_reaches_github():
    _run(_FLOW + r"""
answers[:] = [sr.GitHubUnreachable('dns')]
dlg = open_fresh(); settle(dlg); fill(dlg)
dlg.ssh_btn.click()
assert spin(lambda: boxes, 5)
(kind, title, text), = boxes
assert (kind, title) == ('warning', 'Install not started')
assert "Can't reach GitHub from this computer" in text
assert 'pick "File on this computer"' in text and 'netgen-server-...-linux-x86_64.tar.gz' in text
assert dlg._question is None and workers == [] and dlg.ssh_btn.isEnabled()
print('OK')
""")


def test_no_box_and_no_start_after_closing():
    _run(_FLOW + r"""
# While the server is being looked at.
probe_gate.clear()
dlg = open_fresh(); settle(dlg); fill(dlg)
dlg.ssh_btn.click()
dlg.close()
probe_gate.set()
spin()
assert dlg._question is None and app.activeModalWidget() is None and workers == boxes == []
# While the box is on screen (the client quits).
dlg.show()
box = click_install(dlg)
dlg.close()
spin()
assert not box.isVisible() and dlg._question is None and workers == boxes == []
dlg.show()
assert dlg.ssh_btn.isEnabled() and dlg.ssh_test_btn.isEnabled()
print('OK')
""")


def test_a_late_answer_does_not_start_the_next_install():
    """Install, close, open, Install for another server: the first answer
    must not be taken for the second one."""
    _run(_FLOW + r"""
import threading
gates = []
def check(host, user, port, password, key_path):
    gate = threading.Event(); gates.append((host, gate)); gate.wait(20)
    return replace(EMPTY, host=host)
sp.check = check
dlg = open_fresh(); settle(dlg)
for host in ('first', 'second'):
    dlg.show()
    fill(dlg, host)
    dlg.ssh_btn.click()
    assert spin(lambda: gates and gates[-1][0] == host, 5)
    if host == 'first':
        dlg.close()
gates[0][1].set()
spin()
assert dlg._question is None and 'not installed' not in dlg.log_view.toPlainText()
gates[1][1].set()
assert spin(lambda: dlg._question is not None, 5)
assert 'Install netgen v0.5.428 on second' in words(dlg._question)
print('OK')
""")


# ─────────────────────────────────────── issue 9: the truth about DPDK


def test_a_server_that_can_not_have_netgen_is_told_before_anything_is_copied():
    _run(_FLOW + r"""
server[0] = replace(EMPTY, os_id='debian 12', os_name='Debian GNU/Linux 12', systemd=True,
                    port='other', port_owner='77 nginx', space={'/opt': 90 << 10})
dlg = open_fresh(); settle(dlg)
fill(dlg); dlg.ssh_btn.click()
assert spin(lambda: boxes, 5)
(kind, title, text), = boxes
assert (kind, title) == ('warning', 'Install not started') and workers == []
for part in ('runs Debian GNU/Linux 12. netgen needs Ubuntu 22.04, 24.04 or 26.04.',
             'nginx, process 77', 'Not enough disk space in /opt'):
    assert part in text and part in dlg.log_view.toPlainText(), (part, text)
assert dlg.ssh_btn.isEnabled()
print('OK')
""")


def test_what_a_new_server_still_needs_is_said_at_the_end():
    _run(_FLOW + r"""
def end(**state):
    server[0] = replace(EMPTY, kernel='6.8.0-1-kvm', **state)
    dlg = open_fresh(); settle(dlg)
    dlg.dpdk_cb.setChecked(False)
    click_install(dlg).install_btn.click()
    workers.pop().end(True, il.Results())
    log = dlg.log_view.toPlainText()
    dlg.close()
    (kind, title, text), = boxes
    boxes.clear()
    assert text.startswith('Server installed.')
    return kind, text, log
kind, text, log = end()
assert kind == 'information' and 'Docker' not in text
kind, text, log = end(docker='missing', vrf=False)
for part in ('sudo apt install docker.io', 'sudo apt install linux-modules-extra-6.8.0-1-kvm'):
    assert part in text and part in log
assert kind == 'warning'
print('OK')
""")


def test_the_reason_of_the_installer_is_the_message():
    _run(_FLOW + r"""
dlg = open_fresh(); settle(dlg)
click_install(dlg).install_btn.click()
w = workers.pop()
w.log_chunk.emit('[ERROR] something else\n[client] installer exit rc=9\n')
w.end(False, il.Results(server_failed=True, server_reason='x'), 'netgen was not installed on lab-1.\n\nPort 5050 is used.')
(kind, title, text), = boxes
assert (kind, title) == ('critical', 'Install failed') and 'Port 5050 is used.' in text, text
print('OK')
""")


def test_the_message_at_the_end():
    _run(_FLOW + r"""
def end(ok=True, dpdk=None, wanted=True, resume=False, only=False):
    dlg = open_fresh(); settle(dlg)
    dlg.dpdk_cb.setChecked(wanted)
    server[0] = replace(EMPTY, install_pid='77' if resume else '')
    box = click_install(dlg)
    if resume:
        box.button(QMessageBox.Yes).click()
    else:
        box.install_btn.click()
    w = workers.pop()
    w.end(ok, il.Results(dpdk=dpdk, only_dpdk=only))
    log = dlg.log_view.toPlainText()
    dlg.close()
    (kind, title, text), = boxes
    boxes.clear()
    assert text.startswith('Server installed.') and 'http://lab-1:5050' in text
    assert 'Install complete' not in text + title
    return kind, title, text, log
R = il.DpdkResult
kind, title, text, log = end(dpdk=R(il.DPDK_OK))
assert kind == 'information' and 'DPDK: installed.' in text
kind, title, text, log = end(dpdk=R(il.DPDK_OK, "DPDK can't use the card of this server"))
assert (kind, title) == ('warning', "Server installed, DPDK can't use every card")
assert "But DPDK can't use the card of this server." in text and '[warn] But DPDK' in log
for failed in (R(il.DPDK_FAILED, 'the build stopped'), R(il.DPDK_SKIPPED), None):
    kind, title, text, log = end(dpdk=failed)
    assert (kind, title) == ('warning', 'Server installed, without DPDK'), failed
    what = 'DPDK: not ready, because ' if failed and failed.reason else 'DPDK: not installed, because '
    assert what in text and 'Setup DPDK' in text, text
    assert '[warn] ' + what in log
assert 'because the build stopped.' in end(dpdk=R(il.DPDK_FAILED, 'the build stopped'))[2]
kind, title, text, log = end(dpdk=None, wanted=False)
assert kind == 'information' and 'DPDK: not installed, as chosen.' in text
# Another client started it: what was asked for is not known.
assert 'DPDK' not in end(dpdk=None, resume=True)[2]
kind, title, text, log = end(dpdk=R(il.DPDK_FAILED, 'no compiler'), resume=True)
assert kind == 'warning' and 'because no compiler.' in text
print('OK')
""")


def test_the_message_at_the_end_when_dpdk_was_there_before():
    """An upgrade with the defaults, of a server with working DPDK, by a
    package that can't install DPDK: all of them so far."""
    _run(_FLOW + r"""
READY = dict(dpdk_libs='24.11.1', worker='ok', hugepages=1024)
R = il.DpdkResult
def end(dpdk, wanted=True, resume=False, **state):
    server[0] = replace(INSTALLED, install_pid='77' if resume else '', **{**READY, **state})
    dlg = open_fresh(); settle(dlg)
    dlg.dpdk_cb.setChecked(wanted)
    box = click_install(dlg)
    box.button(QMessageBox.Yes).click() if resume else box.install_btn.click()
    workers.pop().end(True, il.Results(dpdk=dpdk))
    said.append(dlg.status_lbl.text())
    dlg.close()
    (kind, title, text), = boxes
    boxes.clear()
    said.append(title)
    return kind, title, text
said = []           # status line, title of the box, status line, ...
cannot = R(il.DPDK_FAILED, il.UNSUPPORTED_REASON)
for resume in (False, True):
    kind, title, text = end(cannot, resume=resume)
    assert 'not installed' not in text, text
    assert title == 'Server installed, DPDK not updated'
    assert "It was not updated, because this server package can't install DPDK." in text
kind, title, text = end(None, wanted=False)
assert (kind, title) == ('information', 'Server installed') and 'installed, unchanged.' in text
kept = R(il.DPDK_KEPT, 'the DPDK that was already on this server was kept')
for args in (dict(wanted=False, hugepages=0), dict(resume=True), dict(resume=True, hugepages=0)):
    kind, title, text = end(kept, **args)
    assert (kind, title) == ('information', 'Server installed'), args
    assert 'DPDK: the DPDK that was already on this server was kept.' in text, text
# It was not there: as before.
kind, title, text = end(cannot, dpdk_libs='no', worker='no', hugepages=0)
assert (kind, title) == ('warning', 'Server installed, without DPDK')
assert "DPDK: not ready, because this server package can't install DPDK." in text
assert said[::2] == said[1::2], said
print('OK')
""")


def test_a_failed_install_quotes_the_cause():
    _run(_FLOW + r"""
def fail(log):
    dlg = open_fresh(); settle(dlg)
    click_install(dlg).install_btn.click()
    w = workers.pop()
    w.log_chunk.emit(log)
    w.end(False)
    dlg.close()
    (kind, title, text), = boxes
    boxes.clear()
    assert (kind, title) == ('critical', 'Install failed') and 'lab-1' in text
    return text
text = fail('[INFO] 0 errors so far\n[ERROR] disk full\n[WARN] w\n[client] installer exit rc=1\n')
assert '• [ERROR] disk full' in text and 'so far' not in text and 'rc=1' not in text
# No error line: a warning may be all there is.
text = fail('[INFO] a\n2026-12-23 12:00:00,000 - WARNING - Failed to fetch x\n[client] installer exit rc=1\n')
assert 'no error line' in text and 'Failed to fetch x' in text
print('OK')
""")


# ─────────────────────────────── issues 3 and 7: next to the main window


_MAIN = _FLOW + CLIENT + r"""
def open_from_menu():
    # exec_() would not come back: end it, and fail.
    stuck = []
    def end_it():
        w = app.activeModalWidget()
        if w is not None:
            stuck.append(w); w.close()
    watch = QTimer(singleShot=True); watch.timeout.connect(end_it); watch.start(300)
    main.show_install_server_dialog()
    watch.stop()        # or it closes a question that is asked later
    assert not stuck, 'the main window has to wait for the install window'
    dlg = main._install_window
    dlg.tabs.setCurrentIndex(1)
    settle(dlg)
    spin()
    return dlg

def chip():
    spin()
    found = [b.text() for b in main.statusBar().findChildren(QPushButton) if b.isVisible()]
    return found[0] if found else ''
"""


def test_the_main_window_can_be_used_meanwhile():
    _run(_MAIN + r"""
dlg = open_from_menu()
assert dlg.isVisible() and not dlg.isModal() and app.activeModalWidget() is None
assert dlg.parent() is None and dlg.windowFlags() & Qt.WindowType_Mask == Qt.Window
QTest.mouseClick(button, Qt.LeftButton)
assert hits == [1], 'the main window is blocked'
main.activateWindow(); main.raise_()
spin()
assert app.activeWindow() is main
# There is one, and the menu brings it forward.
assert open_from_menu() is dlg and app.activeWindow() is dlg
# Its question blocks it, not the main window.
box = click_install(dlg)
QTest.mouseClick(button, Qt.LeftButton)
assert hits == [1, 1]
box.cancel_btn.click()
print('OK')
""")


def test_an_install_goes_on_while_the_window_is_closed():
    _run(_MAIN + r"""
InstallServerDialog._tell = real_tell
dlg = open_from_menu()
click_install(dlg).install_btn.click()
w = workers[0]
assert chip() == 'Installing netgen on lab-1...'
w.log_chunk.emit('[INFO] one\n'); w.status.emit('Install: one')
dlg.close()
spin()
assert not dlg.isVisible() and w.alive and not w.stopped and asked == boxes == []
assert chip() == 'Installing netgen on lab-1...'
w.log_chunk.emit('[INFO] two\n'); w.status.emit('Install: two')
# Opened again, from the menu or by a click on the status bar.
main.statusBar().findChildren(QPushButton)[0].click()
spin()
assert main._install_window is dlg and dlg.isVisible()
assert dlg.log_view.toPlainText().endswith('[INFO] one\n[INFO] two')
assert dlg.status_lbl.text() == 'Install: two' and not dlg.ssh_btn.isEnabled()
assert dlg.tabs.currentIndex() == 1
# It ends while the window is closed: a message on the main window.
dlg.close()
w.end(True, il.Results(dpdk=il.DpdkResult(il.DPDK_OK)))
spin()
assert chip() == ''
(box,) = [t for t in app.topLevelWidgets() if isinstance(t, QMessageBox) and t.isVisible()]
assert box.parent() is main and box.text().startswith('Server installed.')
assert not box.isModal()
box.close()
# And everything is ready for the next one.
assert open_from_menu() is dlg and dlg.ssh_btn.isEnabled()
assert '[INFO] two' in dlg.log_view.toPlainText()
print('OK')
""")


def test_quitting_the_client():
    _run(_MAIN + r"""
dlg = open_from_menu()
click_install(dlg).install_btn.click()
dlg._toggle_log_popout()
w = workers[0]
# The package is on its way: that ends with the client, so it asks. The
# window may be hidden.
w.fetching = True
choice[0] = 'background'
dlg.close()
asked.clear()
choice[0] = 'stay'
main.close()
assert main.isVisible() and not main._is_closing and main.quits == 0 and not w.stopped
(title, text, labels, default), = asked
assert 'Quitting now stops that' in text and labels == ['Quit anyway', 'Stay'] and default == 'stay'
asked.clear()
choice[0] = 'quit'
main.close()
assert main.quits == 1 and w.stopped and len(asked) == 1
assert not dlg.isVisible() and not dlg._log_popout.isVisible()
print('OK')
""")
    _run(_MAIN + r"""
# The server installs by itself: nothing to ask, it goes on there.
dlg = open_from_menu()
click_install(dlg).install_btn.click()
dlg._toggle_log_popout()
w = workers[0]
main.close()
assert main.quits == 1 and asked == boxes == [] and not dlg.isVisible()
assert not dlg._log_popout.isVisible() and w.stopped
w.end(False)
assert boxes == [], 'a message while the client quits'
print('OK')
""")
    _run(_MAIN + r"""
# The question on the screen when the client quits.
dlg = open_from_menu()
box = click_install(dlg)
main.close()
assert main.quits == 1 and not box.isVisible() and not dlg.isVisible() and workers == []
print('OK')
""")


def test_the_real_question_on_closing():
    _run(_FLOW + r"""
from PyQt5.QtCore import QTimer
InstallServerDialog._ask = real_ask
dlg = open_fresh(); settle(dlg)
click_install(dlg).install_btn.click()
w = workers[0]
w.fetching = True
def answer(how):
    def act():
        box = app.activeModalWidget()
        assert isinstance(box, QMessageBox)
        seen.append((box.text(), box.defaultButton().text()))
        how(box)
    QTimer.singleShot(50, act)
def press(label):
    return lambda box: [b for b in box.buttons() if b.text() == label][0].click()
seen = []
for how, visible, stopped in (
        (lambda b: QTest.keyClick(b, Qt.Key_Escape), True, False),
        (press('Stay'), True, False),
        (lambda b: QTest.keyClick(b, Qt.Key_Return), False, False),
        (press('Keep going in the background'), False, False),
        (press('Stop the install'), False, True)):
    dlg.show(); spin()
    answer(how)
    dlg.close()
    assert (dlg.isVisible(), w.stopped) == (visible, stopped), seen
assert set(seen) == {('The package for lab-1 is still being downloaded or copied.',
                      'Keep going in the background')}, seen
print('OK')
""")


_REAL_BOXES = r"""
from PyQt5.QtCore import QTimer
InstallServerDialog._tell, InstallServerDialog._ask = real_tell, real_ask
def messages():
    return [t for t in app.topLevelWidgets() if isinstance(t, QMessageBox) and t.isVisible()]
def said():
    return sorted(t.text() + t.informativeText() for t in messages())
def press(label):
    box = app.activeModalWidget()
    [b for b in box.buttons() if b.text() == label][0].click()
"""


def test_a_result_that_comes_while_the_question_is_open_stays():
    """The copy failed while "Keep going in the background?" was on the
    screen. The answer to it closed the failure box as well, and nobody
    ever heard that nothing was installed."""
    _run(_MAIN + _REAL_BOXES + r"""
for label in ('Keep going in the background', 'Stop the install'):
    dlg = open_from_menu()
    click_install(dlg).install_btn.click()
    w = workers.pop()
    w.fetching = True
    def meanwhile():
        w.end(False, reason='No space left on lab-1.')
        assert len(messages()) == 2
        press(label)
    QTimer.singleShot(50, meanwhile)
    dlg.close()
    spin()
    assert dlg.isVisible(), 'the window is gone, and with it the bad news'
    assert said() == ['No space left on lab-1.'] and not w.stopped and chip() == ''
    messages()[0].close()
    dlg.close()
    assert not dlg.isVisible()
print('OK')
""")


def test_a_result_that_was_not_read_stays_when_the_window_is_closed():
    _run(_MAIN + _REAL_BOXES + r"""
dlg = open_from_menu()
click_install(dlg).install_btn.click()
workers.pop().end(False, reason='No space left on lab-1.')
dlg._tell('information', 'Test Connection', 'Only of use next to the window.')
assert len(messages()) == 2
dlg.close()
spin()
assert not dlg.isVisible()
(box,) = messages()
assert box.text() == 'No space left on lab-1.' and box.parent() is main and not box.isModal()
# Opening and closing the window again does not take it away either.
open_from_menu().close()
assert messages() == [box]
box.button(QMessageBox.Ok).click()
assert messages() == [] and dlg._boxes == []
# Quitting takes everything along.
open_from_menu()
click_install(dlg).install_btn.click()
workers.pop().end(False, reason='Again.')
main.close()
assert main.quits == 1 and messages() == []
print('OK')
""")


# ────────────────────── following an install that runs on the server


def test_cancel_install():
    """"why there no cancel install option in the client": it was only behind
    the question when the window was closed."""
    _run(_MAIN + r"""
said, reply = [], ['stay']
def ask(title, text, buttons, default, stay):
    said.append((text, [b[1] for b in buttons], default)); return reply[0]
dlg = open_from_menu(); dlg._ask = ask
assert not dlg.cancel_btn.isVisible()
click_install(dlg).install_btn.click()
w = workers.pop(); w.fetching, w.spawned, w.starting = True, False, False
w.status.emit('Copying the package to the server: 3 of 196 MB')
assert dlg.cancel_btn.isVisible() and dlg.cancel_btn.isEnabled() and dlg.cancel_btn.text() == 'Cancel Install'
dlg.cancel_btn.click()
assert not w.stopped and 'lab-1 is still being downloaded or copied. Cancel the install?' in said[0][0], said
assert said[0][1] == ['Cancel Install', 'Let It Go On'] and said[0][2] == 'stay'
reply[0] = 'cancel'
dlg.cancel_btn.click()
assert w.stopped and chip() == '' and not dlg.cancel_btn.isVisible() and dlg.ssh_btn.isEnabled()
w.status.emit('Copying the package to the server: 4 of 196 MB')     # it was on its way
assert dlg.isVisible() and dlg.status_lbl.text().startswith('Cancels the install')
w.end(False)
assert dlg.status_lbl.text() == 'Cancelled. Nothing was installed.' and boxes == []
# In the moment in which it began: say that it goes on.
click_install(dlg).install_btn.click()
w = workers.pop(); w.fetching, w.spawned, w.starting = True, False, False
w.status.emit('Starting'); dlg.cancel_btn.click(); w.starting = True; w.end(False)
assert 'just started and goes on' in dlg.status_lbl.text() and boxes == []
# Once the installer works on the server it is not cut off.
click_install(dlg).install_btn.click()
w = workers.pop(); w.fetching, w.following, count = False, True, len(said)
w.status.emit('Install running')
assert dlg.cancel_btn.isVisible() and not dlg.cancel_btn.isEnabled()
assert 'half installed' in dlg.cancel_btn.toolTip() and dlg.unfollow_btn.isVisible() and len(said) == count
w.end(True, results=[]); assert not dlg.cancel_btn.isVisible()
print('OK')
""")


def test_stop_following():
    """The window is one for all. While it followed an install whose server
    could not be reached any more, nothing else could be done with it."""
    _run(_MAIN + r"""
dlg = open_from_menu()
assert not dlg.unfollow_btn.isVisible()
click_install(dlg).install_btn.click()
w = workers.pop()
w.fetching = True
w.status.emit('Copying the package to the server: 3 of 196 MB')
assert not dlg.unfollow_btn.isVisible(), 'this one can only be stopped'
w.fetching, w.following = False, True
w.status.emit('Install running')
assert dlg.unfollow_btn.isVisible()
# Whatever is refused meanwhile says what to do.
dlg.ssh_test_btn.click()
(kind, title, text), = boxes
assert title == 'Busy' and 'install on lab-1' in text and '"Stop following"' in text
boxes.clear()
dlg.unfollow_btn.click()
assert w.stopped and chip() == '' and not dlg.unfollow_btn.isVisible()
assert dlg.ssh_btn.isEnabled() and dlg.ssh_test_btn.isEnabled()
assert 'install on lab-1 goes on' in dlg.status_lbl.text()
w.end(False)
assert boxes == [] and asked == []
# And the next one can start at once, also while the old one is still ending.
click_install(dlg, 'lab-2').install_btn.click()
assert workers.pop().host == 'lab-2' and chip() == 'Installing netgen on lab-2...'
print('OK')
""")


def test_a_stopped_install_does_not_speak_into_the_next_one():
    _run(_FLOW + r"""
import tempfile
wheel = os.path.join(tempfile.mkdtemp(), 'ostg_trafficgen-0.5.428-py3-none-any.whl')
open(wheel, 'w').close()
class Upload(Endless, FakeWorker):
    from PyQt5.QtCore import pyqtSignal
    http_endpoint_broken = pyqtSignal(str)
    def __init__(self, url, path, token): super().__init__(host=url)
isd.WheelUploadWorker = Upload
def next_install(dlg):
    probe_gate.clear()
    fill(dlg, 'lab-2')
    dlg.ssh_btn.click()
def test_connection(dlg):
    probe_gate.clear()
    fill(dlg, 'lab-2')
    dlg.ssh_test_btn.click()
def upgrade(dlg):
    dlg.up_wheel.setText(wheel)
    dlg.up_btn.click()
for what_next in (next_install, test_connection, upgrade):
    dlg = open_fresh(); settle(dlg)
    click_install(dlg).install_btn.click()
    old = workers.pop()
    old.fetching = True
    choice[0] = 'stop'
    dlg.close()
    old.status.emit('Stopped. Nothing was installed.')      # it may say how it ended
    assert dlg.status_lbl.text() == 'Stopped. Nothing was installed.'
    dlg.show()
    what_next(dlg)
    status, log = dlg.status_lbl.text(), dlg.log_view.toPlainText()
    old.log_chunk.emit('[client] [warn] could not remove /tmp/x on lab-1\n')
    old.status.emit('Stopped. Nothing was installed.')
    assert (dlg.status_lbl.text(), dlg.log_view.toPlainText()) == (status, log), what_next
    probe_gate.set()
    spin()
print('OK')
""")


# ─────────────────────────────────────────────── quitting with Cmd+Q


def test_cmd_q_asks_one_question():
    """Qt then closes all windows, in no fixed order. When the install
    window was the first, it offered to go on in the background, and the
    main window said right after that quitting stops the install."""
    _run(r"""
from PyQt5.QtCore import QCoreApplication, QObject
class InstallWindowFirst(QObject):
    # Qt's own order depends on memory addresses.
    def eventFilter(self, watched, event):
        if event.type() == 20 and watched is app:
            if order[0]().close():
                order[1]().close()
            return True
        return False
""" + _MAIN + r"""
real_order = InstallWindowFirst()
app.installEventFilter(real_order)
def cmd_q():
    QCoreApplication.sendEvent(app, QEvent(QEvent.Type(20)))
for first in ('install window', 'main window'):
    order = [lambda: main._install_window, lambda: main]
    if first == 'main window':
        order.reverse()
    dlg = open_from_menu()
    if not workers:
        click_install(dlg).install_btn.click()
        workers[0].fetching = True
    w = workers[0]
    choice[0] = 'stay'
    cmd_q()
    (title, text, labels, default), = asked
    assert 'Quitting now stops that' in text and default == 'stay', (first, text)
    assert main.isVisible() and dlg.isVisible() and not w.stopped and main.quits == 0
    asked.clear()
    # Not quitting any more: closing only the window asks its own question.
    spin()
    choice[0] = 'background'
    dlg.close()
    assert 'Keep going in the background' in asked.pop()[2] and not dlg.isVisible()
    assert main.isVisible() and not w.stopped
order = [lambda: dlg, lambda: main]
open_from_menu()
choice[0] = 'quit'
cmd_q()
assert len(asked) == 1 and w.stopped and main.quits == 1, (asked, main.quits)
assert not dlg.isVisible()
print('OK')
""")


def test_cmd_q_as_qt_does_it():
    """With Qt's own order and the real question."""
    _run(_MAIN + _REAL_BOXES + r"""
from PyQt5.QtCore import QCoreApplication
dlg = open_from_menu()
click_install(dlg).install_btn.click()
workers[0].fetching = True
seen = []
def answer():
    box = app.activeModalWidget()
    if box is not None:
        seen.append(box.text())
        # As slow as a user: the client must still know that it is quitting.
        QTimer.singleShot(200, lambda: box.defaultButton().click())
        QTimer.singleShot(400, answer)
QTimer.singleShot(50, answer)
QCoreApplication.sendEvent(app, QEvent(QEvent.Type(20)))
spin(seconds=0.6)
assert len(seen) == 1 and 'Quitting now stops that' in seen[0], seen
assert main.isVisible() and dlg.isVisible() and not workers[0].stopped
print('OK')
""")


# ─────────────────────────────────────────────── the other tab, as it was


def test_an_aborted_upgrade_does_not_report_a_sick_server():
    """The window is kept now, so what the stopped upgrade wrote is seen:
    "server did not return to health within 90s", 2 seconds after the stop."""
    _run(_FLOW + r"""
import tempfile, requests
wheel = os.path.join(tempfile.mkdtemp(), 'ostg_trafficgen-0.5.428-py3-none-any.whl')
open(wheel, 'w').close()
running = [True]
def answer(url, **k):
    body = ({'log': 'Processing wheel\n', 'running': running[0], 'return_code': 0} if 'log' in url
            else {'status': 'ok', 'netgen_version': '0.5.427'})
    if 'health' in url: health.append(url)
    return SimpleNamespace(status_code=200, text='', json=lambda: body)
requests.post = lambda url, **k: SimpleNamespace(
    status_code=200, text='', json=lambda: {'pid': 1, 'log_path': '/x'})
requests.get = answer
# While pip runs, and while it waits for the server to come back.
for running[0] in (True, False):
    health = []
    dlg = InstallServerDialog(default_server_url='http://x:5050')
    dlg.show()
    dlg.up_wheel.setText(wheel)
    dlg.up_btn.click()
    w = dlg._worker
    assert spin(lambda: 'Processing' in dlg.log_view.toPlainText() and (running[0] or health), 10)
    dlg.close()
    assert w.wait(5000)
    spin()
    assert dlg.status_lbl.text() == 'Upgrade stopped.', dlg.status_lbl.text()
    log = dlg.log_view.toPlainText()
    assert 'did not return' not in log and '[ERROR]' not in log, log
    assert log.endswith('upgrade stopped by closing the window.')
print('OK')
""")


def test_an_upgrade_that_ends_while_the_question_is_open():
    _run(_MAIN + r"""
import tempfile
wheel = os.path.join(tempfile.mkdtemp(), 'ostg_trafficgen-0.5.428-py3-none-any.whl')
open(wheel, 'w').close()
class Upload(Endless, FakeWorker):
    from PyQt5.QtCore import pyqtSignal
    http_endpoint_broken = pyqtSignal(str)
    def __init__(self, url, path, token): super().__init__(host=url)
isd.WheelUploadWorker = Upload
dlg = open_from_menu()
dlg.tabs.setCurrentIndex(0)
dlg.up_wheel.setText(wheel)
dlg.up_btn.click()
w = workers.pop()
def question(parent, title, text, *a):
    w.end(True)
    return QMessageBox.Yes
QMessageBox.question = staticmethod(question)
dlg.close()
assert dlg.isVisible() and not w.stopped
assert [b[1] for b in boxes] == ['Upgrade complete'] and 'stopped' not in dlg.log_view.toPlainText()
print('OK')
""")


def test_closing_an_upgrade_is_still_an_abort_question():
    _run(_FLOW + r"""
import tempfile
wheel = os.path.join(tempfile.mkdtemp(), 'ostg_trafficgen-0.5.428-py3-none-any.whl')
open(wheel, 'w').close()
class Upload(Endless, FakeWorker):
    from PyQt5.QtCore import pyqtSignal
    http_endpoint_broken = pyqtSignal(str)
    def __init__(self, url, path, token): super().__init__(host=url)
isd.WheelUploadWorker = Upload
for close in (lambda d: d.close(), lambda d: QTest.keyClick(d, Qt.Key_Escape)):
    dlg = InstallServerDialog(default_server_url='http://x:5050')
    dlg.show()
    dlg.up_wheel.setText(wheel)
    dlg.up_btn.click()
    w = workers.pop()
    assert w.alive and not dlg.up_btn.isEnabled()
    reply[0] = QMessageBox.No
    close(dlg)
    assert dlg.isVisible() and not w.stopped and 'mid-flight' in boxes.pop()[2]
    reply[0] = QMessageBox.Yes
    close(dlg)
    assert not dlg.isVisible() and w.stopped and len(boxes) == 1
    boxes.clear()
    w.end(False)                      # nobody waits for it any more
    assert boxes == []
    dlg.show()
    assert dlg.up_btn.isEnabled()
    # A good one ends as before.
    dlg.up_btn.click()
    workers.pop().end(True)
    assert boxes.pop()[1] == 'Upgrade complete' and dlg.up_btn.isEnabled()
    dlg.close()
print('OK')
""")


def test_passwords_do_not_stay_in_the_window():
    _run(_FLOW + r"""
dlg = open_fresh(); settle(dlg); fill(dlg)
dlg.up_ssh_password.setText('pw2')
dlg.close()
assert dlg.ssh_password.text() == '' == dlg.up_ssh_password.text()
assert dlg.ssh_host.currentText() == 'lab-1', 'the rest is kept'
# Opened again with another server selected in the client.
dlg.update_defaults('http://other:5050')
assert dlg.up_server.currentText() == 'http://other:5050'
assert dlg.ssh_host.currentText() == 'lab-1'
dlg.up_server.setEditText('http://typed:1')
dlg.update_defaults('http://third:5050')
assert dlg.up_server.currentText() == 'http://typed:1'
print('OK')
""")


def test_the_quit_watch_is_off_when_python_ends():
    """PyQt deletes what is left when Python ends. With a filter written in
    Python that still saw all of that, about every third run crashed."""
    _run(r"""
import atexit
from PyQt5.QtCore import QEvent
seen = []
isd._QuitWatch.eventFilter = lambda self, watched, event: bool(seen.append(1))
def last():  # after the window's own clean-up, before PyQt's
    seen.clear()
    app.sendEvent(app, QEvent(QEvent.User))
    if seen:
        os._exit(3)
atexit.register(last)
dlg = isd.InstallServerDialog()
dlg.show()
app.sendEvent(app, QEvent(QEvent.User))
assert seen
print('OK', flush=True)
""")


def test_only_dpdk_names_a_card_that_it_cannot_use():
    _run(_FLOW + r"""
server[0] = replace(INSTALLED, version='0.5.428')
dlg = open_fresh(); settle(dlg)
box = click_install(dlg)
box.dpdk_btn.click()
workers.pop().end(True, il.Results(dpdk=il.DpdkResult(
    il.DPDK_OK, "DPDK can't use the card of this server")))
(kind, title, text), = boxes
assert (kind, title) == ('warning', 'DPDK installed')
assert "But DPDK can't use the card of this server." in text, text
print('OK')
""")
