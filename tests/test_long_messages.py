"""A message with hundreds of names fits the screen."""
import json
import os
import subprocess
import sys

from utils.long_messages import shortened

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_what_is_left_of_a_long_text():
    assert shortened("Remove it?\n\n- one\n- two") == "Remove it?\n\n- one\n- two"
    listed = "Remove 300 streams?\n\n" + "\n".join(f"- stream {i}" for i in range(300)) + "\n\nThey stop first.\nGo on?"
    lines = shortened(listed).split("\n")
    assert len(lines) <= 26 and lines[:3] == ["Remove 300 streams?", "", "- stream 0"]
    assert lines[-2:] == ["They stop first.", "Go on?"] and any(x.startswith("… ") for x in lines)
    left = int(next(x for x in lines if x.startswith("… ")).split()[1])
    assert len(lines) - 1 + left == len(listed.split("\n"))
    names = "300 devices have been copied:\n" + ", ".join(f"dev{i}" for i in range(300)) + "\n\nUse Paste Device."
    short = shortened(names)
    assert short.startswith("300 devices have been copied:\ndev0, dev1, ") and short.endswith(" more\n\nUse Paste Device.")
    shown = short.split("\n")[1]
    assert shown.count("dev") + int(shown.split(" and ")[1].split()[0]) == 300
    one = "x" * 5000
    assert len(shortened(one)) < 300 and shortened("<b>" + "y<br>" * 900 + "</b>").count("<br>") == 900


def test_the_box_fits_and_keeps_its_answer():
    code = '''
import json, sys
from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QApplication, QMessageBox, QWidget
app = QApplication([])
from utils import long_messages
long_messages.install(); long_messages.install()
seen = []
def answer(button):
    def click():
        box = app.activeModalWidget()
        seen.append([box.height(), len(box.detailedText().split("\\n")), box.defaultButton() is box.button(QMessageBox.No)])
        box.button(button).click() if button else box.reject()
    QTimer.singleShot(200, click)
top = QWidget(); many = "Remove?\\n" + "\\n".join(f"- {i}" for i in range(300)); got = []
for button in (QMessageBox.Yes, QMessageBox.No, None):
    answer(button); got.append(QMessageBox.question(top, "Remove", many, QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes)
answer(QMessageBox.Ok); got.append(QMessageBox.information(None, "Copied", many) == QMessageBox.Ok)
answer(QMessageBox.Yes); got.append(QMessageBox.question(top, "Short", "Go on?", defaultButton=QMessageBox.No) == QMessageBox.Yes)
print(json.dumps([seen, got]))
'''
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60,
                          env=dict(os.environ, QT_QPA_PLATFORM="offscreen"))
    assert done.returncode == 0, done.stderr[-2000:]
    seen, got = json.loads(done.stdout.strip().splitlines()[-1])
    assert got == [True, False, False, True, True]
    assert [s[1] for s in seen] == [301, 301, 301, 301, 1] and seen[0][2] and seen[4][2]
    assert all(s[0] < 700 for s in seen), seen
