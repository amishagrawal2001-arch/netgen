"""Add Stream with several TX ports: the MAC buttons, what the user sees where,
and the time that a key takes."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402
from tests.ui_stream_ports import run  # noqa: E402


def A(n):
    return f"02:00:00:00:0a:0{n}"


def test_use_port_mac_and_then_several_ports():
    """All streams had the source MAC of the port that was the only one before."""
    out = run("""
def later(d):
    d.mac_source_auto_btn.click(); one = d.mac_source_address.text()
    d.port_input.setText("TG 0 - ens1f0np0, TG 0 - ens1f1np1")
    return one, d.mac_source_address.text(), d.mac_source_address.placeholderText()
def add_all(d): seen = later(d); ok(d); return seen
def and_back(d): later(d); d.port_input.setText("TG 0 - ens2f0np0"); return d.mac_source_address.text()
left("TG 0 - ens1f0np0")
say(back=dialog(w.open_add_stream_dialog, and_back)[0], seen=dialog(w.open_add_stream_dialog, add_all)[0], macs=[macs(s)[0] for s in everything()])
""")
    assert out["seen"] == [A(0), "", "MAC of each TX port"]
    assert out["macs"] == [A(0), A(1)] and out["back"] == A(2)


def test_use_port_mac_and_then_pairs():
    """One of them was sent to 00:00:00:00:00:00, the other one from it."""
    out = run("""
def pairs(d):
    d.rx_port_dropdown.setCurrentText("TG 0 - ens2f0np0"); d.mac_destination_auto_btn.click()
    one = d.mac_destination_address.text()
    d.rx_port_dropdown.setCurrentText("Each other, in pairs"); return one, ok(d)
left("TG 0 - ens1f0np0", "TG 0 - ens1f1np1")
say(got=dialog(w.open_add_stream_dialog, pairs)[0], macs=[macs(s) for s in everything()])
""")
    assert out["got"] == [A(2), True]
    assert out["macs"] == [[A(0), A(1)], [A(1), A(0)]]


def test_why_the_ports_do_not_go_together_is_seen_on_a_small_screen():
    """It was only below the visible part, beside the table."""
    out = run("""
w.resize(1280, 720); pump(.2)
def look(d):
    d.resize(900, 560); d.rx_port_dropdown.setCurrentText("Each other, in pairs"); pump(.2)
    hint, page = d._port_hint, d.tabs
    odd = hint.text(), page.rect().contains(QRect(hint.mapTo(page, QPoint(0, 0)), hint.size())), hint.visibleRegion().isEmpty()
    d.port_input.setText("TG 0 - ens1f0np0, TG 0 - ens1f1np1"); return odd, hint.isVisible()
left("TG 0 - ens1f0np0", "TG 0 - ens1f1np1", "TG 0 - ens2f0np0")
say(got=dialog(w.open_add_stream_dialog, look)[0])
""")
    (text, inside, covered), even = out["got"]
    assert text == "Pairs need an even number of ports on each server. TG 0 has 3."
    assert inside and not covered and not even


def test_a_key_in_the_name_with_many_ports():
    """Each one took 1.2 s with 64 ports: the columns were measured for each cell."""
    out = run_client("""
got = {}
def go():
    d = app.activeModalWidget(); table = d._several_table
    d.port_input.setText(", ".join(f"TG 0 - p{n}" for n in range(64))); pump(.2)
    start = time.monotonic(); QTest.keyClicks(d.stream_name, "a_long_name"); took = time.monotonic() - start
    need = max(table.sizeHintForIndex(table.model().index(r, 0)).width() for r in range(64))
    got.update(rows=table.rowCount(), seen=table.isVisible(), took=took, fits=table.columnWidth(0) >= need)
    d.reject()
QTimer.singleShot(50, go); w.open_add_stream_dialog(); say(**got)
""", before="""
SERVERS[0].answers["/api/interfaces"] = [port(f"p{n}") for n in range(64)]
""")
    assert out["rows"] == 64 and out["seen"] and out["fits"]
    assert out["took"] < 3, "11 keys"


def test_the_guide_names_the_buttons_that_are_there():
    from widgets import stream_dialog
    guide = "".join(value for name, value in vars(stream_dialog).items()
                    if name.endswith("_HTML") and isinstance(value, str))
    assert "<b>Auto</b>" not in guide and "Auto button" not in guide
    assert guide.count("<b>Use port MAC</b>") == 3
