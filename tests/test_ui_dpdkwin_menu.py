"""The other entries of Tools > DPDK: the lists to bind and unbind, a bind that
takes long, Diagnostics, the mark in the status bar, and what texts promise."""
import ast
import pathlib
import re

import pytest

pytest.importorskip("PyQt5")
from tests.test_dpdk_only_what_the_card_needs import (  # noqa: E402
    INSTALLED, INTEL, NVIDIA, with_cards,
)
from tests.test_ui_dpdkwin_blast import client  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
MGMT = {"name": "eno1", "pci": "0000:01:00.0", "driver": "i40e",
        "vendor": "Intel", "management": True, "ipv4": ["10.0.0.5"]}
UNBOUND = {**INTEL, "name": "0000:5e:00.0 (no interface)",
           "former_name": "ens3f0", "pci": "0000:5e:00.0",
           "driver": "unknown", "status": "unbound"}
CARDS = f"""
A["/api/dpdk/interfaces"] = {{"interfaces": [{MGMT!r}, {INTEL!r}]}}
"""
PICK = """
import traffic_client.dpdk_menu_actions as mod
select(0)
SEEN = {}
def choose(card=None):
    '''OK in the list to bind: this card, or whatever is chosen at first.'''
    real = w._create_interface_selection_dialog
    def list_of_cards(*a):
        dialog = real(*a)
        rows = dialog.findChild(QListWidget)
        ok = next(b for b in dialog.findChildren(QPushButton) if b.text() == "OK")
        SEEN.update(title=dialog.windowTitle(), first=ok.isEnabled(),
                    rows=[rows.item(i).text() for i in range(rows.count())])
        def user():
            for i in range(rows.count()):
                if card and card in rows.item(i).text():
                    rows.setCurrentRow(i)
            ok.click()
            return QDialog.Accepted if dialog.selected_interface else QDialog.Rejected
        dialog.exec = user
        return dialog
    w._create_interface_selection_dialog = list_of_cards
"""


# ─────────────────────────────── the lists


def test_nothing_is_chosen_in_the_list_at_first():
    out = client(PICK + """
choose(); w.bind_interface_to_dpdk(); wait(lambda: SEEN); pump(.3)
say(sent=len(sent("/api/dpdk/bind")), host=SERVERS[0].url.split("//")[1], **SEEN)
""", CARDS)
    assert out["first"] is False and out["sent"] == 0
    assert out["title"].endswith(out["host"])
    management, free = out["rows"]
    assert "MGMT, it keeps the server reachable" in management
    assert "10.0.0.5" in management and "MGMT" not in free


def test_a_card_without_a_driver_is_bound_by_the_name_it_had():
    out = client(PICK + """
choose("ens3f0"); w.bind_interface_to_dpdk(); wait(lambda: len(BOXES) == 1)
say(rows=SEEN["rows"], sent=sent("/api/dpdk/bind"), text=BOXES[0][2])
""", f"""
A["/api/dpdk/interfaces"] = {{"interfaces": [{UNBOUND!r}]}}
A["/api/dpdk/bind"] = {{"success": True}}
""")
    assert "will bind to DPDK] ens3f0" in out["rows"][0]
    assert [b["interface"] for b in out["sent"]] == ["ens3f0"]
    assert out["text"] == "Interface ens3f0 bound to DPDK successfully."


# ─────────────────────────────── a bind that takes long

SLOW = PICK + """
Real, asked_for = mod._DpdkApiWorker, {}
def worker(method, url, json=None, timeout=60, **k):
    asked_for[url.rpartition("/")[2]] = timeout
    return Real(method, url, json=json, timeout=.5 if url.endswith("/bind") else timeout, **k)
mod._DpdkApiWorker = worker
taken = []
def bind(_r):
    if BINDS: A["/api/dpdk/interfaces"]["interfaces"][1]["driver"] = "vfio-pci"
    time.sleep(1.2)
    return {"success": True}
A["/api/dpdk/bind"] = bind
choose("ens1f0"); w.bind_interface_to_dpdk()
wait(lambda: BOXES); pump(.3)
say(boxes=BOXES, times=asked_for)
"""


def test_a_slow_bind_that_works_is_no_failure():
    out = client("BINDS = True\n" + SLOW, CARDS)
    (_kind, title, text), = out["boxes"]
    assert title == "Success" and "ens1f0" in text
    # Longer than dpdk_bind.sh may take on the server.
    assert out["times"]["bind"] == 60
    assert out["times"]["status"] == out["times"]["interfaces"] == 10


def test_a_bind_without_an_answer_says_how_the_card_is():
    out = client("BINDS = False\n" + SLOW, CARDS)
    (_kind, title, text), = out["boxes"]
    assert title == "Bind Failed"
    assert "timed out" in text and "not bound now (driver i40e)" in text


@pytest.mark.parametrize("refused", [
    {"success": False, "message": "failed to bind to vfio-pci", "output": "x"}])
def test_the_help_names_the_address_of_the_card(refused):
    out = client(PICK + f"""
A["/api/dpdk/bind"] = (500, {refused!r})
choose("ens1f0"); w.bind_interface_to_dpdk()
wait(lambda: BOXES); say(text=BOXES[0][2])
""", CARDS)
    assert '-name "0000:18:00.0"' in out["text"]


# ─────────────────────────────── Load VFIO Modules


@pytest.mark.parametrize("iommu, says, not_said", [
    (True, "You can now bind", "IOMMU is off"),
    (False, "IOMMU is off, so no card can be bound yet", "You can now bind"),
])
def test_loaded_modules_promise_a_bind_only_with_iommu(iommu, says, not_said):
    out = client(PICK + f"""
A["/api/dpdk/status"]["iommu_enabled"] = {iommu}
A["/api/dpdk/load_modules"] = {{"success": True, "loaded": ["vfio-pci"]}}
def user():
    window = app.activeModalWidget()
    b = window and [b for b in window.findChildren(QPushButton)
                    if b.text() == "Yes, Load Modules"]
    b[0].click() if b else QTimer.singleShot(20, user)
QTimer.singleShot(20, user)
w.show_dpdk_status = lambda *_: None
w.load_vfio_modules(); wait(lambda: BOXES); say(text=BOXES[0][2])
""")
    assert "vfio-pci" in out["text"]
    assert says in out["text"] and not_said not in out["text"]


# ─────────────────────────────── Diagnostics and the status bar


def test_diagnostics_names_each_card_and_what_it_needs(qapp):
    from widgets.dpdk_diagnostics_dialog import _cards_html
    onboard = {"name": "eno1", "driver": "tg3", "pci": "0000:04:00.0"}
    bound = {**INTEL, "name": "0000:5e:00.0 (no interface)",
             "former_name": "ens3f0", "driver": "vfio-pci"}
    html = _cards_html(with_cards(
        INSTALLED, NVIDIA, INTEL, onboard, bound,
        {"name": "br0", "driver": "bridge"}), None)
    rows = {re.search("<b>(.*?)</b>", row)[1]: re.sub("<.*?>", " ", row)
            for row in html.split("<tr>")[1:]}
    assert list(rows) == ["ens3f0np0", "ens1f0", "eno1", "ens3f0"]
    assert "ready to send" in rows["ens3f0np0"]
    assert "IOMMU, bind it to DPDK" in rows["ens1f0"]
    assert "no driver for it" in rows["eno1"]
    assert "needs: IOMMU" in rows["ens3f0"] and "bind" not in rows["ens3f0"]


def test_diagnostics_opens_with_them():
    out = client("""
from widgets.dpdk_diagnostics_dialog import DpdkDiagnosticsDialog
from PyQt5.QtWidgets import QTextBrowser
d = DpdkDiagnosticsDialog(SERVERS[0].url, parent=w); d.show()
say(found=wait(lambda: any("ens1f0np0" in b.toPlainText()
                           for b in d.findChildren(QTextBrowser))))
""", """
A["/api/dpdk/status"]["interfaces"] = [CARD]
""")
    assert out["found"]


def test_the_mark_in_the_status_bar_after_two_failures(qapp):
    from widgets.dpdk_readiness_chip import DpdkReadinessChip
    chip = DpdkReadinessChip(lambda: "http://192.0.2.1:5050", poll_interval_ms=0)
    chip._shown_url = chip._asked_url = "http://192.0.2.1:5050"
    chip._on_async_payload(with_cards(INSTALLED, NVIDIA))
    chip._on_async_failed("timeout")
    assert chip.state() == "green"          # one is a flaky link
    chip._on_async_failed("timeout")
    assert chip.state() == "gray" and "no answer" in chip.text()
    chip._on_async_payload(with_cards(INSTALLED, NVIDIA))
    chip._on_async_failed("timeout")
    assert chip.state() == "green"          # counted anew
    chip.stop()


# ─────────────────────────────── the texts


def _texts(path):
    """The strings of a source file, without its docstrings and comments."""
    tree = ast.parse(path.read_text())
    docs = {id(node.value) for node in ast.walk(tree)
            if isinstance(node, ast.Expr)}
    return [node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and id(node) not in docs]


def test_the_texts_name_what_there_is():
    """The entries have other names now, and Blast a Flow sends 1500 bytes."""
    gone = re.compile(r"DPDK\s*(>|→|&gt;)\s*(Status|Make)|Make\s+DPDK\s+Ready",
                      re.I)
    found = [f"{path.name}: {text[:80]!r}"
             for d in ("widgets", "traffic_client", "utils")
             for path in (ROOT / d).glob("*.py")
             for text in _texts(path) if gone.search(text)]
    assert found == []
    for name in ("traffic_client/main.py", "widgets/dpdk_quick_start_wizard.py",
                 "widgets/dpdk_blast_flow_dialog.py"):
        assert not [t for t in _texts(ROOT / name) if "64-byte" in t], name


def test_the_guide_begins_with_setup_dpdk():
    guide = (ROOT / "widgets/stream_dialog.py").read_text()
    first = re.search(r"Tools → DPDK → [★ ]*(\w+ \w+)", guide)
    assert first and first[1] == "Setup DPDK"


def test_unbind_names_the_card_and_what_it_has_again():
    """It said "0000:5e:00.0 is back with Linux"."""
    out = client("""
select(0)
A["/api/dpdk/unbind"] = {"success": True, "driver": "ice", "had": [],
                         "set_up_again": ["address 192.0.2.7/24", "MTU 9000"]}
w._perform_unbind(SERVERS[0].url, BOUND)
wait(lambda: len(BOXES) > 1); say(boxes=BOXES)
""", f"""
BOUND = {({**INTEL, "name": "0000:5e:00.0 (no interface)", "former_name": "ens3f0", "pci": "0000:5e:00.0", "driver": "vfio-pci"})!r}
""")
    text = str(out["boxes"][-1])
    assert "ens3f0 is back with Linux (driver ice)" in text and "0000:5e:00.0" not in text
    assert "It has again: address 192.0.2.7/24, MTU 9000." in text
