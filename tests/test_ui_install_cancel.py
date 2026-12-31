"""The button Cancel Install in every window of the client that follows an
install on a server. "why there no cancel install option in the client, pls
provide": one that stood still at 0 % could only be waited for."""
import textwrap

import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402
from tests.test_dpdk_only_what_the_card_needs import (  # noqa: E402,F401
    NOTHING, NVIDIA, Dialog, FakeServer, pick,
)
from tests.test_ui_ai_window import BEFORE, BEHIND  # noqa: E402

CANCEL = '''
from widgets.tool_install_dialog import CancelButton
OLLAMA, THE_MODEL, DOCKER = (f"/api/admin/install/{k}/cancel" for k in ("ollama", "model", "docker"))
QUESTION = []
def answer(word):
    """Press this button in the question that comes next."""
    def press():
        box = app.activeModalWidget()
        if not isinstance(box, QMessageBox):
            QTimer.singleShot(20, press); return
        QUESTION[:] = [box.text(), box.informativeText(), box.defaultButton().text()]
        [b for b in box.buttons() if b.text() == word][0].click()
    QTimer.singleShot(0, press)
def cancel_button(d):
    b, = d.findChildren(CancelButton); return b
def runs(log="[INFO] Downloads\\n", **more):
    return {"running": True, "return_code": None, "log": log, "can_cancel": True, "cancelling": False,
            "cancel_text": "", "cancelled": False, **more}
def ended(log="[INFO] Downloads\\n", **more):
    return {"running": False, "return_code": 130, "log": log, "can_cancel": False, "cancelling": False,
            "cancel_text": "", "cancelled": True, **more}
'''


def ai(snippet):
    return run_client("from widgets.ai_window import open_for\n" + BEHIND + CANCEL + '''
def begin(_h):
    S.answers[TOOL + "/log"] = runs(then="model"); return {"started": True}
S.answers[TOOL] = begin
install_menu()["Install Netgen AI..."].trigger(); d = install(); b = cancel_button(d)
wait(lambda: d.go.isEnabled()); before = b.isVisible()
d.go.click(); wait(lambda: b.isVisible() and b.isEnabled())
''' + textwrap.dedent(snippet), before=BEFORE)


def test_an_install_is_cancelled_after_a_question():
    out = ai('''
    there = [before, b.isVisible(), b.text()]
    answer("Let It Go On"); b.click(); pump(.3); kept = [sent(OLLAMA), b.isEnabled(), list(QUESTION)]
    def cancelled(_h):
        S.answers[TOOL + "/log"] = runs(can_cancel=False, cancelling=True, cancel_text="It sets up packages.", then="model")
        return {"cancelling": ["ollama"]}
    S.answers[OLLAMA] = cancelled
    answer("Cancel Install"); b.click(); wait(lambda: "packages" in d.status.text())
    going = [b.text(), b.isEnabled(), d.status.text()]
    S.answers[TOOL + "/log"] = ended(then=""); wait(lambda: not b.isVisible())
    end = [d.status.text(), d.go.text(), d.go.isEnabled(), d.installed, d.progress.isVisible()]
    asked = len([1 for m, p, _b in S.asked if (m, p) == ("POST", TOOL)])
    d.go.click(); wait(lambda: "Install" == d.go.text() and d.go.isEnabled()); d.go.click(); wait(lambda: b.isVisible() and b.isEnabled())
    say(there=there, kept=kept, going=going, end=end, sent=len(sent(OLLAMA)), again=b.text(), boxes=BOXES,
        window=in_window(), starts=[asked, len([1 for m, p, _b in S.asked if (m, p) == ("POST", TOOL)])])
    ''')
    assert out["there"] == [False, True, "Cancel Install"]
    assert out["kept"][:2] == [[], True]
    question, more, default = out["kept"][2]
    assert "Cancel the install of Netgen AI on" in question and "stays on the server" in more
    assert default == "Let It Go On"
    assert out["going"][:2] == ["Cancelling…", False] and "It sets up packages." in out["going"][2]
    assert "Cancelled. The install of Netgen AI did not finish." in out["end"][0]
    assert out["end"][1:] == ["Install Again…", True, False, False]
    assert out["sent"] == 1 and out["again"] == "Cancel Install" and out["starts"] == [1, 2]
    assert out["boxes"] == [] and out["window"] == []


@pytest.mark.parametrize("here, words", [
    (False, "Ollama is installed, its language model is not"), (None, "Ollama is installed, its language model is not"),
    # Seen on new machines: the model had come in that moment, or its first question was cancelled.
    (True, "It is installed, so Netgen AI can be used")])
def test_the_language_model_alone_is_cancelled_and_ollama_stays(here, words):
    out = ai('''
    S.answers[TOOL + "/log"] = ended(return_code=0, cancelled=False, then="model")
    S.answers[MODEL + "/log"] = runs("[INFO]   0% of 2019 MB\\n")
    wait(lambda: d.kind == "model" and b.isEnabled())
    def cancelled(_h):
        S.answers[MODEL + "/log"] = ended("[INFO]   0% of 2019 MB\\n", model_here=HERE); return {"cancelling": ["model"]}
    S.answers[THE_MODEL] = cancelled
    answer("Cancel Install"); b.click(); wait(lambda: not b.isVisible())
    say(end=d.status.text(), sent=[len(sent(OLLAMA)), len(sent(THE_MODEL))], boxes=BOXES)
    '''.replace("HERE", repr(here)))
    assert words in out["end"] and out["sent"] == [0, 1]
    assert out["boxes"] == []


@pytest.mark.parametrize("log, code, words, off", [
    ('{"running": True, "return_code": None, "log": "x\\n"}', None, "", True),      # an older server
    ("runs()", "(404, {'error': 'Not found'})", "older netgen", True),
    ("runs()", "(500, {'error': 'no room for the file'})", "No room for the file. The install goes on.", False),
    ("runs()", "(403, {'error': 'x', 'code': 'insufficient_role'})", "The install goes on.", False)],
    ids=["older", "unknown", "error", "viewer"])
def test_a_server_that_can_not_do_it(log, code, words, off):
    out = ai(f'''
    S.answers[TOOL + "/log"] = {log}
    if {code!r} is None:
        wait(lambda: b.toolTip() and not b.isEnabled())
    else:
        S.answers[OLLAMA] = {code}
        answer("Cancel Install"); b.click(); wait(lambda: "goes on" in d.status.text()); pump(1)
        {"S.answers[TOOL + '/log'] = {'running': True, 'return_code': None, 'log': ''}; pump(1)" if off else "pass"}
    say(shown=b.isVisible(), on=b.isEnabled(), text=b.text(), tip=b.toolTip(), status=d.status.text(), boxes=BOXES)
    ''')
    assert out["shown"] and out["text"] == "Cancel Install" and out["on"] is not off
    assert words in out["status"] and out["boxes"] == []
    assert ("Upgrade it first" in out["tip"]) is off


def test_an_install_that_ended_while_the_question_was_open():
    out = ai('''
    def late():
        S.answers[TOOL + "/log"] = ended("OLLAMA-RESULT failed reason=No room.\\n", return_code=1, cancelled=False, then="")
        wait(lambda: not b.isVisible()); answer("Cancel Install")
    QTimer.singleShot(0, late); b.click(); pump(.4)
    say(sent=sent(OLLAMA), end=d.status.text())
    ''')
    assert out["sent"] == [] and "No room" in out["end"]


def test_behind_the_window_a_cancelled_one_is_no_failure():
    out = ai('''
    d.close_button.click(); wait(chips)
    S.answers[TOOL + "/log"] = runs(can_cancel=False, cancelling=True); wait(lambda: "Cancelling" in chips()[0]); chip = chips()
    S.answers[TOOL + "/log"] = ended(then=""); wait(lambda: not chips())
    say(chip=chip, bar=w.statusBar().currentMessage(), boxes=BOXES,
        notes=[x.text() for x in w.findChildren(QMessageBox) if x.isVisible()])
    ''')
    assert len(out["chip"]) == 1 and out["boxes"] == [] and out["notes"] == []
    assert "Cancelled. The install of Netgen AI did not finish." in out["bar"]


def test_the_rdma_window():
    out = run_client(CANCEL + '''
from widgets.setup_rdma_dialog import SetupRdmaDialog
d = SetupRdmaDialog(S.url, parent=w); d.show(); b = d.cancel_btn; before = b.isVisible()
wait(d.install_btn.isEnabled); d.install_btn.click(); wait(lambda: d._poll_timer is not None)
d._poll_timer.setInterval(100); wait(lambda: b.isVisible() and b.isEnabled()); there = b.isVisible()
def cancelled(_h):
    A[LOG] = runs(can_cancel=False, cancelling=True, cancel_text="It sets up packages."); return {"cancelling": ["rdma"]}
A["/api/admin/install/rdma/cancel"] = cancelled
answer("Cancel Install"); b.click(); wait(lambda: "packages." in d.status_label.text()); going = [d.status_label.text(), b.text()]
A[LOG] = ended(); wait(d.install_btn.isEnabled)
say(before=before, there=there, going=going, q=QUESTION[0], end=d.status_label.text(), after=b.isVisible(), boxes=BOXES)
''', before='''
S = SERVERS[0]; A = S.answers; LOG = "/api/admin/install_rdma/log"
A["/api/admin/install_checks/rdma"] = {"can_start": True, "summary": "", "checks": []}
def begin(_h):
    A[LOG] = {"running": True, "return_code": None, "log": "x\\n", "can_cancel": True, "cancelling": False}
    return {"started": True}
A["/api/admin/install_rdma"] = begin
''')
    assert (out["before"], out["there"], out["after"]) == (False, True, False)
    assert out["going"] == ["Cancels the install… It sets up packages.", "Cancelling…"]
    assert "the RDMA tools" in out["q"] and out["end"].startswith("Cancelled.") and out["boxes"] == []


@pytest.mark.parametrize("kind", ["dialog", "wizard"])
def test_both_dpdk_windows(qapp, pick, monkeypatch, kind):  # noqa: F811
    import widgets.tool_install_dialog as tool
    asked = []
    monkeypatch.setattr(tool.CancelButton, "_agreed", lambda _s, name: asked.append(name) or True)
    monkeypatch.setattr(tool, "cancel", lambda server, what: asked.append((server, what)) or "")
    monkeypatch.setattr(tool, "in_background", lambda _w, work, done: done(work(), None))
    server = FakeServer(NOTHING, [NVIDIA])
    on = {"running": True, "can_cancel": True, "log": "Step 5"}
    server.log = [on] * 3
    d = Dialog(kind, server, monkeypatch)
    b = d.page._cancel_btn
    assert b.isHidden()
    d.run()
    ask = d.page._poll_install_dpdk_log if kind == "dialog" else d.page._ask_install
    ask()
    assert not b.isHidden() and b.isEnabled()
    server.log = [{**on, "can_cancel": False, "cancelling": True, "cancel_text": "It puts files in their place."}] * 2
    b.click()
    assert asked[1][1] == "dpdk" and b.text() == "Cancelling…" and not b.isEnabled()
    assert "It puts files in their place." in d.text()
    server.log = [{"running": False, "return_code": 130, "cancelled": True, "log": "Step 5"}] * 3
    ask()
    assert b.isHidden() and "Cancelled." in d.text() and "cancelled" in d.rows()[0] and "✗" not in d.rows()[0]
    # Nothing after it ran, and it can be started again.
    assert server.paths() == ["/api/admin/install_dpdk"]
    server.log = [on] * 3
    d.run()
    assert server.paths() == ["/api/admin/install_dpdk"] * 2
    ask()
    assert not b.isHidden() and b.isEnabled()
    d.w.close()
