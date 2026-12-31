"""Install / Upgrade Server for several servers at once: one click, one
question, a log for each, and one message at the end."""
from __future__ import annotations

import os
import threading
import time

import pytest

from tests.test_client_wheel_upgrade import _GITHUB
from tests.test_install_window_flow import _FLOW, _MAIN
from tests.test_v05428_github_install_dialog import _run
from utils import server_release as sr
from widgets.server_runs import host_of, name_of, split_names, url_of

_SEVERAL = r"""
from PyQt5.QtWidgets import QCheckBox, QTreeWidgetItem
from widgets.install_check_dialog import SeveralCheckDialog
from widgets.server_runs import PickServers
states = {}                  # what is on each server; the others are empty
def look(host, user, port, password, key_path):
    probe_gate.wait()
    state = states.get(host, EMPTY)
    if isinstance(state, Exception): raise state
    return replace(state, host=host, user=user)
sp.check = look
def rows(dlg):
    found = dlg.run_list
    return {found.topLevelItem(n).text(0): found.topLevelItem(n).text(1) for n in range(found.topLevelItemCount())}
def pick(dlg, name):
    found = dlg.run_list
    found.setCurrentItem(next(found.topLevelItem(n) for n in range(found.topLevelItemCount())
                              if found.topLevelItem(n).text(0) == name)); spin()
def asked_for(dlg):
    assert spin(lambda: dlg._question is not None, 5), (boxes, rows(dlg), dlg.log_view.toPlainText())
    return dlg._question
def log(dlg): return dlg.log_view.toPlainText()
"""


@pytest.mark.parametrize("typed, names", [
    ("lab-1", ["lab-1"]),
    ("lab-1, lab-2 lab-3;lab-1\nlab-4", ["lab-1", "lab-2", "lab-3", "lab-4"]),
    ("http://lab-1:5050  —  in the rack, lab-2", ["http://lab-1:5050", "lab-2"]),
    ("  ", []),
])
def test_what_is_typed(typed, names):
    assert split_names(typed) == names


@pytest.mark.parametrize("typed, url, host, name", [
    ("lab-1", "http://lab-1:5050", "lab-1", "lab-1"),
    ("http://lab-1:5050/", "http://lab-1:5050", "lab-1", "lab-1"),
    ("https://lab-1:8443", "https://lab-1:8443", "lab-1", "lab-1:8443"),
    ("lab-1:6000", "http://lab-1:6000", "lab-1", "lab-1:6000"),
    ("192.0.2.1", "http://192.0.2.1:5050", "192.0.2.1", "192.0.2.1"),
    ("2001:db8::1", "http://[2001:db8::1]:5050", "2001:db8::1", "2001:db8::1"),
    ("http://[2001:db8::1]:5050", "http://[2001:db8::1]:5050", "2001:db8::1", "2001:db8::1"),
])
def test_names_and_addresses(typed, url, host, name):
    assert (url_of(typed), host_of(typed), name_of(typed)) == (url, host, name)


# ───────────────────────────────────────────────────────── fresh installs

def test_three_installs_with_one_question_and_one_message():
    _run(_FLOW + _SEVERAL + r"""
states['lab-2'] = replace(INSTALLED, streams=3)
states['lab-3'] = sp.ProbeError('Could not log in to lab-3: wrong password.')
dlg = open_fresh(); settle(dlg)
assert dlg.ssh_btn.text() == 'Install' and not dlg.run_list.isVisible()
fill(dlg, 'lab-1, lab-2, lab-3')
assert dlg.ssh_btn.text() == 'Install on 3 Servers'
dlg.ssh_btn.click()
box = asked_for(dlg)
assert isinstance(box, SeveralCheckDialog) and workers == [] == boxes
text = words(box) + ' '.join(b.text() for b in box.findChildren(QCheckBox))
for part in ('Install netgen v0.5.428 on lab-1', 'Upgrade netgen on lab-2 from v0.5.427 to v0.5.428',
             '3 running streams will be interrupted', 'lab-3: Could not log in to lab-3: wrong password.'):
    assert part in text, (part, text)
assert box.install_btn.text() == 'Install on 2 Servers'
box.install_btn.click()
one, two = workers
assert [w.host for w in workers] == ['lab-1', 'lab-2'] and one.alive and two.alive
assert one.args['shared'] is two.args['shared'] and one.args['release'] is REL
assert dlg.run_list.isVisible() and list(rows(dlg)) == ['lab-1', 'lab-2', 'lab-3']
assert dlg.ssh_btn.isEnabled() and dlg.ssh_btn.text() == 'Install on lab-3', 'it can be tried again'
# Each has its own log and its own state.
one.log_chunk.emit('[INFO] from one\n'); two.log_chunk.emit('[INFO] from two\n')
one.status.emit('Install: one'); two.status.emit('Install: two')
assert 'from one' in log(dlg) and 'from two' not in log(dlg) and dlg.status_lbl.text() == 'lab-1: Install: one'
assert rows(dlg)['lab-2'] == 'Install: two'
pick(dlg, 'lab-2')
assert 'from two' in log(dlg) and 'from one' not in log(dlg) and dlg.status_lbl.text() == 'lab-2: Install: two'
pick(dlg, 'lab-3')
assert 'wrong password' in log(dlg) and not dlg.cancel_btn.isVisible()
# The first that is ready says nothing yet.
one.end(True, il.Results(dpdk=il.DpdkResult(il.DPDK_OK)))
assert boxes == [] and rows(dlg)['lab-1'].startswith('Server installed.')
assert dlg.ssh_btn.text() == 'Install on lab-3', 'lab-1 is done, lab-2 at work'
two.end(False, reason='Not enough disk space in /opt on lab-2.')
(kind, title, text), = boxes
assert (kind, title) == ('critical', 'Install') and text.startswith('1 of 3 servers has netgen now.'), text
assert 'lab-2: Install failed: Not enough disk space in /opt on lab-2.' in text and 'lab-3: Could not log in' in text, text
assert dlg.ssh_btn.isEnabled() and dlg.ssh_btn.text() == 'Install on 3 Servers'
print('OK')
""")


def test_the_question_can_leave_one_out_or_be_cancelled():
    _run(_FLOW + _SEVERAL + r"""
states['lab-2'] = replace(INSTALLED, version='0.5.999')       # newer: not by itself
dlg = open_fresh(); settle(dlg); fill(dlg, 'lab-1 lab-2'); dlg.ssh_btn.click()
box = asked_for(dlg)
assert box.install_btn.text() == 'Install on 1 Server' and not box.boxes['lab-2'].isChecked()
box.cancel_btn.click()
assert workers == boxes == [] and dlg._question is None and set(rows(dlg).values()) == {'Cancelled. Nothing was changed.'}
dlg.ssh_btn.click()
asked_for(dlg).install_btn.click()
assert [w.host for w in workers] == ['lab-1'] and rows(dlg)['lab-2'] == 'Cancelled. Nothing was changed.'
workers[0].end(True)
(kind, title, text), = boxes
assert text.startswith('1 of 2 servers has netgen now.'), text
print('OK')
""")


def test_one_server_is_not_started_twice():
    _run(_FLOW + _SEVERAL + r"""
dlg = open_fresh(); settle(dlg); fill(dlg, 'lab-1, http://LAB-1:5050, lab-1:5050')
assert dlg.ssh_btn.text() == 'Install on lab-1'
dlg.ssh_btn.click()
assert isinstance(asked_for(dlg), InstallCheckDialog) and [r.host for r in dlg._runs] == ['lab-1']
dlg._question.install_btn.click()
fill(dlg, 'lab-1'); dlg.ssh_test_btn.click()
assert len(workers) == 1 and boxes[-1][1] == 'Busy' and 'in progress on lab-1' in boxes[-1][2]
# A good test is not an install that is done.
fill(dlg, 'lab-2, lab-3'); states['lab-3'] = replace(EMPTY, arch='aarch64'); boxes.clear()
dlg.ssh_test_btn.click(); assert spin(lambda: boxes, 5)
assert dlg.ssh_btn.text() == 'Install on 2 Servers', dlg.ssh_btn.text()
print('OK')
""")


def test_none_of_them_can_be_installed():
    _run(_FLOW + _SEVERAL + r"""
answers[:] = [sr.GitHubUnreachable()]
dlg = open_fresh(); settle(dlg); fill(dlg, 'lab-1 lab-2'); dlg.ssh_btn.click()
assert spin(lambda: boxes, 5) and workers == [] and dlg._question is None
(kind, title, text), = boxes
assert text.startswith('None of the 2 servers has netgen now.') and 'File on this computer' in text, text
print('OK')
""")


def test_another_server_while_one_is_installed():
    """The window was blocked by the first one."""
    _run(_FLOW + _SEVERAL + r"""
dlg = open_fresh(); settle(dlg)
click_install(dlg, 'lab-1').install_btn.click()
assert not dlg.ssh_btn.isEnabled() and not dlg.run_list.isVisible()
fill(dlg, 'lab-1, lab-2')
assert dlg.ssh_btn.isEnabled() and dlg.ssh_btn.text() == 'Install on lab-2'
box = click_install(dlg, 'lab-2')
assert isinstance(box, InstallCheckDialog)
box.install_btn.click()
one, two = workers
assert one.alive and two.alive and list(rows(dlg)) == ['lab-1', 'lab-2']
one.end(True); two.end(True)
assert [b[1][:16] for b in boxes] == ['Server installed'] * 2, (boxes, 'they were not started together')
# With nothing at work, the next one starts with a clean window.
click_install(dlg, 'lab-3')
assert not dlg.run_list.isVisible() and dlg.status_lbl.text() != '' and 'lab-3' in log(dlg)
print('OK')
""")


def test_cancelling_one_leaves_the_other_alone():
    _run(_MAIN + _SEVERAL + r"""
InstallServerDialog._ask = lambda self, *a, **k: (asked.append(a), 'cancel')[1]
dlg = open_from_menu(); fill(dlg, 'lab-1,lab-2'); dlg.ssh_btn.click(); asked_for(dlg).install_btn.click()
one, two = workers
assert chip() == 'Installing netgen on 2 servers...'
one.fetching = two.fetching = True
one.status.emit('The server is downloading v0.5.428: 1 of 196 MB'); two.status.emit('x')
pick(dlg, 'lab-2'); assert dlg.cancel_btn.isEnabled()
dlg.cancel_btn.click()
assert two.stopped and not one.stopped and 'lab-2' in asked[0][1]
two.alive = False; two.finished.emit(); spin()
assert rows(dlg)['lab-2'] == 'Cancelled. Nothing was installed.' and rows(dlg)['lab-1'].startswith('The server is')
assert chip() == 'Installing netgen on lab-1...' and boxes == []
one.end(True)
(kind, title, text), = boxes
assert text.startswith('1 of 2 servers has netgen now.') and 'lab-2: Cancelled.' in text and chip() == '', text
print('OK')
""")


def test_closing_and_quitting_with_several():
    _run(_MAIN + _SEVERAL + r"""
dlg = open_from_menu(); fill(dlg, 'lab-1,lab-2,lab-3'); dlg.ssh_btn.click(); asked_for(dlg).install_btn.click()
one, two, three = workers
one.fetching = two.fetching = True         # the third works on its server
choice[0] = 'stay'; dlg.close()
(title, text, labels, default), = asked
assert dlg.isVisible() and 'lab-1, lab-2 are still being' in text and 'Stop the installs' in labels, (text, labels)
choice[0] = 'background'; dlg.close()
assert not dlg.isVisible() and not any(w.stopped for w in workers) and chip() == 'Installing netgen on 3 servers...'
assert open_from_menu() is dlg and list(rows(dlg)) == ['lab-1', 'lab-2', 'lab-3']
choice[0] = 'quit'; asked.clear(); main.close()
assert len(asked) == 1 and one.stopped and two.stopped and three.stopped and not dlg.isVisible() and boxes == []
print('OK')
""")


def test_an_install_that_runs_already_is_followed():
    _run(_FLOW + _SEVERAL + r"""
states['lab-2'] = replace(EMPTY, install_pid=77)
dlg = open_fresh(); settle(dlg); fill(dlg, 'lab-1 lab-2'); dlg.ssh_btn.click()
box = asked_for(dlg)
assert 'An install is running there already. Its log is followed.' in words(box)
box.install_btn.click()
assert [(w.host, w.args['resume_mode']) for w in workers] == [('lab-1', False), ('lab-2', True)]
print('OK')
""")


def test_test_connection_for_several():
    _run(_FLOW + _SEVERAL + r"""
states['lab-2'] = replace(EMPTY, arch='aarch64')
dlg = open_fresh(); settle(dlg); fill(dlg, 'lab-1 lab-2'); dlg.ssh_test_btn.click()
assert spin(lambda: boxes, 5), rows(dlg)
(kind, title, text), = boxes
assert title == 'Test Connection' and text.startswith('1 of 2 servers is ready for Install.') and 'lab-2:' in text, text
assert workers == [] and rows(dlg)['lab-1'].startswith('Ready.') and dlg.ssh_test_btn.isEnabled()
print('OK')
""")


# ─────────────────────────────────────────────────────────────── upgrades

_UPGRADES = _GITHUB + _SEVERAL + r"""
from widgets.server_runs import name_of
servers = {}
def serve(name, runs='1.0.0', refuse=None, fails=''):
    mine = dict(state, running=runs, got=[], refuse=refuse, tokens=[], polls=[
        ended(f'[INFO] NETGEN-RESULT upgrade=failed  reason={fails}\n', 1) if fails else
        ended('[INFO] NETGEN-RESULT upgrade=ok  reason=\n', 0)])
    class Own(H):
        def do_GET(self):
            global state
            with turn:
                before, state = state, mine
                try: H.do_GET(self)
                finally: state = before
        def do_POST(self):
            global state
            mine['tokens'].append(self.headers.get('Authorization'))
            with turn:
                before, state = state, mine
                try: H.do_POST(self)
                finally: state = before
    s = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Own)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    servers[name] = mine
    mine['url'] = 'http://127.0.0.1:%d' % s.server_port
    return mine['url']
turn = threading.Lock()
def go(dlg, *urls):
    boxes.clear(); dlg.up_server.setEditText(', '.join(urls)); dlg.up_btn.click()
"""


def test_several_upgrades_share_one_download():
    _run(_UPGRADES + r"""
a, b, c = serve('a'), serve('b', runs='1.1.0'), serve('c', fails='pip found no room')
dlg = window()
dlg.up_server.setEditText(f'{a}, {b}, {c}')
assert dlg.up_btn.text() == 'Upgrade 3 Servers'
go(dlg, a, b, c)
assert spin(lambda: boxes, 20), rows(dlg)
(kind, title, text), = boxes
assert (kind, title) == ('critical', 'Upgrade') and text.startswith('2 of 3 servers run the new version now.'), text
found = rows(dlg)
assert found[name_of(a)] == 'Runs netgen 1.1.0 now', found
assert found[name_of(b)] == 'Not changed. This server runs netgen 1.1.0 already. That is the newest version.', found
assert found[name_of(c)] == 'Upgrade failed: pip found no room', found
assert len(fetched) == 1 and servers['b']['got'] == [], (fetched, servers['b'])
assert dlg.up_btn.isEnabled() and dlg._question is None and asked == []
print('OK')
""")


def test_running_traffic_is_asked_about_for_each_server():
    _run(_UPGRADES + r"""
busy = {'ok': False, 'code': 'STREAMS_RUNNING', 'can_force': True, 'error': 'This stops 2 running streams.'}
a, b, c = serve('a', refuse=busy), serve('b', refuse=busy), serve('c')
dlg = window(); go(dlg, a, b, c)
assert spin(lambda: dlg._question is not None and dlg._questions and rows(dlg)[name_of(c)].startswith('Runs'), 20), rows(dlg)
first = dlg._question
name = next(n for n in (name_of(a), name_of(b)) if n in first.text())
assert first.text() == f'{name}: This stops 2 running streams.' and dlg._shown.name == name
button(first, 'Upgrade anyway').click()
second = dlg._question
other = name_of(b) if name == name_of(a) else name_of(a)
assert second is not first and other in second.text() and dlg._shown.name == other
button(second, 'Cancel').click()
assert spin(lambda: boxes, 20), rows(dlg)
assert boxes[0][2].startswith('2 of 3 servers run the new version now.') and rows(dlg)[other].startswith('Not upgraded.')
print('OK')
""")


def test_each_server_gets_its_own_login():
    _run(_UPGRADES + r"""
a, b = serve('a'), serve('b')
server_login._servers[server_login._origin(a)] = 'own-of-a'
dlg = window()
dlg.up_server.setEditText(a)
assert dlg.up_token.text() == 'own-of-a'
dlg.up_server.setEditText(f'{a} {b}')
assert dlg.up_token.text() == '' and "each server's own one" in dlg.up_token.placeholderText()
dlg.up_token.setText('typed')
go(dlg, a, b)
assert spin(lambda: boxes, 20), rows(dlg)
assert set(servers['a']['tokens']) == {'Bearer own-of-a'} and set(servers['b']['tokens']) == {'Bearer typed'}, servers
print('OK')
""")


def test_an_upgrade_beside_an_install():
    _run(_FLOW + _UPGRADES + r"""
a = serve('a')
dlg = window(); dlg.tabs.setCurrentIndex(1); settle(dlg)
click_install(dlg, 'lab-1').install_btn.click()
dlg.tabs.setCurrentIndex(0); go(dlg, a)
assert spin(lambda: boxes, 20), rows(dlg)
assert boxes[0][1] == 'Upgrade complete' and workers[0].alive and not dlg.ssh_btn.isEnabled()
assert list(rows(dlg)) == ['lab-1', name_of(a)]
print('OK')
""")


def test_picking_servers():
    _run(_UPGRADES + r"""
import widgets.add_tgen_dialog as add
old, new = serve('old'), serve('new', runs='1.1.0')
def entry(url, label=''): return {'address': '127.0.0.1', 'port': int(url.rsplit(':', 1)[1]), 'scheme': 'http', 'label': label}
add._load_history = lambda: [entry(old, 'in the rack'), entry(new), entry(old), {'address': 'gone.invalid', 'port': 5050}]
dlg = window()
assert spin(lambda: dlg._up_newest == '1.1.0', 5)
dlg.up_server.setEditText(f'{new}, lab-9')
dlg.up_several.click(); spin()
box = dlg.findChild(PickServers)
found = [box.list.topLevelItem(n) for n in range(box.list.topLevelItemCount())]
assert [i.text(1) for i in found] == [name_of(old) + '  —  in the rack', name_of(new), 'gone.invalid']
assert [i.checkState(0) for i in found] == [Qt.Unchecked, Qt.Checked, Qt.Unchecked] and box.others.toPlainText() == 'lab-9'
assert spin(lambda: all(i.text(2) != '…' for i in found), 15)
assert [i.text(2) for i in found] == ['1.0.0, the newest is 1.1.0', '1.1.0, the newest', 'Does not answer']
box.older_button.click()
assert [i.checkState(0) for i in found] == [Qt.Checked, Qt.Unchecked, Qt.Unchecked] and box.ok.text() == 'Take 2 Servers'
box.ok.click()
assert dlg.up_server.currentText() == f'{old}, lab-9' and dlg.up_btn.text() == 'Upgrade 2 Servers'
print('OK')
""")


# ───────────────────────────────────────────────────────── one download

def _release():
    return sr.ServerRelease("1.0.0", "x.whl", 10, "a" * 64, "https://example.invalid/x.whl")


def test_the_first_one_downloads_and_the_others_wait(monkeypatch):
    calls, seen, paths = [], [], []

    def download(release, dest, progress=None, should_stop=None, timeout=None):
        calls.append(dest)
        progress(4, 10)
        time.sleep(.6)
        with open(dest, "w") as fh:
            fh.write("x")
    monkeypatch.setattr(sr, "download", download)
    shared = sr.SharedDownload(_release())
    threads = [threading.Thread(target=lambda: paths.append(
        shared.download(lambda done, total: seen.append((done, total))))) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(calls) == 1 and paths == [shared.path] * 4
    assert seen.count((4, 10)) > 1, "those who wait see how far it is"


def test_the_package_is_deleted_after_the_last_server(monkeypatch):
    """It is about 200 MB."""
    pytest.importorskip("PyQt5")
    from widgets.install_server_dialog import SshInstallWorker

    def download(release, dest, progress=None, should_stop=None, timeout=None):
        progress(10, 10)
        with open(dest, "w") as fh:
            fh.write("x")
    monkeypatch.setattr(sr, "download", download)
    copied, shared = [], sr.SharedDownload(_release())
    workers = [SshInstallWorker("lab", "root", None, "/key", "", "", [], release=_release(), shared=shared)
               for _ in range(2)]
    del shared
    for n, worker in enumerate(workers):
        monkeypatch.setattr(worker, "_copy_and_check", lambda _client, path: copied.append((path, os.path.isfile(path))))
        worker._client_download_and_copy(None)
        assert os.path.exists(copied[0][0]) == (n == 0)
    assert copied == [(copied[0][0], True)] * 2


def test_all_get_the_same_answer_when_it_fails(monkeypatch):
    calls = []

    def look(*_args):
        calls.append(1)
        time.sleep(.5)
        raise sr.GitHubUnreachable("x")
    monkeypatch.setattr(sr, "fetch_latest_wheel", look)
    wheel, said = sr.NewestWheel(), []

    def ask():
        try:
            wheel.look_up()
        except sr.GitHubUnreachable as e:
            said.append(e)
    threads = [threading.Thread(target=ask) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(said) == 5 and len(calls) == 1
    ask()
    assert len(calls) == 2, "the next click asks again"


def test_the_one_that_downloads_is_cancelled(monkeypatch):
    first, stop = threading.Event(), threading.Event()

    def download(release, dest, progress=None, should_stop=None, timeout=None):
        if not first.is_set():
            first.set()
            stop.wait(5)
            raise sr.DownloadStopped()
        with open(dest, "w") as fh:
            fh.write("x")
    monkeypatch.setattr(sr, "download", download)
    shared, ended = sr.SharedDownload(_release()), []

    def cancelled():
        with pytest.raises(sr.DownloadStopped):
            shared.download()
        ended.append("stopped")
    one = threading.Thread(target=cancelled)
    one.start()
    assert first.wait(5)
    two = threading.Thread(target=lambda: ended.append(shared.download()))
    two.start()
    time.sleep(.3)
    stop.set()
    one.join(5)
    two.join(5)
    assert sorted(ended) == sorted(["stopped", shared.path]) and shared.path
