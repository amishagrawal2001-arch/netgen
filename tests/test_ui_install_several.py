"""Netgen AI and telemetry on several servers from one window: what each
server has is said before anything is installed, the installs run side by
side, and each one can be cancelled alone. "also allow user to install
multiple server from the same window"."""
import textwrap

import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402
from tests.test_ui_ai_window import BEFORE  # noqa: E402
from tests.test_ui_install_cancel import CANCEL  # noqa: E402

# TG 0 has nothing, TG 1 has Netgen AI, TG 2 has Ollama without a model, TG 3 runs 0.5.433, TG 4 is off.
SERVERS = '''
from widgets.tool_install_dialog import InstallWatch
InstallWatch.EVERY = 100
TOOL, MODEL, CHECKS = ("/api/admin/install_tool/ollama", "/api/admin/install_tool/model",
                       "/api/admin/install_checks/ollama")
def has(server, ollama, *models):
    server.answers["/api/ai/status"] = {"answers": bool(models), "text": "x", "cloud": {"key": False},
        "local": {"running": ollama, "version": "1", "models": list(models), "model": models[0] if models else ""}}
def starts(server):
    def begin(_h):
        server.answers[TOOL + "/log"] = runs("[INFO] Downloads\\n", then="model"); return {"started": True}
    return begin
while len(SERVERS) < 4:
    SERVERS.append(Server())
S, T, U, V = SERVERS
for one in SERVERS:
    one.answers.update({CHECKS: {"can_start": True, "summary": "It can start.", "checks": []}, TOOL: starts(one),
                        TOOL + "/log": {"running": False, "log": ""}, MODEL + "/log": {"running": False, "log": ""}})
has(S, False); has(T, True, "llama3.2:latest", "llama3.1:8b"); has(U, True); has(V, True)
del V.answers[MODEL + "/log"]
V.answers["/api/health"] = {"status": "ok", "netgen_version": "0.5.433", "running_version": "0.5.433"}
OFF = "http://127.0.0.1:9"
def asked(server, path=TOOL):
    return len([1 for m, p, _b in server.asked if (m, p) == ("POST", path)])
def model_comes(server, percent):
    server.answers[MODEL + "/log"] = runs(f"[INFO]   {percent}% of 2019 MB\\n")
    server.answers[TOOL + "/log"] = ended("OLLAMA-RESULT ok reason=\\n", return_code=0, cancelled=False, then="model")
def model_ends(server, code=0, log="[OK] It answers. Netgen AI can use it.\\nMODEL-RESULT ok reason=\\n"):
    server.answers[MODEL + "/log"] = ended(log, return_code=code, cancelled=False)
'''
OPEN = '''
w.server_interfaces = [{"tg_id": n, "address": u, "online": True}
                       for n, u in enumerate([S.url, T.url, U.url, V.url, OFF][:COUNT])]
def chips():
    return [b for b in w.statusBar().findChildren(QPushButton) if b.isVisible() and "Netgen AI" in b.text()]
def lines():
    return [d.list.topLevelItem(n).text(2) for n in range(d.list.topLevelItemCount())]
def boxes():
    """None: it can't be ticked"""
    return [None if d.list.topLevelItem(n).data(0, Qt.CheckStateRole) is None else
            d.list.topLevelItem(n).checkState(0) == Qt.Checked for n in range(d.list.topLevelItemCount())]
def tick(n, on=True):
    d.list.topLevelItem(n).setCheckState(0, Qt.Checked if on else Qt.Unchecked)
def open_it():
    global d
    install_menu()["Install Netgen AI..."].trigger(); d = install()
    wait(lambda: all(p.step for p in d.pages)); return d
open_it()
'''


def several(code, count=5, older=1):
    """older: 2 for a TG 2 that is as old as TG 3"""
    more = "del U.answers[MODEL + '/log']; U.answers['/api/health'] = V.answers['/api/health']\n" if older > 1 else ""
    return run_client("from widgets.ai_window import open_for\n" + CANCEL + OPEN.replace("COUNT", str(count)) +
                      textwrap.dedent(code), before=BEFORE + CANCEL + SERVERS + more)


def test_the_window_says_what_each_server_has_and_installs_on_the_ticked_ones():
    out = several('''
    first = [lines(), boxes(), d.go.text(), d.go.isEnabled()]
    asked_checks = [len([1 for _m, p, _b in s.asked if p == CHECKS]) for s in (S, T, U, V)]
    tick(2); wait(lambda: d.go.isEnabled() and "2" in d.go.text()); two = [d.go.text(), lines()[2]]
    d.go.click(); wait(lambda: asked(S) and asked(U)); wait(lambda: lines()[0] == lines()[2] == "Installing…")
    runs_ = [boxes(), d.go.isEnabled(), asked(T), asked(V)]
    model_comes(S, 35); wait(lambda: "35 %" in lines()[0]); far = lines()
    has(S, True, "llama3.2:latest"); has(U, True, "llama3.2:latest")
    model_comes(U, 90); model_ends(S); wait(lambda: lines()[0] == "Installed"); one = lines()
    model_ends(U); wait(lambda: lines()[2] == "Installed")
    say(first=first, checks=asked_checks, two=two, runs=runs_, far=far, one=one, end=d.status.text(), go=d.go.text(),
        installed=[p.installed for p in d.pages], messages=BOXES, waited=in_window(),
        about=" ".join(l.text() for l in d.findChildren(QLabel) if l.isVisible()))
    ''')
    lines, boxes, go, on = out["first"]
    assert lines == ["Ready to install", "Installed: llama3.2, llama3.1:8b", "Its language model is missing", "Older netgen, upgrade it first",
                     "Does not answer"]
    assert boxes == [True, None, False, None, False] and go == "Install" and on
    assert out["checks"] == [1, 0, 0, 0], "only what is wanted is checked"
    assert out["two"] == ["Install on 2 Servers", "Ready to install"]
    assert out["runs"] == [[None, None, None, None, False], False, 0, 0]
    assert out["far"][0] == "Installing: 35 %" and out["far"][2] == "Installing…"
    assert out["one"][0] == "Installed" and out["one"][2].startswith("Installing")
    assert "installed and answers" in out["end"] and out["go"] == "Open Netgen AI"
    assert out["installed"] == [True, False, True, False, False]
    assert out["messages"] == [] and out["waited"] == []


def test_what_is_there_already_is_named_and_an_older_server_is_upgraded_first():
    out = several('''
    d.show_server(T.url); other = d.go.text(); tick(0, False); there = [d.status.text(), d.go.text()]
    d.show_server(V.url); old = [d.status.text(), d.go.text(), d.go.isEnabled()]
    d.go.click(); wait(lambda: getattr(w, "_install_window", None) and w._install_window.isVisible())
    up = w._install_window; seen = [up.tabs.currentIndex(), up.up_server.currentText()]
    say(there=there, other=other, old=old, up=seen, same=[V.url, asked(V)], checks=[p for _m, p, _b in V.asked if p == CHECKS])
    ''')
    assert "language models llama3.2 and llama3.1:8b" in out["there"][0] and out["there"][1] == "Open Netgen AI"
    assert out["other"] == "Install on 1 Server", "the ticked one, which is not the one that is shown"
    assert "runs netgen 0.5.433" in out["old"][0] and out["old"][1:] == ["Upgrade This Server…", True]
    assert out["up"] == [0, out["same"][0]] and out["same"][1] == 0 and out["checks"] == []


def test_all_older_servers_go_to_the_upgrade_together():
    out = several('''
    d.show_server(U.url); there = [d.go.text(), d.pages[2].again.text()]; tick(0, False); there += [d.go.text()]
    d.go.click(); wait(lambda: getattr(w, "_install_window", None) and w._install_window.isVisible())
    up = w._install_window; say(there=there, up=[up.up_server.currentText(), up.up_btn.text()], want=f"{U.url}, {V.url}")
    ''', older=2)
    assert out["there"] == ["Install on 1 Server", "Upgrade These 2 Servers…", "Upgrade These 2 Servers…"]
    assert out["up"] == [out["want"], "Upgrade 2 Servers"]


def test_back_from_the_upgrade_the_server_is_asked_again():
    out = several('''
    V.answers[MODEL + "/log"] = {"running": False, "log": ""}
    d.pages[3].looked -= 10; app.sendEvent(d, QEvent(QEvent.WindowActivate))
    wait(lambda: d.pages[3].step == "later"); say(line=lines()[3], box=boxes()[3])
    ''')
    assert out["line"] == "Its language model is missing" and out["box"] is False


def test_select_all_takes_those_on_which_it_can_be_installed():
    out = several('''
    d.all_button.click(); wait(lambda: "2" in d.go.text() and d.go.isEnabled()); all_ = [boxes(), d.all_button.text()]
    again = d.pages[4].again; d.show_server(OFF); shown = [again.isVisible(), again.text(), d.go.text()]
    d.all_button.click(); say(all=all_, shown=shown, none=boxes(), text=d.all_button.text())
    ''')
    assert out["all"] == [[True, None, True, None, True], "Select None"]
    assert out["shown"] == [True, "Check Again", "Install on 2 Servers"]
    assert out["none"] == [False, None, False, None, False] and out["text"] == "Select All"


def test_only_the_shown_one_is_cancelled():
    out = several('''
    tick(2); wait(lambda: d.go.isEnabled() and "2" in d.go.text()); d.go.click()
    d.show_server(U.url); b = d.cancel_button; wait(lambda: b.isVisible() and b.isEnabled())
    def cancelled(_h):
        U.answers[TOOL + "/log"] = ended(then=""); return {"cancelling": ["ollama"]}
    U.answers[OLLAMA] = cancelled
    answer("Cancel Install"); b.click(); wait(lambda: lines()[2] == "Cancelled")
    say(asked=[asked(S, OLLAMA), asked(U, OLLAMA)], question=QUESTION[0], lines=lines(), go=d.go.text(), box=boxes()[2])
    ''')
    assert out["asked"] == [0, 1] and "TG 2" in out["question"]
    assert out["lines"][0] == "Installing…" and out["go"] == "Install Again…" and out["box"] is True


def test_behind_the_window_there_is_one_line_and_one_message_for_all():
    out = several('''
    tick(2); wait(lambda: d.go.isEnabled() and "2" in d.go.text()); d.go.click(); wait(lambda: lines()[2] == "Installing…")
    d.close_button.click(); wait(chips); both = [c.text() for c in chips()]
    model_comes(S, 40); wait(lambda: "40 %" in chips()[0].toolTip()); tip = chips()[0].toolTip()
    model_ends(S); wait(lambda: "1 of 2" in chips()[0].text())
    bar = w.statusBar().currentMessage(); early = [b.text() for b in w.findChildren(QMessageBox) if b.isVisible()]
    U.answers[TOOL + "/log"] = ended("OLLAMA-RESULT failed reason=The disk is full.\\n", return_code=1, cancelled=False)
    wait(lambda: any(b.isVisible() for b in w.findChildren(QMessageBox))); box = note()
    told = [box.text(), box.informativeText(), [b.text() for b in box.buttons()]]; left = len(chips())
    button(box, "Try Again").click(); d = install(); wait(lambda: d.page.step)
    say(both=both, tip=tip, bar=bar, early=early, told=told, left=left, shown=d.server == U.url, box=boxes()[2])
    ''')
    assert out["both"] == ["Installing Netgen AI: 0 of 2 servers ready"]
    assert "TG 0" in out["tip"] and "language model 40 %" in out["tip"] and "installing" in out["tip"]
    assert "installed and answers" in out["bar"] and out["early"] == []
    text, more, buttons = out["told"]
    assert text == "Netgen AI: installed on 1 of 2 servers." and "The disk is full." in more and "TG 0" in more
    assert "Try Again…" in buttons and out["left"] == 0
    assert out["shown"] and out["box"] is True


def test_the_window_opened_again_shows_all_that_run():
    out = several('''
    tick(2); wait(lambda: d.go.isEnabled() and "2" in d.go.text()); d.go.click(); wait(lambda: lines()[2] == "Installing…")
    d.close_button.click(); wait(chips); chips()[0].click(); d = install()
    wait(lambda: all(p.step or p.working for p in d.pages)); wait(lambda: lines()[0] == lines()[2] == "Installing…")
    wait(lambda: "Downloads" in d.pages[2].log.toPlainText())
    w.server_interfaces.append({"tg_id": 5, "address": T.url + "/x", "online": True})
    install_menu()["Install Netgen AI..."].trigger()
    say(lines=lines(), chips=len(chips()), log=d.pages[2].log.toPlainText(), rows=len(lines()), same=install() is d)
    ''')
    assert out["chips"] == 0 and "Downloads" in out["log"] and out["rows"] == 6 and out["same"]


def test_one_server_needs_no_list():
    out = several('''
    say(shown=[d.list.isVisible(), d.all_button.isVisible()], go=d.go.text(), height=d.height(),
        where=d.where.text())
    ''', count=1)
    assert out["shown"] == [False, False] and out["go"] == "Install" and "Server:" in out["where"]


def test_an_older_server_whose_download_stands_still_says_what_to_do():
    """Seen on 31 December: "0% of 2019 MB" for half an hour, and nothing to press"""
    out = several('''
    d.reject(); V.answers[TOOL + "/log"] = {"running": True, "return_code": None, "log": "[INFO]   0% of 2019 MB\\n"}
    import widgets.tool_install_dialog as t; t.STILL = .5
    install_menu()["Install Netgen AI..."].trigger(); d = install(); d.show_server(V.url)
    wait(lambda: "Nothing new" in d.status.text()); b = d.cancel_button
    say(says=d.status.text(), button=[b.isVisible(), b.isEnabled()], line=lines()[3])
    ''')
    assert "waits very long" in out["says"] and "You can upgrade the server now" in out["says"]
    assert out["button"] == [True, False] and out["line"] == "Installing: 0 %"
