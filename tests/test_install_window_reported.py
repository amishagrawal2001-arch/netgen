"""The reported issues, one test each, from the click to the end.

Only what the user has is used: the menu, the window, its buttons, the
boxes that come up, the log. So these tests also run on the version the
report is about, and fail there. The server is a directory on this machine
in which the client's real commands are run by a real shell.
"""
from __future__ import annotations

from tests.install_window_helpers import CLIENT, run

_SERVER = r"""
import re, requests, tempfile, threading
from pathlib import Path
import paramiko
from tests import test_v05428_github_install_worker as w

class Server(w.Server):
    # Everything the client looks at is inside the test's directory.
    def here(self, text):
        text = super().here(text)
        for place in ('/etc/', '/usr/', '/sys/', '/lib/systemd', '/proc/', '/run/systemd'):
            text = re.sub(r'(?<![\w*])' + place, str(self.root) + place, text)
        return text

def package(script):
    import io, tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as t:
        info = tarfile.TarInfo('netgen-server-0.5.428/bin/netgen-install')
        info.size, info.mode = len(script), 0o755
        t.addfile(info, io.BytesIO(script.encode()))
        t.addfile(tarfile.TarInfo('netgen-server-0.5.428/filler'))
    return buf.getvalue()

def server(script, internet=True):
    data = package('#!/bin/sh\n' + script)
    root = Path(tempfile.mkdtemp())
    srv = Server(root, data)
    (root / 'run/systemd/system').mkdir(parents=True)
    srv.put('df', '#!/bin/sh\necho x; echo "/dev/x 9 1 90000000 1% /"\n')
    srv.put('id', '#!/bin/sh\necho 0\n')
    for name in ('head', 'cut', 'sort', 'touch', 'kill', 'true'):
        path = w.shutil.which(name)
        if path and not (srv.bin / name).exists():
            (srv.bin / name).symlink_to(path)
    if not internet:
        srv.curl('7')
    web = w.Web(data)
    requests.get = web.get
    server_release.download = real_download
    paramiko.SSHClient = lambda: srv
    release = w._release(data)
    server_release.fetch_latest = lambda *a, **k: release
    return srv

# Boxes that come up, whichever kind: noted, and answered by `answer`.
said, answer = [], [lambda box: 'default']
def text_of(box):
    from PyQt5.QtWidgets import QLabel
    return '\n'.join([box.text(), box.informativeText()] if isinstance(box, QMessageBox)
                     else [l.text() for l in box.findChildren(QLabel)])
def look():
    for box in app.topLevelWidgets():
        if isinstance(box, QDialog) and box.isVisible() and not isinstance(
                box, isd.InstallServerDialog) and not box.property('seen') \
                and not hasattr(box, '_view') and box.isActiveWindow():
            box.setProperty('seen', True)
            said.append(text_of(box))
            how = answer[0](said[-1])
            if how == 'cancel':
                box.reject()
            else:
                [b for b in box.findChildren(QPushButton) if b.isDefault()][0].click()
from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QPushButton
looker = QTimer(); looker.timeout.connect(look); looker.start(20)

def fill(dlg, host='lab-1'):
    dlg.tabs.setCurrentIndex(1)
    dlg.ssh_host.setEditText(host)
    dlg.ssh_password.setText('pw')

def log(dlg):
    return dlg.log_view.toPlainText()
"""

_INSTALLER = r"""
echo '2026-12-23 19:44:02,481 [INFO] netgen-server installation complete.'
echo '2026-12-23 19:44:02,482 [INFO] NETGEN-RESULT server=ok'
echo '2026-12-23 19:44:02,482 [INFO] NETGEN-RESULT dpdk=failed reason=No compiler.'
"""


def test_3_other_windows_can_be_used():
    run(r"""
stuck = []
def end_it():
    w = app.activeModalWidget()
    if w is not None:
        stuck.append(w); w.close()
QTimer.singleShot(500, end_it)
main.show_install_server_dialog()
assert not stuck, 'the main window has to wait until the install window is closed'
QTest.mouseClick(button, Qt.LeftButton)
assert hits == [1]
""", _SERVER + CLIENT)


def test_5_the_client_checks_whether_the_server_has_internet():
    run(r"""
srv = server(%r, internet=False)
dlg = open_window(); fill(dlg)
dlg.ssh_btn.click()
until(lambda: 'installer exit rc=0' in log(dlg), 40)
before = log(dlg).split('this computer downloads')[0]
assert "can't reach GitHub" in before or "can't download from GitHub" in before, before
# So nobody waits for a download that can't work.
assert not [c for c in srv.curl_calls() if '-o' in c and 'netgen-server' in c], srv.curl_calls()
assert srv.copied
""" % _INSTALLER, _SERVER)


def test_7_the_install_is_there_again_when_the_window_is_opened_again():
    run(r"""
srv = server(r'''
echo '[INFO] first step'
n=0; until [ -e "$ROOT/go" ] || [ $((n+=1)) -gt 1200 ]; do sleep 0.1; done
echo '[INFO] last step'
''')
opened = []
def show():
    # On the reported version this only returns once the window is closed.
    main.show_install_server_dialog()
def current():
    found = [t for t in app.topLevelWidgets()
             if isinstance(t, isd.InstallServerDialog) and t.isVisible()]
    return found[0] if found else None
def session():
    dlg = current(); fill(dlg)
    dlg.ssh_btn.click()
    until(lambda: 'first step' in log(dlg), 40)
    dlg.close()
    opened.append(dlg)
QTimer.singleShot(100, session)
show()
until(lambda: opened, 60)
def again():
    dlg = current()
    pump()
    opened.append((log(dlg), dlg))
    (srv.root / 'go').touch()
    try:
        until(lambda: 'last step' in log(dlg), 20)
        opened.append('followed')
    except AssertionError:
        opened.append('lost')
    dlg.close()
QTimer.singleShot(100, again)
show()
until(lambda: len(opened) == 3, 60)
assert 'first step' in opened[1][0], 'the log is gone: %%r' %% opened[1][0]
assert opened[2] == 'followed'
""".replace("%%", "%"), _SERVER + CLIENT)


def test_8_what_is_on_the_server_is_checked_before_anything_is_changed():
    run(r"""
srv = server(%r)
old = srv.root / 'opt/netgen-server/bin/netgen-install'
old.parent.mkdir(parents=True)
old.write_text('#!/bin/sh\n'); old.chmod(0o755)
(srv.root / 'opt/netgen-server/netgen-venv/lib/python3.10/site-packages'
 / 'ostg_trafficgen-0.5.427.dist-info').mkdir(parents=True)
answer[0] = lambda text: 'cancel'
dlg = open_window(); fill(dlg)
dlg.ssh_btn.click()
until(lambda: said or 'installer exit' in log(dlg), 40)
assert said and 'from v0.5.427 to v0.5.428' in said[0], 'replaced without a question'
for part in ('DPDK', 'Ollama', 'Docker'):
    assert part in said[0]
pump()
assert srv.spawns == [] and old.exists() and not (srv.root / 'opt/netgen-server.bak').exists()
""" % _INSTALLER, _SERVER)


def test_9_the_end_tells_that_dpdk_is_not_installed():
    run(r"""
srv = server(%r)
dlg = open_window(); fill(dlg)
dlg.ssh_btn.click()
until(lambda: any('http://lab-1:5050' in s for s in said), 40)
end = said[-1]
assert 'DPDK: not ready, because no compiler.' in end and 'Setup DPDK' in end, end
""" % (_INSTALLER + "# --with-dpdk\n"), _SERVER)
