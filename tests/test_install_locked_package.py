"""Installs and upgrades with locked packages, from the click to the server.

The license server is a pretend one that answers over real http; the package
is really locked, downloaded, opened, copied and installed (see
test_v05428_github_install_worker.py for the pretend server).
"""
from __future__ import annotations

import hashlib
import os
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tests.pretend_license_server import EMAIL, PASSWORD, SECRET, LicenseServer
from tests.test_client_wheel_upgrade import _GITHUB
from tests.test_install_several_servers import _SEVERAL
from tests.test_install_window_flow import _FLOW
from tests.test_license_online import home  # noqa: F401 - a place of its own for the license files
from tests.test_v05428_github_install_dialog import _run
from tests.test_v05428_github_install_worker import (  # noqa: F401 - lab is a fixture
    NAME, STORE, URL, VERSION, _no_package_left, _run_until, lab)
from utils import license_online as online
from utils import package_lock
from utils import server_release as sr

KEY = package_lock.release_key(SECRET, VERSION)


@pytest.fixture
def license_server():
    it = LicenseServer()
    yield it
    it.close()


@pytest.fixture
def locked(lab, license_server, tmp_path):  # noqa: F811
    """lab, with the same package locked on GitHub, and a user who is signed in."""
    plain = tmp_path / NAME
    plain.write_bytes(lab.web.payload)
    path = package_lock.lock(str(plain), KEY)
    data = open(path, "rb").read()
    plain.unlink()
    release = sr.ServerRelease(version=VERSION, name=NAME + ".locked", size=len(data), locked=True,
                               sha256=hashlib.sha256(data).hexdigest(), url=URL + ".locked")
    real = lab.web.get
    lab.web.get = lambda url, **k: real(url.replace(".locked", ""), **k)
    import requests
    requests.get = lab.web.get      # the fixture "lab" puts the real one back
    lab.web.payload = data
    lic, why = online.sign_in(EMAIL, PASSWORD, server=license_server.url)
    assert lic is not None, why
    license_server.asked.clear()
    return SimpleNamespace(**vars(lab), release=release, path=path, license=license_server)


def _never_told(got, lab, license_server):  # noqa: F811
    """The key reaches neither the log nor the server."""
    for key in (package_lock.key_text(KEY), KEY.hex()):
        assert key not in got.log + " ".join(got.status) + " ".join(lab.server.commands)
    assert license_server.url not in " ".join(lab.server.commands)


@pytest.mark.parametrize("user", ["root", "lab"])
def test_a_locked_package_from_github(locked, user):
    got = locked.run(release=locked.release, user=user)     # "automatic" was picked
    assert got.ok == [True], got.log
    assert locked.server.installed and locked.web.calls == [URL, STORE]
    # The server was not asked to download what it can't open.
    assert locked.server.curl_calls() == []
    (copied,) = locked.server.copied
    assert copied.endswith("/" + NAME), "the server gets the package itself"
    assert "package opened with the key for your license" in got.log
    assert locked.license.paths() == ["package-key"]
    _never_told(got, locked, locked.license)
    _no_package_left(locked)


def test_a_locked_file_on_this_computer(locked):
    chosen = sr.LockedFile(locked.path)
    got = locked.run(release=chosen.look_up(), shared=chosen)
    assert got.ok == [True], got.log
    assert locked.server.installed and locked.web.calls == []
    assert f"this computer opens {NAME}.locked" in got.log and "github" not in got.log
    _never_told(got, locked, locked.license)
    del chosen, got
    import gc
    gc.collect()
    _no_package_left(locked)
    assert os.path.exists(locked.path), "the user's own file stays"


@pytest.mark.parametrize("state, words", [
    ({"refuse": "LICENSE_EXPIRED"}, online.explain("LICENSE_EXPIRED")),
    ({"secret": b"x" * 32}, "The license server has no key for this package."),
    ({"answer": (503, {})}, "The license server is busy (HTTP 503)."),
    ({"answer": (200, {"status": "VALID", "key": package_lock.key_text(b"x" * 32)})},
     "a key that does not open this package")])
def test_without_the_key_nothing_is_installed(locked, state, words):
    locked.license.__dict__.update(state)
    got_parts = []
    locked.web.on_chunk = lambda: got_parts.append(1)
    locked.web.payload += b"x" * 500_000        # the key is asked for long before its end
    got = locked.run(release=replace(locked.release, size=len(locked.web.payload),
                                     sha256=hashlib.sha256(locked.web.payload).hexdigest()))
    assert got.ok == [False] and locked.server.untouched() and locked.server.copied == []
    assert words in got.worker.failure_reason, got.worker.failure_reason
    if "does not open" not in words:
        assert len(got_parts) == 1, "no download for nothing"
    _no_package_left(locked)


def test_nobody_signed_in(locked):
    online.clear_session()
    got = locked.run(release=locked.release)
    assert got.ok == [False] and got.worker.failure_reason == online.SIGN_IN_FIRST
    assert locked.server.untouched() and locked.web.calls == []
    _no_package_left(locked)


def test_a_package_of_another_version_under_this_name(locked, tmp_path):
    other = tmp_path / NAME.replace(VERSION, "1.1.0")
    other.write_bytes(b"old and vulnerable")
    data = open(package_lock.lock(str(other), KEY), "rb").read()     # with the key that is given out
    locked.web.payload = data
    release = sr.ServerRelease(**{**vars(locked.release), "size": len(data),
                                  "sha256": hashlib.sha256(data).hexdigest()})
    got = locked.run(release=release)
    assert got.ok == [False] and locked.server.untouched()
    assert got.worker.failure_reason == "The package does not contain what its name says."
    assert locked.license.asked == []
    _no_package_left(locked)


def test_stop_while_a_locked_package_is_downloaded(locked):
    locked.web.on_chunk = lambda: time.sleep(0.05)
    got = locked.make(release=locked.release)
    _run_until(locked, got, lambda: any("is downloading v0.5.428:" in s for s in got.status))
    assert locked.server.copied == [] and os.listdir(locked.client_tmp) == []


# ───────────────────────────────────────────────────── what GitHub offers


def _asset(name, size=5):
    return {"name": name, "state": "uploaded", "size": size, "digest": "sha256:" + "a" * 64,
            "browser_download_url": f"{sr.DOWNLOAD_ROOT}/v{VERSION}/{name}"}


def test_a_readable_package_goes_before_a_locked_one():
    both = {"tag_name": "v" + VERSION, "assets": [_asset(NAME + ".locked"), _asset(NAME)]}
    assert not sr.parse_release(both).locked and sr.parse_release(both).name == NAME
    one = {"tag_name": "v" + VERSION, "assets": [_asset(NAME + ".locked")]}
    found = sr.parse_release(one)
    assert found.locked and found.plain_name == NAME and found.name == NAME + ".locked"
    wheel = f"ostg_trafficgen-{VERSION}-py3-none-any.whl"
    one["assets"] = [_asset(wheel + ".locked")]
    assert sr.parse_release(one, "ostg_trafficgen-", "-py3-none-any.whl", sr.NoWheel).plain_name == wheel
    with pytest.raises(sr.NoServerPackage):
        sr.parse_release(one)
    one["assets"] = [_asset(NAME + ".locked"), _asset(NAME + ".locked")]
    with pytest.raises(sr.BadReleaseData):
        sr.parse_release(one)


# ─────────────────────────────────────────────────────────── the window

_LOCKED = r"""
import json, pathlib, tempfile
from tests.pretend_license_server import LicenseServer, SECRET, EMAIL, PASSWORD
from utils import license as lic, package_lock
place = pathlib.Path(tempfile.mkdtemp())
lic.LICENSE_DIR, lic.LICENSE_FILE, lic.TRIAL_FILE = place, place / 'license.jwt', place / 'trial.json'
lic.LICENSE_AUDIT_LOG, lic._SYSTEM_LICENSE_FILE = place / 'audit.log', place / 'none.jwt'
for name in ('NETGEN_LICENSE_TOKEN', 'NETGEN_LICENSE_FILE'): os.environ.pop(name, None)
lo.machine_fingerprint = lambda: 'ab' * 32
licenses = LicenseServer()
def sign_in(): assert lo.sign_in(EMAIL, PASSWORD, server=licenses.url)[0]
def locked_file(name, data=b'x', version=None):
    path = place / name; path.write_bytes(data)
    at = package_lock.lock(str(path), package_lock.release_key(SECRET, version or package_lock.version_of(name)))
    path.unlink()
    return at
# The box that offers the sign-in: what it says, and the answer to it.
offers, offer = [], ['Cancel']
def exec_box(box):
    offers.append(box.text())
    pick = next(b for b in box.buttons() if b.text().replace('&', '') == offer[0])
    box.clickedButton = lambda: pick
    return 0
QMessageBox.exec_ = exec_box
import widgets.license_activation_dialog as lad
def exec_sign_in(dlg):
    assert dlg.parent() is not None
    dlg._email_edit.setText(EMAIL); dlg._password_edit.setText(PASSWORD); dlg._server_edit.setText(licenses.url)
    dlg._signin_btn.click()
    return 1
lad.LicenseActivationDialog.exec_ = exec_sign_in
"""


def test_install_offers_the_sign_in_first():
    _run(_FLOW + _LOCKED + r"""
REL = replace(REL, name=REL.name + '.locked', locked=True); answers[:] = [REL]
dlg = open_fresh(); settle(dlg)
fill(dlg, 'lab-1'); dlg.ssh_btn.click(); spin()
assert offers == ['The package of netgen v0.5.428 is locked, and your license opens it. '
                  'Sign in with your Tyllink account once, then this happens by itself.']
assert checks == [] and workers == [] and boxes == [] and dlg.ssh_btn.isEnabled()
offer[0] = 'Sign In…'
box = click_install(dlg)
assert boxes[0][1] == 'Signed in' and 'will now start' not in boxes[0][2], boxes
assert lo.has_session() and len(offers) == 2
text = words(box)
assert 'This computer downloads the full package (v0.5.428, 196 MB) from GitHub and copies it over.' in text, text
assert 'opens it with the key for your license and copies it over' in dlg.log_view.toPlainText()
box.install_btn.click()
assert workers[0].args['release'] is REL and workers[0].args['server_downloads'] is False
# Signed in now: no question any more, and Test Connection never asks.
dlg2 = open_fresh(); settle(dlg2); click_install(dlg2, 'lab-2')
assert len(offers) == 2
print('OK')
""")


def test_a_trial_or_an_offline_license_does_not_open_it():
    _run(_FLOW + _LOCKED + r"""
answers[:] = [replace(REL, name=REL.name + '.locked', locked=True)]
offer[0] = 'Sign In…'
dlg = open_fresh(); settle(dlg)
for done, told in ((1, ['Still locked']), (0, [])):        # started a trial, or just closed the window
    lad.LicenseActivationDialog.exec_ = lambda _dlg: done
    boxes.clear(); fill(dlg, 'lab-1'); dlg.ssh_btn.click(); spin()
    assert [b[1] for b in boxes] == told and workers == [] and checks == [], boxes
    assert dlg.ssh_btn.isEnabled()
print('OK')
""")


def test_install_that_was_clicked_before_github_answered():
    _run(_FLOW + _LOCKED + r"""
answers[:] = [replace(REL, name=REL.name + '.locked', locked=True)]
gate.clear()
dlg = open_fresh(); fill(dlg, 'lab-1'); dlg.ssh_btn.click(); spin()
gate.set()
assert spin(lambda: boxes, 5)
assert boxes[0][1:] == ('Install not started', lo.SIGN_IN_FIRST), boxes
assert workers == [] and offers == [] and dlg.ssh_btn.isEnabled()
print('OK')
""")


def test_install_with_a_locked_file():
    _run(_FLOW + _SEVERAL + _LOCKED + r"""
sign_in()
full = locked_file('netgen-server-0.5.428-linux-x86_64.tar.gz')
wheel = locked_file('ostg_trafficgen-0.5.428-py3-none-any.whl')
dlg = open_fresh(); settle(dlg)
dlg.pkg_file_rb.setChecked(True); dlg.ssh_wheel.setText(full)
assert 'Full package' in dlg._fresh_install_mode_label.text() and not dlg.ssh_installer.isEnabled()
box = click_install(dlg)
assert 'netgen-server-0.5.428-linux-x86_64.tar.gz' in words(box) and '0.5.428' in words(box)
box.install_btn.click()
args = workers[0].args
assert args['release'].locked and args['release'].version == '0.5.428' and args['shared'].chosen
assert not args['server_downloads'] and not args['tarball_path'] and not args['wheel_path']
# The others that do not fit say so, and nothing starts.
damaged = str(place / 'netgen-server-0.5.9-linux-x86_64.tar.gz.locked'); open(damaged, 'wb').write(b'NGPKG1\n')
for path, why in ((wheel, 'This is the locked package for an upgrade.'),
                  (damaged, 'This is not a locked netgen package.')):
    dlg = open_fresh(); dlg.pkg_file_rb.setChecked(True); dlg.ssh_wheel.setText(path)
    boxes.clear(); fill(dlg, 'lab-5'); dlg.ssh_btn.click()
    assert spin(lambda: boxes, 5) and why in boxes[0][2], (path, boxes)
    assert len(workers) == 1 and dlg.ssh_btn.isEnabled()
    dlg.close()
# Several servers open the file once.
dlg = open_fresh(); dlg.pkg_file_rb.setChecked(True); dlg.ssh_wheel.setText(full)
fill(dlg, 'lab-6, lab-7'); dlg.ssh_btn.click()
asked_for(dlg).install_btn.click()
one, two = workers[1:]
assert one.args['shared'] is two.args['shared'] and one.args['shared'].chosen
print('OK')
""")


_LOCKED_WHEEL = _GITHUB + _LOCKED + r"""
DATA = b'PK the wheel itself' * 1000
on_github = locked_file('ostg_trafficgen-1.1.0-py3-none-any.whl', DATA)
WHEEL = replace(WHEEL, name=WHEEL.name + '.locked', locked=True); wheel_answers[:] = [WHEEL]
def download(release, dest, progress=None, should_stop=None, timeout=None, started=None):
    started(open(on_github, 'rb').read(package_lock.START))
    fetched.append(dest); progress(release.size, release.size)
    open(dest, 'wb').write(open(on_github, 'rb').read())
sr.download = download
sent = []
real_post = H.do_POST
def do_POST(self):
    size = int(self.headers['Content-Length']); body = self.rfile.read(size); sent.append(body)
    import io
    was, self.rfile = self.rfile, io.BytesIO(body)
    try: real_post(self)
    finally: self.rfile = was
H.do_POST = do_POST
"""


def test_an_upgrade_with_the_locked_wheel_of_the_newest_release():
    _run(_LOCKED_WHEEL + r"""
dlg = window()
assert spin(lambda: says(dlg).startswith('v1.1.0'), 5)
dlg.up_btn.click(); spin()
assert len(offers) == 1 and dlg._worker is None and state['got'] == [] and boxes == []
offer[0] = 'Sign In…'
dlg.up_btn.click()
assert spin(lambda: len(boxes) == 2, 20), (boxes, dlg.log_view.toPlainText())
assert boxes[1][1:3] == ('Upgrade complete', 'The server runs netgen 1.1.0 now.'), boxes
# The server got the wheel itself, under its own name.
assert DATA in sent[0] and b'filename="ostg_trafficgen-1.1.0-py3-none-any.whl"' in sent[0]
log = dlg.log_view.toPlainText()
assert log.count('Opened it with the key for your license') == 1, log
key = package_lock.release_key(SECRET, '1.1.0')
assert key.hex() not in log and package_lock.key_text(key) not in log
assert os.listdir(os.path.dirname(fetched[0])) == ['ostg_trafficgen-1.1.0-py3-none-any.whl']
# The license has ended since.
licenses.refuse = 'LICENSE_EXPIRED'; boxes.clear(); sent.clear(); state['running'] = '1.0.0'
dlg.up_btn.click()
assert spin(lambda: boxes, 20)
assert boxes[0][1] == 'Upgrade failed' and "can't open the new version" in boxes[0][2], boxes
assert lo.explain('LICENSE_EXPIRED') in boxes[0][2] and '/releases' not in boxes[0][2] and sent == []
assert len(fetched) == 1, 'nothing is downloaded that can not be opened'
print('OK')
""")


def test_an_upgrade_with_a_locked_file():
    _run(_LOCKED_WHEEL + r"""
sign_in()
dlg = window()
dlg.up_wheel.setText(on_github)
dlg.up_btn.click()
assert spin(lambda: boxes, 20) and boxes[0][1] == 'Upgrade complete', (boxes, dlg.log_view.toPlainText())
assert DATA in sent[0] and fetched == [] and os.path.exists(on_github)
assert 'Opening ostg_trafficgen-1.1.0' in dlg.log_view.toPlainText()
full = locked_file('netgen-server-1.1.0-linux-x86_64.tar.gz')
damaged = str(place / 'x.whl.locked'); open(damaged, 'wb').write(b'PK')
for path, title in ((full, 'Not a wheel'), (damaged, "Can't open this file")):
    boxes.clear(); sent.clear(); dlg.up_wheel.setText(path); dlg.up_btn.click(); spin()
    assert [b[1] for b in boxes] == [title] and sent == [] and dlg.up_btn.isEnabled(), boxes
print('OK')
""")
