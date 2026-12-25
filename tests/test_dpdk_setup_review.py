"""DPDK setup: what a review of "ask a server only for what its cards need"
found."""
import sys
from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QObject, pyqtSignal
from PyQt5.QtWidgets import QDialog, QMessageBox

from tests.test_dpdk_only_what_the_card_needs import (  # noqa: F401
    INSTALLED, INTEL, NOTHING, NVIDIA, NO_MEMORY, ONBOARD, URL, Dialog,
    FakeServer, open_on, pick, window, with_cards, _added,
)

# Server 0.5.427 without tx_worker, so every fresh install of it.
NO_WORKER_427 = {
    "_status_code": 500,
    "error": "cannot access local variable 'tx_worker_path_found' where it "
             "is not associated with a value",
}
IOMMU_ON = {**INSTALLED, "iommu_enabled": True}


@pytest.fixture(autouse=True)
def _errors_in_slots(monkeypatch):
    """Without a hook, Qt ends the whole process for an error in a slot."""
    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda _t, e, _tb: errors.append(e))
    yield
    # Timers of a DevicesTab from an earlier test file can still run.
    mine = [e for e in errors if not any(
        gone in str(e) for gone in ("DevicesTab has been", "QTreeWidget has been"))]
    assert not mine, mine


# ─────────────────────────────── released servers


def test_a_released_server_without_dpdk_can_be_set_up(open_on, pick):
    server = FakeServer(NOTHING, [NVIDIA])
    server.answers["/api/dpdk/status"] = NO_WORKER_427
    server.log = [{"running": True}] * 3
    d = open_on(server)
    assert "tx_worker_path_found" not in d.survey()
    d.run()
    assert server.paths() == ["/api/admin/install_dpdk"]


def test_a_released_server_without_dpdk_gets_the_message(window):
    box = _added(window, NO_WORKER_427, code=500)
    assert box is not None and "DPDK is not installed on" in box.text


# ─────────────────────────────── how an install ended


def _ended(kind, monkeypatch, after=NOTHING, **end):
    server = FakeServer(NOTHING, [NVIDIA])
    server.log = [{"running": False, "log_path": "/tmp/i.log", **end}] * 4
    d = Dialog(kind, server, monkeypatch)
    server.status = dict(after)
    d.run()
    ask = getattr(d.page, "_poll_install_dpdk_log", None) \
        or d.page._ask_install
    return server, d, ask


@pytest.mark.parametrize("kind", ["dialog", "wizard"])
def test_a_failed_install_is_shown_with_its_reason(
        qapp, pick, monkeypatch, kind):
    """The server's log answer has "success": false then."""
    server, d, ask = _ended(kind, monkeypatch, return_code=1, success=False,
                            log="fatal: could not reach github.com")
    for _ in range(3):
        if "✗" not in d.rows()[0]:
            ask()
    assert "could not reach github.com" in d.text()
    assert "still be running" not in d.text() and "MAY" not in d.text()
    d.w.close()


@pytest.mark.parametrize("kind", ["dialog", "wizard"])
def test_an_install_that_only_waits_for_a_reboot_has_worked(
        qapp, pick, monkeypatch, kind):
    """Released servers end with 75 when they changed the boot settings."""
    pick.append("ens3f0np0")
    server, d, ask = _ended(kind, monkeypatch, INSTALLED, return_code=75,
                            success=True, reboot_required=True)
    if "✗" not in d.rows()[0] and "✓" not in d.rows()[0]:
        ask()
    assert "✓" in d.rows()[0], d.rows()[0]
    assert d.said_ready()
    d.w.close()


@pytest.mark.parametrize("answer", [
    {"error": "DPDK install is already running", "log_path": "/tmp/i.log"},
    {"error": "The DPDK install is already running. Wait until it has "
              "finished.", "code": "BUSY", "can_force": True,
     "busy": {"kind": "dpdk"}, "log_path": "/tmp/i.log"},
])
@pytest.mark.parametrize("kind", ["dialog", "wizard"])
def test_an_install_that_runs_already_is_waited_for(
        qapp, pick, monkeypatch, kind, answer):
    server = FakeServer(NOTHING, [NVIDIA])
    server.answers["/api/admin/install_dpdk"] = {"_status_code": 409, **answer}
    server.log = [{"running": True}] * 3
    d = Dialog(kind, server, monkeypatch)
    d.run()
    assert "◐" in d.rows()[0], d.rows()[0]
    d.w.close()


# ─────────────────────────────── why a bind did not work


def test_the_reason_of_the_bind_script_is_shown(open_on, pick):
    """dpdk_bind.sh writes its reason to the output, not to stderr."""
    server = FakeServer(IOMMU_ON, [INTEL])
    server.answers["/api/dpdk/bind"] = {
        "_status_code": 500, "success": False, "message": "Binding failed",
        "output": "\033[0;34m[INFO]\033[0m Binding 0000:18:00.0 (Intel)...\n"
                  "\033[1;33m[!]\033[0m Interface ens1f0 has active routes\n"
                  "\033[0;31m[✗]\033[0m Binding would disrupt network "
                  "connectivity\n"}
    d = open_on(server)
    pick.append("ens1f0")
    d.run()
    assert "ens1f0 has active routes" in d.text()
    assert "[0;31m" not in d.text()


# ─────────────────────────────── cards that can't send


UNBOUND_NVIDIA = {
    "name": "0000:3b:00.0 (no interface)", "pci": "0000:3b:00.0",
    "driver": "unknown", "vendor": "NVIDIA/Mellanox", "status": "unbound",
    "kernel_driver": "mlx5_core", "has_interface": False}


@pytest.mark.parametrize("driver", ["unknown", "vfio-pci"])
def test_an_nvidia_card_without_its_linux_driver_can_not_send(
        open_on, pick, driver):
    from utils.dpdk_orchestrator import is_dpdk_ready
    card = {**UNBOUND_NVIDIA, "driver": driver}
    assert not is_dpdk_ready(IOMMU_ON, [card])
    server = FakeServer(IOMMU_ON, [card])
    d = open_on(server)
    assert "already ready" not in d.survey()
    pick.append("0000:3b:00.0")
    d.run()
    assert not d.said_ready() and "mlx5_core" in d.text()


@pytest.mark.parametrize("card", [ONBOARD, {**INTEL, "management": True}])
def test_no_reboot_for_a_card_that_can_not_be_used(open_on, pick, card):
    server = FakeServer(INSTALLED, [card, NVIDIA])
    d = open_on(server)
    pick.append(card["name"])
    d.run()
    assert not any("IOMMU" in row for row in d.rows()), d.rows()
    assert card["name"] in d.text() and server.posts == []


def test_the_chip_is_not_green_when_no_card_can_be_used():
    from widgets.dpdk_readiness_chip import classify_dpdk_status
    state, words, tip = classify_dpdk_status(with_cards(INSTALLED, ONBOARD))
    assert state != "green" and "ready" not in words
    assert "no card" in tip.lower()


# ─────────────────────────────── a window that was closed


class SlowServer(FakeServer):
    """Answers a request only when the test says so."""

    def __init__(self, *a):
        super().__init__(*a)
        self.hold, self.held = (), []

    def worker(self):
        server = self

        class Worker(QObject):
            done = pyqtSignal(object, str)

            def __init__(self, method, url, json=None, timeout=0):
                super().__init__()
                self.url = url
                self.ask = (method, url[len(URL):], json)

            def isRunning(self):
                return any(worker is self for worker, _data in server.held)

            def start(self):
                data = {"_status_code": 200, **server.answer(*self.ask)}
                if self.ask[1] in server.hold:
                    server.held.append((self, data))
                else:
                    self.done.emit(data, "")
        return Worker

    def let_go(self):
        held, self.held = self.held, []
        for worker, data in held:
            worker.done.emit(data, "")


@pytest.mark.parametrize("kind", ["dialog", "wizard"])
def test_no_step_runs_after_the_window_was_closed(
        qapp, monkeypatch, kind):
    monkeypatch.setattr(QDialog, "exec_", lambda *_: pytest.fail(
        "a card window without the setup window"))
    monkeypatch.setattr(QMessageBox, "exec_", lambda *_: 0)
    status = {**NO_MEMORY, "iommu_enabled": True, "vfio_loaded": False}
    server = SlowServer(status, [INTEL])
    server.hold = ("/api/dpdk/load_modules",)
    d = Dialog(kind, server, monkeypatch)
    d.run()
    assert server.paths() == ["/api/dpdk/load_modules"]
    d.w.reject()                # the Cancel button
    server.let_go()
    assert server.paths() == ["/api/dpdk/load_modules"]


def test_the_install_is_not_asked_about_after_cancel(qapp, monkeypatch):
    monkeypatch.setattr(QDialog, "exec_", lambda *_: pytest.fail(
        "a card window without the setup window"))
    server = FakeServer(NOTHING, [NVIDIA])
    server.log = [{"running": True}]
    d = Dialog("dialog", server, monkeypatch)
    d.run()
    timer = d.w._install_poll_timer
    d.w.reject()
    assert not timer.isActive()


def test_back_and_next_do_not_install_again(qapp, pick, monkeypatch):
    server = FakeServer(NOTHING, [INTEL])
    server.log = [{"running": False, "return_code": 0}]
    server.status["iommu_enabled"] = True
    server.answers["/api/dpdk/bind"] = {
        "_status_code": 409, "error": "A stream runs on ens1f0."}
    d = Dialog("wizard", server, monkeypatch)
    pick.append("ens1f0")
    d.run()
    d.page._ask_install()
    assert "A stream runs on ens1f0." in d.text() and "Back" in d.text()
    d.w.back()
    pick.append("ens1f0")
    d.w.next()
    assert server.paths().count("/api/admin/install_dpdk") == 1
    d.w.close()


# ─────────────────────────────── the chip with several servers


def test_the_chip_does_not_show_one_server_for_another(qapp):
    from widgets.dpdk_readiness_chip import DpdkReadinessChip
    url = ["http://ready:5050"]
    chip = DpdkReadinessChip(lambda: url[0], poll_interval_ms=0)
    chip._fetch_in_flight = object()        # a request that still runs
    chip.refresh()
    chip._fetch_in_flight = None
    chip._apply(with_cards(INSTALLED, NVIDIA))
    assert chip.state() == "green"
    url[0] = "http://no-dpdk:5050"
    chip._fetch_in_flight = object()
    chip.refresh()                          # the user picked the other server
    chip._on_async_failed("HTTP 500")
    assert chip.state() == "gray" and chip.last_payload() == {}
    chip._fetch_in_flight = None
    chip.stop()


# ─────────────────────────────── the bind menu


@pytest.fixture
def menu(qapp):
    from PyQt5.QtWidgets import QWidget
    from traffic_client.dpdk_menu_actions import (
        TrafficGenClientDPDKMenuActions as Menu)

    class Window(QWidget, Menu):
        def _perform_bind(self, *_a, force=False):
            self.forced = force
    w = Window()
    w.forced = None
    yield w
    w.deleteLater()


def test_enter_does_not_bind_the_management_card(menu):
    """What released servers answer for the card of the default route."""
    from PyQt5.QtCore import Qt, QTimer
    from PyQt5.QtTest import QTest
    seen = []

    def press():
        box = menu.findChild(QMessageBox)
        seen.append(box.informativeText())
        QTest.keyClick(box, Qt.Key_Return)
    QTimer.singleShot(100, press)
    menu._handle_bind_result(URL, {"name": "eno1"}, False, {
        "_status_code": 409, "_full_text": "", "code": "BIND_UNSAFE",
        "can_force": True, "error": "'eno1' carries the default route"}, "")
    assert "Bind anyway?" in seen[0]
    assert menu.forced is None


@pytest.mark.parametrize("code, page", [
    ("MANAGEMENT_CARD", True), ("NO_PMD", True), ("BUSY", False)])
def test_a_refused_bind_says_where_it_can_be_forced(
        menu, monkeypatch, code, page):
    said = []
    monkeypatch.setattr(QMessageBox, "warning",
                        lambda _p, _t, text: said.append(text))
    menu._handle_bind_result(URL, {"name": "eno1"}, False, {
        "_status_code": 409, "_full_text": "", "code": code,
        "can_force": True, "error": "No."}, "")
    assert (f"{URL}/admin" in said[0]) is page
    assert menu.forced is None


def test_blast_a_flow_says_that_choosing_a_card_starts_traffic(
        qapp, monkeypatch):
    import widgets.dpdk_make_ready_dialog as mod
    from widgets.dpdk_blast_flow_dialog import DpdkBlastFlowDialog
    server = FakeServer(INSTALLED, [NVIDIA])
    monkeypatch.setattr(mod, "_api_worker", server.worker)
    d = DpdkBlastFlowDialog(URL)
    d._fetch_status()
    assert "start" in d._run_btn.text()
    assert "Otherwise close" not in d._detail.toPlainText()
    d.close()
    d.deleteLater()


@pytest.mark.parametrize("answered", [True, False])
@pytest.mark.parametrize("how", ["x", "escape", "button"])
def test_closing_blast_a_flow_stops_the_flow(
        qapp, monkeypatch, how, answered):
    from PyQt5.QtCore import Qt
    from PyQt5.QtTest import QTest
    import traffic_client.dpdk_menu_actions as menu_mod
    import widgets.dpdk_blast_flow_dialog as blast_mod
    server = SlowServer(INSTALLED, [NVIDIA])
    server.hold = () if answered else ("/api/traffic/start",)
    worker = server.worker()
    monkeypatch.setattr(menu_mod, "_DpdkApiWorker", worker)
    if hasattr(blast_mod, "_api_worker"):
        monkeypatch.setattr(blast_mod, "_api_worker", lambda: worker)
    d = blast_mod.DpdkBlastFlowDialog(URL)
    d.show()
    d._on_dpdk_ready("ens3f0np0")
    d._stop_stats_poll()
    if how == "x":
        d.close()
    elif how == "escape":
        QTest.keyClick(d, Qt.Key_Escape)
    else:
        d._close_btn.click()
    QTest.qWait(150)
    # A stop that comes before the start would stop nothing.
    assert server.paths().count("/api/traffic/stop") == answered
    server.let_go()             # the start is answered only now
    QTest.qWait(250)
    assert server.paths() == ["/api/traffic/start", "/api/traffic/stop"]
    d.deleteLater()


# ─────────────────────────────── the number of hugepages


TOO_MANY = {
    "_status_code": 409, "ok": False, "code": "NOT_ENOUGH_MEMORY",
    "error": "1,024 pages of 2 MB need 2.0 GB memory, but the server has "
             "only 1.0 GB free. Set at most 256.", "can_force": False}


def _choose(d, count):
    """Type a number, and in the wizard click Next after it."""
    if d.kind == "dialog":
        d.w._hugepages.setValue(count)
        return
    d.w.currentPage()._hugepages.setValue(count)
    d.w.next()


def _sent(server):
    return [body for path, body in server.posts
            if path == "/api/dpdk/hugepages"]


def test_the_number_of_hugepages_counts(open_on, pick):
    """It was read when the plan was made, and not again."""
    pick.append("ens3f0np0")
    server = FakeServer(NO_MEMORY, [NVIDIA])
    d = open_on(server)
    if d.kind == "wizard":
        d.w.next()
    _choose(d, 512)
    assert "Allocate 512 × 2MB" in "".join(
        d.rows() if d.kind == "dialog" else
        [b.text() for b in d.w.page(d.w.pageIds()[2])._step_checks])
    if d.kind == "dialog":
        d.run()
    assert _sent(server) == [{"num_pages": 512, "page_size": "2MB"}]


def test_a_refused_number_can_be_changed(open_on, pick):
    pick.append("ens3f0np0")
    server = FakeServer(NO_MEMORY, [NVIDIA])
    server.answers["/api/dpdk/hugepages"] = TOO_MANY
    d = open_on(server)
    d.run()
    assert "Set at most 256." in d.text()
    assert ("change the number" if d.kind == "dialog" else "Back") in d.text()
    del server.answers["/api/dpdk/hugepages"]
    if d.kind == "wizard":
        d.w.back()
    _choose(d, 256)
    if d.kind == "dialog":
        d.run()
    assert [body["num_pages"] for body in _sent(server)] == [1024, 256]
    assert "✓" in d.rows()[0] and "256" in d.rows()[0]


def test_another_number_after_the_step_worked_is_set_too(
        qapp, pick, monkeypatch):
    server = FakeServer({**NO_MEMORY, "iommu_enabled": True}, [INTEL])
    server.answers["/api/dpdk/bind"] = {
        "_status_code": 409, "error": "A stream runs on ens1f0."}
    d = Dialog("wizard", server, monkeypatch)
    pick.extend(["ens1f0", "ens1f0"])
    d.run()
    d.w.back()
    _choose(d, 2048)
    assert [body["num_pages"] for body in _sent(server)] == [1024, 2048]
    d.w.close()


def test_no_box_for_a_number_that_would_not_be_used(open_on):
    d = open_on(FakeServer(INSTALLED, [NVIDIA]))
    if d.kind == "wizard":
        d.w.next()
    page = d.w if d.kind == "dialog" else d.w.currentPage()
    assert page._hugepages.isHidden()
    assert "1024 × 2MB, set already" in page._hugepages_there.text()


@pytest.mark.parametrize("cards, offered", [
    ([NVIDIA, INTEL, {**INTEL, "name": "x", "driver": "igb_uio"}], ["ens1f0"]),
    ([NVIDIA], None)])
def test_the_bind_window_does_not_offer_an_nvidia_card(
        menu, monkeypatch, cards, offered):
    """It needs no bind, and one that was saved was gone after a reboot."""
    import traffic_client.dpdk_menu_actions as mod
    server = FakeServer(IOMMU_ON, cards)
    monkeypatch.setattr(mod, "_DpdkApiWorker", server.worker())
    menu._track_dpdk_worker = lambda _w: None
    menu._get_selected_servers = lambda: [{"address": URL, "online": True}]
    shown, said = [], []

    def window(found, _title, _server):
        shown.append([c["name"] for c in found])
        return SimpleNamespace(exec=lambda: QDialog.Rejected)
    menu._create_interface_selection_dialog = window
    monkeypatch.setattr(QMessageBox, "information",
                        lambda _p, _t, text: said.append(text))
    menu.bind_interface_to_dpdk()
    assert shown == ([offered] if offered else [])
    assert offered or "NVIDIA/Mellanox cards need no bind" in said[0]


def test_an_answer_that_nothing_was_bound_is_not_called_success(
        menu, monkeypatch):
    said = []
    monkeypatch.setattr(QMessageBox, "information",
                        lambda _p, title, text: said.append((title, text)))
    menu._handle_bind_result(URL, {"name": "ens9"}, False, {
        "_status_code": 200, "_full_text": "", "success": True,
        "bound": False, "message": "ens9 needs no bind."}, "")
    assert said == [("Not Bound", "ens9 needs no bind.")]
