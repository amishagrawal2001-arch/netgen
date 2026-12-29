"""The AI windows: the client stays usable while a server is slow, and it is
said in plain words what came out. No AI model runs here, all answers are
made up."""
import json
import textwrap

import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

START = '''
from widgets.ai_unified_dialog import AIUnifiedDialog
from widgets.ai_settings_dialog import AISettingsDialog
from widgets.ai_troubleshooting_dialog import AITroubleshootingDialog
from widgets.ai_model_management_dialog import AIModelManagementDialog
S = SERVERS[0]
GONE = "http://127.0.0.1:1"
TERMINATED = []
QThread.terminate = lambda self: TERMINATED.append(type(self).__name__)
def late(answer, seconds=1.2):
    def said(_h):
        time.sleep(seconds); return answer
    return said
def in_window():
    return [c for c in IN_WINDOW if "/api/ai/" in c or "/api/tags" in c]
def sent(path):
    return [body for _m, p, body in S.asked if p == path]
def button(d, text):
    return [b for b in d.findChildren(QPushButton) if text in b.text()][0]
def shown(d):
    d.show(); pump(.2); return d
def click(b):
    "How long the window stood still, and whether a second click counts."
    start = time.monotonic(); b.click()
    return [time.monotonic() - start < .5, b.isEnabled()]
def script():
    path = TMP + "/test_x.py"; open(path, "w").write("def test_x(): pass"); return path
'''
SETTINGS = '''
def settings(**more):
    json.dump(more, open(os.path.expanduser("~/.ostg_ai_settings.json"), "w"))
settings(ollama_url=SERVERS[0].url, ollama_model="mine:latest")
'''


def run(code):
    return run_client(START + textwrap.dedent(code), before=SETTINGS)


def test_no_button_of_netgenai_stops_the_window():
    out = run('''
    settings(openai_api_key="made-up", preferred_ai_mode="hybrid")
    S.answers["/api/ai/troubleshoot"] = late(
        {"root_cause": "The port is down", "confidence": .9, "solutions": ["no shutdown"]})
    tests = {"success": True, "results": {"dev1": {"status": "success", "passed": 2, "failed": 0,
             "output": "2 passed <ok>"}}, "summary": {"total_tests": 2, "passed": 1, "failed": 0, "error": 1}}
    for path in ("execute-devices", "execute-device-type"):
        S.answers["/api/ai/pytest/" + path] = late(tests)
    S.answers["/api/ai/settings"] = late({"has_api_key": False}, .6)
    S.answers["/api/ai/test/plan/generate"] = {"test_plan": {"title": "Plan A", "test_cases": []}}
    d = shown(AIUnifiedDialog(w)); clicks = {}
    d.troubleshoot_device.setText("dev1"); d.troubleshoot_symptoms.setPlainText("link down")
    d.test_device.setText("dev1"); d.pytest_file_path.setText(script())
    d.device_test_script.setPlainText("def test_x(): pass")
    d.test_plan_title.setText("A")
    named = {"diagnosis": d.troubleshoot_btn, "tests": d.run_test_btn,
             "device tests": d.execute_test_btn, "plan": d.test_plan_generate_btn}
    for name, b in named.items():
        clicks[name] = click(b); b.click()
    wait(lambda: all(b.isEnabled() for b in named.values())); pump(.1)
    say(clicks=clicks, in_window=in_window(), boxes=BOXES,
        diagnosis=d.troubleshoot_results.toPlainText(), tests=d.test_results.toPlainText(),
        device_tests=d.device_test_results.toPlainText(), plan=d.test_plan_results.toPlainText(),
        paths=sorted(p for _m, p, _b in S.asked if "/api/ai/" in p), key=sent("/api/ai/settings"))
    ''')
    assert out["clicks"] == dict.fromkeys(out["clicks"], [True, False])
    assert out["in_window"] == [] and out["boxes"] == []
    assert "The port is down" in out["diagnosis"] and "no shutdown" in out["diagnosis"]
    assert "Tests Completed" in out["tests"] and "2 passed <ok>" in out["tests"]
    assert "Total: 2\nPassed: 1\nFailed: 1" in out["device_tests"]
    assert "Plan A" in out["plan"]
    # Each once, although each button was pressed twice.
    assert out["paths"] == [
        "/api/ai/pytest/execute-device-type", "/api/ai/pytest/execute-devices",
        "/api/ai/settings", "/api/ai/settings", "/api/ai/test/plan/generate",
        "/api/ai/troubleshoot"]
    assert {"openai_api_key": "made-up", "openai_api_base": None} in out["key"]


def test_device_tests_say_why_there_are_no_results():
    """The server answers with 200 and an error, and it has no type "all"."""
    out = run('''
    d = shown(AIUnifiedDialog(w)); b = d.execute_test_btn
    S.answers["/api/ai/pytest/execute-device-type"] = {
        "success": False, "error": "No devices found for type: cisco", "results": []}
    d.device_test_script.setPlainText("x"); d.device_test_type.setCurrentText("cisco")
    b.click(); wait(b.isEnabled); pump(.1); none = d.device_test_results.toPlainText()
    d.device_test_type.setCurrentText("all"); b.click(); pump(.2)
    say(none=none, boxes=BOXES, sent=len(sent("/api/ai/pytest/execute-device-type")))
    ''')
    assert out["none"] == "❌ No devices found for type: cisco"
    assert out["sent"] == 1
    assert "Choose a device type" in out["boxes"][0][2]


def test_no_test_result_is_no_success():
    """What the server answers when it can't find pytest: a success with 0
    tests, and the reason only in the output."""
    none = {"passed": 0, "failed": 0, "error": 0, "skipped": 0, "pass_rate": 0, "total_tests": 0}
    answer = {"success": True, "devices_tested": ["dev-1"], "summary": none, "results": {"dev-1": {
        "status": "success", "passed": 0, "failed": 0, "total": 0, "summary": none,
        "output": "[Errno 2] No such file or directory: 'pytest'"}}}
    out = run('''
    S.answers["/api/ai/pytest/execute-devices"] = json.loads(%r)
    d = shown(AIUnifiedDialog(w)); b = d.execute_test_btn
    d.device_test_devices.setText("dev-1"); d.device_test_script.setPlainText("def test_x(): assert 0")
    b.click(); wait(b.isEnabled)
    d.test_device.setText("dev-1"); d.pytest_file_path.setText(script())
    d.run_test_btn.click(); wait(d.run_test_btn.isEnabled); pump(.1)
    say(device_tests=d.device_test_results.toPlainText(), tests=d.test_results.toPlainText())
    ''' % json.dumps(answer))
    assert out["device_tests"] == ("❌ No test gave a result. The server says:\n\n"
                                   "[Errno 2] No such file or directory: 'pytest'")
    assert "❌ No test gave a result" in out["tests"] and "Completed" not in out["tests"]
    assert "No such file or directory: 'pytest'" in out["tests"]


@pytest.mark.parametrize("window", ["unified", "troubleshooting", "models", "settings"])
def test_closing_a_window_while_it_waits(window):
    """At once, however it is closed, and nothing comes up afterwards."""
    out = run('''
    window = %r; took = []; alive = []
    for path in ("chat", "troubleshoot", "code/generate", "test/plan/agent", "model/versions", "settings"):
        S.answers["/api/ai/" + path] = late((503, {"error": "No LLM client available"}), .8)
    S.answers["/api/tags"] = late({"models": [{"name": "other"}]}, .8)
    def unified():
        d = shown(AIUnifiedDialog(w))
        d.chat_input.setText("hi"); d.send_btn.click()
        d.troubleshoot_device.setText("dev1"); d.troubleshoot_symptoms.setPlainText("x")
        d.troubleshoot_btn.click()
        d.test_plan_title.setText("A"); d.test_plan_agent_checkbox.setChecked(True)
        d.test_plan_generate_btn.click()
        d.code_prompt.setPlainText("x"); d.code_generate_btn.click()
        return d, button(d, "Close")
    def troubleshooting():
        d = shown(AITroubleshootingDialog(w)); d.device_id_input.setText("dev1")
        d.link_down.setChecked(True); d.diagnose_btn.click()
        return d, button(d, "Close")
    def models():
        d = shown(AIModelManagementDialog(w)); return d, button(d, "Close")
    def settings_():
        d = shown(AISettingsDialog(w)); d.use_cloud_ai.setChecked(True)
        d.openai_key.setText("made-up"); d.save_btn.click()
        return d, button(d, "Cancel")
    made = settings_ if window == "settings" else globals()[window]
    for way in ("button", "Esc", "X"):
        d, close = made(); pump(.1)
        start = time.monotonic()
        if way == "button": close.click()
        elif way == "Esc": QTest.keyClick(d, Qt.Key_Escape)
        else: d.close()
        took.append(time.monotonic() - start); alive.append(d.isVisible())
    pump(1.6)
    say(took=took, visible=alive, boxes=BOXES, terminated=TERMINATED, client=w.isVisible(),
        asked=len([1 for _m, p, _b in S.asked if "/api/ai/" in p]), in_window=in_window())
    ''' % window)
    assert max(out["took"]) < .5, "the window waited for the server"
    assert out["visible"] == [False] * 3 and out["client"]
    assert out["boxes"] == [] and out["terminated"] == [] and out["in_window"] == []
    assert out["asked"] >= 3
    assert "unexpected error" not in out["stderr"]


def test_clear_and_the_next_question_drop_the_answer_before():
    out = run('''
    long = "The first answer. " + "It has many words. " * 200
    S.answers["/api/ai/chat"] = lambda h: (
        time.sleep(.8 if h.body["message"] == "one" else .1),
        {"response": {"one": "The answer to one.", "three": long}.get(h.body["message"], "The answer to two."),
         "model": "m", "source": "local_llm"})[1]
    d = shown(AIUnifiedDialog(w)); took = []
    def ask(text):
        d.chat_input.setText(text); took.append(click(d.send_btn)[0])
    ask("one"); pump(.2); ask("two"); pump(1.4); both = d.chat_display.toPlainText()
    ask("one"); pump(.2); took.append(click(button(d, "Clear"))[0]); pump(1.2)
    cleared = d.chat_display.toPlainText()
    ask("three"); wait(lambda: "The first answer" in d.chat_display.toPlainText())
    typing = hasattr(d, "_progress_full_text"); button(d, "Clear").click(); pump(.4)
    say(both=both, cleared=cleared, typing=typing, again=d.chat_display.toPlainText(),
        took=took, terminated=TERMINATED)
    ''')
    assert "answer to two" in out["both"] and "answer to one" not in out["both"]
    assert "Thinking" not in out["both"]
    assert "answer" not in out["cleared"]
    assert out["typing"] and "answer" not in out["again"], "it was typed on after Clear"
    assert all(out["took"]) and out["terminated"] == []


def test_the_settings_wait_for_no_ollama_and_no_server():
    out = run('''
    S.answers["/api/tags"] = late({"models": [{"name": "zeta"}, {"name": "mine:latest"}]})
    S.answers["/api/ai/settings"] = late({"status": "success", "persisted": True})
    start = time.monotonic(); d = shown(AISettingsDialog(w)); opened = time.monotonic() - start
    at_once = d.ollama_model.currentText()
    wait(lambda: d.ollama_model.count()); m = d.ollama_model
    heights = [f.height() >= f.minimumSizeHint().height() for f in (m, d.ollama_url, d.openai_key)]
    listed = [m.currentText(), [m.itemText(i) for i in range(m.count())], d.ollama_note.text()]
    QTest.keyClicks(d.ollama_url, "/abc"); pump(.9)
    typed = [p for _m, p, _b in S.asked if p.endswith("/api/tags")][1:]
    d.use_cloud_ai.setChecked(True); d.openai_key.setText("made-up")
    saved = click(d.save_btn) + [d.save_btn.text(), d.isVisible()]; d.save_btn.click()
    wait(lambda: BOXES); pump(.1)
    say(opened=opened, at_once=at_once, listed=listed, typed=typed, saved=saved, boxes=BOXES,
        closed=not d.isVisible(), sent=sent("/api/ai/settings"), in_window=in_window(),
        heights=heights)
    ''')
    assert out["in_window"] == [] and out["opened"] < 1
    assert out["at_once"] == "mine:latest"
    assert out["listed"] == ["mine:latest", ["mine:latest", "zeta"], "Ollama has 2 model(s)."]
    assert out["typed"] == ["/abc/api/tags"], "one request for each letter"
    assert out["heights"] == [True] * 3, "the note took the room of a field"
    assert out["saved"] == [True, False, "Saving...", True]
    assert out["sent"] == [{"openai_api_key": "made-up", "openai_api_base": None}]
    assert out["boxes"] == [["information", "Settings Saved", "AI settings have been "
                             "saved successfully to all 1 server(s)."]]
    assert out["closed"]


def test_without_ollama_the_settings_say_so_and_keep_the_model():
    """The first name of a fixed list took its place, and was saved."""
    out = run('''
    said = {}
    for name, answer in (("no model", {"models": []}), ("no Ollama", (404, "<html>"))):
        S.answers["/api/tags"] = answer
        d = shown(AISettingsDialog(w)); wait(lambda: d.ollama_model.count())
        said[name] = [d.ollama_model.currentText(), d.ollama_note.text()]; d.reject()
    settings(ollama_url=GONE, ollama_model="mine:latest")
    d = shown(AISettingsDialog(w)); wait(lambda: d.ollama_model.count())
    said["gone"] = [d.ollama_model.currentText(), d.ollama_note.text()]
    d.save_btn.click(); saved = json.load(open(d.settings_file))["ollama_model"]
    settings(ollama_url=GONE)
    d = shown(AISettingsDialog(w)); wait(lambda: d.ollama_model.count())
    never_saved = d.ollama_model.currentText(); wrong = {}
    for address in ("localhost:9", "foo bar", "http://", "http://[", "http://127.0.0.1:x"):
        d.ollama_url.setText(address); d.refresh_models()
        wait(lambda: "Asking" not in d.ollama_note.text()); wrong[address] = d.ollama_note.text()
    say(said=said, url=S.url, saved=saved, never_saved=never_saved, wrong=wrong)
    ''')
    rest = " The list only has some usual names."
    assert out["said"] == {
        "no model": ["mine:latest", "Ollama has no model yet." + rest],
        "no Ollama": ["mine:latest", f"There is no Ollama at {out['url']}." + rest],
        "gone": ["mine:latest", "Could not reach http://127.0.0.1:1. Is it running?" + rest]}
    assert out["saved"] == "mine:latest" and out["never_saved"] == "llama3.2:latest"
    assert out["wrong"] == {address: f"{address} is not a complete address. Write it like "
                            "http://name:port or https://name:port." + rest
                            for address in out["wrong"]}


NO_SKLEARN = "AI troubleshooting not available. Install dependencies: pip install scikit-learn"
PROBLEMS = {
    "gone": (None, "Could not reach http://127.0.0.1:1. Is it running?"),
    "401": ((401, {"ok": False, "error": "Missing or invalid bearer token"}),
            "The server asks for a login. Enter its token in Server > Add TGEN Chassis."),
    "403": ((403, {"error": "insufficient role: this endpoint requires 'admin'"}),
            "Your login is not allowed to do this: Insufficient role: this "
            "endpoint requires 'admin'."),
    "404": ((404, "<html>Not Found</html>"),
            "This server does not have this AI function. Update the server."),
    "503": ((503, {"error": NO_SKLEARN}),
            f"The AI on the server is not ready: {NO_SKLEARN}."),
    "html": ("<html>a proxy</html>", None),
}


def test_every_window_says_in_plain_words_why_there_is_no_answer():
    out = run('''
    problems = json.loads(%r); told = {}
    paths = ["chat", "troubleshoot", "code/generate", "test/plan/generate", "test/plan/generate-pytest",
             "pytest/execute-devices", "pytest/execute-device-type", "model/versions"]
    for name, answer in problems.items():
        for path in paths:
            S.answers["/api/ai/" + path] = tuple(answer) if isinstance(answer, list) else answer
        if name == "html":      # not JSON, although with a 200
            real = json.dumps; json.dumps = lambda v, *a, **k: v if v == answer else real(v, *a, **k)
        d = shown(AIUnifiedDialog(w)); t = shown(AITroubleshootingDialog(w)); m = AIModelManagementDialog(w)
        wait(m.actions_group.isEnabled)
        if name == "gone":
            d.server_url = t.server_url = m.server_url = GONE; m.load_versions()
        d.chat_input.setText("hi"); d.send_btn.click()
        d.troubleshoot_device.setText("dev1"); d.troubleshoot_symptoms.setPlainText("x")
        d.test_device.setText("dev1"); d.pytest_file_path.setText(script())
        d.device_test_script.setPlainText("x"); d.test_plan_title.setText("A"); d.code_prompt.setPlainText("x")
        d.current_test_plan = {"title": "A"}; d.test_plan_pytest_btn.setEnabled(True)
        t.device_id_input.setText("dev1"); t.link_down.setChecked(True)
        named = [d.troubleshoot_btn, d.run_test_btn, d.execute_test_btn, d.test_plan_generate_btn,
                 d.test_plan_pytest_btn, d.code_generate_btn, t.diagnose_btn]
        for b in named: b.click()
        wait(lambda: all(b.isEnabled() for b in named) and m.actions_group.isEnabled()
             and "AI Error" in d.chat_display.toPlainText()); pump(.1)
        told[name] = dict(chat=d.chat_display.toPlainText(), diagnosis=d.troubleshoot_results.toPlainText(),
            tests=d.test_results.toPlainText(), device_tests=d.device_test_results.toPlainText(),
            plan=d.test_plan_overview.toPlainText(), pytest=d.test_plan_pytest_script.toPlainText(),
            code=d.code_results.toPlainText(), other_diagnosis=t.results_text.toPlainText(),
            models=m.status_text.toPlainText(), labels=m.current_created_label.text())
        d.reject(); t.reject(); m.reject()
    say(told=told, boxes=[b[2] for b in BOXES], url=S.url)
    ''' % json.dumps({k: v[0] for k, v in PROBLEMS.items()}))
    for name, windows in out["told"].items():
        want = PROBLEMS[name][1] or f"{out['url']} sent an answer that the client can't read."
        assert windows.pop("labels") == "Unknown", name
        for window, text in windows.items():
            assert " ".join(want.split()) in " ".join(text.split()), (name, window, text)
            for raw in ("Thinking", "Generating", "HTTPConnection", "Expecting value", "{", "<html"):
                assert raw not in text, (name, window, text)
    assert not [b for b in out["boxes"] if "HTTPConnection" in b or "{" in b]


def test_agent_mode_without_a_cloud_ai():
    """The server offers Ollama as well, and never uses it for the agent."""
    out = run('''
    S.answers["/api/ai/test/plan/agent"] = (503, {
        "error": "No LLM client available. Please configure OpenAI API key or ensure Ollama is running.",
        "hint": "Agent mode requires LLM with function calling support"})
    d = shown(AIUnifiedDialog(w)); d.test_plan_title.setText("A")
    d.current_test_plan = {"title": "A"}; d.test_plan_agent_checkbox.setChecked(True)
    d.generate_pytest_from_plan(); wait(d.test_plan_pytest_btn.isEnabled); pump(.1)
    d.test_plan_generate_btn.click(); wait(d.test_plan_generate_btn.isEnabled); pump(.1)
    say(plan=d.test_plan_overview.toPlainText(), pytest=d.test_plan_pytest_script.toPlainText(),
        asked=BOXES[0][1], agent=d.test_plan_agent_checkbox.isChecked())
    ''')
    for text in (out["plan"], out["pytest"]):
        assert "Ollama is not enough" in text and "ensure Ollama is running" not in text
        assert "Tools > AI Assistant > AI Settings" in text and "Agent Mode off" in text
    assert out["asked"] == "Disable Agent Mode?" and not out["agent"]


def test_the_chat_says_when_no_ai_model_answered():
    out = run('''
    d = shown(AIUnifiedDialog(w)); seen = []
    def ask(answer):
        S.answers["/api/ai/chat"] = answer; d.chat_input.setText("hi"); d.send_btn.click()
        wait(lambda: "typing" not in d.chat_display.toPlainText()
             and "Thinking" not in d.chat_display.toPlainText()); pump(.2)
        seen.append(d.no_model_note.isVisible())
    built_in = {"response": "Hello, I can help.", "model": "rule-based", "source": "fallback"}
    ask(built_in); ask({"response": "Hello from a model.", "model": "m", "source": "local_llm"})
    ask(built_in); ask((500, {"error": "Cloud API failed and Cloud Only mode is enabled", "source": "cloud_api_error",
               "response": "Invalid API key or authentication failed. Please check:\\n\\n1. API key is correct"}))
    say(seen=seen, note=d.no_model_note.text(), chat=d.chat_display.toPlainText())
    ''')
    assert out["seen"] == [True, False, True, False], "it stayed above an error"
    assert "No AI model answered" in out["note"] and "AI Settings" in out["note"]
    assert "Invalid API key or authentication failed" in out["chat"]


def test_a_short_and_an_empty_answer():
    """30 characters come at once; it read on in what was finished already."""
    out = run('''
    d = shown(AIUnifiedDialog(w)); seen = []
    for answer in ("Yes.", "x" * 30, "y" * 31, "z" * 61, "", " \\n", None):
        S.answers["/api/ai/chat"] = {"response": answer, "model": "m", "source": "local_llm"}
        d.clear_conversation(); d.chat_input.setText("hi"); d.send_btn.click()
        wait(lambda: not any(t in d.chat_display.toPlainText() for t in ("Thinking", "typing")))
        pump(.1); seen.append([d.chat_display.toPlainText(), d._progress_timer.isActive()])
    say(seen=seen)
    ''')
    for answer, (chat, typing) in zip(("Yes.", "x" * 30, "y" * 31, "z" * 61), out["seen"]):
        assert chat.split("AI:")[1].strip() == answer and "Error" not in chat and not typing
    for chat, typing in out["seen"][4:]:
        assert "The AI gave an empty answer. Ask again" in chat and "object" not in chat and not typing


def test_return_presses_the_button_of_the_field():
    """It was the first button of the window: another question took the place
    of the one that was sent, and a new version made a backup."""
    out = run('''
    S.answers["/api/ai/chat"] = {"response": "All is well.", "model": "m", "source": "local_llm"}
    S.answers["/api/ai/model/versions"] = {"troubleshooting_classifier": {"current_version": "1.0", "versions": {}}}
    d = shown(AIUnifiedDialog(w)); d.activateWindow(); d.chat_input.setFocus()
    QTest.keyClicks(d.chat_input, "hello"); QTest.keyClick(d.chat_input, Qt.Key_Return); pump(.3)
    left = d.chat_input.text(); d.chat_input.setText("not yet")
    d.tabs.setCurrentIndex(1); pump(.1); d.troubleshoot_device.setFocus()
    QTest.keyClick(d.troubleshoot_device, Qt.Key_Return); pump(.2)
    m = shown(AIModelManagementDialog(w)); wait(m.actions_group.isEnabled)
    m.new_version_input.setFocus(); QTest.keyClicks(m.new_version_input, "2.0")
    QTest.keyClick(m.new_version_input, Qt.Key_Return); pump(.3)
    say(left=left, sent=[b["message"] for b in sent("/api/ai/chat")],
        asked=BOXES[0][1], trained=sent("/api/ai/model/train"), backup=sent("/api/ai/model/backup"))
    ''')
    assert out["left"] == "" and out["sent"] == ["hello"]
    assert out["asked"] == "Train New Model"
    assert out["trained"] == [{"version": "2.0"}] and out["backup"] == []


GOOD = "def f(x):\n    if x:\n        a()\n    b()\n    return {'a': 1}"
YAML = "ports:\n  - name: eth0\n    mtu: 9000\n  - name: eth1"


TODO = GOOD + "\n\n\n# TODO: Implement retries for flaky links\nf(1)"


def test_the_empty_frames_of_the_server_are_named():
    """What the server really makes without an AI model."""
    from utils.ai.advanced_code_generator import AdvancedCodeGenerator
    server = AdvancedCodeGenerator(use_local_llm=False)
    frames = {language: server.generate_code(language.lower(), "ping a host")
              for language in ("Python", "Bash", "Go", "YAML", "JSON")}
    # The context breaks a comment of the frame into lines that are no Python.
    broken = server.generate_code("python", "ping a host", {"code_type": "function"})
    out = run('''
    frames, broken = json.loads(%r); d = shown(AIUnifiedDialog(w)); seen = {}
    for name, code in [*frames.items(), ("broken", broken)]:
        S.answers["/api/ai/code/generate"] = {"code": code}
        d.code_language.setCurrentText("Python" if name == "broken" else name)
        d.code_prompt.setPlainText("x"); d.code_generate_btn.click()
        wait(d.code_generate_btn.isEnabled); pump(.1); seen[name] = d.code_results.toPlainText()
    say(seen=seen)
    ''' % json.dumps([frames, broken]))
    assert len(out["seen"]) == 6
    for name, text in out["seen"].items():
        assert text.startswith("No AI model answered") and "ping a host" in text, name
        assert ("quick syntax check" in text) == (name == "broken"), name


def test_python_that_came_on_one_line():
    """A comment at the start makes the whole line valid Python."""
    out = run('''
    d = shown(AIUnifiedDialog(w)); seen = []
    for line in ("# demo import os import sys def main(): print(1)", "# See issue #12",
                 "# First install it, then import it"):
        S.answers["/api/ai/code/generate"] = {"code": line}
        d.code_prompt.setPlainText("x"); d.code_generate_btn.click()
        wait(d.code_generate_btn.isEnabled); pump(.1); seen.append(d.code_results.toPlainText())
        S.answers["/api/ai/chat"] = {"response": "```python\\n" + line + "\\n```", "model": "m", "source": "local_llm"}
        d.clear_conversation(); d.chat_input.setText("write"); d.send_btn.click()
        wait(lambda: "AI (code)" in d.chat_display.toPlainText()); seen.append(d.chat_display.toPlainText())
    say(seen=seen)
    ''')
    lines = ["import os", "import sys", "def main():", "    print(1)"]
    code, chat = ([line.rstrip() for line in text.split("\n") if line] for text in out["seen"][:2])
    assert code == lines and chat[-4:] == lines
    for text, comment in zip(out["seen"][2:], ["# See issue #12"] * 2 + ["# First install it, then import it"] * 2):
        assert text.rstrip().endswith(comment), "only a comment stays as it is"


def test_generate_code_shows_the_code_as_it_came():
    """The button never sent anything, and the lines lost their indents."""
    out = run('''
    good, yaml, todo = %r, %r, %r; d = shown(AIUnifiedDialog(w)); seen = []
    d.black_checkbox.setChecked(False)
    def generate(language, answer):
        S.answers["/api/ai/code/generate"] = answer
        d.code_language.setCurrentText(language); d.code_prompt.setPlainText("x")
        d.code_generate_btn.click(); waiting = d.code_results.toPlainText()
        wait(d.code_generate_btn.isEnabled); pump(.1)
        assert "Generating" in waiting
        seen.append(d.code_results.toPlainText())
    generate("Python", {"code": good})
    generate("Python", {"code": "Here it is:\\n```python\\n" + good + "\\n```\\nHave fun."})
    generate("Python", {"code": "import os import sys"})
    generate("Python", {"code": "def f(:\\n        what is this"})
    generate("YAML", {"code": yaml})
    generate("Python", {"code": todo})
    S.answers["/api/ai/chat"] = {"response": "```python\\n" + good + "\\n```", "model": "m", "source": "local_llm"}
    d.chat_input.setText("write f"); d.send_btn.click(); wait(lambda: "AI (code)" in d.chat_display.toPlainText())
    say(seen=seen, chat=d.chat_display.toPlainText(), sent=len(sent("/api/ai/code/generate")))
    ''' % (GOOD, YAML, TODO))
    good, fenced, joined, broken, yaml, todo = out["seen"]
    assert out["sent"] == 6
    assert good == fenced == GOOD and yaml == YAML
    assert joined.split("\n") == ["import os", "import sys"], "it can still be repaired"
    assert "quick syntax check" in broken and broken.endswith("def f(:\n        what is this")
    assert todo == TODO, "a TODO in the code of a model is no empty frame"
    assert GOOD in out["chat"], "the chat moved a line into the block before it"


def test_the_model_window_does_one_thing_at_a_time():
    out = run('''
    said = {"troubleshooting_classifier": {"current_version": "1.0", "versions": {}}}
    S.answers["/api/ai/model/versions"] = said
    S.answers["/api/ai/model/backup"] = late((404, {"error": "No current model to backup"}), .6)
    m = shown(AIModelManagementDialog(w)); wait(m.actions_group.isEnabled)
    first = [m.status_text.toPlainText(), m.current_training_cases_label.text(), m.current_created_label.text()]
    b = button(m, "Backup"); clicks = click(b); others = button(m, "Train").isEnabled(); b.click()
    wait(lambda: BOXES[1:]); pump(.1)
    say(first=first, clicks=clicks, others=others, after=b.isEnabled(), boxes=BOXES,
        sent=len(sent("/api/ai/model/backup")), text=m.status_text.toPlainText())
    ''')
    assert out["first"] == ["No model was trained on this server yet. Train New "
                            "Model makes the first version.", "Unknown", "Unknown"]
    assert out["clicks"] == [True, False] and not out["others"] and out["after"]
    assert out["sent"] == 1
    assert out["boxes"][1:] == [["warning", "Error", "Operation failed:\nNo current model to backup."]]


def test_each_entry_of_the_menu_opens_without_a_chosen_server():
    """No server is ticked: the first of the list is asked, not "None/api"."""
    out = run('''
    S.answers["/api/ai/model/versions"] = {"troubleshooting_classifier": {"current_version": "1.0"}}
    w.server_url = None; w.server_tree.clearSelection(); titles = []
    def look():
        d = app.activeModalWidget(); titles.append([d.windowTitle(), d.server_url if hasattr(d, "server_url") else ""])
        d.reject()
    for action in w.ai_menu.actions():
        if not action.isSeparator():
            QTimer.singleShot(150, look); action.trigger()
    say(titles=titles, url=S.url, boxes=BOXES)
    ''')
    assert len(out["titles"]) == 10 and out["boxes"] == []
    assert {t[1] for t in out["titles"]} == {out["url"], ""}


def test_the_model_window_names_the_server_that_it_changes():
    """No server is ticked, and the first one of the list is offline."""
    out = run('''
    S.answers["/api/ai/model/versions"] = {"troubleshooting_classifier": {
        "current_version": "1.0", "versions": {"1.0": {}, "2.0": {}}}}
    listed = w.server_interfaces
    w.server_interfaces = [{"tg_id": 7, "address": GONE, "online": False}, *listed]
    w.server_url = None; w.server_tree.clearSelection()
    m = shown(AIModelManagementDialog(w)); title = m.windowTitle()
    def do(what):
        wait(m.actions_group.isEnabled); pump(.1); what()
    m.new_version_input.setText("9.9")
    do(m.backup_model); do(m.train_model)
    for change in (m.activate_model, m.rollback_model):
        do(lambda: m.versions_table.selectRow(0)); do(change)
    do(lambda: None); m.reject()
    w.server_interfaces = listed
    say(title=title, url=S.url, asked=[b[2].split("\\n")[0] for b in BOXES if b[0] == "question"],
        sent=[p for m_, p, _b in S.asked if m_ == "POST" and "/ai/model/" in p])
    ''')
    assert out["title"].endswith(out["url"])
    assert len(out["asked"]) == 4 and all(q.endswith(f" on {out['url']}?") for q in out["asked"])
    assert out["sent"] == ["/api/ai/model/" + a for a in ("backup", "train", "activate", "rollback")]


@pytest.mark.parametrize("how", ["removed", "none chosen"])
def test_without_a_server_each_window_says_so(how):
    """It asked http://localhost:5051, or the server that was just removed."""
    out = run('''
    w.server_tree.setCurrentItem(w.server_tree.topLevelItem(0)); pump(.2)
    w.remove_selected_server(); pump(.2); BOXES.clear()
    if %r == "none chosen": w.server_url = None
    asked = []; real = _requests.Session.request
    def request(self, method, url, *a, **k):
        if "/api/ai/" in url: asked.append(url)
        return real(self, method, url, *a, **k)
    _requests.Session.request = request
    d = shown(AIUnifiedDialog(w)); t = shown(AITroubleshootingDialog(w)); m = shown(AIModelManagementDialog(w))
    d.chat_input.setText("hi"); d.send_btn.click()
    d.troubleshoot_device.setText("dev1"); d.troubleshoot_symptoms.setPlainText("x")
    d.test_device.setText("dev1"); d.pytest_file_path.setText(script())
    d.device_test_devices.setText("dev1"); d.device_test_script.setPlainText("x")
    d.test_plan_title.setText("A"); d.code_prompt.setPlainText("x")
    d.current_test_plan = {"title": "A"}; d.test_plan_pytest_btn.setEnabled(True)
    t.device_id_input.setText("dev1"); t.link_down.setChecked(True)
    named = [d.troubleshoot_btn, d.run_test_btn, d.execute_test_btn, d.test_plan_generate_btn,
             d.test_plan_pytest_btn, d.code_generate_btn, t.diagnose_btn]
    for b in named: b.click()
    again = wait(lambda: all(b.isEnabled() for b in named) and "Error" in d.chat_display.toPlainText())
    pump(.1)
    say(told=dict(chat=d.chat_display.toPlainText(), diagnosis=d.troubleshoot_results.toPlainText(),
        tests=d.test_results.toPlainText(), device_tests=d.device_test_results.toPlainText(),
        plan=d.test_plan_overview.toPlainText(), pytest=d.test_plan_pytest_script.toPlainText(),
        code=d.code_results.toPlainText(), other_diagnosis=t.results_text.toPlainText(),
        models=m.status_text.toPlainText()), again=again, boxes=BOXES,
        asked=[u for u in asked if "://" in u], train=button(m, "Train").isEnabled())
    ''' % how)
    for window, text in out["told"].items():
        assert "There is no server yet. Add one: Server > Add TGEN Chassis." in " ".join(text.split()), window
        assert "Thinking" not in text and "Generating" not in text, window
    assert out["again"] and out["asked"] == [] and not out["train"]
    assert all("There is no server yet" in b[2] for b in out["boxes"])


def test_the_button_of_the_devices_tab_needs_no_device():
    """It said "Please select a device first.", also for a plain question."""
    out = run('''
    opened = []
    AIUnifiedDialog.exec_ = lambda d: opened.append(d.context.get("device_id"))
    D = w.devices_tab; D.devices_table.clearSelection(); BOXES.clear()
    D.ai_assistant_button.click(); pump(.1)
    say(opened=opened, boxes=[str(b) for b in BOXES])
    ''')
    assert out["opened"] == [None] and out["boxes"] == []
