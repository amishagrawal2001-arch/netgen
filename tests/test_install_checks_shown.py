"""The admin console and the client show what a server needs before DPDK or the
RDMA tools can be installed, and why the last install did not work.

Reported: the DPDK install "failed at step 1" without a reason, the RDMA
install was called "finished" although its tools were not there, and the
install log kept the line about RDMA when DPDK was chosen.
"""
import json
import threading
import time

import pytest

from tests._admin_page import health, run_page

READY = {"kind": "dpdk", "can_start": True, "checks": [
    {"id": "internet", "name": "Internet", "state": "ok", "text": "Reachable.",
     "fix": ""},
    {"id": "nvidia", "name": "NVIDIA packages", "state": "note",
     "text": "From the folder 3.3.0.", "fix": ""}],
    "summary": "Everything needed is there. The install can start."}
BLOCKED = {"kind": "dpdk", "can_start": False, "checks": [
    {"id": "internet", "name": "Internet", "state": "stop",
     "text": "This server can't reach <b>archive.ubuntu.com</b>.",
     "fix": "Set your proxy, then check again."},
    {"id": "disk", "name": "Disk space", "state": "ok", "text": "56 GB free.",
     "fix": ""}],
    "summary": "The install can't work yet: 1 thing to fix first."}


# ─── the server ──────────────────────────────────────────────────────────────

@pytest.fixture
def server(monkeypatch):
    import run_tgen_server as server
    from resources.dpdk import install_checks
    server._INSTALL_CHECKS.clear()
    asked = []

    def check(kind, rebuild=False, no_dpdk_drivers=()):
        asked.append((kind, rebuild))
        assert no_dpdk_drivers == server._NO_PMD_DRIVERS
        return dict(READY, kind=kind)
    monkeypatch.setattr(install_checks, "check", check)
    server.asked = asked
    yield server
    server._INSTALL_CHECKS.clear()


def get(server, path):
    return server.app.test_client().get(f"/api/admin/install_checks/{path}")


def test_the_server_answers_for_each_kind(server):
    assert get(server, "rdma").get_json() == dict(READY, kind="rdma")
    assert get(server, "dpdk?rebuild=1").get_json()["can_start"] is True
    # "Reinstall RDMA" asks for more than "Install".
    assert get(server, "rdma?rebuild=1").status_code == 200
    assert get(server, "docker").status_code == 200
    assert get(server, "ollama?rebuild=1").status_code == 200
    assert server.asked == [("rdma", False), ("dpdk", True), ("rdma", True),
                            ("docker", False), ("ollama", False)]
    assert get(server, "vim").status_code == 404


def test_the_same_question_is_not_worked_out_twice(server, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: now[0])
    get(server, "dpdk"), get(server, "dpdk")
    assert len(server.asked) == 1
    get(server, "dpdk?rebuild=1")           # another question
    assert len(server.asked) == 2
    now[0] += 3
    get(server, "dpdk?fresh=1")             # "Check again"
    assert len(server.asked) == 3
    now[0] += 31
    get(server, "dpdk")
    assert len(server.asked) == 4


def test_two_people_at_once_get_one_check(server, monkeypatch):
    from resources.dpdk import install_checks
    plain = install_checks.check

    def slow(*a, **kw):
        time.sleep(.3)
        return plain(*a, **kw)
    monkeypatch.setattr(install_checks, "check", slow)
    people = [threading.Thread(target=get, args=(server, "dpdk?fresh=1"))
              for _ in range(3)]
    for p in people:
        p.start()
    for p in people:
        p.join()
    assert len(server.asked) == 1


def test_an_install_makes_the_answer_old(server, monkeypatch):
    get(server, "dpdk")
    monkeypatch.setattr(server, "_install_state_save", lambda: None)
    monkeypatch.setattr(server, "_admin_audit", lambda *a, **k: None)
    for key in list(server._ADMIN_INSTALL_RDMA_STATE):
        monkeypatch.setitem(server._ADMIN_INSTALL_RDMA_STATE, key, None)
    server._install_started("rdma", None, "/tmp/x", None, None)
    get(server, "dpdk")
    assert len(server.asked) == 2


def test_the_check_says_that_netgen_installs_something_else(server, monkeypatch):
    """It said "the install waits for it", and the start was refused. A new
    server gets the small tools it misses right after its first start."""
    plain = get(server, "docker").get_json()
    assert plain["can_start"] is True
    monkeypatch.setitem(server._ADMIN_PACKAGE_STATE, "started_at",
                        "2026-12-27T00:30:50")
    answer = get(server, "docker").get_json()       # also a kept answer says so
    assert answer["can_start"] is False
    assert answer["summary"].startswith("The install can't work yet: 1 thing")
    assert [c for c in answer["checks"] if c["id"] == "busy"] == [{
        "id": "busy", "name": "Package system", "state": "stop",
        "text": "The package install is running.",
        "fix": "Wait until it has finished, then check again."}]
    assert [c for c in answer["checks"] if c["id"] != "busy"] == \
        [c for c in plain["checks"] if c["id"] != "busy"]
    monkeypatch.setitem(server._ADMIN_PACKAGE_STATE, "started_at", None)
    assert get(server, "docker").get_json() == plain
    assert len(server.asked) == 1


def test_a_running_install_is_no_reason_against_itself(server, monkeypatch):
    monkeypatch.setattr(server, "_job_result", lambda kind: (kind == "rdma", None))
    assert get(server, "rdma").get_json()["can_start"] is True
    assert "The RDMA install is running." in str(get(server, "dpdk").get_json())


def test_a_check_that_breaks_says_so(server, monkeypatch):
    from resources.dpdk import install_checks

    def check(*a, **k):
        raise RuntimeError("no apt")
    monkeypatch.setattr(install_checks, "check", check)
    answer = get(server, "dpdk")
    assert answer.status_code == 500 and "no apt" in answer.get_json()["error"]
    assert server._INSTALL_CHECKS == {}, "the next try asks again"


# ─── how the last installs ended ─────────────────────────────────────────────

@pytest.fixture
def ended(monkeypatch, tmp_path):
    """ended(kind, code, log): that install has ended."""
    import run_tgen_server as server
    states = {"dpdk": {}, "rdma": {}, "upgrade": {}}
    codes = {}
    monkeypatch.setattr(server, "_job_states", lambda: states)
    monkeypatch.setattr(server, "_install_result",
                        lambda kind: (False, codes[kind]))
    monkeypatch.setattr(server, "_job_result",
                        lambda kind: (False, codes[kind]))

    def end(kind, code, log, at="10:00"):
        path = tmp_path / f"{kind}.log"
        path.write_text(log)
        codes[kind] = code
        states[kind] = {"started_at": f"2026-12-25T{at}:00",
                        "finished_at": f"2026-12-25T{at}:30",
                        "log_path": str(path)}
        return server
    return end


def test_the_reason_is_told_for_each_kind(ended):
    ended("dpdk", 1, "Step 1: Pre-flight Checks\nDPDK-RESULT failed "
                     "reason=RDMA has to be set up first.\nFinished\n")
    server = ended("rdma", 1, "RDMA-RESULT failed reason=Not installed: "
                              "perftest.\n", at="11:00")
    done = server._ended_installs()
    assert done["dpdk"]["text"] == \
        "DPDK install failed: RDMA has to be set up first."
    assert done["rdma"]["reason"] == "Not installed: perftest."
    assert (done["dpdk"]["ok"], done["rdma"]["ok"]) == (False, False)
    assert server._last_install()["kind"] == "rdma"


def test_the_dpdk_log_has_the_rdma_result_too(ended):
    server = ended("dpdk", 0, "RDMA-RESULT ok reason=not this\n"
                              "DPDK-RESULT ok reason=\n")
    done = server._ended_installs()["dpdk"]
    assert done["reason"] == "" and done["text"] == "DPDK install finished."


def test_dpdk_stopped_right_after_its_rdma_part(ended):
    """The result of the RDMA part is not the one of DPDK."""
    server = ended("dpdk", 137, "RDMA-RESULT ok reason=RDMA tests can run.\n")
    assert server._ended_installs()["dpdk"]["reason"] == ""


def test_an_install_that_worked_can_have_something_to_say(ended):
    server = ended("rdma", 0, "RDMA-RESULT ok reason=RDMA tests can run. "
                              "DPDK can't be built yet.\n")
    done = server._ended_installs()["rdma"]
    assert done["ok"] and done["text"].endswith("DPDK can't be built yet.")


@pytest.mark.parametrize("log, text", [
    ("Step 4: Build DPDK\nninja failed\n", "at step 4 (Build DPDK)"),
    ("nothing\n", "DPDK install failed. See the log."),
])
def test_a_log_without_a_reason(ended, log, text):
    """Of an older version, or killed."""
    assert text in ended("dpdk", 1, log)._ended_installs()["dpdk"]["text"]


def test_a_log_that_is_gone(ended, tmp_path):
    server = ended("rdma", 1, "")
    (tmp_path / "rdma.log").unlink()
    assert server._ended_installs()["rdma"]["text"] == \
        "RDMA install failed. See the log."


# ─── the page ────────────────────────────────────────────────────────────────

NEEDS_DPDK = health(dpdk={"installed": False, "ready": False})
CHECKS = "GET /api/admin/install_checks/dpdk"
START = {"POST /api/admin/install_dpdk": {"json": {"started": True}}}


def test_the_page_checks_before_the_install_can_start():
    out = run_page("""
        const b = t.$('#ask-ok'), seen = [];
        t.routes['%s'] = 'hang';
        await t.click('#btn-install-dpdk'); seen.push(b.disabled, t.question());
        await t.advance(5000); seen.push(b.disabled);
        return seen;
    """ % CHECKS, health_answer=NEEDS_DPDK, extra=START)
    assert out[0] is True and "Checking internet, packages" in out[1]
    assert out[2] is True


def test_a_ready_server_can_start():
    out = run_page("""
        const b = t.$('#ask-ok');
        await t.click('#btn-install-dpdk'); const q = t.question(), off = b.disabled;
        await t.click('#ask-ok');
        return [off, q, t.posts('/api/admin/install_dpdk').length];
    """, health_answer=NEEDS_DPDK, extra={CHECKS: {"json": READY}, **START})
    assert out[0] is False and out[2] == 1
    for text in ("Internet: Reachable.", "From the folder 3.3.0.",
                 READY["summary"]):
        assert text in out[1]


def test_a_server_without_internet_can_not_start_until_it_is_fixed():
    out = run_page("""
        const b = t.$('#ask-ok'), seen = [];
        await t.click('#btn-install-dpdk'); seen.push(b.disabled, t.question());
        await t.advance(2000); seen.push(b.disabled);
        t.routes['%s'] = {json: %s};
        await t.click('#ask-recheck'); seen.push(b.disabled);
        seen.push(t.calls.map(c => c.path).filter(p => p.includes('install_checks')));
        await t.click('#ask-ok'); seen.push(t.posts('/api/admin/install_dpdk').length);
        return seen;
    """ % (CHECKS, json.dumps(READY)), health_answer=NEEDS_DPDK,
        extra={CHECKS: {"json": BLOCKED}, **START})
    assert out[0] is True and out[2] is True
    assert "Set your proxy, then check again." in out[1]
    assert BLOCKED["summary"] in out[1]
    # Text of the server, never HTML.
    assert "<b>archive.ubuntu.com</b>" in out[1]
    assert out[3] is False and out[5] == 1
    assert out[4][-1].endswith("?fresh=1") and "fresh" not in out[4][0]


def test_a_check_that_does_not_work_is_not_the_end():
    out = run_page("""
        await t.click('#btn-install-dpdk');
        const seen = [t.$('#ask-ok').disabled, t.question()];
        await t.click('#ask-ok');
        return [...seen, t.posts('/api/admin/install_dpdk').length];
    """, health_answer=NEEDS_DPDK, extra={
        CHECKS: {"status": 500, "json": {"error": "no apt"}}, **START})
    assert out[0] is False and out[2] == 1
    assert "The check did not work." in out[1] and "no apt" in out[1]


def test_an_old_answer_does_not_reach_the_next_question():
    """Closed while the check ran, and another install was asked for."""
    out = run_page("""
        await t.click('#btn-install-dpdk'); await t.click('#ask-cancel');
        await t.click('#btn-install-rdma'); await t.advance(6000);
        return [t.question(), t.$('#ask-ok').disabled];
    """, health_answer=health(
        dpdk={"installed": False, "ready": False},
        rdma={"perftest_installed": False}), extra={
        CHECKS: {"delay": 5000, "json": READY},
        "GET /api/admin/install_checks/rdma": {
            "json": dict(BLOCKED, kind="rdma")}})
    assert BLOCKED["summary"] in out[0] and READY["summary"] not in out[0]
    assert out[1] is True


def test_a_rebuild_asks_for_what_a_rebuild_needs():
    out = run_page("""
        await t.click('#btn-install-dpdk');
        return t.calls.map(c => c.path).filter(p => p.includes('install_checks'));
    """, extra={CHECKS: {"json": READY}})
    assert out == ["/api/admin/install_checks/dpdk?rebuild=1"]


def test_other_questions_have_no_checks():
    out = run_page("""
        await t.click('#btn-install-dpdk'); await t.click('#ask-cancel');
        await t.click('#btn-restart-server');
        return [t.question() !== '', t.$('#ask-checks').hidden, t.$('#ask-ok').disabled];
    """, health_answer=NEEDS_DPDK, extra={CHECKS: {"json": BLOCKED}})
    assert out == [True, True, False]


def _last(kind, ok, text, reason=""):
    return {"kind": kind, "ok": ok, "text": text, "reason": reason,
            "started": "2026-12-25T10:00:00Z", "ended": "2026-12-25T10:01:00Z",
            "log_path": f"/tmp/{kind}.log"}


FAILED = _last("dpdk", False, "DPDK install failed: no RDMA files.",
               "no RDMA files.")
WORKED = _last("rdma", True, "RDMA install finished.")
LOGS = {"GET /api/admin/install_dpdk/log": {
            "json": {"running": False, "return_code": 1, "log": "dpdk text"}},
        "GET /api/admin/install_rdma/log": {
            "json": {"running": False, "return_code": 0, "log": "rdma text"}}}


def test_the_card_says_why_the_last_install_failed():
    out = run_page("""
        return [t.text('#dpdk-last'), t.$('#dpdk-last').hidden, t.$('#rdma-last').hidden];
    """, health_answer=health(
        dpdk={"installed": False, "ready": False},
        last_install=WORKED, last_installs={"dpdk": FAILED, "rdma": WORKED}),
        extra=LOGS)
    assert out[0].startswith("DPDK install failed: no RDMA files.")
    assert out[1:] == [False, True]


def test_each_log_has_its_own_result_above_it():
    """The DPDK log was chosen, and the line said "RDMA install finished"."""
    out = run_page("""
        const line = () => t.text('#last-install'), seen = [];
        for (const k of ['dpdk', 'rdma', 'upgrade']) {
          await t.click(`.log-tab[data-source="${k}"]`); seen.push(line());
        }
        return seen;
    """, health_answer=health(
        last_install=WORKED, last_installs={"dpdk": FAILED, "rdma": WORKED}),
        extra=LOGS)
    assert "no RDMA files." in out[0] and "RDMA install" not in out[0]
    assert "DPDK install failed" not in out[0], "the tab and the mark say it"
    assert "RDMA install finished." in out[1] and "DPDK" not in out[1]
    assert "No upgrade was started" in out[2]


def test_an_older_server_answer_has_only_the_last_one():
    out = run_page("return t.text('#last-install');",
                   health_answer=health(last_install=WORKED))
    assert "RDMA install finished." in out
