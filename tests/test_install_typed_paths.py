"""Paths that are typed into Install / Upgrade Server.

The key fields suggest "~/.ssh/id_ed25519". Typing exactly that gave "Pick a
valid SSH key file.": only a shell knows "~", opening a file does not."""
from __future__ import annotations

from tests.install_window_helpers import REPO, run

HOME = r"""
import pathlib, tempfile
home = pathlib.Path(tempfile.mkdtemp())
os.environ['HOME'] = os.environ['USERPROFILE'] = str(home)
(home / '.ssh').mkdir()
(home / '.ssh' / 'id_ed25519').write_text('a key')
said = []
QMessageBox.warning = staticmethod(lambda *a, **k: said.append(a[2]))
"""


def test_the_suggested_key_path_can_be_typed():
    run(r"""
dlg = open_window()
dlg.ssh_host.setEditText('srv')
dlg.auth_key_rb.setChecked(True)
dlg.ssh_key.setText(dlg.ssh_key.placeholderText())
login = dlg._login()
assert said == [], said
assert login['key_path'] == str(home / '.ssh' / 'id_ed25519'), login
""", HOME)


def test_a_key_that_is_not_there_is_still_refused():
    run(r"""
dlg = open_window()
dlg.ssh_host.setEditText('srv')
dlg.auth_key_rb.setChecked(True)
dlg.ssh_key.setText('~/.ssh/other')
assert dlg._login() is None
assert said == ['Pick a valid SSH key file.'], said
""", HOME)


def test_what_a_typed_path_means():
    run(r"""
from PyQt5.QtWidgets import QLineEdit
for typed, real in (('~/a.whl', f'{home}/a.whl'), ('  ~/a.whl ', f'{home}/a.whl'),
                    ('/tmp/a~b.whl', '/tmp/a~b.whl'), ('a.whl', 'a.whl'), ('', '')):
    got = isd._typed_path(QLineEdit(typed))
    assert got == real, (typed, got)
""", HOME)


def test_no_field_for_a_path_is_read_as_it_is():
    source = (REPO / "widgets" / "install_server_dialog.py").read_text(encoding="utf-8")
    for name in ("ssh_key", "up_ssh_key", "ssh_wheel", "up_wheel", "ssh_installer"):
        assert f"self.{name}.text()" not in source, name
