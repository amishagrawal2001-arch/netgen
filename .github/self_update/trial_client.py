"""Takes the place of run_tgen_client.py in the OLDER package of this trial.
It holds the same modules, opens the real About window with a stand-in for the
newest release (the file that was just built), presses Update and Restart and
notes what happens. The client itself and its license window are not started."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import traceback

from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QApplication, QMainWindow, QMessageBox

from traffic_client.main import TrafficGeneratorClient  # noqa: F401 - what the package holds
from utils import client_update as cu
from utils import server_release as sr

out = {}


def update():
    new = os.environ["TRIAL_NEW"]
    data = open(new, "rb").read()
    how = cu.installed()
    name = f"Netgen-Client-0.5.433{how.after}"
    sr.ask_github = lambda *_a: {
        "tag_name": "v0.5.433", "published_at": "2026-12-29T08:00:00Z", "assets": [{
            "name": name, "size": len(data), "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            "browser_download_url": f"{sr.DOWNLOAD_ROOT}/v0.5.433/{name}"}]}

    def download(release, target, progress, _stop):
        shutil.copyfile(new, target)
        progress(release.size, release.size)
    sr.download = download
    started, popen = [], subprocess.Popen

    def note(*a, **k):
        started.append(popen(*a, **k))
        return started[-1]
    subprocess.Popen = note
    QMessageBox.warning = lambda *a: out.update(box=a[2])

    app = QApplication(sys.argv)

    class Owner(QMainWindow):
        def closeEvent(self, event):
            event.accept()
            app.quit()
    owner = Owner()
    owner.show()
    from widgets.about_dialog import AboutDialog, update_and_restart
    d = AboutDialog(owner)
    d.show()

    def wait():
        while d._work is not None:
            app.processEvents()
            time.sleep(.02)
    wait()
    out.update(kind=type(how).__name__, version=d.version.text(), place=d.place.text(),
               there=d.on_github.text(), offered=d.update_button.isEnabled(), first=d.said.text())
    d.grab().save(os.environ["TRIAL_OUT"] + ".png")
    t = time.monotonic()

    def press():
        d.update_button.click()
        wait()
        app.processEvents()
        out["prepared_s"] = round(time.monotonic() - t, 1)
        if cu.wanted is None:
            app.quit()
    QTimer.singleShot(0, press)
    app.exec_()
    out.update(said=d.said.text(), wanted=cu.wanted is not None)
    if cu.wanted:
        t = time.monotonic()
        update_and_restart(cu.wanted)
        out["replaced_s"] = round(time.monotonic() - t, 1)
        out["new_args"] = started[-1].args
        out["new_exit"] = started[-1].wait(240)


def main():
    mode = os.environ.get("TRIAL_RUN")
    if not mode:
        return print("netgen-client", cu.running_version()) if sys.stdout else None
    try:
        if mode == "update":
            update()
        else:
            cu.client_started()
            time.sleep(8)
    except BaseException:  # noqa: BLE001 - it has no console on Windows
        out["error"] = traceback.format_exc()
    with open(os.environ["TRIAL_OUT"], "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)


if __name__ == "__main__":
    main()
