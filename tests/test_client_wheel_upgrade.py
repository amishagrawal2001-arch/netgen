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
button(question(dlg), 'Stop it and upgrade').click()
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
