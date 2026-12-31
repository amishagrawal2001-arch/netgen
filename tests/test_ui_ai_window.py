"""The window of Netgen AI: one for the whole client, reached from everywhere,
and it never stops the client while a server is slow. It says in plain words
who answers, or why nobody does. No AI model runs here, all answers are made
up."""
import json
import re
import textwrap

import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402
from utils.local_time import local_time

BEFORE = '''
S = SERVERS[0]
READY = {"answers": True, "text": "The AI of this server answers, model m:latest.",
         "local": {"running": True, "version": "1", "models": ["m:latest"], "model": "m:latest"},
         "cloud": {"key": False, "address": "https://api.openai.com/v1", "models": [], "model": ""}}
S.answers["/api/ai/status"] = READY
S.answers["/api/device/database/devices"] = {"count": 2, "devices": [
    {"device_id": "id-1", "device_name": "leaf-1"}, {"device_id": "id-2", "device_name": "spine-1"}]}
def lines(*pieces, **end):
    said = [{"text": p} for p in pieces]
    said.append({"done": True, "response": "".join(pieces), "model": "m:latest", "source": "local_llm",
                 "answered": True, "looked_at": ["the devices"], "note": "", **end})
    return b"".join(json.dumps(x).encode() + b"\\n" for x in said)
def late(answer, seconds=1.2):
    def said(_h):
        time.sleep(seconds); return answer
    return said
def sent(path):
    return [body for _m, p, body in S.asked if p == path]
def button(d, text):
    return [b for b in d.findChildren(QPushButton) if text in b.text()][0]
def install_menu():
    bar, = [a.menu() for a in w.menuBar().actions() if a.text().replace("&", "") == "Install"]
    return {a.text(): a for a in bar.actions() if a.text()}
def install():
    """The window of the install. It does not stop the client."""
    assert wait(lambda: w.__dict__.get("_tool_installs")) and app.activeModalWidget() is None
    return w._tool_installs["ollama"]
def note():
    """What the client says when it ended"""
    box, = [b for b in w.findChildren(QMessageBox) if b.isVisible()]
    return box
def in_window():
    return [c for c in IN_WINDOW if "/api/ai/" in c]
def click(b):
    "Did the window go on at once?"
    start = time.monotonic(); b.click()
    return time.monotonic() - start < .5
'''


def run(code, before=""):
    return run_client("from widgets.ai_window import open_for\n" + textwrap.dedent(code),
                      before=BEFORE + textwrap.dedent(before))


# --------------------------------------------------------------- to the window

def test_the_button_is_in_every_tab_and_opens_one_window():
    out = run('''
    seen = []
    tabs = w.ai_button.parentWidget()
    for n in range(tabs.count()):
        tabs.setCurrentIndex(n); pump(.05); seen.append(w.ai_button.isVisible())
    for _ in range(2):
        w.ai_button.click(); pump(.2)
    a = w._ai_window
    wait(lambda: a.who.text())
    windows = [x for x in app.topLevelWidgets() if type(x).__name__ == "AiWindow"]
    say(seen=seen, windows=len(windows), visible=a.isVisible(), modal=a.isModal(), who=a.who.text(),
        line=a.no_ai.isVisible(), boxes=BOXES, waited=in_window(),
        installs=[p for m, p, _b in S.asked if m == "POST" and "install" in p])
    ''')
    assert len(out["seen"]) >= 5 and all(out["seen"])
    assert out["windows"] == 1 and out["visible"] and not out["modal"] and not out["line"]
    assert out["who"] == "The AI of this server answers, model m:latest."
    # The button opens the window, it installs nothing.
    assert out["boxes"] == [] and out["waited"] == [] and out["installs"] == []


def test_each_entry_of_the_menu_shows_its_tab():
    out = run('''
    shown = {}
    for action in w.ai_menu.actions():
        if action.text() and "Settings" not in action.text():
            action.trigger(); pump(.05)
            shown[action.text()] = w._ai_window.tabs.tabText(w._ai_window.tabs.currentIndex())
    say(shown=shown, boxes=BOXES, installs=list(install_menu()))
    ''')
    assert {k.replace("&", ""): v.split(" ", 1)[1] for k, v in out["shown"].items()} == {
        "Chat...": "Chat", "Troubleshooting...": "Troubleshooting", "Test Plans...": "Test Plans",
        "Run Tests...": "Run Tests", "Code Generator...": "Code Generator"}
    assert out["boxes"] == [] and "Install Netgen AI..." in out["installs"]


def test_a_device_of_the_devices_tab_is_what_the_questions_are_about():
    out = run('''
    S.answers["/api/ai/chat"] = lines("Up.")
    a = open_for(w, "chat", "id-2", S.url, "spine-1")
    wait(lambda: a.chat.device.count() == 3)
    before = [a.chat.device.currentText(), a.diagnosis.device.device()]
    a.chat.input.setPlainText("Is it up?"); a.chat.button.click()
    wait(lambda: a.chat.turns)
    # A device that this server does not know (yet) is still named.
    open_for(w, "troubleshooting", "id-9", S.url, "new-one")
    say(before=before, asked=sent("/api/ai/chat")[0]["context"], other=a.diagnosis.device.currentText())
    ''')
    assert out["before"] == ["spine-1", "id-2"] and out["asked"] == {"device_id": "id-2"}
    assert out["other"] == "new-one"


def test_closed_and_opened_again_the_talk_is_still_there():
    out = run('''
    S.answers["/api/ai/chat"] = lines("First ", "answer.")
    a = open_for(w); a.chat.ask("one"); wait(lambda: a.chat.turns)
    a.close(); pump(.1); hidden = a.isVisible(); b = open_for(w); same = a is b
    b.chat.ask("two"); wait(lambda: len(b.chat.turns) == 4)
    text = b.chat.view.toPlainText()
    b.chat.new.click(); pump(.05)
    say(hidden=hidden, same=same, history=sent("/api/ai/chat")[1]["history"], text=text,
        after=b.chat.view.toPlainText(), turns=b.chat.turns)
    ''')
    assert not out["hidden"] and out["same"]
    assert out["history"] == [{"role": "user", "content": "one"}, {"role": "assistant", "content": "First answer."}]
    assert "one" in out["text"] and "two" in out["text"] and "m:latest" in out["text"]
    assert "two" not in out["after"] and out["turns"] == []


# ------------------------------------------------------- slow servers, no servers

def test_a_slow_server_never_stops_the_client():
    out = run('''
    plan = {"title": "T", "overview": "o", "test_cases": [{"name": "c", "steps": ["s"], "expected_result": "e"}]}
    for path, said in {"chat": {"response": "Yes.", "model": "m"},
                       "troubleshoot": {"root_cause": "The port is down", "device_id": "id-1", "state": "x"},
                       "test/plan/generate": {"test_plan": plan, "model": "m"},
                       "pytest/execute-devices": {"tests": [{"name": "t", "outcome": "passed"}],
                                                  "summary": {"passed": 1}},
                       "code/generate": {"code": "print(1)", "problems": [], "model": "m"}}.items():
        S.answers["/api/ai/" + path] = late(said)
    a = open_for(w); pump(.3); BOXES.clear()
    a.chat.input.setPlainText("hi"); a.diagnosis.device.setEditText("leaf-1")
    a.plan.wanted.setPlainText("BGP is up"); a.tests.script.setPlainText("def test_a(): pass")
    a.code.task.setPlainText("print one")
    buttons = [a.chat.button, a.diagnosis.button, a.plan.make, a.tests.run, a.code.button]
    went_on = [click(b) for b in buttons]
    again = [b.isEnabled() for b in buttons[1:]] + [a.chat.button.text()]
    wait(lambda: all(b.isEnabled() for b in buttons) and a.chat.button.text() == "Send")
    say(went_on=went_on, again=again, chat=a.chat.view.toPlainText(), diagnosis=a.diagnosis.view.toPlainText(),
        plan=a.plan.view.toPlainText(), tests=a.tests.view.toPlainText(), code=a.code.code.toPlainText(),
        waited=in_window(), boxes=BOXES)
    ''')
    assert out["went_on"] == [True] * 5 and out["again"] == [False] * 4 + ["Stop"]
    assert "Yes." in out["chat"] and "The port is down" in out["diagnosis"] and "1 passed" in out["tests"]
    assert out["plan"].startswith("T") and out["code"] == "print(1)\n"
    assert out["waited"] == [] and out["boxes"] == []


def test_stop_keeps_what_came_and_nothing_comes_later():
    out = run('''
    S.answers["/api/ai/chat"] = late({"response": "too late", "model": "m"}, .8)
    a = open_for(w); a.chat.ask("hi"); pump(.2); a.chat.button.click(); pump(1.2)
    say(text=a.chat.view.toPlainText(), button=a.chat.button.text(), turns=a.chat.turns)
    ''')
    assert "Stopped." in out["text"] and "too late" not in out["text"]
    assert out["button"] == "Send" and out["turns"] == []


@pytest.mark.parametrize("answer, words", [
    ('(503, {"error": "This server has no AI yet."})', "This server has no AI yet."),
    ('(404, {})', "Update the server"),
    ('(401, {"error": "Unauthorized"})', "og"),     # to log in, or a login
    ('(500, {"error": "That did not work: x"})', "That did not work: x"),
    ('{"response": "  "}', "empty answer"),
    ('b"{\\"text\\": \\"Half\\"}\\n"', "cut before")])
def test_why_there_is_no_answer(answer, words):
    out = run(f'''
    S.answers["/api/ai/chat"] = {answer}
    a = open_for(w); a.chat.ask("hi"); wait(lambda: not a.chat.worker)
    say(text=a.chat.view.toPlainText())
    ''')
    assert "❌" in out["text"] and words in out["text"], out["text"]


def test_without_a_server_each_tab_says_so():
    out = run('''
    w.server_tree.setCurrentItem(w.server_tree.topLevelItem(0)); pump(.2)
    w.remove_selected_server(); pump(.2); BOXES.clear()
    a = open_for(w); before = len(S.asked)
    a.chat.ask("hi"); a.diagnosis.device.setEditText("d"); a.diagnosis.start()
    a.plan.wanted.setPlainText("x"); a.plan.start()
    a.tests.script.setPlainText("x"); a.tests.start(); a.code.task.setPlainText("x"); a.code.start()
    pump(.2)
    say(line=a.no_ai.isVisible(), told=[a.no_ai.text.text(), a.chat.view.toPlainText(),
        a.diagnosis.view.toPlainText(), a.plan.note.text(), a.tests.note.text(), a.code.note.text()],
        buttons=[a.no_ai.install.isVisible()], asked=[p for _m, p, _b in S.asked[before:] if "/ai/" in p], boxes=BOXES)
    ''')
    assert out["line"] and all("There is no server yet. Add one:" in text for text in out["told"]), out["told"]
    assert out["asked"] == [] and out["boxes"] == [] and out["buttons"] == [False]


# --------------------------------------------------------------- no AI there

@pytest.mark.parametrize("status, says, install, settings", [
    ({"answers": False, "text": "This server has no AI yet, so nobody answers here.",
      "local": {"running": False, "models": []}}, "no AI yet", True, "Use a Cloud AI…"),
    ({"answers": False, "text": "The AI of this server has no language model yet.",
      "local": {"running": True, "models": []}}, "no language model", True, "Use a Cloud AI…"),
    (None, "too old to install one", False, "Use a Cloud AI…")])
def test_the_line_that_says_nobody_answers(status, says, install, settings):
    out = run(f'''
    S.answers["/api/ai/status"] = {status!r} or (404, {{"error": "Not Found"}})
    S.answers["/api/admin/deps"] = {{"packages": [{{"name": "Ollama", "installed": False}}]}}
    a = open_for(w); wait(lambda: a.no_ai.isVisible())
    say(text=a.no_ai.text.text(), install=a.no_ai.install.isVisible(), settings=a.no_ai.settings.text(),
        who=a.who.text())
    ''')
    assert says in out["text"] and out["install"] is install and out["settings"] == settings and out["who"] == ""


def test_an_older_server_that_answers_is_said_to_know_little():
    """A new client with a server that was not upgraded: the answers are general, and nothing said why"""
    out = run('''
    S.answers["/api/ai/status"] = (404, {"error": "Not Found"})
    S.answers["/api/admin/deps"] = {"packages": [{"name": "Ollama", "installed": True}]}
    a = open_for(w); wait(lambda: a.no_ai.isVisible()); old = a.no_ai.text.text()
    buttons = [a.no_ai.install.isVisible(), a.no_ai.settings.isVisible()]
    from utils import ai_server
    there = ai_server.own(a.server()).installed
    S.answers["/api/ai/status"] = READY; a.no_ai.look(); wait(lambda: not a.no_ai.isVisible())
    say(old=old, buttons=buttons, there=there, after=a.no_ai.isVisible(), who=a.who.text())
    ''')
    assert "older than this client" in out["old"] and "Upgrade running server" in out["old"]
    assert out["buttons"] == [False, False] and out["there"] is True and not out["after"] and out["who"]


def test_the_install_starts_only_after_a_click_and_on_the_chosen_server():
    out = run('''
    from widgets.ai_install_dialog import AiInstallDialog
    S.answers["/api/ai/status"] = {"answers": False, "text": "none", "local": {"running": False, "models": []}}
    seen = {}
    def look():
        d = install()
        wait(lambda: any("/install_checks/" in p for _m, p, _b in S.asked)); pump(.2)
        seen.update(title=d.windowTitle(), text=" ".join(l.text() for l in d.findChildren(QLabel)),
                    started=[p for m, p, _b in S.asked if m == "POST"])
        d.reject()
    install_menu()["Install Netgen AI..."].trigger(); look()
    say(**seen, boxes=BOXES)
    ''')
    assert out["title"] == "Install Netgen AI" and "on the netgen server" in out["text"]
    assert [p for p in out["started"] if "install" in p] == [] and out["boxes"] == []


def test_the_install_from_the_first_check_to_the_open_window():
    out = run('''
    from widgets.ai_install_dialog import AiInstallDialog
    NONE = {"answers": False, "text": "none", "local": {"running": False, "models": []}}
    S.answers["/api/ai/status"] = NONE; TOOL = "/api/admin/install_tool/ollama"
    S.answers["/api/admin/install_checks/ollama"] = {"can_start": True, "summary": "It can start.", "checks": [
        {"name": "Internet", "state": "ok", "text": "There is one.", "fix": ""}]}
    S.answers[TOOL + "/log"] = {"running": False, "log": ""}
    def begin(_h):
        S.answers[TOOL + "/log"] = {"running": True, "log": "[INFO] Downloads\\n"}
        return {"started": True}
    S.answers[TOOL] = begin
    seen = {}
    def go():
        d = install()
        wait(lambda: d.go.isEnabled()); seen["ready"] = [d.go.text(), d.checks.text().count("There is one.")]
        seen["before"] = sent(TOOL); d.go.click(); assert wait(lambda: "Downloads" in d.log.toPlainText())
        S.answers["/api/ai/status"] = READY
        S.answers[TOOL + "/log"] = {"running": False, "return_code": 0, "log": "[INFO] Downloads\\n[OK] It answers. Netgen AI can use it.\\nOLLAMA-RESULT ok reason=\\n"}
        wait(lambda: d.installed); seen["end"] = [d.go.text(), d.status.text()]; d.go.click()
    install_menu()["Install Netgen AI..."].trigger(); go()
    wait(lambda: getattr(w, "_ai_window", None) and w._ai_window.who.text())
    say(**seen, started=len(sent(TOOL)), who=w._ai_window.who.text(), waited=in_window(), boxes=BOXES)
    ''')
    assert out["ready"] == ["Install", 1] and out["before"] == [] and out["started"] == 1
    assert out["end"][0] == "Open Netgen AI" and "installed and answers" in out["end"][1]
    assert out["who"].startswith("The AI of this server answers") and out["waited"] == [] and out["boxes"] == []


def test_a_server_that_did_not_ask_the_model_is_not_said_to_answer():
    """netgen up to 0.5.438 installs it, but asks it nothing"""
    out = run('''
    from widgets.ai_install_dialog import AiInstallDialog
    f = AiInstallDialog.done_text
    say(old=f("[OK] Ollama 1 answers on this server.\\n[OK] llama3.2 is here.\\nOLLAMA-RESULT ok reason=\\n"),
        new=f("[OK] It answers. Netgen AI can use it.\\nMODEL-RESULT ok reason=\\n"),
        gpu=f("[OK] It answers. Netgen AI can use it.\\n[INFO] It runs on the GPU (NVIDIA L40S).\\nMODEL-RESULT ok reason=\\n"))
    ''')
    assert out["old"] == "Netgen AI is installed." and out["new"] == "Netgen AI is installed and answers."
    assert out["gpu"] == "Netgen AI is installed and answers. It runs on the GPU (NVIDIA L40S)."


def test_an_install_whose_model_is_missing_does_not_say_that_it_answers():
    out = run('''
    from widgets.ai_install_dialog import AiInstallDialog
    why = "Ollama runs, but its language model llama3.2 could not be downloaded."
    S.answers["/api/ai/status"] = {"answers": False, "text": "none", "local": {"running": False, "models": []}}
    S.answers["/api/admin/install_checks/ollama"] = {"can_start": True, "summary": "", "checks": []}
    TOOL = "/api/admin/install_tool/ollama"; S.answers[TOOL + "/log"] = {"running": False, "log": ""}
    S.answers[TOOL] = {"started": True}
    seen = {}
    def go():
        d = install(); wait(lambda: d.go.isEnabled())
        S.answers[TOOL + "/log"] = {"running": False, "return_code": 0, "log": f"OLLAMA-RESULT ok reason={why}\\n"}
        d.go.click(); wait(lambda: d.installed); seen["end"] = d.status.text(); d.go.click()
    install_menu()["Install Netgen AI..."].trigger(); go()
    say(**seen, why=why, boxes=BOXES)
    ''')
    assert re.sub("<[^>]+>", "", out["end"]) == out["why"] and out["boxes"] == []


BEHIND = '''
from widgets.tool_install_dialog import InstallWatch
InstallWatch.EVERY = 100
NONE = {"answers": False, "text": "none", "local": {"running": False, "models": []}}
S.answers["/api/ai/status"] = NONE
S.answers["/api/admin/install_checks/ollama"] = {"can_start": True, "summary": "", "checks": []}
TOOL, MODEL = "/api/admin/install_tool/ollama", "/api/admin/install_tool/model"
S.answers[TOOL + "/log"] = {"running": False, "log": ""}
def begin(_h):
    S.answers[TOOL + "/log"] = {"running": True, "return_code": None, "log": "[INFO] Downloads\\n", "then": "model"}
    return {"started": True}
S.answers[TOOL] = begin
def chips():
    return [b.text() for b in w.statusBar().findChildren(QPushButton) if b.isVisible() and "Netgen AI" in b.text()]
def program_is_there(percent=35):
    S.answers[MODEL + "/log"] = {"running": True, "return_code": None, "log": f"[INFO]   {percent}% of 2019 MB\\n"}
    S.answers[TOOL + "/log"] = {"running": False, "return_code": 0, "log": "OLLAMA-RESULT ok reason=\\n", "then": "model"}
def model_ends(code, log):
    S.answers[MODEL + "/log"] = {"running": False, "return_code": code, "log": log}
'''


def behind(snippet):
    return run(BEHIND + textwrap.dedent(snippet))


def test_the_model_comes_in_the_background_and_the_user_is_told():
    """"otherwise the client is not usable": the window waited for 2 GB"""
    out = behind('''
    install_menu()["Install Netgen AI..."].trigger(); d = install()
    wait(lambda: d.go.isEnabled()); d.go.click(); wait(lambda: "Downloads" in d.log.toPlainText())
    says = d.status.text(); w.tab_widget.setCurrentIndex(1); usable = w.isEnabled() and app.activeModalWidget() is None
    d.close_button.click(); wait(chips); first = chips()
    program_is_there(); wait(lambda: "35" in "".join(chips())); then = chips()
    model_ends(0, "[OK] It answers. Netgen AI can use it.\\n[INFO] It runs on the GPU (NVIDIA L40S).\\nMODEL-RESULT ok reason=\\n")
    S.answers["/api/ai/status"] = READY
    wait(lambda: any(b.isVisible() for b in w.findChildren(QMessageBox))); box = note()
    told, modal, left = box.text(), box.isModal(), chips()
    names = [b.text() for b in box.buttons()]; button(box, "Open Netgen AI").click()
    wait(lambda: getattr(w, "_ai_window", None) and w._ai_window.who.text())
    say(says=says, usable=usable, first=first, then=then, told=told, modal=modal, left=left, names=names,
        who=w._ai_window.who.text(), posts=[p for m, p, _b in S.asked if m == "POST" and "install" in p])
    ''')
    assert "You can go on working" in out["says"] and out["usable"]
    assert out["first"][0].startswith("Installing Netgen AI on ") and out["then"][0].endswith(": language model 35 %")
    assert out["told"].endswith(": Netgen AI is installed and answers. It runs on the GPU (NVIDIA L40S).")
    assert not out["modal"] and out["left"] == [] and out["who"]
    assert out["posts"] == ["/api/admin/install_tool/ollama"], "the server goes on by itself"


def test_the_window_opened_again_shows_what_runs_now():
    out = behind('''
    S.answers[MODEL + "/log"] = {"running": False, "return_code": None, "log": ""}
    install_menu()["Install Netgen AI..."].trigger(); d = install()
    wait(lambda: d.go.isEnabled()); d.go.click(); wait(lambda: "Downloads" in d.log.toPlainText())
    d.close_button.click(); wait(chips)
    [b for b in w.statusBar().findChildren(QPushButton) if "Netgen AI" in b.text()][0].click()
    again = install(); wait(lambda: "Downloads" in again.log.toPlainText()); log = again.log.toPlainText()
    program_is_there(); wait(lambda: again.progress.value() == 35)
    say(new=again is not d, log=log, bar=again.progress.value(), chips=chips())
    ''')
    assert out["new"] and "Downloads" in out["log"] and out["bar"] == 35 and out["chips"] == []


def test_a_model_that_does_not_come_is_told_too():
    out = behind('''
    install_menu()["Install Netgen AI..."].trigger(); d = install()
    wait(lambda: d.go.isEnabled()); d.go.click(); wait(lambda: "Downloads" in d.log.toPlainText())
    d.close_button.click(); program_is_there(0); wait(lambda: " 0 %" in "".join(chips()))
    model_ends(1, "MODEL-RESULT failed reason=The download stands still.\\n")
    S.answers[TOOL + "/log"]["then"] = ""
    wait(lambda: any(b.isVisible() for b in w.findChildren(QMessageBox))); box = note(); told = box.text()
    button(box, "Try Again").click(); d = install(); wait(lambda: d.go.isEnabled())
    say(told=told, left=chips(), again=d.go.text())
    ''')
    assert out["told"].endswith(": The download stands still.") and out["left"] == [] and out["again"] == "Install"


def test_the_open_window_goes_on_with_the_model():
    out = behind('''
    install_menu()["Install Netgen AI..."].trigger(); d = install()
    wait(lambda: d.go.isEnabled()); d.go.click(); wait(lambda: "Downloads" in d.log.toPlainText())
    program_is_there(); wait(lambda: d.progress.value() == 35); bar = [d.progress.maximum(), d.progress.value()]
    install_menu()["Install Netgen AI..."].trigger(); same = install() is d
    model_ends(0, "[OK] It answers. Netgen AI can use it.\\nMODEL-RESULT ok reason=\\n")
    wait(lambda: d.installed)
    say(bar=bar, same=same, end=d.status.text(), chips=chips(), log=d.log.toPlainText(),
        boxes=[b.text() for b in w.findChildren(QMessageBox)])
    ''')
    assert out["bar"] == [100, 35] and out["same"] and "installed and answers" in out["end"]
    assert out["chips"] == [] and out["boxes"] == [] and "Downloads" in out["log"] and "35%" in out["log"]


def test_the_ai_window_sees_an_install_that_somebody_else_started():
    out = behind('''
    program_is_there(80); w.show_ai_assistant(); a = w._ai_window
    wait(lambda: a.no_ai.isVisible() and chips()); line, name = a.no_ai.text.text(), a.no_ai.install.text()
    wait(lambda: "80" in chips()[0]); chip = chips()
    a.no_ai.install.click(); d = install(); wait(lambda: d.progress.value() == 80); while_open = chips()
    d.close_button.click(); wait(chips); S.answers["/api/ai/status"] = READY
    model_ends(0, "[OK] It answers. Netgen AI can use it.\\nMODEL-RESULT ok reason=\\n")
    wait(lambda: not a.no_ai.isVisible())
    say(line=line, name=name, chip=chip, while_open=while_open, after=a.no_ai.isVisible())
    ''')
    assert "language model is being downloaded in the background" in out["line"] and out["name"] == "Show"
    assert out["chip"][0].endswith(": language model 80 %") and out["while_open"] == [] and not out["after"]


def test_the_client_ends_while_an_install_runs():
    out = behind('''
    install_menu()["Install Netgen AI..."].trigger(); d = install()
    wait(lambda: d.go.isEnabled()); d.go.click(); wait(lambda: "Downloads" in d.log.toPlainText())
    w._quit_agreed = True; w.close(); pump(.5)
    say(open=[x.windowTitle() for x in app.topLevelWidgets() if x.isVisible() and x.windowTitle() == "Install Netgen AI"],
        timer=w._install_watch._timer.isActive())
    ''')
    assert out["open"] == [] and out["timer"] is False


def test_the_answer_says_whether_the_gpu_did_it():
    out = run('''
    S.answers["/api/ai/chat"] = lambda _h: lines("Fine.", runs_on={"on": "gpu", "text": "x"})
    w.show_ai_assistant(); a = w._ai_window; a.chat.input.setPlainText("Hi"); a.chat.button.click()
    wait(lambda: "Fine." in a.chat.view.toPlainText() and " s" in a.chat.view.toPlainText().split("Fine.")[-1])
    say(text=a.chat.view.toPlainText())
    ''')
    assert "(GPU)" in out["text"]


# ---------------------------------------------------------------- the settings

def test_the_settings_open_at_once_and_list_the_models_of_the_server():
    out = run('''
    from widgets.ai_settings_dialog import AISettingsDialog
    S.answers["/api/ai/status"] = late({**READY, "local": {"running": True, "version": "1", "model": "a:latest",
                                                          "models": ["a:latest", "b:7b"]}}, .8)
    start = time.monotonic(); d = AISettingsDialog(w); d.show(); pump(.05); took = time.monotonic() - start
    wait(lambda: d.model.count() == 3)
    listed = [d.model.itemText(n) for n in range(3)]; d.model.setCurrentIndex(2); d.save_and_close()
    say(took=took, listed=listed, cloud=d.cloud.isEnabled(), told=len(sent("/api/ai/settings")), open=d.isVisible(),
        kept=json.load(open(os.path.expanduser("~/.ostg_ai_settings.json"))), waited=in_window())
    ''')
    assert out["took"] < .6 and out["listed"] == ["The active one of the server (a:latest)", "a:latest", "b:7b"]
    # No key: nothing to tell the servers.
    assert out["kept"]["ollama_model"] == "b:7b" and out["told"] == 0 and not out["open"] and not out["cloud"]
    assert out["waited"] == []


def test_a_key_goes_to_the_servers_and_a_wrong_one_is_told():
    out = run('''
    from widgets.ai_settings_dialog import AISettingsDialog
    S.answers["/api/ai/settings"] = {"persisted": True}
    d = AISettingsDialog(w); d.show(); d.mode["cloud"].click(); d.save_and_close(); empty = d.result.text()
    d.service.setCurrentIndex(1); d.key.setText("made-up"); d.save_and_close()
    wait(lambda: d.save_btn.isEnabled()); wrong = d.result.text(); still = d.isVisible()
    S.answers["/api/ai/status"] = {**READY, "cloud": {"key": True, "address": "x", "models": ["m"], "model": "m"}}
    d.save_and_close(); wait(lambda: not d.isVisible()); shut = not d.isVisible()
    d = AISettingsDialog(w); d.show(); d.key.clear(); d.mode["local"].click(); d.save_and_close()
    wait(lambda: not d.isVisible())
    say(empty=empty, wrong=wrong, still=still, shut=shut, told=sent("/api/ai/settings"), waited=in_window(),
        boxes=BOXES)
    ''')
    assert "Enter the API key" in out["empty"] and "the key is wrong" in out["wrong"] and out["still"] and out["shut"]
    groq = {"openai_api_key": "made-up", "openai_api_base": "https://api.groq.com/openai/v1"}
    assert out["told"][:2] == [groq, groq] and out["told"][2]["openai_api_key"] == ""      # removed there too
    assert out["waited"] == [] and out["boxes"] == []


# ----------------------------------------------------------------- the servers

def test_the_server_can_be_changed_in_the_window():
    out = run('''
    S.answers["/api/ai/chat"] = lines("From one."); T.answers["/api/ai/chat"] = lines("From two.")
    w.server_interfaces = [*w.server_interfaces, {"tg_id": 1, "address": T.url, "online": True}]
    a = open_for(w); wait(lambda: a.chat.device.count() == 3)
    a.chat.ask("one"); wait(lambda: a.chat.turns)
    wheel = QWheelEvent(QPointF(5, 5), QPointF(a.server_box.mapToGlobal(QPoint(5, 5))), QPoint(0, -120),
                        QPoint(0, -120), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
    a.server_box.clearFocus(); app.sendEvent(a.server_box, wheel); wheeled = a.server() == S.url
    a.server_box.setCurrentIndex(1); a.server_box.activated.emit(1)
    wait(lambda: a.chat.device.count() == 2)
    a.chat.ask("two"); wait(lambda: a.chat.turns)
    names = [a.chat.device.itemText(n) for n in range(a.chat.device.count())]
    text = a.chat.view.toPlainText(); open_for(w); kept = a.server() == T.url
    say(wheeled=wheeled, names=names, history=T.asked and [b["history"] for _m, p, b in T.asked if p == "/api/ai/chat"],
        text=text, kept=kept)
    ''', '''
    T = Server(); SERVERS.append(T)
    T.answers.update({"/api/ai/status": READY, "/api/device/database/devices": {"count": 1, "devices": [
        {"device_id": "id-7", "device_name": "other"}]}})
    ''')
    assert out["wheeled"] and out["names"] == ["The whole server", "other"] and out["kept"]
    assert out["history"] == [[]] and "From here on:" in out["text"] and "From one." in out["text"]


# ------------------------------------------------------------ the single tabs

def test_the_diagnosis_comes_first_then_the_words_of_the_ai():
    out = run('''
    base = {"device_id": "id-1", "device_name": "leaf-1", "diagnosis": "Problem found", "state": "BGP Active",
            "root_cause": "The gateway <does> not answer.", "solutions": ["Check the VLAN"], "confidence": .95,
            "solved_before": [{"solution": "New cable", "when": "2026-12-01 20:30:59"}, {"solution": "No time"}]}
    def said(h):
        if h.body.get("explain") is False: return base
        time.sleep(.5); return {**base, "explanation": "Look at **VLAN 7**.", "model": "m:latest"}
    S.answers["/api/ai/troubleshoot"] = said
    S.answers["/api/ai/train-case"] = {"message": "Saved."}
    a = open_for(w, "troubleshooting", "id-1", "", "leaf-1"); d = a.diagnosis
    d.start(); wait(lambda: "gateway" in d.view.toPlainText()); first = d.view.toPlainText()
    wait(d.button.isEnabled); both = d.view.toPlainText()
    def fill():
        box = app.activeModalWidget(); box.what.setPlainText("the cable"); box.accept()
    QTimer.singleShot(100, fill); d.solved.click(); wait(lambda: d.kept.text())
    say(first=first, both=both, kept=d.kept.text(), saved=sent("/api/ai/train-case"))
    ''')
    assert "The gateway <does> not answer. (certain)" in out["first"] and "writes more" in out["first"]
    assert "Look at VLAN 7." in out["both"] and "writes more" not in out["both"]
    # The server writes UTC, and the user reads the time of their computer.
    assert f"New cable {local_time('2026-12-01 20:30:59')[:-3]}\n" in out["first"]
    assert out["kept"] == "✅ Saved." and out["saved"][0]["solution"] == "the cable"


def test_from_the_plan_to_the_run(tmp_path):
    plan = {"title": "Lab", "overview": "o", "test_cases": [
        {"id": "TC-1", "name": "BGP", "steps": ["look"], "expected_result": "up", "automation": "waits"}]}
    script = 'import os\nSEND = os.environ.get("SEND") or \'ens1\'\ndef test_a(): pass\n'
    out = run(f'''
    PLAN, SCRIPT = {plan!r}, {script!r}
    S.answers["/api/ai/test/plan/generate"] = {{"test_plan": PLAN, "model": "m:latest"}}
    S.answers["/api/ai/test/plan/generate-pytest"] = {{"pytest_script": SCRIPT}}
    S.answers["/api/ai/pytest/execute-devices"] = {{"tests": [
        {{"name": "test_a", "outcome": "failed", "message": "no link", "seconds": 1.5}}], "output": "=== 1 failed",
        "summary": {{"failed": 1}}}}
    a = open_for(w, "plan"); p = a.plan
    off = [p.save.isEnabled(), p.script.isEnabled()]
    p.title.setText("Lab"); p.wanted.setPlainText("1. BGP is up\\n\\n- the gateway answers"); p.make.click()
    wait(lambda: p.plan)
    where = TMP + "/plan.json"
    QFileDialog.getSaveFileName = staticmethod(lambda *_a: (where, ""))
    QFileDialog.getOpenFileName = staticmethod(lambda *_a: (where, ""))
    p.keep("json"); p.plan = {{}}; p.wanted.clear(); p.load(); again = [p.plan, p.wanted.toPlainText()]
    p.script.click(); wait(lambda: a.tests.script.toPlainText())
    t = a.tests; tab_now = a.tabs.currentIndex() == a._tab["tests"]
    t.ports["SEND"].setText("ens9"); t.add_devices(["leaf-1"]); t.run.click(); wait(lambda: t.said)
    short = t.view.toPlainText(); t.output.setChecked(True)
    say(off=off, asked=sent("/api/ai/test/plan/generate")[0]["functional_spec"], again=again, tab_now=tab_now,
        ran=sent("/api/ai/pytest/execute-devices")[0], short=short, long=t.view.toPlainText(), boxes=BOXES)
    ''')
    assert out["off"] == [False, False] and out["boxes"] == []
    assert out["asked"] == {"title": "Lab", "requirements": ["BGP is up", "the gateway answers"]}
    assert out["again"][0]["title"] == "Lab" and out["again"][1] == "BGP is up\nthe gateway answers"
    assert out["tab_now"] and out["ran"]["pytest_script"] == script and out["ran"]["device_ids"] == ["leaf-1"]
    assert out["ran"]["test_config"] == {"timeout": 300, "env": {"SEND": "ens9"}}
    assert "1 failed" in out["short"] and "no link" in out["short"] and "===" not in out["short"]
    assert "=== 1 failed" in out["long"]


def test_code_is_shown_as_it_came_with_what_is_wrong():
    out = run('''
    S.answers["/api/ai/code/generate"] = {"code": "# a\\n# the part for this task\\nx = 1\\n", "model": "m",
                                          "problems": ["Netgen has no .fly()."]}
    a = open_for(w, "code"); c = a.code
    c.task.setPlainText("t"); c.button.click(); wait(lambda: c.code.toPlainText()); wrong = c.note.text()
    S.answers["/api/ai/code/generate"] = {"code": "x = 1", "model": "m", "problems": []}
    c.button.click(); wait(lambda: c.code.toPlainText() == "x = 1\\n")
    c.copy.click()
    say(wrong=wrong, right=c.note.text(), copied=app.clipboard().text())
    ''')
    assert "Netgen has no .fly()." in out["wrong"] and out["right"].startswith("Written by m.")
    assert out["copied"] == "x = 1\n"


# --------------------------------------------------------------- without Qt

def test_a_list_of_devices_from_a_file(tmp_path):
    from widgets.ai_tests import from_csv
    path = tmp_path / "d.csv"
    path.write_text("Name,User,Password,Port\nsw-1,root,p,22\nsw-2,,,\n")
    assert from_csv(str(path)) == [("sw-1", {"username": "root", "password": "p", "port": "22"}), ("sw-2", {})]
    path.write_text("a,b\n1,2\n")
    with pytest.raises(ValueError, match="first line"):
        from_csv(str(path))


def test_the_settings_of_this_client(tmp_path, monkeypatch):
    from utils import ai_client
    monkeypatch.setenv("HOME", str(tmp_path))
    assert ai_client.wishes() == {"ai_mode_preference": "local", "cloud_model": "", "ollama_model": "",
                                  "cloud_sees_devices": False}
    assert ai_client.save({"openai_api_key": "made-up", "preferred_ai_mode": "cloud", "cloud_sees_devices": 1}) == ""
    kept = tmp_path / ".ostg_ai_settings.json"
    assert kept.stat().st_mode & 0o777 == 0o600
    # Only a clear yes lets a cloud AI see the devices, and the key goes with no question.
    assert ai_client.wishes()["cloud_sees_devices"] is False and "made-up" not in json.dumps(ai_client.wishes())
    kept.write_text("{broken")
    assert ai_client.wishes()["ai_mode_preference"] == "local"
