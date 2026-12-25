"""Setup DPDK and its wizard: a question before something ends, a way to go on
when the server does not answer, and what the server says about hugepages."""
import re

import pytest

pytest.importorskip("PyQt5")
from PyQt5.QtGui import QColor, QPalette  # noqa: E402
from PyQt5.QtWidgets import (  # noqa: E402
    QApplication, QComboBox, QDialog, QLabel, QListWidget, QMessageBox,
    QTextBrowser,
)

from tests.test_dpdk_only_what_the_card_needs import (  # noqa: E402,F401
    INSTALLED, INTEL, NO_MEMORY, NOTHING, NVIDIA, URL, Dialog, FakeServer,
    open_on, pick, with_cards,
)
from tests.test_ui_dpdkwin_blast import client  # noqa: E402
from widgets import dpdk_cards  # noqa: E402

BROADCOM = {"name": "ens2f0np0", "pci": "0000:41:00.0", "driver": "bnxt_en",
            "vendor": "Broadcom", "ipv4": ["10.0.0.7"], "link": "up"}
IOMMU_ON = {**INSTALLED, "iommu_enabled": True}


# ─────────────────────────────── the question before a bind


@pytest.fixture
def asked(monkeypatch, pick):  # noqa: F811
    """[(question, what it says more)]; `asked.agree` is the answer."""
    class Asked(list):
        agree = False
    seen = Asked()

    def ask(_parent, _title, text, more, _yes, _no="Cancel"):
        seen.append((text, more))
        return seen.agree
    monkeypatch.setattr(dpdk_cards, "ask", ask)
    for module in ("dpdk_make_ready_dialog", "dpdk_quick_start_wizard"):
        monkeypatch.setattr(f"widgets.{module}.ask_to_bind",
                            dpdk_cards.ask_to_bind)
    return seen


def test_a_card_is_bound_only_after_a_question(open_on, pick, asked):  # noqa: F811
    server = FakeServer(IOMMU_ON, [NVIDIA, BROADCOM])
    d = open_on(server)
    pick.append("ens2f0np0")
    d.run()
    (text, more), = asked
    assert "Bind ens2f0np0 to DPDK?" in text
    assert "10.0.0.7 goes away" in more and "after a reboot" in more
    assert "Unbind" in more
    assert server.posts == [] and "—" in d.rows()[-1]
    if d.kind == "dialog":
        # The main button asks for a card once more.
        asked.agree = True
        pick.append("ens2f0np0")
        d.run()
        assert server.posts == [("/api/dpdk/bind", {
            "interface": "ens2f0np0", "pci": "0000:41:00.0"})]
        assert d.said_ready()


def test_a_card_that_needs_no_bind_needs_no_question(open_on, pick, asked):  # noqa: F811
    d = open_on(FakeServer(IOMMU_ON, [NVIDIA, BROADCOM]))
    pick.append("ens3f0np0")
    d.run()
    assert asked == [] and d.said_ready()


def test_a_card_without_a_driver_is_bound_by_the_name_it_had(open_on, pick, asked):  # noqa: F811
    """An unbind can leave a card without a driver, and so without a name."""
    asked.agree = True
    server = FakeServer(IOMMU_ON, [NVIDIA, {
        **BROADCOM, "driver": "unknown", "status": "unbound", "ipv4": [],
        "name": "0000:41:00.0 (no interface)", "former_name": "ens2f0np0"}])
    d = open_on(server)
    pick.append("ens2f0np0")
    d.run()
    assert server.posts == [("/api/dpdk/bind", {
        "interface": "ens2f0np0", "pci": "0000:41:00.0"})]
    assert "Bind ens2f0np0 to DPDK?" in asked[0][0] and d.said_ready()


def test_the_default_of_a_question_is_no(qapp, monkeypatch):
    seen = []

    def exec_(box):
        seen.append((box.defaultButton().text(), box.escapeButton().text()))
        box.escapeButton().click()
    monkeypatch.setattr(QMessageBox, "exec_", exec_)
    assert dpdk_cards.ask(None, "t", "x", "y", "Reboot Now", "Later") is False
    assert seen == [("Later", "Later")]


# ─────────────────────────────── the list of cards


def proposed(monkeypatch, cards, **kw):
    """The card that the list has chosen when it opens, and its rows."""
    shown = []

    def exec_(dialog):
        box = dialog.findChild(QComboBox)
        shown.append((box.currentData(),
                      [box.itemText(i) for i in range(box.count())]))
    monkeypatch.setattr(QDialog, "exec_", exec_)
    dpdk_cards.choose_card(None, cards, **kw)
    return shown[0]


def test_the_port_that_is_selected_in_the_tree_is_proposed(qapp, monkeypatch):
    free = {**INTEL, "link": "up"}
    assert proposed(monkeypatch, [NVIDIA, free, BROADCOM],
                    selected="ens2f0np0")[0] == "ens2f0np0"
    # Not one that DPDK can not use, or that keeps the server reachable.
    onboard = {"name": "eno1", "driver": "tg3", "pci": "0000:04:00.0"}
    mgmt = {**BROADCOM, "management": True}
    assert proposed(monkeypatch, [onboard, mgmt, free],
                    selected="eno1")[0] == "ens1f0"
    assert proposed(monkeypatch, [onboard, mgmt, free],
                    selected="ens2f0np0")[0] == "ens1f0"


def test_a_card_that_linux_uses_is_not_proposed(qapp, monkeypatch):
    free = {**INTEL, "link": "up", "speed_mbps": 25000}
    card, rows = proposed(monkeypatch, [BROADCOM, free])
    assert card == "ens1f0"
    assert "10.0.0.7" in rows[0] and "25 Gb/s" in rows[1]


def test_the_windows_get_the_port_of_their_own_server():
    out = client("""
select(0, "enp160s0f0np0")
from widgets.dpdk_make_ready_dialog import MakeDpdkReadyDialog
from widgets.dpdk_quick_start_wizard import DpdkQuickStartWizard
got = []
def keep(d):
    got.append(d._selected_iface if hasattr(d, "_selected_iface")
               else d.page(d.pageIds()[3])._selected_iface)
MakeDpdkReadyDialog.exec_ = DpdkQuickStartWizard.exec_ = keep
MakeDpdkReadyDialog.exec = DpdkQuickStartWizard.exec = keep
w.show_dpdk_make_ready_dialog(); w.show_dpdk_quick_start_wizard()
w.show_dpdk_blast_flow_dialog(); keep(w._blast_dialogs[-1])
select(0); w.show_dpdk_make_ready_dialog()
say(got=got, other=w._port_selected_on(SERVERS[1].url))
""")
    assert out["got"] == ["enp160s0f0np0"] * 3 + [None]
    assert out["other"] is None


# ─────────────────────────────── a server that does not answer


def test_try_again_after_an_error(qapp, monkeypatch):
    server = FakeServer(IOMMU_ON, [NVIDIA])
    server.answers["/api/dpdk/status"] = {"_status_code": 500,
                                          "error": "no answer from devbind"}
    d = Dialog("dialog", server, monkeypatch)
    button = d.w._run_btn
    assert "no answer from devbind" in d.text()
    assert button.isEnabled() and button.text() == "Try again"
    del server.answers["/api/dpdk/status"]
    button.click()
    assert d.rows() and "already ready" in d.text()
    assert button.text() == "Choose another card…"
    d.w.close()


def test_try_again_when_the_last_check_fails(qapp, monkeypatch, pick):  # noqa: F811
    server = FakeServer(IOMMU_ON, [NVIDIA])
    d = Dialog("dialog", server, monkeypatch)
    server.status["tx_worker_exists"] = False       # gone meanwhile
    pick.append("ens3f0np0")
    d.run()
    assert "not ready" in d.text()
    assert d.w._run_btn.isEnabled() and d.w._run_btn.text() == "Try again"
    d.w._run_btn.click()
    assert "Install DPDK" in d.rows()[0]
    d.w.close()


# ─────────────────────────────── the install and the hugepages


def test_the_install_goes_on_without_the_window(qapp, monkeypatch):
    server = FakeServer(NOTHING, [NVIDIA])
    server.log = [{"running": True, "phase": {"current_step": 2,
                                              "total_steps": 9}}]
    d = Dialog("dialog", server, monkeypatch)
    d.run()
    assert d.w._close_btn.text() == "Close"
    assert "Step 2/9" in d.text()
    assert "The install goes on on the server" in d.text()
    d.w.close()


def test_a_part_of_the_hugepages_gets_no_tick(open_on, pick):  # noqa: F811
    server = FakeServer({**NO_MEMORY, "iommu_enabled": True}, [NVIDIA])
    server.answers["/api/dpdk/hugepages"] = {
        "success": True, "requested": 1024, "actual_allocated": 300,
        "message": "Only 300 of 1024 pages could be set aside."}
    d = open_on(server)
    pick.append("ens3f0np0")
    server_status = dict(server.status)
    server.status = {**server_status, "hugepages_configured": True,
                     "hugepages_available": 300}
    d.run()
    row = d.rows()[0]
    assert row.strip().startswith("!") and "✓" not in row
    assert "Only 300 of 1024" in row
    # It goes on with them, and the end says it once more.
    assert d.said_ready() and "Only 300 of 1024" in d.text()


def test_pages_of_1_gb_can_be_chosen(qapp, monkeypatch, pick):  # noqa: F811
    server = FakeServer(NO_MEMORY, [NVIDIA])
    d = Dialog("dialog", server, monkeypatch)
    assert d.w._hugepage_1gb.isEnabled()
    d.w._hugepage_1gb.click()
    assert d.w._hugepages.value() == 4
    pick.append("ens3f0np0")
    d.run()
    (path, body), = server.posts
    assert path == "/api/dpdk/hugepages"
    assert (body["num_pages"], body["page_size"]) == (4, "1GB")
    d.w.close()


# ─────────────────────────────── the reboot

REBOOT = """
from widgets.dpdk_make_ready_dialog import MakeDpdkReadyDialog
RUNS["s1"] = {"stream_id": "s1", "stream_name": "nightly", "status": "Running",
              "interface": "ens5f0"}
A["/api/device/database/devices"] = {"devices": [
    {"device_name": "r1", "status": "Running"}, {"status": "Stopped"}]}
d = MakeDpdkReadyDialog(SERVERS[0].url, parent=w)
d.show(); wait(lambda: d._run_btn.isEnabled())
"""
IOMMU_OFF = """
A["/api/dpdk/status"]["iommu_enabled"] = False
CARD.update(driver="ice", vendor="Intel")
A["/api/dpdk/iommu"] = {"success": True}
"""


def test_the_reboot_after_iommu_is_asked_about_and_return_means_no():
    out = client(REBOOT + """
d._run_btn.click(); wait(lambda: ASKED); pump(.3)
say(asked=ASKED, sent=len(sent("/api/system/reboot")), text=text(d),
    button=[d._run_btn.text(), d._run_btn.isEnabled()], host=SERVERS[0].url)
A["/api/dpdk/status"]["iommu_enabled"] = True       # rebooted by hand
d._run_btn.click()
say(after=wait(lambda: "Survey complete" in text(d)), steps=d._list.count())
""", IOMMU_OFF)
    (text, more, default), = out["asked"]
    assert default == "I'll Reboot Later" and out["sent"] == 0
    assert out["host"].split("//")[1] in text
    assert "nightly on ens5f0" in more and "1 running device" in more
    assert "other people" in more
    assert out["button"] == ["Try again", True] and out["after"]
    assert out["steps"] == 1        # only the bind is left


def test_the_window_goes_on_when_the_server_is_back():
    out = client(REBOOT + """
def away(_r): raise OSError("the server is down")
status = A["/api/dpdk/status"]
A["/api/system/reboot"] = {"ok": True, "delay_s": 5}
CLICKS.append("Reboot Now"); d._reboot_btn.click()
wait(lambda: d._back_timer); d._back_timer.setInterval(100)
say(text=text(d), bodies=sent("/api/system/reboot"), more=ASKED[0][1])
pump(.6); say(early="already ready" in text(d))
A["/api/dpdk/status"] = away; pump(.6)
A["/api/dpdk/status"] = status
say(back=wait(lambda: "already ready" in text(d)), timer=d._back_timer)
""")
    assert out["bodies"] == [{"ask": True}]
    assert "restarts now" in out["text"]
    # It still answers for some seconds: that is not "back".
    assert not out["early"] and out["back"] and out["timer"] is None
    assert "wait until it has ended" in out["more"]
    assert "breaks it off" in out["more"]


def test_a_second_reboot_does_not_leave_a_second_timer():
    """It asked the server every 5 s until the client was closed."""
    out = client(REBOOT + """
A["/api/system/reboot"] = {"ok": True, "delay_s": 5}
for n in (1, 2):
    CLICKS.append("Reboot Now"); d._reboot_btn.click()
    wait(lambda: len(sent("/api/system/reboot")) == n and "restarts now" in text(d))
    pump(.3)
def timers():
    return sum(t.isActive() and t.interval() == 5000 for t in d.findChildren(QTimer))
say(waiting=timers()); d.close(); say(closed=timers())
""")
    assert out["waiting"] == 1 and out["closed"] == 0


def test_what_began_after_the_question_is_asked_about_too():
    out = client(REBOOT + """
def reboot(r):
    if r.body.get("force"):
        return {"ok": True, "delay_s": 5}
    return 409, {"error": "This stops 2 running streams.", "streams": NOW,
                 "devices": 1, "code": "STREAMS_RUNNING", "can_force": True}
A["/api/system/reboot"] = reboot
NOW = 2; CLICKS.append("Reboot Now"); d._reboot_btn.click()
wait(lambda: len(ASKED) == 2); pump(.2)
say(asked=list(ASKED), first=sent("/api/system/reboot"))
NOW = 1; CLICKS.append("Reboot Now"); d._reboot_btn.click()
wait(lambda: "restarts now" in text(d))
say(questions=len(ASKED), all=sent("/api/system/reboot"))
""")
    assert out["asked"][1][1] == "This stops 2 running streams."
    assert out["asked"][1][2] == "Cancel" and out["first"] == [{"ask": True}]
    # Nothing new: that was asked already.
    assert out["questions"] == 3
    assert out["all"] == [{"ask": True}, {"ask": True}, {"force": True}]


def test_a_server_that_does_not_say_what_runs():
    from widgets.dpdk_make_ready_dialog import _what_ends
    assert "did not say what runs" in _what_ends(None, [])
    assert _what_ends([], []) == (
        "No stream and no device runs on the server now.")
    many = [{"stream_name": f"s{n}", "interface": "e0"} for n in range(5)]
    assert "5 running streams: s0 on e0, s1 on e0, s2 on e0 and 2 more" \
        in _what_ends(many, [])


# ─────────────────────────────── light and dark


def _contrast(one, two):
    def light(name):
        parts = [int(name[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = (p / 12.92 if p <= .03928 else ((p + .055) / 1.055) ** 2.4
                   for p in parts)
        return .2126 * r + .7152 * g + .0722 * b
    a, b = sorted((light(one), light(two)), reverse=True)
    return (a + .05) / (b + .05)


def _colors(window):
    """(text, its colour, the colour behind it) of the texts of a window."""
    for w in window.findChildren(QLabel) + window.findChildren(QTextBrowser):
        label = isinstance(w, QLabel)
        html = w.text() if label else w.toHtml()
        role = QPalette.Window if label else QPalette.Base
        styles = w.styleSheet() + html
        behind = re.findall(r"background(?:-color)?:\s*(#[0-9a-f]{6})",
                            styles, re.I)
        behind = behind[0] if behind else w.palette().color(role).name()
        own = re.findall(r"(?<!-)color:\s*(#[0-9a-f]{6})", styles, re.I)
        for color in own or [w.palette().color(w.foregroundRole()).name()]:
            yield html[-60:], color, behind
    for w in window.findChildren(QListWidget):
        for i in range(w.count()):
            brush = w.item(i).foreground()
            text = brush.color() if brush.style() else w.palette().text().color()
            yield w.item(i).text(), text.name(), \
                w.palette().color(QPalette.Base).name()


@pytest.fixture(params=["light", "dark"])
def palette(request, qapp):
    old = QApplication.palette()
    new = QPalette(old)
    window, text = (("#f0f0f0", "#111111") if request.param == "light"
                    else ("#2b2b2b", "#e6e6e6"))
    for role, color in ((QPalette.Window, window), (QPalette.Base,
                        "#ffffff" if request.param == "light" else "#1e1e1e"),
                        (QPalette.WindowText, text), (QPalette.Text, text)):
        new.setColor(role, QColor(color))
    QApplication.setPalette(new)
    yield request.param
    QApplication.setPalette(old)


def test_every_text_can_be_read(palette, open_on, pick):  # noqa: F811
    server = FakeServer({**NO_MEMORY, "iommu_enabled": True}, [NVIDIA, INTEL])
    windows = [open_on(server)]
    windows[0].w.show()
    server.answers["/api/dpdk/hugepages"] = {
        "success": True, "requested": 9, "actual_allocated": 3}
    seen = list(_colors(windows[0].w))
    server.status["hugepages_configured"] = True
    pick.append("ens3f0np0")
    windows[0].run()
    seen += _colors(windows[0].w)
    bad = [(text, round(_contrast(color, behind), 1), color, behind)
           for text, color, behind in seen if _contrast(color, behind) < 4.5]
    assert len(seen) > 10 and bad == []


def test_blast_and_diagnostics_can_be_read(palette, qapp, monkeypatch):
    import widgets.dpdk_blast_flow_dialog as blast
    import widgets.dpdk_diagnostics_dialog as diagnostics
    b = blast.DpdkBlastFlowDialog(URL)
    seen = list(_colors(b))
    for state in ("ok", "bad", "warn", "busy", "note"):
        b._detail.setText(dpdk_cards.colored(state, "x", b))
        b._stats_label.setText(dpdk_cards.colored(state, "x", b))
        seen += _colors(b)
    d = diagnostics.DpdkDiagnosticsDialog(URL)
    for status in (NOTHING, IOMMU_ON):
        d._status_browser = d.findChildren(QTextBrowser)[0]
        d._status_browser.setHtml(d._render_status_html(
            with_cards(status, NVIDIA, INTEL, {**INTEL, "driver": "tg3"})))
        seen += _colors(d)
    bad = [(text, round(_contrast(color, behind), 1), color, behind)
           for text, color, behind in seen if _contrast(color, behind) < 4.5]
    assert len(seen) > 20 and bad == []
    b.close()
    d.close()
