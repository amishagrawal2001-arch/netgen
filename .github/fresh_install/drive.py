"""The client's install window, offscreen, against a server over SSH.
usage: drive.py PACKAGE|auto KEY OUT [dpdk] [port=22] [expect=text||text] [minutes=5]
Nothing is replaced: checks, copy or download, and the install are real."""
import os, sys, time
os.environ["QT_QPA_PLATFORM"] = "offscreen"
PKG, KEY, OUT = sys.argv[1:4]
OPT = dict(a.split("=", 1) if "=" in a else (a, "1") for a in sys.argv[4:])
sys.path.insert(0, os.getcwd()); os.makedirs(OUT, exist_ok=True)
from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QApplication, QLabel, QMessageBox, QPushButton
app = QApplication(["inst"]); T0 = time.time()
def say(m): print(f"[+{time.time()-T0:6.1f}s] {m}", flush=True)
import widgets.add_tgen_dialog as atd
atd._load_history = lambda: []
import widgets.install_server_dialog as isd
from widgets.install_check_dialog import InstallCheckDialog
d = isd.InstallServerDialog(default_server_url="http://localhost:5050"); d.show(); d.tabs.setCurrentIndex(1)
d.ssh_host.setEditText("localhost"); d.ssh_port.setValue(int(OPT.get("port", 22))); d.ssh_user.setText("root")
d.auth_key_rb.setChecked(True); d.ssh_key.setText(KEY)
if PKG == "auto": d.pkg_auto_rb.click()
else: d.pkg_file_rb.click(); d.ssh_wheel.setText(PKG)
d.dpdk_cb.setChecked("dpdk" in OPT)
S = {"seen": set(), "n": 0, "end": "", "status": ""}
def text_of(box): return "\n      ".join(l.text() for l in box.findChildren(QLabel) if l.text().strip())
def tick():
    lines = d.log_view.lines()
    for l in lines[S["n"]:]: print("   " + str(l)[:400], flush=True)
    S["n"] = len(lines)
    for w in app.topLevelWidgets():
        if not w.isVisible() or id(w) in S["seen"]: continue
        if isinstance(w, InstallCheckDialog):
            S["seen"].add(id(w)); say("CHECK BOX\n      " + text_of(w)); w.grab().save(f"{OUT}/check.png")
            [b for b in w.findChildren(QPushButton) if b.text() not in ("Cancel",)][-1].click()
        elif isinstance(w, QMessageBox):
            S["seen"].add(id(w)); S["end"] += f"{w.text()}\n{w.informativeText()}\n"
            say(f"BOX {w.text()} | {w.informativeText()}")
            w.grab().save(f"{OUT}/end.png"); d.grab().save(f"{OUT}/window.png"); QTimer.singleShot(1500, app.quit)
t = QTimer(); t.timeout.connect(tick); t.start(200)
def click():
    if PKG == "auto" and d._release_lookup is not None: return QTimer.singleShot(500, click)
    say("click Install"); d.ssh_btn.click()
QTimer.singleShot(1500, click)
QTimer.singleShot(int(float(OPT.get("minutes", 5)) * 60000), lambda: (say("TIMEOUT"), app.quit()))
app.exec_(); tick()
bad = [t for t in OPT.get("expect", "").split("||") if t and t not in S["end"]]
print("::group::What the user saw at the end"); print(S["end"] or "NOTHING"); print("::endgroup::")
if bad: print(f"::error::missing in the message: {bad}")
sys.stdout.flush(); os._exit(1 if bad or not S["end"] else 0)
