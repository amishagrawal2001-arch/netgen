"""The client's Upgrade tab: the real window and the real upload, against a
small server.

It said "pip exited rc=1; aborting" without the reason, went back to an older
version and stopped running traffic without a question, and filled the log
with errors while the server restarted.
"""
from __future__ import annotations

from tests.test_v05428_github_install_dialog import _run

_SERVER = r"""
import http.server, json, tempfile, time
from utils import server_login
isd_worker = isd.WheelUploadWorker
state = {'running': '1.0.0', 'got': [], 'polls': [], 'refuse': None, 'after': '1.1.0', 'down': 0}
class H(http.server.BaseHTTPRequestHandler):
    def answer(self, body, code=200):
        data = json.dumps(body).encode()
        self.send_response(code); self.send_header('Content-Length', str(len(data)))
        self.end_headers(); self.wfile.write(data)
    def do_GET(self):
        if self.path == '/api/health':
            return self.answer({'netgen_version': state['running'], 'running_version': state['running']})
        if state['down']:
            state['down'] -= 1
            self.connection.close(); return
        poll = state['polls'].pop(0) if len(state['polls']) > 1 else state['polls'][0]
        if not poll['running'] and poll['return_code'] == 0:
            state['running'] = state['after']
        if 'down' in poll: state['down'] = poll['down']
        self.answer({'log_path': '/x', **poll})
    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length'])).decode('latin1')
        said = [w for w in ('ask', 'force') if 'name="%s"' % w in body]
        state['got'] += said
        if state['refuse'] and said == ['ask']:
            return self.answer(state['refuse'], 409)
        self.answer({'ok': True, 'pid': 1, 'log_path': '/x'})
    def log_message(self, *a): pass
srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
isd.time = type('T', (), {'time': staticmethod(time.time), 'sleep': staticmethod(lambda s: time.sleep(0.02))})

def running(log): return {'running': True, 'return_code': None, 'log': log}
def ended(log, code): return {'running': False, 'return_code': code, 'log': log}
def upgrade(version='1.1.0', wait=True):
    boxes.clear()
    wheel = os.path.join(tempfile.mkdtemp(), f'ostg_trafficgen-{version}-py3-none-any.whl')
    open(wheel, 'w').write('x')
    dlg = InstallServerDialog(default_server_url='http://127.0.0.1:%d' % srv.server_port)
    dlg.show()
    dlg.up_wheel.setText(wheel)
    dlg.up_btn.click()
    if wait:
        assert spin(lambda: boxes, 20), dlg.log_view.toPlainText()
        assert dlg.up_btn.isEnabled()
    return dlg
def question(dlg):
    assert spin(lambda: dlg._question is not None, 20), (boxes, dlg.log_view.toPlainText())
    return dlg._question
def button(box, text):
    return next(b for b in box.buttons() if b.text().replace('&', '') == text)
"""


def test_a_failed_upgrade_says_why():
    _run(_SERVER + r"""
why = ('The new netgen server stops while it starts: OSError: x. The version before (v1.0.0) '
       'is back and runs, with its devices and settings.')
log = '[INFO] $ pip install\n'
state['polls'] = [running(log), ended(log + f'[ERROR] {why}\n[INFO] NETGEN-RESULT upgrade=failed  reason={why}\n', 1)]
dlg = upgrade()
kind, title, text = boxes.pop()[:3]
assert title == 'Upgrade failed' and why in text and 'rc=' not in text, text
assert dlg.log_view.toPlainText().count(why) == 2      # its own two lines, and no third
# A netgen-upgrade that gives no reason
state['polls'] = [ended('[ERROR] pip install failed\n', 2)]
upgrade()
assert '[ERROR] pip install failed' in boxes[0][2] and 'ended with code 2' in boxes[0][2], boxes
print('OK')
""")


def test_an_upgrade_that_works_and_the_restart_in_the_middle():
    _run(_SERVER + r"""
log = '[INFO] one\n'
more = log + '[INFO] $ systemctl restart netgen-server.service\n'
state['polls'] = [running(log), {**running(more), 'down': 5},
                  ended(more + '[INFO] NETGEN-RESULT upgrade=ok  reason=\n', 0)]
dlg = upgrade()
assert boxes[0][1:3] == ('Upgrade complete', 'The server runs netgen 1.1.0 now.'), boxes
text = dlg.log_view.toPlainText()
assert text.count('It does that while it restarts') == 1 and 'poll error' not in text, text
assert 'The server runs netgen 1.0.0' in text and text.count('[INFO] one') == 1
assert state['got'] == ['ask']
# What did not work besides
state.update(running='1.0.0', polls=[ended('[INFO] NETGEN-RESULT upgrade=ok  reason=DPDK is not up to date: no compiler.\n', 0)])
upgrade()
assert boxes[0][1] == 'Upgrade complete' and 'DPDK is not up to date: no compiler.' in boxes[0][2]
print('OK')
""")


def test_running_traffic_is_stopped_only_after_a_yes():
    _run(_SERVER + r"""
state['refuse'] = {'ok': False, 'code': 'STREAMS_RUNNING', 'can_force': True,
                   'error': 'This stops 2 running streams. They do not start again by themselves.'}
state['polls'] = [ended('[INFO] NETGEN-RESULT upgrade=ok  reason=\n', 0)]
dlg = upgrade(wait=False)
box = question(dlg)
assert 'This stops 2 running streams' in box.text() and not dlg.up_btn.isEnabled()
button(box, 'Cancel').click()
assert spin(lambda: dlg.up_btn.isEnabled(), 5)
assert dlg.status_lbl.text() == 'Not upgraded. Nothing was changed.' and boxes == []
assert state['got'] == ['ask'] and state['running'] == '1.0.0'
dlg = upgrade(wait=False)
button(question(dlg), 'Upgrade anyway').click()
assert spin(lambda: boxes, 20) and boxes[0][1] == 'Upgrade complete', boxes
assert state['got'] == ['ask', 'ask', 'force']
# Busy with something else: there is nothing to agree to.
state.update(running='1.0.0', refuse={'ok': False, 'code': 'BUSY', 'can_force': False, 'error': 'Upgrade already in progress'})
upgrade()
assert boxes[0][1] == 'Upgrade failed' and 'Upgrade already in progress' in boxes[0][2]
print('OK')
""")


def test_an_older_version_only_after_a_yes():
    _run(_SERVER + r"""
state['polls'] = [ended('[INFO] NETGEN-RESULT upgrade=ok  reason=\n', 0)]
state['after'] = '0.9.9'
dlg = upgrade('0.9.9', wait=False)
box = question(dlg)
assert box.text() == 'This server runs netgen 1.0.0. The wheel has the older version 0.9.9. Install it anyway?'
button(box, 'Cancel').click()
assert spin(lambda: dlg.up_btn.isEnabled(), 5) and state['got'] == []
dlg = upgrade('0.9.9', wait=False)
button(question(dlg), 'Install it anyway').click()
assert spin(lambda: boxes, 20) and boxes[0][1] == 'Upgrade complete', boxes
# The same version again needs no question.
state['after'] = '0.9.9'
upgrade('0.9.9')
assert boxes[0][1] == 'Upgrade complete'
print('OK')
""")


def test_a_log_that_is_cut_at_the_front():
    from widgets.install_server_dialog import _new_part
    lines = [f"line {i}\n" for i in range(3000)]
    assert _new_part("", "a\n") == "a\n"
    assert _new_part("".join(lines[:5]), "".join(lines[:7])) == "".join(lines[5:7])
    before = "[...cut...]\n" + "".join(lines[100:900])
    now = "[...cut...]\n" + "".join(lines[150:950])
    assert _new_part(before, now) == "".join(lines[900:950])
    assert _new_part(before, before) == ""


# ───────────────────────────────────────────── no wheel given: from GitHub

_GITHUB = _SERVER + r"""
import re, html
WHEEL = sr.ServerRelease(version='1.1.0', name='ostg_trafficgen-1.1.0-py3-none-any.whl',
                         size=6 << 20, sha256='b' * 64, url='https://github.com/x/w.whl')
wheel_answers[:] = [WHEEL]
OLD_AND_LATE = threading.Event(); OLD_AND_LATE.set()
fetched, fails = [], []
def download(release, dest, progress=None, should_stop=None, timeout=None):
    fetched.append(dest)
    progress(1 << 20, release.size)
    while not OLD_AND_LATE.wait(0.01):
        if should_stop():
            raise sr.DownloadStopped()
    if fails: raise fails.pop(0)
    progress(release.size, release.size)
    open(dest, 'w').write('x')
sr.download = download
state['polls'] = [ended('[INFO] NETGEN-RESULT upgrade=ok  reason=\n', 0)]
def window():
    boxes.clear()
    dlg = InstallServerDialog(default_server_url='http://127.0.0.1:%d' % srv.server_port)
    dlg.show()
    return dlg
def says(dlg):
    return html.unescape(re.sub('<[^>]*>', '', dlg._up_info_lbl.text())).replace('\xa0', ' ')
def statuses(dlg):
    seen, real = [], dlg._set_status
    dlg._set_status = lambda text: (seen.append(text), real(text))
    return seen
"""


def test_without_a_file_the_newest_release_is_taken():
    _run(_GITHUB + r"""
dlg = window()
assert dlg.up_github_rb.isChecked() and not dlg.up_wheel.isVisible()
assert spin(lambda: says(dlg).startswith('v1.1.0, 6 MB.'), 5), says(dlg)
assert wheel_lookups == [False] and lookups == [], 'off the UI thread, and only the wheel'
# Return in the address field starts nothing.
QTest.keyClick(dlg.up_server.lineEdit(), Qt.Key_Return); spin()
assert dlg._worker is None and boxes == []
seen = statuses(dlg)
dlg.up_btn.click()
assert spin(lambda: boxes, 20), dlg.log_view.toPlainText()
assert boxes[0][1:3] == ('Upgrade complete', 'The server runs netgen 1.1.0 now.'), boxes
assert len(wheel_lookups) == 2, 'an upgrade looks again'
assert 'This computer is downloading v1.1.0: 1 of 6 MB' in seen, seen
assert [os.path.basename(f) for f in fetched] == [WHEEL.name]
log = dlg.log_view.toPlainText()
for line in ('The newest release on GitHub is 1.1.0', 'The server runs netgen 1.0.0',
             'Downloaded ' + WHEEL.name + ', its checksum is right'):
    assert log.count(line) == 1, (line, log)
# Nothing stays on this computer.
folder = os.path.dirname(fetched[0])
assert os.path.isdir(folder)
dlg._pending_upgrade = None; dlg._worker = dlg._told_worker = None
import gc; spin(seconds=0.3); gc.collect()
assert spin(lambda: not os.path.exists(folder), 5)
print('OK')
""")


def test_a_server_that_has_the_newest_version_is_asked_about_first():
    _run(_GITHUB + r"""
state['running'] = '1.1.0'
dlg = window()
dlg.up_btn.click()
box = question(dlg)
assert box.text() == 'This server runs netgen 1.1.0 already. That is the newest version. Install it again?'
button(box, 'Cancel').click()
assert spin(lambda: dlg.up_btn.isEnabled(), 5) and state['got'] == [] and fetched == []
assert dlg.status_lbl.text() == 'Not upgraded. Nothing was changed.'
dlg.up_btn.click()
button(question(dlg), 'Install it again').click()
assert spin(lambda: boxes, 20) and boxes[0][1] == 'Upgrade complete', boxes
# A trial build that is newer than the release
state['running'] = '1.2.0rc1'
dlg = window()
dlg.up_btn.click()
box = question(dlg)
assert 'The newest release on GitHub has the older version 1.1.0' in box.text(), box.text()
button(box, 'Cancel').click()
assert spin(lambda: dlg.up_btn.isEnabled(), 5) and len(fetched) == 1
print('OK')
""")


def test_it_is_downloaded_once_when_a_question_comes_after_it():
    _run(_GITHUB + r"""
state['refuse'] = {'ok': False, 'can_force': True, 'error': 'This stops 2 running streams.'}
dlg = window()
assert spin(lambda: dlg._up_lookup is None, 5)
dlg.up_btn.click()
button(question(dlg), 'Upgrade anyway').click()
assert spin(lambda: boxes, 20) and boxes[0][1] == 'Upgrade complete', boxes
assert state['got'] == ['ask', 'force'] and len(fetched) == 1 and len(wheel_lookups) == 2
print('OK')
""")


def test_without_github_it_says_what_to_do():
    _run(_GITHUB + r"""
wheel_answers[:] = [sr.GitHubUnreachable('timed out')]
dlg = window()
assert spin(lambda: says(dlg).startswith(str(sr.GitHubUnreachable()) + ' The server installs it'), 5), says(dlg)
dlg.up_btn.click()
assert spin(lambda: boxes, 20)
kind, title, text = boxes[0]
assert (kind, title) == ('critical', 'Upgrade failed')
assert 'Nothing was changed on the server.' in text and str(sr.GitHubUnreachable()) in text
assert '/releases' in text and 'File on this computer' in text, text
assert 'timed out' in dlg.log_view.toPlainText()
assert dlg.up_btn.isEnabled() and state['got'] == [] and fetched == []
# It comes back: the line is looked up again when the tab is shown again.
wheel_answers[:] = [WHEEL]
dlg.tabs.setCurrentIndex(1); dlg.tabs.setCurrentIndex(0)
assert spin(lambda: says(dlg).startswith('v1.1.0'), 5), says(dlg)
n = len(wheel_lookups)
dlg.tabs.setCurrentIndex(1); dlg.tabs.setCurrentIndex(0); spin()
assert len(wheel_lookups) == n, 'known for a while'
# The download breaks off, or something nobody thought of goes wrong
for error, words in ((sr.DownloadFailed('The download stopped.', 'reset'), 'The download stopped.'),
                     (ZeroDivisionError('odd'), 'could not get the new version: odd')):
    boxes.clear(); fails.append(error)
    dlg.up_btn.click()
    assert spin(lambda: boxes, 20) and words in boxes[0][2], boxes
    assert dlg.up_btn.isEnabled() and state['got'] == []
print('OK')
""")


def test_closing_while_this_computer_downloads_asks_nothing():
    _run(_GITHUB + r"""
OLD_AND_LATE.clear()
dlg = window()
dlg.up_btn.click()
assert spin(lambda: fetched, 10)
worker = dlg._worker
dlg.close()
assert not dlg.isVisible() and boxes == [], boxes       # no "may leave the server ..."
assert spin(lambda: worker.isFinished(), 5) and state['got'] == []
dlg.show()
assert dlg.up_btn.isEnabled() and dlg.status_lbl.text() == 'Upgrade stopped.'
# While the server works on it, closing asks.
OLD_AND_LATE.set()
state['polls'] = [running('[INFO] one\n')]
dlg.up_btn.click()
assert spin(lambda: 'one' in dlg.log_view.toPlainText(), 20)
reply[0] = QMessageBox.No
dlg.close()
assert dlg.isVisible() and 'mid-flight' in boxes[0][2], boxes
state['polls'] = [ended('[INFO] NETGEN-RESULT upgrade=ok  reason=\n', 0)]
assert spin(lambda: boxes[-1][1] == 'Upgrade complete', 20), boxes
print('OK')
""")


def test_the_upgrade_can_be_cancelled_during_the_download():
    _run(_GITHUB + r"""
said = []
def ask(title, text, buttons, default, stay):
    said.append(text); return 'cancel'
OLD_AND_LATE.clear()
dlg = InstallServerDialog(default_server_url='http://127.0.0.1:%d' % srv.server_port); dlg._ask = ask; dlg.show()
assert not dlg.cancel_btn.isVisible()
dlg.up_btn.click()
assert spin(lambda: fetched and dlg.cancel_btn.isVisible() and dlg.cancel_btn.isEnabled(), 20), dlg.log_view.toPlainText()
assert dlg.cancel_btn.text() == 'Cancel Upgrade'
w = dlg._worker
dlg.cancel_btn.click()
w.status.emit('This computer is downloading v1.1.0: 2 of 6 MB')      # it was on its way
assert 'Cancel the upgrade?' in said[0] and dlg.status_lbl.text() == 'Cancelled. Nothing was changed.'
assert not dlg.cancel_btn.isVisible() and dlg.up_btn.isEnabled() and dlg.isVisible()
spin(lambda: False, .5)
assert boxes == [] and state['got'] == [] and dlg.status_lbl.text() == 'Cancelled. Nothing was changed.'
print('OK')
""")


def test_a_file_that_is_picked_is_what_gets_installed():
    _run(_GITHUB + r"""
dlg = window()
wheel = os.path.join(tempfile.mkdtemp(), 'ostg_trafficgen-1.1.0-py3-none-any.whl')
open(wheel, 'w').write('x')
dlg.up_wheel.setText(wheel)
assert dlg.up_file_rb.isChecked() and not dlg.up_wheel.isHidden() and says(dlg).startswith('The server installs it')
dlg.up_btn.click()
assert spin(lambda: boxes, 20) and boxes[0][1] == 'Upgrade complete' and fetched == []
# No file, or one that is not there
for path, words in (('', 'No wheel file is picked.'), ('/no/such.whl', 'There is no file /no/such.whl.')):
    dlg.up_file_rb.setChecked(True); dlg.up_wheel.setText(path)
    for btn in (dlg.up_btn, dlg.up_ssh_manual_btn):
        boxes.clear(); btn.click()
        assert words in boxes[0][2] and 'Newest version from GitHub' in boxes[0][2], boxes
print('OK')
""")


def test_over_ssh_too():
    """The server gets the same file, once; and the same questions come first."""
    _run(_GITHUB + r"""
puts, ran = [], []
class Channel:
    def set_combine_stderr(self, on): pass
    def recv_exit_status(self): return 0
class Out:
    channel = Channel()
    def __init__(self): self.lines = ['[INFO] NETGEN-RESULT upgrade=ok  reason=\n', '']
    def readline(self): return self.lines.pop(0)
class Sftp:
    def put(self, here, there): puts.append((os.path.isfile(here), there))
    def close(self): pass
class Client:
    def set_missing_host_key_policy(self, p): pass
    def connect(self, **kw): pass
    def open_sftp(self): return Sftp()
    def exec_command(self, cmd, **kw):
        ran.append(cmd); state['running'] = '1.1.0'
        return None, Out(), None
    def close(self): pass
paramiko.SSHClient = Client
dlg = window()
dlg.up_ssh_enable_cb.setChecked(True)
dlg.up_ssh_password.setText('pw')
dlg.up_ssh_manual_btn.click()
assert spin(lambda: boxes, 20) and boxes[0][1] == 'Upgrade complete', (boxes, dlg.log_view.toPlainText())
assert boxes[0][2] == 'The server runs netgen 1.1.0 now.', boxes
assert puts == [(True, '/tmp/' + WHEEL.name)] and len(ran) == 1 and len(fetched) == 1
# It has that version already
boxes.clear()
dlg.up_ssh_manual_btn.click()
box = question(dlg)
assert 'already' in box.text() and len(puts) == 1
button(box, 'Install it again').click()
assert spin(lambda: boxes, 20) and boxes[0][1] == 'Upgrade complete' and len(puts) == 2
# HTTP breaks after the download: the same file goes over SSH, without a second question
state['refuse'] = {'error': 'broken'}
real = H.answer
H.answer = lambda self, body, code=200: real(self, body, 500 if code == 409 else code)
boxes.clear(); fetched.clear()
dlg.up_btn.click()
button(question(dlg), 'Install it again').click()
assert spin(lambda: boxes, 20) and boxes[0][1] == 'Upgrade complete', (boxes, dlg.log_view.toPlainText())
assert len(fetched) == 1 and len(puts) == 3 and 'Falling back to SSH' in dlg.log_view.toPlainText()
print('OK')
""")
