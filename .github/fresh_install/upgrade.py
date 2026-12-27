"""The client's Upgrade tab, offscreen. The upload and the upgrade are real.
usage: upgrade.py WHEEL OUT [expect=text||text] [yes=text on the button] [ask=text of the question] [minutes=8] [url=]"""
import os, sys, time
os.environ["QT_QPA_PLATFORM"] = "offscreen"
WHEEL, OUT = sys.argv[1:3]; OPT = dict(a.split("=", 1) for a in sys.argv[3:])
sys.path.insert(0, os.getcwd()); os.makedirs(OUT, exist_ok=True)
from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QApplication, QMessageBox
app = QApplication(["up"]); T0 = time.time()
def say(m): print(f"[+{time.time()-T0:6.1f}s] {m}", flush=True)
import widgets.add_tgen_dialog as atd
atd._load_history = lambda: []
import widgets.install_server_dialog as isd
d = isd.InstallServerDialog(default_server_url=OPT.get("url", "http://localhost:5050")); d.show(); d.tabs.setCurrentIndex(0)
d.up_wheel.setText(WHEEL); S = {"seen": set(), "n": 0, "end": "", "asked": "", "status": ""}
def tick():
    lines = d.log_view.lines()
    for l in lines[S["n"]:]: print("   " + str(l)[:300], flush=True)
    S["n"] = len(lines)
    if d.status_lbl.text() != S["status"]: S["status"] = d.status_lbl.text(); say("status: " + S["status"])
    for w in app.topLevelWidgets():
        if not isinstance(w, QMessageBox) or not w.isVisible() or id(w) in S["seen"]: continue
        S["seen"].add(id(w)); text = f"{w.text()}\n{w.informativeText()}".strip()
        yes = [b for b in w.buttons() if OPT.get("yes") and b.text().replace("&", "") == OPT["yes"]]
        say(("QUESTION " if yes else "END ") + text); w.grab().save(f"{OUT}/{'question' if yes else 'end'}.png")
        if yes: S["asked"] += text; yes[0].click()
        else: S["end"] += text; d.grab().save(f"{OUT}/window.png"); QTimer.singleShot(1000, app.quit)
t = QTimer(); t.timeout.connect(tick); t.start(200)
QTimer.singleShot(1000, lambda: (say("click " + d.up_btn.text()), d.up_btn.click()))
QTimer.singleShot(int(float(OPT.get("minutes", 8)) * 60000), lambda: (say("TIMEOUT"), app.quit()))
app.exec_(); tick()
bad = [x for x in OPT.get("expect", "").split("||") if x and x not in S["end"]]
if OPT.get("ask", "") not in S["asked"] or (OPT.get("yes") and not S["asked"]): bad.append("the question: " + OPT.get("ask", OPT.get("yes", "")))
print("::group::What the user saw at the end"); print(S["end"] or "NOTHING"); print("::endgroup::")
if bad: print(f"::error::missing: {bad}")
sys.stdout.flush(); os._exit(1 if bad or not S["end"] else 0)
