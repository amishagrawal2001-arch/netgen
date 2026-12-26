"""Setup RDMA, Setup DPDK and the DPDK wizard show what the server needs
before an install starts, and why an install did not work."""
import pytest

pytest.importorskip("PyQt5")

from tests.client_window import run_client  # noqa: E402
from tests.test_dpdk_only_what_the_card_needs import (  # noqa: E402,F401
    NOTHING, NVIDIA, FakeServer, open_on, pick,
)
from tests.test_install_checks_shown import BLOCKED, READY  # noqa: E402
from utils.dpdk_orchestrator import install_checks, install_reason  # noqa: E402

CHECKS = "/api/admin/install_checks/dpdk?fresh=1"
INSTALL = "/api/admin/install_dpdk"


# ─── DPDK: the window and the wizard ─────────────────────────────────────────

def _start(open_on, server):  # noqa: F811
    # An error in the fake server would end the whole run.
    server.log = server.log or [{"running": True, "log": ""}] * 9
    d = open_on(server)
    if d.kind == "wizard":
        d.run()         # the plan; the install is the first step
    return d


def test_dpdk_does_not_start_on_a_server_that_is_not_ready(open_on, pick):  # noqa: F811
    server = FakeServer(NOTHING, [NVIDIA])
    server.answers[CHECKS] = BLOCKED
    d = _start(open_on, server)
    assert server.posts == []
    assert "Set your proxy, then check again." in d.text()
    # Text of the server, never HTML.
    assert "archive.ubuntu.com" in d.text()
    if d.kind == "dialog":
        assert BLOCKED["summary"] in d.text()
        assert d.page._run_btn.text() == "Check again"
        d.run()
        assert server.posts == [] and BLOCKED["summary"] in d.text()
    # Fixed on the server meanwhile.
    server.answers[CHECKS] = READY
    d.run()
    if d.kind == "dialog":
        assert READY["summary"] in d.text() and server.posts == []
        assert d.page._run_btn.text() == "Run All Steps"
        d.run()
    assert server.paths() == [INSTALL]


@pytest.mark.parametrize("answer", [
    {"_status_code": 404, "error": "not found"}, {"success": True},
    {"_status_code": 500, "error": "The check did not work: no apt"}])
def test_a_server_without_the_checks_works_as_before(open_on, pick, answer):  # noqa: F811
    server = FakeServer(NOTHING, [NVIDIA])
    server.answers[CHECKS] = answer
    d = _start(open_on, server)
    if d.kind == "dialog":
        assert "action(s) needed" in d.text()
        d.run()
    assert server.paths() == [INSTALL]


def test_dpdk_that_is_here_needs_no_check(open_on, pick):  # noqa: F811
    server = FakeServer({**NOTHING, "dpdk_installed": True,
                         "tx_worker_exists": True}, [NVIDIA])
    server.answers[CHECKS] = BLOCKED
    d = open_on(server)
    if d.kind == "dialog":
        assert "action(s) needed" in d.text()


def test_the_reason_of_a_failed_install_comes_first(open_on, pick):  # noqa: F811
    server = FakeServer(NOTHING, [NVIDIA])
    server.log = [{
        "running": False, "return_code": 1, "log_path": "/tmp/x.log",
        "log": "one\nDPDK-RESULT failed reason=Not enough <disk> space.\n"}]
    d = _start(open_on, server)
    if d.kind == "dialog":
        d.run()         # asks for the log at once, the wizard after 5 s
    else:
        d.page._ask_install()
    # As text: a part of it could look like HTML.
    assert ("Not enough <disk> space." if d.kind == "dialog"
            else "Not enough &lt;disk&gt; space.") in d.text()
    assert "/tmp/x.log" in d.text() and "Common causes" not in d.text()
    assert "Not enough <disk> space." in d.rows()[0]


def test_reading_the_answers():
    assert install_checks(READY) == READY
    for data, err in ((READY, "timeout"), (None, ""), ({"checks": 3}, ""),
                      ({"error": "no"}, "")):
        assert install_checks(data, err) is None
    log = "\x1b[0mDPDK-RESULT ok reason=\nRDMA-RESULT failed reason=no net \n"
    assert install_reason(log) == ""
    assert install_reason(log, "RDMA") == "no net"
    assert install_reason(None) == ""


# ─── RDMA ────────────────────────────────────────────────────────────────────

RDMA = """
from widgets.setup_rdma_dialog import SetupRdmaDialog
def asked(path):
    return [a[2] for a in SERVERS[0].asked if a[1] == path]
CHECKS, INSTALL = "/api/admin/install_checks/rdma", "/api/admin/install_rdma"
A = SERVERS[0].answers
d = SetupRdmaDialog(SERVERS[0].url, parent=w); d.show()
first = (d.install_btn.isEnabled(), d.status_label.text())
wait(lambda: d.install_btn.isEnabled())
"""


def test_rdma_does_not_start_on_a_server_that_is_not_ready():
    out = run_client(RDMA + f"""
say(first=first, button=d.install_btn.text(), text=d.log_view.toPlainText(),
    status=d.status_label.text())
A[CHECKS] = {READY!r}
d.install_btn.click(); wait(lambda: d.install_btn.text() == "Install")
say(posts=len(asked(INSTALL)), checks=len(asked(CHECKS)), button2=d.install_btn.text())
d.install_btn.click(); wait(lambda: asked(INSTALL))
say(posts2=len(asked(INSTALL)), boxes=BOXES)
""", before=f"""
SERVERS[0].answers["/api/admin/install_checks/rdma"] = {BLOCKED!r}
""")
    assert out["first"][0] is False and "Checking the server" in out["first"][1]
    assert out["button"] == "Check again"
    assert "Set your proxy, then check again." in out["text"]
    assert "<b>archive.ubuntu.com</b>" in out["text"]
    assert out["text"].startswith(BLOCKED["summary"])
    assert out["status"] == "Fix this on the server, then check again."
    assert out["posts"] == 0 and out["checks"] == 2
    assert out["button2"] == "Install" and out["posts2"] == 1


@pytest.mark.parametrize("code, log, said", [
    (1, "RDMA-RESULT failed reason=Not installed: perftest.",
     "✗ RDMA is not ready. Not installed: perftest."),
    (0, "RDMA-RESULT ok reason=RDMA tests can run. DPDK can't.",
     "✓ RDMA install complete. RDMA tests can run. DPDK can't."),
    (0, "RDMA-RESULT ok reason=", "✓ RDMA install complete. Review"),
    (2, "an older server", "✗ install_rdma.sh exited rc=2."),
])
def test_rdma_tells_how_the_install_ended(code, log, said):
    """No checks on this server: it installs as before."""
    out = run_client(RDMA + """
say(status=d.status_label.text(), button=d.install_btn.text())
d.install_btn.click()
wait(lambda: d._install_finished)
say(end=d.status_label.text(), again=d.install_btn.isEnabled())
""", before=f"""
SERVERS[0].answers.update({{
    "/api/admin/install_rdma": {{"started": True, "pid": 7}},
    "/api/admin/install_rdma/log": {{"running": False, "return_code": {code},
                                     "log": {log!r}}}}})
""")
    assert out["status"] == "Ready to install." and out["button"] == "Install"
    assert out["end"].startswith(said) and out["again"]
