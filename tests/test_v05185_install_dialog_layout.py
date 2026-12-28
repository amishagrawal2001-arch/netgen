"""v0.5.185: Install / Upgrade Server dialog — Fresh install tab
layout regression.

Operator screenshot (2026-07-12) showed the Fresh install via SSH
tab painting rows on top of each other: Wheel / tarball, Installer,
and the flags QGroupBox visually overlapped. Root causes:

  * The QGroupBox for install_ostg_complete.py flags had
    `padding-top:6px` — too small for the title glyph, which
    rendered on top of the first checkbox.
  * The QFormLayout had no explicit vertical spacing set.
  * There was no scroll fallback, so a user-resized (narrow)
    dialog clipped the buttons at the bottom instead of scrolling.

The Qt/pytest combo on macOS + Python 3.14 SIGABRTs on direct
QDialog construction inside pytest. We run the widget assertions
in a fresh subprocess (same as the operator's real launch path) to
sidestep that flake. Source-level assertions run inline.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


# ── source-level guards (fast, no Qt) ─────────────────────────────


def test_form_has_explicit_vertical_spacing():
    src = (REPO / "widgets" / "install_server_dialog.py").read_text()
    # Look inside _build_fresh_install_tab for setVerticalSpacing.
    body = src.split("def _build_fresh_install_tab", 1)[1]
    body = body.split("\n    def ", 1)[0]
    assert "setVerticalSpacing" in body, \
        "form vertical spacing not set on Fresh install tab"
    assert "setHorizontalSpacing" in body, \
        "form horizontal spacing not set on Fresh install tab"


def test_fresh_install_tab_wrapped_in_scrollarea():
    """The Fresh install tab must be a QScrollArea so a narrow /
    resized dialog scrolls instead of clipping the fields."""
    src = (REPO / "widgets" / "install_server_dialog.py").read_text()
    body = src.split("def _build_fresh_install_tab", 1)[1]
    body = body.split("\n    def ", 1)[0]
    # v0.5.428: a QScrollArea subclass (_FitScrollArea); the live test
    # below checks isinstance(..., QScrollArea).
    assert "ScrollArea()" in body, \
        "Fresh install tab is not wrapped in a QScrollArea"
    assert "setWidgetResizable(True)" in body, \
        "scroll area must be widget-resizable"
    # v0.5.428: the tab is a page = [scroll area holding the form] +
    # [fixed Test Connection / Install row]. The scroll area must be
    # added to that page, and the page returned (not the raw form).
    assert "page_layout.addWidget(scroll, 1)" in body, \
        "scroll area must be the stretching part of the Fresh install page"
    assert "return page" in body, \
        "Fresh install tab must return the page that holds the scroll area"


# ── live widget check (subprocess) ─────────────────────────────────


def test_dialog_constructs_and_wires_scrollarea_live():
    """End-to-end: construct the dialog with an offscreen QApplication
    and assert the Fresh install tab is a QScrollArea with the
    expected form widgets and unclipped buttons."""
    script = r"""
import os, sys
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
sys.path.insert(0, %r)
from PyQt5.QtWidgets import QApplication, QScrollArea, QFormLayout
app = QApplication(sys.argv)
from widgets.install_server_dialog import InstallServerDialog
dlg = InstallServerDialog(default_server_url='http://x:5050')
dlg.tabs.setCurrentIndex(1)
page = dlg.tabs.currentWidget()
scrolls = page.findChildren(QScrollArea)
assert len(scrolls) == 1, scrolls
scroll = scrolls[0]
assert scroll is dlg._fresh_scroll
assert scroll.widgetResizable() is True
form_w = scroll.widget()
layout = form_w.layout()
assert isinstance(layout, QFormLayout)
assert layout.verticalSpacing() >= 8, layout.verticalSpacing()
assert layout.horizontalSpacing() >= 8, layout.horizontalSpacing()
# The flags box is gone: DPDK is one option for every kind of package.
# What this file protects is that no two rows overlap.
dlg.pkg_file_rb.click()
dlg.ssh_wheel.setText('/x/a.whl')
dlg.resize(900, 780); dlg.show()
for _ in range(4): app.processEvents()
rows = [dlg.ssh_host, dlg.auth_pw_rb, dlg.ssh_password, dlg.pkg_auto_rb,
        dlg.pkg_copy_rb, dlg._pkg_about_lbl, dlg.pkg_file_rb, dlg.ssh_wheel,
        dlg._fresh_install_mode_label, dlg.ssh_installer,
        dlg.dpdk_cb, dlg.flag_skip_dpdk_build]
ends = 0
for row in rows:
    top = row.mapTo(form_w, row.rect().topLeft()).y()
    assert row.isVisibleTo(form_w) and top >= ends, (row, top, ends)
    ends = top + row.height()
assert dlg.ssh_test_btn.sizeHint().height() > 0
assert dlg.ssh_btn.sizeHint().height() > 0
# v0.5.428: the action buttons live outside the scroll area.
assert not form_w.isAncestorOf(dlg.ssh_btn), 'Install is inside the scroll area'
assert not form_w.isAncestorOf(dlg.ssh_test_btn), 'Test Connection is inside the scroll area'
assert page.isAncestorOf(dlg.ssh_btn)
print('OK')
""" % str(REPO)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, \
        f"subprocess crashed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    assert "OK" in proc.stdout, proc.stdout


def test_the_fields_of_the_upgrade_tab_take_the_whole_width():
    """On macOS a form leaves its fields small: of the wheel only the end
    "7-py3-none-any.whl" could be read. Offscreen they grow in any case, so
    the setting itself is what is checked here."""
    script = r"""
import os, sys
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
sys.path.insert(0, %r)
from PyQt5.QtWidgets import QApplication, QFormLayout
app = QApplication(sys.argv)
from widgets.install_server_dialog import InstallServerDialog
dlg = InstallServerDialog(default_server_url='http://x:5050')
forms = dlg.tabs.widget(0).findChildren(QFormLayout)
assert len(forms) == 2, forms
for form in forms:
    assert form.fieldGrowthPolicy() == QFormLayout.AllNonFixedFieldsGrow
print('OK')
""" % str(REPO)
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-1500:]
