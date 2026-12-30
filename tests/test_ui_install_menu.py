"""The Install menu, and the window About Netgen Client."""
import re

import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

FAKE = """
from utils import client_update as cu
class How(cu.Installed):
    newer, fails, slow, got, package = True, "", 0, [], "x"
    def look(self):
        if self.fails: raise cu.UpdateError(self.fails)
        return cu.Newest("9.9", self.newer, "There is a newer version." if self.newer else "You have the newest version.",
                         "1 Dec 2026", "https://example.org/v9.9", self.newer and self.package)
    def prepare(self, newest, progress=None, should_stop=None):
        for n in range(10):
            progress((n + 1) * 1024 ** 2, 10 * 1024 ** 2); time.sleep(self.slow)
        self.got.append("prepared"); return "package"
    def install(self, package): self.got.append("installed " + package)
    def forget(self, package): self.got.append("forgot " + package)
    def start(self): self.got.append("started")
cu.installed = lambda: How("/opt/me")
def menu(name): return next(a.menu() for a in w.menuBar().actions() if a.text().replace("&", "") == name)
def entries(name): return [a.text() for a in menu(name).actions() if a.text()]
def about():
    next(a for a in menu("Install").actions() if "About" in a.text()).trigger()
    d = w._about_window; wait(lambda: d._work is None); pump(.1); return d
def cut(d):
    return [l.text()[:30] for l in d.findChildren(QLabel) if l.isVisible() and l.height() < l.heightForWidth(l.width())] + [
        b.text() for b in d.findChildren(QPushButton) if b.isVisible() and b.width() < b.sizeHint().width()]
"""


def test_the_menus():
    out = run_client(FAKE + """
say(bar=[a.text().replace("&", "") for a in w.menuBar().actions()], install=entries("Install"), help=entries("Help"),
    roles=[a.menuRole() == QAction.NoRole for a in menu("Install").actions() if "About" in a.text()])
next(a for a in menu("Install").actions() if "Server" in a.text()).trigger(); pump(.3)
say(opened=w._install_window.isVisible())
""")
    assert out["bar"][-3:] == ["Tools", "Install", "Help"]
    assert out["install"] == ["Install / Upgrade Server...", "Install Telemetry...", "Install Netgen AI...",
                              "About Netgen Client..."]
    assert not [entry for entry in out["help"] if "Server" in entry or "About" in entry]
    assert out["roles"] == [True] and out["opened"]


def test_about_says_what_there_is():
    out = run_client(FAKE + """
def words(d): return [l.text() for l in d.findChildren(QLabel) if l.isVisible()]
d = about(); say(all=words(d), can=d.update_button.isEnabled(), page=d.page.isVisible(), cut=cut(d))
How.package = None; d.again.click(); wait(lambda: d._work is None); say(by_hand=[d.update_button.isEnabled(), d.page.isVisible()])
How.newer = False; d.again.click(); wait(lambda: d._work is None); pump(.1)
say(same=words(d), can_not=d.update_button.isEnabled(), no_page=d.page.isVisible())
How.fails = "Can't reach GitHub from this computer. " * 6; d.again.click(); wait(lambda: d._work is None); pump(.1)
say(away=[d.published.text(), d.said.text()], nor=d.update_button.isEnabled(), page2=d.page.isVisible(), cut2=cut(d))
d.close(); How.fails = ""; say(once=about() is d, looks_again=d.said.text())
""")
    from utils.client_update import running_version
    # Nothing of folders, branches and commits.
    versions = ["Netgen Client", "Version:", running_version(), "Newest version:", "9.9, published 1 Dec 2026"]
    assert out["all"][:-1] == out["same"][:-1] == versions
    assert re.match(r"There is a newer version. Checked at \d\d:\d\d.\n\nThe servers are not changed", out["all"][-1])
    assert out["by_hand"] == [False, True] and not out["no_page"]
    assert out["can"] and out["page"] and out["cut"] == out["cut2"] == []
    assert not out["can_not"] and not out["nor"] and not out["page2"]
    same = r"You have the newest version. Checked at \d\d:\d\d.$"
    assert re.match(same, out["same"][-1])
    assert "Can't reach" in out["away"][0] and out["away"][1] == ""
    assert out["once"] and re.match(same, out["looks_again"])


def test_update_and_restart():
    out = run_client(FAKE + """
d = about(); w._ask_about_unsaved = lambda: False
d.update_button.click(); wait(lambda: d._work is None); pump(.2)
say(stays=[w.isVisible(), cu.wanted is None, d.said.text()], first=list(How.got)); How.got.clear()
# A flow has to be stopped first, and then the user stays.
w._ask_about_unsaved = lambda: True; real = w.end_blast_flows_to_quit; w.end_blast_flows_to_quit = lambda: False
d.update_button.click(); wait(lambda: d._work is None); pump(.2)
say(waits=cu.wanted is not None); cu.give_up(); say(late=[cu.wanted is None] + How.got); How.got.clear()
w.end_blast_flows_to_quit = real
QTimer.singleShot(0, d.update_button.click); app.exec_()
say(wanted=cu.wanted is not None, before=list(How.got))
from widgets.about_dialog import update_and_restart
update_and_restart(cu.wanted); say(done=How.got, hidden=not w.isVisible(), no_more=cu.wanted is None)
def bad(self, package): raise cu.UpdateError("The disk is full.")
How.install = bad; How.got.clear(); BOXES.clear()
update_and_restart(cu.Update(How("/x"), cu.Newest("9.9", True), "package")); say(failed=How.got, box=BOXES[-1][2])
""")
    assert out["stays"] == [True, True, "Not updated: the client was not closed."]
    assert out["first"] == ["prepared", "forgot package"]
    assert out["waits"] and out["late"] == [True, "prepared", "forgot package"]
    assert out["wanted"] and out["before"] == ["prepared"]
    assert out["done"] == ["prepared", "installed package", "started"] and out["hidden"] and out["no_more"]
    assert out["failed"] == ["started"] and "The disk is full." in out["box"] and "former version" in out["box"]


def test_closing_the_window_stops_the_download():
    out = run_client(FAKE + """
How.slow = .08; d = about(); d.update_button.click(); pump(.3)
say(bar=d.bar.isVisible(), size=d.bar.maximum(), busy=not d.update_button.isEnabled() and not d.again.isEnabled())
thread = d._work; d.close(); say(stopped=thread.stopped); wait(thread.isFinished); pump(.2)
say(got=list(How.got), wanted=cu.wanted is None, open=w.isVisible())
d = about(); d.update_button.click(); pump(.3); How.got.clear(); w._ask_about_unsaved = lambda: True
QTimer.singleShot(0, w.close); t0 = time.monotonic(); app.exec_(); say(quit=How.got, took=time.monotonic() - t0)
""")
    assert out["bar"] and out["size"] == 10 * 1024 and out["busy"] and out["stopped"]
    assert out["got"] == ["prepared", "forgot package"] and out["wanted"] and out["open"]
    assert out["quit"] == ["prepared", "forgot package"] and out["took"] < 4
