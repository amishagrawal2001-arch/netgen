"""Apply needs no server selected on the left: each device has its own."""
import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402


def test_apply_works_with_nothing_selected_on_the_left():
    """As after the start of the client: it asked for a server."""
    out = run_devices("""
    w.server_tree.clearSelection(); w.server_url = None
    d._select_cells({"a1": [0], "b2": [0]}); BOXES.clear()
    d.apply_selected_device_with_arp()
    wait(lambda: BOXES or all(posts(s, "device/apply") for s in SERVERS))
    say(sent=[[body["device_name"] for _, body in posts(s, "device/apply")] for s in SERVERS], said=BOXES)
    """, 'has(SERVERS[0], row("a1"))\nhas(SERVERS[1], row("b2"))')
    assert (out["sent"], out["said"]) == ([["a1"], ["b2"]], [])


def test_retry_failed_works_with_nothing_selected_on_the_left():
    out = run_devices("""
    def box(self):
        BOXES.append(("box", "", self.text()))
        retry = [one for one in self.buttons() if one.text().startswith("Retry") and not REFUSE.clear()]
        (retry or self.buttons())[0].click()
    QMessageBox.exec_ = box; REFUSE = {"a1": 1}
    SERVERS[0].answers[("POST", "/api/device/apply")] = lambda asked: (500, {"error": "busy"}) if REFUSE else {"status": "ok"}
    w.server_tree.clearSelection(); w.server_url = None
    select("a1"); d.apply_selected_device_with_arp()
    wait(lambda: len(posts(SERVERS[0], "device/apply")) > 1, 4)
    say(sent=[body["device_name"] for _, body in posts(SERVERS[0], "device/apply")], said=[text for _, _, text in BOXES])
    """, 'has(SERVERS[0], row("a1"))\nhas(SERVERS[1])')
    assert out["sent"] == ["a1", "a1"]
    assert len(out["said"]) == 1 and out["said"][0].startswith("\u274c a1: Failed to apply to server")


def test_a_device_without_a_server_does_not_stop_the_others():
    """It was refused when that one was the first row."""
    out = run_devices("""
    QMessageBox.exec_ = lambda self: BOXES.append(("box", "", self.text()))
    w.server_interfaces.pop(); w.update_server_tree(); seen = []
    for order in (Qt.AscendingOrder, Qt.DescendingOrder):
        d.devices_table.sortItems(0, order); w.server_tree.clearSelection(); w.server_url = None
        d._select_cells({"a1": [0], "b2": [0]}); BOXES.clear(); SERVERS[0].asked.clear()
        first = d.devices_table.item(0, 0).text(); d.apply_selected_device_with_arp()
        wait(lambda: BOXES); pump(.2)
        seen.append([first, [body["device_name"] for _, body in posts(SERVERS[0], "device/apply")], [text for _, _, text in BOXES]])
    say(seen=seen)
    """, 'has(SERVERS[0], row("a1"))\nhas(SERVERS[1], row("b2"))')
    said = ["\u274c b2: Failed to apply to server - its server (TG 1) is not in this client"]
    assert out["seen"] == [["a1", ["a1"], said], ["b2", ["a1"], said]]
