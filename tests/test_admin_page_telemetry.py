"""The Telemetry card of the console."""
import json

import pytest

from tests._admin_page import health, run_page

GB = 1024 ** 3
READY = {
    "installed": True, "state": "ready", "text": "2 switches send data.", "port": 9090,
    "collector": {"running": True, "version": "1.41.0", "since": 65},
    "database": {"running": True, "version": "3.17.0", "since": 65}, "newer": {},
    "user": "netgen", "keep_days": 7, "keep_gb": 10, "limited_to": None, "stored": 1.2 * GB,
    "free": 50 * GB, "now": 2000000, "oldest": 2000000 - 3 * 86400, "switches": [], "servers": []}


def card(test, state=READY, **extra):
    return run_page(test, extra={
        "GET /api/telemetry/status": state if state.get("status") else {"json": state},
        "GET /api/telemetry/login": {"json": {"user": "netgen", "password": "s3cret-pw",
                                              "port": 9090}}, **extra})


SHOWN = """({pill: t.text('#p-tele'), text: t.text('#tele-text'),
             buttons: t.all('#card-telemetry button').filter(b => !b.hidden).map(b => b.textContent)})"""


def test_before_the_install():
    out = card(f"""const now = {SHOWN}; await t.click('#btn-install-telemetry');
                   return [now, t.question(), t.$('#tele-facts').hidden];""",
               {"installed": False, "state": "not_installed", "text": "Not installed."})
    assert out[0]["pill"] == "Not installed" and "One netgen server does it" in out[0]["text"]
    assert out[2] is True
    question = json.dumps(out[1])
    for word in ("Install telemetry on this server?", "7 days", "10 GB", "password"):
        assert word in question


def test_when_it_runs():
    out = card(f"""return [{SHOWN}, t.text('#tele-collector'), t.text('#tele-database'),
        t.text('#tele-stored'), t.text('#tele-address'), t.$('#tele-days').value,
        t.text('#tele-password')];""")
    assert out[0]["pill"] == "Ready" and out[0]["text"] == "2 switches send data."
    for name in ("Reinstall telemetry", "Stop", "Delete stored data…", "Copy", "Show password",
                 "New password", "Set"):
        assert name in out[0]["buttons"], name
    assert out[1].startswith("Running, version 1.41.0") and "3.17.0" in out[2]
    assert "the oldest value is 3 d" in out[3]
    assert out[4].endswith(":9090") and str(out[5]) == "7"
    assert out[6] == ""             # not before it is asked for


def test_where_it_sends():
    out = card("return t.$('#tele-sends').hidden;")
    assert out is True
    out = card("return [t.$('#tele-sends').hidden, t.text('#tele-sends-to')];", {
        **READY, "destinations": [
            {"name": "central", "label": "Sending", "text": ""},
            {"name": "<b>x", "label": "Login refused", "text": "x refused the login."}]})
    assert out == [False, "central: Sending · <b>x: Login refused. x refused the login."]


def test_after_an_install_nothing_runs():
    out = card(f"""const now = {SHOWN}; const look = t.$('#btn-tele-run').className;
                   await t.click('#btn-tele-run'); return [now, look, t.question()];""", {
        **READY, "state": "stopped", "text": "The telemetry server is stopped."},
        **{"POST /api/telemetry/run": {"json": {"ok": True, "port": 9090}}})
    assert out[0]["pill"] == "Stopped" and "Start" in out[0]["buttons"]
    assert out[1] == "" and not out[2], "it is the next step, and asks nothing"


def test_the_password_is_shown_and_hidden():
    out = card("""await t.click('#btn-tele-show'); const one = t.text('#tele-password');
                  await t.click('#btn-tele-show'); return [one, t.text('#tele-password')];""")
    assert out == ["password s3cret-pw", ""]


@pytest.mark.parametrize("state, pill, button", [
    ({"state": "stopped", "text": "Stopped."}, "Stopped", "Start"),
    ({"state": "problem", "text": "The database does not run: no space.",
      "database": {"running": False}}, "Does not run", "Start again"),
])
def test_when_it_does_not_run(state, pill, button):
    out = card(f"return {SHOWN};", {**READY, **state})
    assert out["pill"] == pill and out["text"] == state["text"] and button in out["buttons"]


def test_an_older_server_has_no_card():
    assert card("return t.$('#card-telemetry').hidden;", {"status": 404, "json": {}}) is True


@pytest.mark.parametrize("button, path, body, words", [
    ("#btn-tele-run", "/api/telemetry/run", {"do": "stop"}, "nobody can query"),
    ("#btn-tele-new", "/api/telemetry/login/new", {}, "stop working"),
])
def test_changes_ask_first(button, path, body, words):
    out = card(f"""await t.click('{button}'); const q = JSON.stringify(t.question());
        const before = t.calls.filter(c => c.method === 'POST').length;
        await t.click('#ask-ok');
        const sent = t.calls.filter(c => c.method === 'POST').map(c => [c.path || c.url || c.key, c.body]);
        return [q, before, sent];""", **{
        f"POST {path}": {"json": {"ok": True, "password": "n"}}})
    assert words in out[0] and out[1] == 0
    (sent,) = out[2]
    assert path in sent[0]
    assert (json.loads(sent[1]) if isinstance(sent[1], str) else sent[1]) == body


def test_the_data_is_only_deleted_after_a_word_is_typed():
    out = card("""await t.click('#btn-tele-delete'); const off = t.$('#ask-ok').disabled;
        await t.type('#ask-input', 'delete'); return [off, t.$('#ask-ok').disabled];""")
    assert out == [True, False]


def test_a_failed_install_is_said_on_its_card():
    last = {"kind": "telemetry", "ok": False, "text": "Telemetry install failed: no room.",
            "ended": "2026-12-30T04:00:00Z"}
    out = run_page("return [t.$('#telemetry-last').hidden, t.text('#telemetry-last'), "
                   "t.$('#tools-last').hidden];",
                   health_answer=health(last_installs={"telemetry": last}, last_install=last),
                   extra={"GET /api/telemetry/status": {"json": READY}})
    assert out[0] is False and "no room" in out[1] and out[2] is True
