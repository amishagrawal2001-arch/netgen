"""v0.5.428 — Fresh install via SSH: Install is always visible.

Operator report: on the Install / Upgrade Server dialog's "Fresh
install via SSH" tab the Install button was not visible and nothing
said the form scrolls. Cause: the Test Connection / Install row was
the last row INSIDE the tab's QScrollArea. At the default 900x780 the
tab page was ~270px tall but the form needed ~420px, so Install, Test
Connection and both DPDK flags sat below the fold, and macOS hides
scroll bars until you scroll.

Pins:
  * Install + Test Connection are fully visible without scrolling at
    the dialog's minimum size (fixed footer, outside the scroll area).
  * A "More options below" cue shows while form rows are hidden and
    hides once they're in view (or after clicking it).
  * At the height the dialog opens at on a normal screen (980) the
    whole default form fits: no cue. (The package from GitHub is the
    default since v0.5.428; the wheel/installer rows only show for
    "File on this computer", which is longer and scrolls, with the cue.)
  * The log box is never squeezed below its minimum (QBoxLayout treats
    a height-for-width child's height as its minimum, which clipped
    the log on short dialogs), and the log gets the spare height on
    both tabs, so it grows with the dialog.
  * Ctrl+Return on the Fresh install tab clicks Install (it looked
    for attributes that don't exist and did nothing).
  * Picking a chassis from history doesn't copy its HTTP port (5050)
    into the SSH port; the field is labelled "SSH port:".
  * A wheel/tarball older than the running client is flagged.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

_PRELUDE = r"""
import os, sys
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
sys.path.insert(0, %r)
from PyQt5.QtWidgets import QApplication
from PyQt5.QtCore import QRect, QPoint
app = QApplication(sys.argv)
import widgets.install_server_dialog as isd
from widgets.install_server_dialog import InstallServerDialog
# Showing the Fresh install tab looks up the newest release: no network here.
from utils import server_release
def _no_lookup(*a, **k):
    raise server_release.GitHubUnreachable()
server_release.fetch_latest = server_release.fetch_latest_wheel = _no_lookup

def fully_visible(dlg, w):
    # Clip the widget's rect by every ancestor up to the dialog: a
    # widget below a scroll area's viewport is clipped to nothing.
    r = QRect(w.mapTo(dlg, QPoint(0, 0)), w.size())
    p = w.parentWidget()
    while p is not None and p is not dlg:
        r = r.intersected(QRect(p.mapTo(dlg, QPoint(0, 0)), p.size()))
        p = p.parentWidget()
    return (w.isVisibleTo(dlg) and r.height() >= w.height() - 1
            and r.width() >= w.width() - 1)

def open_fresh(height, from_file=False):
    dlg = InstallServerDialog(default_server_url='http://x:5050')
    dlg.resize(900, height)
    dlg.show()
    dlg.tabs.setCurrentIndex(1)
    if from_file:
        dlg.pkg_file_rb.setChecked(True)
    for _ in range(3):
        app.processEvents()
    return dlg
""" % str(REPO)


def _run(body: str) -> str:
    proc = subprocess.run(
        [sys.executable, "-c", _PRELUDE + body],
        capture_output=True, text=True, timeout=90,
    )
    assert proc.returncode == 0, (
        f"subprocess failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    )
    assert "OK" in proc.stdout, proc.stdout
    return proc.stdout


def test_install_and_test_buttons_visible_at_minimum_size():
    _run(r"""
for from_file in (False, True):
    dlg = open_fresh(780, from_file)
    assert dlg.height() == 780, dlg.height()
    assert fully_visible(dlg, dlg.ssh_btn), 'Install hidden at 900x780'
    assert fully_visible(dlg, dlg.ssh_test_btn), 'Test Connection hidden at 900x780'
    form = dlg._fresh_scroll.widget()
    assert not form.isAncestorOf(dlg.ssh_btn)
    assert not form.isAncestorOf(dlg.ssh_test_btn)
    dlg.close()
print('OK')
""")


def test_picking_the_file_option_shows_the_file_field():
    """At 900x780 its row starts below the fold: only the small "More
    options below" link changed, while a wheel filled in there would be
    installed unseen."""
    _run(r"""
for h in (780, 790, 800, 815, 860, 980):
    dlg = open_fresh(h)
    dlg.pkg_file_rb.click()
    for _ in range(3):
        app.processEvents()
    for w in (dlg.ssh_wheel, dlg._fresh_install_mode_label,
              dlg.pkg_auto_rb, dlg.pkg_copy_rb, dlg.pkg_file_rb):
        assert fully_visible(dlg, w), (h, w)
    # Back to a short form: nothing stays scrolled away.
    dlg.pkg_auto_rb.click()
    for _ in range(3):
        app.processEvents()
    for w in (dlg.ssh_password, dlg.pkg_auto_rb, dlg.pkg_copy_rb, dlg.pkg_file_rb):
        assert fully_visible(dlg, w), (h, w)
    dlg.close()
# The dialog is gone before the event loop gets to scrolling.
from PyQt5 import sip
dlg = open_fresh(780)
dlg.pkg_file_rb.click()
sip.delete(dlg)
app.processEvents()
print('OK')
""")


def test_more_options_cue_tracks_hidden_rows():
    _run(r"""
dlg = open_fresh(780, from_file=True)
dlg.ssh_wheel.setText('/x/a.whl')   # the longest form: it has one more option
app.processEvents()
bar = dlg._fresh_scroll.verticalScrollBar()
assert bar.maximum() > 16, 'form unexpectedly fits at 780; cue test is moot'
assert not fully_visible(dlg, dlg.flag_skip_dpdk_build)
assert dlg._fresh_more_hint.isVisible(), 'no cue while rows are hidden'
dlg._fresh_more_hint.click()
app.processEvents()
assert bar.value() == bar.maximum(), (bar.value(), bar.maximum())
assert not dlg._fresh_more_hint.isVisible(), 'cue still shown at the bottom'
assert fully_visible(dlg, dlg.flag_skip_dpdk_build)
bar.setValue(0)
app.processEvents()
assert dlg._fresh_more_hint.isVisible(), 'cue not back after scrolling up'
print('OK')
""")


def test_default_height_for_screen():
    _run(r"""
h = InstallServerDialog._default_height
assert h(600) == 600 and h(0) == 600 and h(None) == 600
assert h(720) == 680
assert h(900) == 860
assert h(1020) == 980 and h(1440) == 980
# The constructor uses it (offscreen's screen is too small to show it).
InstallServerDialog._default_height = staticmethod(lambda avail: 955)
dlg = InstallServerDialog(default_server_url='http://x:5050')
assert dlg.height() == 955, dlg.height()
print('OK')
""")


def test_dialog_opening_height_fits_whole_form_without_cue():
    _run(r"""
dlg = open_fresh(InstallServerDialog._default_height(1080))
assert dlg.height() == 980, dlg.height()
assert not dlg._fresh_more_hint.isVisible()
for w in (dlg.pkg_auto_rb, dlg.pkg_copy_rb, dlg.pkg_file_rb, dlg.dpdk_cb,
          dlg.ssh_btn, dlg.ssh_test_btn):
    assert fully_visible(dlg, w), w.text()
print('OK')
""")


def test_log_box_never_squeezed_and_grows_on_both_tabs():
    _run(r"""
from PyQt5.QtWidgets import QDialogButtonBox
logs = {}
for h in (600, 780, 860, 980, 1080):
    # The longest form; the shorter GitHub one is checked below.
    dlg = open_fresh(h, from_file=True)
    box = dlg.log_view.parentWidget()
    bb = dlg.findChild(QDialogButtonBox)
    for tab in (1, 0, 1):
        dlg.tabs.setCurrentIndex(tab)
        for _ in range(3):
            app.processEvents()
        assert box.height() >= box.minimumSizeHint().height(), (h, tab, box.height())
        assert dlg.log_view.geometry().bottom() < box.height(), (h, tab, 'log view overflows its box')
        assert box.geometry().bottom() < bb.y(), (h, tab, 'log box overlaps Close')
        logs[(h, tab)] = dlg.log_view.height()
    dlg.close()
# Fresh tab: form first, then the log grows with the dialog.
assert logs[(1080, 1)] > logs[(980, 1)] > logs[(860, 1)] - 1, logs
# Upgrade tab: its short form leaves the rest to the log at every size.
assert logs[(780, 0)] >= logs[(780, 1)], logs
assert logs[(980, 0)] > logs[(980, 1)], logs
assert logs[(1080, 0)] > logs[(980, 0)] > logs[(860, 0)] > logs[(780, 0)], logs
# The default (GitHub) form is shorter: the log gets the difference.
assert open_fresh(980).log_view.height() > logs[(980, 1)]
print('OK')
""")


def test_upgrade_tab_controls_never_clipped():
    _run(r"""
from PyQt5.QtWidgets import QPushButton, QLineEdit
for h in (780, 980):
    for ssh_fallback in (False, True):
        dlg = open_fresh(h)
        dlg.tabs.setCurrentIndex(0)
        # The SSH fallback section grows the page while the dialog is open.
        dlg.up_ssh_enable_cb.setChecked(ssh_fallback)
        for _ in range(4):
            app.processEvents()
        page = dlg.tabs.widget(0)
        ws = [w for w in page.findChildren((QPushButton, QLineEdit)) if w.isVisibleTo(page)]
        assert len(ws) > (6 if ssh_fallback else 3), (ssh_fallback, len(ws))
        hidden = [getattr(w, 'text', lambda: '')() or w.placeholderText() for w in ws
                  if not fully_visible(dlg, w)]
        assert not hidden, (h, ssh_fallback, hidden)
        dlg.close()
print('OK')
""")


def test_ctrl_return_on_fresh_tab_clicks_install():
    _run(r"""
hits = []
InstallServerDialog._start_ssh_install = lambda self: hits.append('install')
InstallServerDialog._start_ssh_test = lambda self: hits.append('test')
dlg = open_fresh(780)
dlg._on_ctrl_return()
app.processEvents()
assert hits == ['install'], hits
dlg.ssh_btn.setEnabled(False)
dlg._on_ctrl_return()
app.processEvents()
assert hits == ['install'], 'clicked a disabled Install: ' + repr(hits)
print('OK')
""")


def test_chassis_pick_keeps_ssh_port_and_label_says_ssh():
    _run(r"""
from PyQt5.QtWidgets import QLabel
dlg = open_fresh(780)
labels = [l.text() for l in dlg.tabs.widget(1).findChildren(QLabel)]
assert 'SSH port:' in labels, labels
assert 'port:' not in labels, labels
dlg.ssh_port.setValue(22)
combo = dlg.ssh_host
combo.addItem('lab-a — lab', {'address': 'lab-a', 'port': 5050, 'scheme': 'http'})
dlg._on_chassis_picked(combo, combo.count() - 1, full_url=False)
assert combo.currentText() == 'lab-a', combo.currentText()
assert dlg.ssh_port.value() == 22, 'HTTP port leaked into SSH port: %d' % dlg.ssh_port.value()
combo.addItem('lab-b', {'address': 'lab-b', 'port': 5050, 'ssh_port': 2222})
dlg._on_chassis_picked(combo, combo.count() - 1, full_url=False)
assert dlg.ssh_port.value() == 2222, dlg.ssh_port.value()
print('OK')
""")


def test_stale_artifact_note():
    _run(r"""
import utils.license_online as lo
lo._app_version = lambda: '0.5.427'
note = InstallServerDialog._stale_artifact_note
assert '0.5.416' in note('/x/ostg_trafficgen-0.5.416-py3-none-any.whl')
assert '0.5.427' in note('/x/ostg_trafficgen-0.5.416-py3-none-any.whl')
assert note('/x/ostg_trafficgen-0.5.427-py3-none-any.whl') == ''
assert note('/x/ostg_trafficgen-0.5.430-py3-none-any.whl') == ''
assert note('/x/ostg_trafficgen-0.5.99-py3-none-any.whl')      # 99 < 427 numerically
assert note('/x/netgen-server-0.5.400.tar.gz')
assert note('/x/netgen-server-0.5.427.tar.gz') == ''
assert note('/x/whatever.whl') == ''
assert note('') == ''
lo._app_version = lambda: None
assert note('/x/ostg_trafficgen-0.5.1-py3-none-any.whl') == ''
lo._app_version = lambda: '0.5.427'
dlg = open_fresh(780, from_file=True)
dlg.ssh_wheel.setText('/x/ostg_trafficgen-0.5.416-py3-none-any.whl')
app.processEvents()
assert dlg._fresh_stale_label.isVisibleTo(dlg), 'stale wheel not flagged'
dlg.ssh_wheel.setText('/x/ostg_trafficgen-0.5.427-py3-none-any.whl')
app.processEvents()
assert not dlg._fresh_stale_label.isVisibleTo(dlg), 'current wheel flagged as stale'
print('OK')
""")
