"""DPDK counts as ready by what the cards of a server need.

Reported on 23 Dec 2026: DPDK had just been installed on a server, and the
client still said that the server "isn't configured for DPDK yet". IOMMU,
vfio and a bound card were asked of every server. NVIDIA/Mellanox cards need
none of them, and binding any other card is a later choice of the user.

Also here: a bind that the server refused was shown as bound.
"""
import os
import tempfile
import types

import pytest
from PyQt5.QtCore import QObject, pyqtSignal
from PyQt5.QtWidgets import (
    QComboBox, QDialog, QLabel, QMainWindow, QMessageBox,
)

# Before run_tgen_server opens its database at import.
os.environ.setdefault("NETGEN_DB_PATH", os.path.join(
    tempfile.mkdtemp(prefix="ng_dpdk_cards_"), "t.db"))

URL = "http://lab-srv:5050"

# What the server answered right after a successful install.
INSTALLED = {
    "dpdk_installed": True, "dpdk_version": "23.11.0",
    "hugepage_size": "2MB", "hugepages_available": 1024,
    "hugepages_configured": True, "hugepages_mount_point": "/dev/hugepages",
    "hugepages_mounted": True, "interfaces": [],
    "iommu_details": "IOMMU not enabled in kernel (required for vfio-pci)",
    "iommu_enabled": False, "reboot_needed": False, "reboot_reasons": [],
    "tx_worker_built": "2026-12-23 23:25", "tx_worker_exists": True,
    "vfio_loaded": True, "vfio_pci_loaded": True,
}
NOTHING = {
    **INSTALLED, "dpdk_installed": False, "dpdk_version": None,
    "tx_worker_exists": False, "tx_worker_built": None,
    "hugepages_configured": False, "hugepages_available": 0,
    "vfio_loaded": False, "vfio_pci_loaded": False,
}
NO_MEMORY = {**INSTALLED, "hugepages_configured": False,
             "hugepages_available": 0}

NVIDIA = {"name": "ens3f0np0", "pci": "0000:3b:00.0", "driver": "mlx5_core",
          "vendor": "NVIDIA/Mellanox"}
INTEL = {"name": "ens1f0", "pci": "0000:18:00.0", "driver": "i40e",
         "vendor": "Intel"}
BOUND = {"name": "0000:18:00.1 (no interface)", "pci": "0000:18:00.1",
         "driver": "vfio-pci", "vendor": "Intel"}
ONBOARD = {"name": "eno1", "pci": "0000:04:00.0", "driver": "tg3",
           "vendor": "Broadcom"}
REFUSED = {
    "_status_code": 409, "ok": False, "success": False,
    "error": "ens1f0 is the management card: you are connected through it.",
    "code": "MANAGEMENT_CARD", "can_force": True, "type_to_confirm": "ens1f0",
}


def with_cards(status, *cards):
    return {**status, "interfaces": list(cards)}


# ─────────────────────────────── the shared conditions


def _kinds(*args, **kw):
    from utils.dpdk_orchestrator import plan
    return [a.kind.value for a in plan(*args, **kw)]


def test_a_server_with_only_nvidia_cards_is_ready_without_iommu():
    from utils.dpdk_orchestrator import is_dpdk_ready, missing_parts
    no_vfio = {**INSTALLED, "vfio_loaded": False, "vfio_pci_loaded": False}
    for status in (INSTALLED, no_vfio):
        assert is_dpdk_ready(status, [NVIDIA])
        assert is_dpdk_ready(with_cards(status, NVIDIA, ONBOARD))
        assert missing_parts(status, [NVIDIA, ONBOARD]) == []
        assert _kinds(status, interfaces=[NVIDIA, ONBOARD]) == [
            "bind_interface"]
    assert _kinds(NOTHING, interfaces=[NVIDIA]) == [
        "install_dpdk", "allocate_hugepages", "bind_interface"]


def test_a_card_that_needs_iommu_is_not_called_ready():
    from utils.dpdk_orchestrator import is_dpdk_ready, missing_parts
    assert not is_dpdk_ready(INSTALLED, [INTEL])
    assert not is_dpdk_ready(INSTALLED, [BOUND])
    assert missing_parts(INSTALLED, [INTEL]) == ["IOMMU"]
    assert _kinds(INSTALLED, interfaces=[INTEL]) == [
        "enable_iommu", "bind_interface"]
    # The order stays, and so does the reboot stop.
    assert _kinds(NOTHING, interfaces=[INTEL]) == [
        "install_dpdk", "enable_iommu", "load_vfio", "allocate_hugepages",
        "bind_interface"]


def test_with_both_kinds_the_picked_card_decides():
    from utils.dpdk_orchestrator import is_dpdk_ready
    both = [NVIDIA, INTEL]
    assert is_dpdk_ready(INSTALLED, both)
    assert _kinds(INSTALLED, interfaces=both) == ["bind_interface"]
    assert is_dpdk_ready(INSTALLED, both, card=NVIDIA)
    assert not is_dpdk_ready(INSTALLED, both, card=INTEL)
    assert _kinds(INSTALLED, interfaces=both, card=INTEL) == [
        "enable_iommu", "bind_interface"]


@pytest.mark.parametrize("status", [NOTHING, NO_MEMORY])
@pytest.mark.parametrize("card", [NVIDIA, INTEL, BOUND])
def test_without_the_software_no_card_makes_a_server_ready(status, card):
    from utils.dpdk_orchestrator import is_dpdk_ready
    assert not is_dpdk_ready(status, [card])
    assert not is_dpdk_ready(status, card=card)


def test_the_management_card_and_cards_without_a_driver_do_not_count():
    from utils.dpdk_orchestrator import (
        is_dpdk_ready, pick_default_bind_target, vfio_needed)
    managed = {**INTEL, "management": True}
    assert vfio_needed(INSTALLED, [managed, ONBOARD]) is False
    assert not is_dpdk_ready(INSTALLED, [managed, ONBOARD])
    assert vfio_needed(INSTALLED, [INTEL], management_iface="ens1f0") is False
    assert pick_default_bind_target([ONBOARD, managed, NVIDIA]) == "ens3f0np0"


def test_client_and_server_name_the_same_cards_without_a_dpdk_driver():
    import run_tgen_server
    from utils.dpdk_orchestrator import _NO_DPDK_DRIVERS
    assert set(run_tgen_server._NO_PMD_DRIVERS) == set(_NO_DPDK_DRIVERS)


def test_the_status_answer_lists_the_cards_without_the_dpdk_tools(monkeypatch):
    import run_tgen_server as srv
    monkeypatch.setattr(srv, "_resolve_dpdk_bind_script", lambda: "/none")
    monkeypatch.setattr(srv, "_get_interfaces_from_sys", lambda: [NVIDIA])
    answer = srv.app.test_client().get("/api/dpdk/status").get_json()
    assert answer["interfaces"] == [NVIDIA]


def test_the_servers_own_words_for_a_refusal():
    from utils.dpdk_orchestrator import answer_error
    assert answer_error({"_status_code": 200, "success": True}) == ""
    assert answer_error({"log_path": "/x"}) == ""
    assert answer_error(REFUSED) == REFUSED["error"]
    assert answer_error({"_status_code": 500, "message": "no"}) == "no"
    assert "502" in answer_error({"_status_code": 502, "_full_text": "<html>"})
    assert answer_error({"_status_code": 200, "success": False})
    assert answer_error(None, "timed out") == "timed out"
    assert answer_error(None)


# ─────────────────────────────── the message after adding a server


@pytest.fixture
def window(qapp, monkeypatch):
    from traffic_client.menu_actions import TrafficGenClientMenuAction

    class Window(QMainWindow, TrafficGenClientMenuAction):
        def show_dpdk_make_ready_dialog(self):
            self.opened = True

    w = Window()
    w.opened, w.boxes = False, []
    w.press = None

    def exec_(box):
        buttons = {b.text(): b for b in box.buttons()}
        w.boxes.append(types.SimpleNamespace(
            text=box.text(), info=box.informativeText(), buttons=buttons))
        monkeypatch.setattr(box, "clickedButton",
                            lambda: buttons.get(w.press), raising=False)
        return 0
    monkeypatch.setattr(QMessageBox, "exec_", exec_)
    yield w
    w.deleteLater()


def _added(window, status, code=200):
    window._on_dpdk_probe_for_suggest(
        URL, {**status, "_status_code": code}, "")
    assert len(window.boxes) <= 1
    return window.boxes[0] if window.boxes else None


@pytest.mark.parametrize("cards", [[], [NVIDIA], [INTEL], [NVIDIA, INTEL]])
def test_no_message_when_dpdk_was_installed(window, cards):
    assert _added(window, with_cards(INSTALLED, *cards)) is None
    said = window.statusBar().currentMessage()
    assert said.startswith("DPDK is installed on lab-srv:5050.")
    # Only a hint, and only when a card here can need it.
    assert ("IOMMU" in said) is (cards != [NVIDIA])


def test_message_when_nothing_is_installed(window):
    window.press = "Setup Now"
    box = _added(window, NOTHING)
    assert "DPDK is not installed on" in box.text and "lab-srv:5050" in box.text
    for part in ("DPDK libraries", "tx_worker", "reserved memory"):
        assert part in box.info
    assert "IOMMU" not in box.info and "vfio" not in box.info
    assert len(box.buttons) == 2
    assert window.opened


def test_message_names_only_the_missing_memory(window):
    box = _added(window, with_cards(NO_MEMORY, INTEL))
    assert "not complete" in box.text and "not installed" not in box.text
    assert "Missing: reserved memory (hugepages)." in box.info
    assert "IOMMU" not in box.info and "libraries" not in box.info
    assert "Setup Now" in box.buttons
    assert not window.opened


def test_message_asks_for_the_reboot_when_that_is_missing(window):
    box = _added(window, {**NO_MEMORY, "reboot_needed": True,
                          "reboot_reasons": ["sysctl --system reload failed"]})
    assert "needs a reboot" in box.text
    assert "sysctl --system reload failed" in box.info
    assert "Setup Now" not in box.buttons


def test_a_reboot_does_not_replace_a_missing_install(window):
    box = _added(window, {**NOTHING, "reboot_needed": True})
    assert "not installed" in box.text and "Setup Now" in box.buttons


def test_no_message_when_the_server_does_not_answer_the_question(window):
    assert _added(window, {"error": "Login needed"}, code=401) is None
    assert window.statusBar().currentMessage() == ""


# ─────────────────────────────── the dialogs


class FakeServer:
    """Answers the dialogs at once, and keeps what they asked."""

    def __init__(self, status, cards):
        self.status, self.cards = dict(status), list(cards)
        self.posts, self.answers = [], {}
        self.log = []

    def answer(self, method, path, body):
        if method == "POST":
            self.posts.append((path, dict(body or {})))
        if path in self.answers:
            return dict(self.answers[path])
        if path == "/api/dpdk/status":
            return dict(self.status)
        if path == "/api/dpdk/interfaces":
            return {"interfaces": [dict(c) for c in self.cards]}
        if path == "/api/admin/bind_history":
            return {"history": {}}
        if path.startswith("/api/admin/install_dpdk/log"):
            return self.log.pop(0)
        return {"success": True}

    def paths(self):
        return [path for path, _ in self.posts]

    def worker(self):
        server = self

        class Worker(QObject):
            done = pyqtSignal(object, str)

            def __init__(self, method, url, json=None, timeout=0):
                super().__init__()
                self.ask = (method, url[len(URL):], json)

            def isRunning(self):
                return False

            def start(self):
                self.done.emit(
                    {"_status_code": 200, **server.answer(*self.ask)}, "")
        return Worker


@pytest.fixture
def pick(monkeypatch):
    """Choose this card in the next card windows, and agree to bind it."""
    wanted = []
    for module in ("dpdk_make_ready_dialog", "dpdk_quick_start_wizard"):
        monkeypatch.setattr(f"widgets.{module}.ask_to_bind", lambda *_a: True)

    def exec_(dialog):
        combo = dialog.findChild(QComboBox)
        name = wanted.pop(0)
        # An error in here would end the whole run: without that card the
        # first one is taken, and the test sees the wrong one.
        row = next((i for i in range(combo.count())
                    if combo.itemText(i).startswith(name)), 0)
        combo.setCurrentIndex(row)
        return QDialog.Accepted
    monkeypatch.setattr(QDialog, "exec_", exec_)

    def box(*_a):
        pytest.fail("a message box that nobody can close here")
    monkeypatch.setattr(QMessageBox, "exec_", box)
    monkeypatch.setattr(QMessageBox, "information", box)
    return wanted


class Dialog:
    """The Setup DPDK window and the wizard, driven the same way."""

    def __init__(self, kind, server, monkeypatch):
        self.kind, self.ready = kind, []
        if kind == "dialog":
            import widgets.dpdk_make_ready_dialog as mod
            monkeypatch.setattr(mod, "_api_worker", server.worker)
            self.w = self.page = mod.MakeDpdkReadyDialog(URL)
            self.w.finished_ready.connect(self.ready.append)
            self.w._fetch_status()
        else:
            import widgets.dpdk_quick_start_wizard as mod
            monkeypatch.setattr(mod, "_api_worker", server.worker)
            self.w = mod.DpdkQuickStartWizard(URL)
            self.w.restart()
            self.w.next()
            self.page = self.w.page(self.w.pageIds()[3])

    def run(self):
        if self.kind == "dialog":
            assert self.page._run_btn.isEnabled()
            self.page._run_btn.click()
        elif self.w.currentPage() is self.page:
            assert not self.page._go_on_btn.isHidden()
            self.page._go_on_btn.click()
        else:
            self.w.next()
            self.w.next()

    def text(self):
        text = self.page._detail
        return text.toPlainText() if self.kind == "dialog" else text.text()

    def survey(self):
        if self.kind == "dialog":
            return self.text()
        page = self.w.currentPage()
        return page._summary.text() + "\n".join(
            page._list.item(i).text() for i in range(page._list.count()))

    def rows(self):
        rows = self.page._list
        return [rows.item(i).text() for i in range(rows.count())]

    def said_ready(self):
        return "✓ DPDK is ready" in self.text()


@pytest.fixture(params=["dialog", "wizard"])
def open_on(request, qapp, monkeypatch):
    opened = []

    def open_(server):
        opened.append(Dialog(request.param, server, monkeypatch))
        return opened[-1]
    yield open_
    for d in opened:
        d.w.close()
        d.w.deleteLater()


def test_nvidia_only_needs_nothing_but_the_choice(open_on, pick):
    server = FakeServer(INSTALLED, [NVIDIA, ONBOARD])
    d = open_on(server)
    assert "already ready" in d.survey()
    assert "✗" not in d.survey()
    pick.append("ens3f0np0")
    d.run()
    assert d.said_ready() and "Linux driver" in d.text()
    assert server.posts == []
    if d.kind == "dialog":
        assert d.ready == ["ens3f0np0"]


def test_an_intel_card_brings_its_steps_and_waits(open_on, pick):
    """IOMMU is off. The card is on a server that is ready for its other
    card, so nothing may be bound and nothing called ready."""
    server = FakeServer(INSTALLED, [NVIDIA, INTEL])
    d = open_on(server)
    assert "already ready" in d.survey()
    pick.append("ens1f0")
    d.run()
    assert server.posts == [] and not d.said_ready() and not d.ready
    assert "ens1f0 needs more" in d.text() and "IOMMU" in d.text()
    assert len(d.rows()) == 2 and "IOMMU" in d.rows()[0]


def test_the_picked_card_is_bound_once_its_steps_are_done(open_on, pick):
    status = {**INSTALLED, "iommu_enabled": True, "vfio_loaded": False,
              "vfio_pci_loaded": False}
    server = FakeServer(status, [NVIDIA, INTEL])
    d = open_on(server)
    pick.append("ens1f0")
    d.run()
    assert server.posts == []
    server.status.update(vfio_loaded=True, vfio_pci_loaded=True)
    d.run()
    assert server.posts == [
        ("/api/dpdk/load_modules", {}),
        ("/api/dpdk/bind", {"interface": "ens1f0", "pci": "0000:18:00.0"}),
    ]
    assert d.said_ready() and "bound to vfio-pci" in d.text()


def test_a_refused_bind_is_not_shown_as_bound(open_on, pick):
    server = FakeServer({**NO_MEMORY, "iommu_enabled": True}, [INTEL])
    server.answers["/api/dpdk/bind"] = REFUSED
    d = open_on(server)
    pick.append("ens1f0")
    d.run()
    assert server.paths() == ["/api/dpdk/hugepages", "/api/dpdk/bind"]
    assert REFUSED["error"] in d.text()
    assert "✗" in d.rows()[-1] and "was not bound" in d.rows()[-1]
    assert not d.said_ready() and not d.ready
    # Another try asks for the card again and repeats no step before it.
    del server.answers["/api/dpdk/bind"]
    server.status["hugepages_configured"] = True
    pick.append("ens1f0")
    d.run()
    assert server.paths()[2:] == ["/api/dpdk/bind"]
    assert d.said_ready()


def test_a_bound_card_is_not_bound_again(open_on, pick):
    server = FakeServer({**INSTALLED, "iommu_enabled": True}, [BOUND])
    d = open_on(server)
    pick.append("0000:18:00.1")
    d.run()
    assert server.posts == [] and d.said_ready()


def test_a_refused_step_stops_the_run(open_on, pick):
    server = FakeServer(NO_MEMORY, [NVIDIA])
    server.answers["/api/dpdk/hugepages"] = {
        "_status_code": 409, "error": "Not enough free memory."}
    d = open_on(server)
    d.run()
    assert "Not enough free memory." in d.text() and "✗" in d.rows()[0]
    assert not d.said_ready()


def test_not_ready_when_the_server_still_misses_something(open_on, pick):
    """The steps ran, but the server has no memory for DPDK after them."""
    server = FakeServer(NO_MEMORY, [NVIDIA])
    d = open_on(server)
    pick.append("ens3f0np0")
    d.run()
    assert not d.said_ready() and not d.ready
    assert "not ready" in d.text() and "reserved memory" in d.text()


def test_no_plan_from_an_answer_that_is_no_status(open_on):
    """A login error is not a server without DPDK."""
    server = FakeServer(NOTHING, [NVIDIA])
    server.answers["/api/dpdk/status"] = {
        "_status_code": 401, "error": "Login needed"}
    d = open_on(server)
    assert "Login needed" in d.survey()
    if d.kind == "dialog":
        assert d.rows() == [] and d.page._run_btn.text() == "Try again"
    else:
        assert not d.w.currentPage().isComplete()


def test_the_wizard_waits_for_the_install(qapp, pick, monkeypatch):
    server = FakeServer(NOTHING, [NVIDIA])
    server.log = [{"running": True}, {"running": False, "return_code": 0}]
    d = Dialog("wizard", server, monkeypatch)
    d.run()
    assert server.paths() == ["/api/admin/install_dpdk"]
    d.page._ask_install()
    assert len(server.posts) == 1       # it still runs
    server.status = dict(INSTALLED)
    pick.append("ens3f0np0")
    d.page._ask_install()
    assert server.paths()[1:] == ["/api/dpdk/hugepages"]
    assert d.said_ready()
    assert d.page._install_timer is None
    d.w.close()


@pytest.mark.parametrize("kind", ["dialog", "wizard"])
def test_an_install_with_an_unknown_end_is_no_success(
        qapp, pick, monkeypatch, kind):
    """A server that restarted during the install has no result for it."""
    server = FakeServer(NOTHING, [NVIDIA])
    server.log = [{"running": False}] * 4
    d = Dialog(kind, server, monkeypatch)
    d.run()
    ask = d.page._poll_install_dpdk_log if kind == "dialog" \
        else d.page._ask_install
    for _ in range(3):
        if "does not know" not in d.text():
            ask()
    assert "does not know" in d.text()
    assert "✗" in d.rows()[0] and server.paths() == ["/api/admin/install_dpdk"]
    d.w.close()


def test_a_refused_reboot_is_not_shown_as_scheduled(qapp, monkeypatch):
    from widgets.dpdk_make_ready_dialog import MakeDpdkReadyDialog
    said = []
    monkeypatch.setattr(QMessageBox, "warning",
                        lambda _p, _t, text, *a: said.append(text))
    d = MakeDpdkReadyDialog(URL)
    d._on_reboot_response(
        {"_status_code": 409, "error": "2 streams run now."}, "")
    assert "2 streams run now." in said[0]
    assert "scheduled" not in d._detail.toPlainText()
    d.deleteLater()


def test_the_buttons_do_not_cover_the_text(qapp, monkeypatch):
    from widgets.dpdk_make_ready_dialog import MakeDpdkReadyDialog
    monkeypatch.setattr(MakeDpdkReadyDialog, "_fetch_status", lambda self: None)
    d = MakeDpdkReadyDialog(URL)
    d.show()
    qapp.processEvents()
    buttons = d._run_btn.mapTo(d, d._run_btn.rect().topLeft()).y()
    assert d._detail.geometry().bottom() < buttons
    d.close()
    d.deleteLater()


# ─────────────────────────────── chip, stream window, status text


def test_the_chip_goes_by_the_cards_too():
    from widgets.dpdk_readiness_chip import classify_dpdk_status
    for cards in ([], [NVIDIA], [NVIDIA, INTEL]):
        state, _, tip = classify_dpdk_status(with_cards(INSTALLED, *cards))
        assert state == "green" and "Missing" not in tip, cards
    state, _, tip = classify_dpdk_status(with_cards(INSTALLED, INTEL))
    assert state == "amber" and "Missing: IOMMU" in tip
    assert classify_dpdk_status(NOTHING)[0] == "red"
    assert classify_dpdk_status(with_cards(NO_MEMORY, NVIDIA))[0] == "amber"


@pytest.mark.parametrize("status, shown", [
    (with_cards(INSTALLED, NVIDIA), None),
    (with_cards(INSTALLED, NVIDIA, INTEL), "DPDK is installed"),
    (with_cards(INSTALLED, INTEL), "Missing: IOMMU"),
    (with_cards(NO_MEMORY, NVIDIA), "Missing: reserved memory"),
])
def test_the_stream_window_says_what_a_card_still_needs(qapp, status, shown):
    from widgets.dpdk_readiness_chip import DpdkReadinessChip
    from widgets.stream_dialog import AddStreamDialog
    chip = DpdkReadinessChip(lambda: None, poll_interval_ms=0)
    chip._apply(status)
    banner = QLabel()
    main = types.SimpleNamespace(dpdk_chip=chip)
    AddStreamDialog._refresh_dpdk_readiness_banner(types.SimpleNamespace(
        parent=lambda: main, _dpdk_not_ready_banner=banner))
    assert banner.isHidden() is (shown is None)
    assert (shown or "") in banner.text()
    chip.stop()


def test_the_status_text_warns_only_when_a_card_needs_it():
    from traffic_client.dpdk_menu_actions import (
        TrafficGenClientDPDKMenuActions as Menu)
    text = Menu._format_dpdk_status(None, with_cards(INSTALLED, NVIDIA))
    assert "WARNING" not in text and "NVIDIA/Mellanox NICs do not" in text
    text = Menu._format_dpdk_status(None, with_cards(INSTALLED, INTEL))
    assert "WARNING: IOMMU is required" in text


def test_the_menu_shows_the_servers_sentence_for_a_refused_bind(monkeypatch):
    from traffic_client.dpdk_menu_actions import (
        TrafficGenClientDPDKMenuActions as Menu)
    said = []
    monkeypatch.setattr(QMessageBox, "warning",
                        lambda _parent, title, text: said.append((title, text)))
    answer = {"error": "Streams are running on ens1f0. Stop them first.",
              "code": "STREAMS_RUNNING", "can_force": False,
              "_status_code": 409, "_full_text": '{"code": "STREAMS_RUNNING"}'}
    Menu._handle_bind_result(None, URL, {"name": "ens1f0"}, False, answer, "")
    assert said == [("Not Bound", "ens1f0 was not bound. Streams are running "
                                  "on ens1f0. Stop them first.")]


def test_diagnostics_shows_no_cross_for_what_no_card_needs(qapp):
    from widgets.dpdk_diagnostics_dialog import DpdkDiagnosticsDialog
    render = DpdkDiagnosticsDialog._render_status_html
    assert "✗" not in render(None, with_cards(INSTALLED, NVIDIA))
    assert "✗" in render(None, with_cards(INSTALLED, INTEL))
