"""The fields of every form take the width of the window, also on macOS."""
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("PyQt5")
ROOT = Path(__file__).resolve().parent.parent


def test_the_fields_fill_the_row_in_the_style_of_macos():
    """In Add TGEN Chassis the address had a sixth of the row, and what a field
    is for could not be read: "(only if NETGEN_..." """
    script = """
import os, sys
from PyQt5.QtWidgets import QApplication, QFormLayout, QLineEdit, QStyleFactory, QWidget
app = QApplication(sys.argv)
if "macintosh" in [name.lower() for name in QStyleFactory.keys()]:
    app.setStyle("macintosh")
from utils.wide_form import WideForm
window = QWidget(); window.resize(800, 100)
form, field = WideForm(window), QLineEdit()
form.addRow("Address:", field); form.setGeometry(window.rect())     # it is not drawn: offscreen that ends macOS' style
assert isinstance(form, QFormLayout)
print(field.width(), flush=True); os._exit(0)
"""
    done = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True,
                          text=True, timeout=60, env={"QT_QPA_PLATFORM": "offscreen", "PATH": ""})
    assert done.returncode == 0, done.stderr[-1500:]
    assert int(done.stdout) > 600


def test_every_form_is_such_a_form():
    bare = [f"{path.relative_to(ROOT)}:{number}"
            for folder in ("widgets", "traffic_client", "utils")
            for path in (ROOT / folder).glob("*.py")
            for number, line in enumerate(path.read_text().splitlines(), 1)
            if re.search(r"= QFormLayout\(", line)]
    assert bare == []
