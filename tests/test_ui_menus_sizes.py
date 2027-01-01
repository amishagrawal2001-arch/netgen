"""Windows of the menus on a laptop's screen: they can be made small enough,
the buttons stay in the window, and the rest can be reached."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

START = """
import types
from PyQt5.QtWidgets import *
from PyQt5.QtCore import QPoint, QPointF, QRect
from PyQt5.QtGui import QWheelEvent
URL = SERVERS[0].url
def on_a_screen_of(height):
    room = types.SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 1280, height))
    QWidget.screen = lambda self: room
    QDialog.screen = lambda self: room
def shown(window, width=0, height=0):
    window.show()
    if width:
        window.resize(width, height)
    pump(0.3)
    return window
def seen(widget, less=0):
    "All of it is on the screen, or all but so many pixels at the top and bottom."
    above = widget.parentWidget()
    while above is not None:
        if not above.rect().contains(QRect(widget.mapTo(above, QPoint(0, 0)), widget.size()).adjusted(0, less, 0, -less)):
            return False
        above = None if above.isWindow() else above.parentWidget()
    return widget.isVisible()
def button(window, text):
    return [b for b in window.findChildren(QPushButton) if b.text() == text][0]
def reached(window, widget):
    "It is on the screen after a turn of the scroll bar."
    bar = window.findChild(QScrollArea).verticalScrollBar()
    for place in range(0, bar.maximum() + 20, 20):
        bar.setValue(place)
        if seen(widget):
            return True
def ai():
    from widgets.ai_window import open_for
    return open_for(w)
def rdma():
    from widgets.rdma_blast_flow_dialog import RdmaBlastFlowDialog
    return RdmaBlastFlowDialog(URL, URL, server_tg_label="TG 0", client_tg_label="TG 0", parent=w)
def topology():
    from widgets.rdma_topology_dialog import RdmaTopologyDialog
    return RdmaTopologyDialog(parent=w, known_servers=[(URL, "TG 0")])
def dpdk():
    from widgets.dpdk_blast_flow_dialog import DpdkBlastFlowDialog
    return DpdkBlastFlowDialog(URL, parent=w)
def ready():
    from widgets.dpdk_make_ready_dialog import MakeDpdkReadyDialog
    return MakeDpdkReadyDialog(URL, parent=w)
def add():
    from widgets.add_tgen_dialog import AddTGenDialog
    return AddTGenDialog(w)
def install():
    w.show_install_server_dialog()
    return w._install_window
"""


def windows(code):
    run_client(START + code)


@pytest.mark.parametrize("name", ["ai", "rdma", "topology", "dpdk", "ready", "install"])
def test_fits_a_laptop(name):
    """1280 x 720, less the menu bar and the title: about 640 are left."""
    windows(f"""
on_a_screen_of(680)
d = shown({name}())
assert d.width() <= 1280 and d.height() <= 640, ("opens", d.width(), d.height())
d.resize(1000, 600); pump(0.3)
assert d.height() == 600, d.height()
if {name!r} not in ("topology", "ai"):      # that one is no question to be answered
    assert seen(button(d, "Close"))
""")


@pytest.mark.parametrize("name, fields", [
    ("rdma", "d._stats_view, d._start_btn, d._bidir_check"),
    ("topology", "d._stats_table, d._start_btn, d._bidir_check"),
    ("dpdk", "d._detail, d._hugepages, d._frame_size, d._rate_pps"),
])
def test_all_rows_have_their_height_and_can_be_reached(name, fields):
    windows(f"""
on_a_screen_of(680)
d = shown({name}(), 1000, 600)
for field in ({fields}):
    assert field.height() >= field.minimumSizeHint().height(), (field, field.height())
    assert reached(d, field), field
""")


@pytest.mark.parametrize("name", ["rdma", "topology", "dpdk"])
def test_opens_as_high_as_it_needs_when_the_screen_has_the_room(name):
    windows(f"""
on_a_screen_of(1400)
d = shown({name}())
bar = d.findChild(QScrollArea).verticalScrollBar()
assert d.height() < 1300 and bar.maximum() == 0, (d.height(), bar.maximum())
if {name!r} == "rdma":
    assert d._stats_view.height() >= 320, d._stats_view.height()
""")


def test_topology_rows_are_whole_at_its_own_size():
    windows("""
on_a_screen_of(1400)
d = shown(topology())
assert seen(d._bidir_check) and d._bidir_check.height() >= d._bidir_check.sizeHint().height()
""")


def test_the_pages_of_the_ai_window():
    windows("""
on_a_screen_of(680)
d = shown(ai(), 760, 560)
names = [d.tabs.tabText(n).split(" ", 1)[1] for n in range(d.tabs.count())]
assert names == ["Chat", "Troubleshooting", "Test Plans", "Run Tests", "Code Generator"], names
assert d.width() == 760, d.width()
for n in range(d.tabs.count()):
    d.tabs.setCurrentIndex(n); pump(0.1)
    page = d.tabs.currentWidget()
    assert page.horizontalScrollBar().maximum() == 0, names[n]
    fields = [f for f in page.findChildren((QPushButton, QLineEdit, QComboBox)) if f.isVisible()]
    assert fields
    for f in fields:
        page.ensureWidgetVisible(f)
        assert f.height() >= f.minimumSizeHint().height() - 2, (names[n], f, f.height())
        assert not f.visibleRegion().isEmpty(), (names[n], f)
""")


def test_names_of_the_buttons_in_add_tgen_are_whole():
    windows("""
d = shown(add(), 760, 600)
cut = [(b.text(), b.width()) for b in d.findChildren(QPushButton)
       if b.isVisible() and b.width() < b.sizeHint().width()]
assert not cut, cut
for text in ("Connect Selected", "Open Server Console", "Remove from history",
             "Test all", "Restart TGEN Service", "Reboot Physical Server"):
    assert seen(button(d, text)), text
""")


@pytest.mark.parametrize("name", ["ai", "rdma", "topology", "dpdk", "install"])
def test_the_wheel_changes_no_value(name):
    """It is for the page, but in a field that was clicked, as before. (That
    the page moves can't be seen here: Qt hands on only a real mouse's.)"""
    windows(f"""
on_a_screen_of(680)
d = shown({name}(), 1000, 600)
if {name!r} == "ai":
    d.tabs.setCurrentIndex(4); pump(0.1)
if {name!r} == "install":
    d.up_ssh_enable_cb.setChecked(True); pump(0.1)
def wheel(field):
    turn = QWheelEvent(QPointF(5, 5), QPointF(field.mapToGlobal(QPoint(5, 5))),
                       QPoint(0, -120), QPoint(0, -120), Qt.NoButton, Qt.NoModifier,
                       Qt.NoScrollPhase, False)
    QApplication.sendEvent(field, turn)
    return turn.isAccepted()
def value(field):
    return field.text() if isinstance(field, QAbstractSpinBox) else field.currentIndex()
fields = [f for f in d.findChildren(QSpinBox) + d.findChildren(QComboBox) if f.isVisible() and f.isEnabled()]
assert fields
for field in fields:
    field.clearFocus()
    before = value(field)
    assert not wheel(field) and value(field) == before, (field.toolTip(), before, value(field))
    assert not field.focusPolicy() & Qt.WheelFocus & ~Qt.StrongFocus
d.activateWindow()
for field in [f for f in fields if isinstance(f, QSpinBox)][-1:]:
    field.setValue(field.minimum() + field.singleStep()); field.setFocus(); pump(0.05)
    wheel(field)
    assert field.value() == field.minimum(), field.value()
""")


def test_a_button_that_gets_disabled_does_not_move_the_page():
    windows("""
on_a_screen_of(680)
d = shown(topology(), 1000, 450)
d.activateWindow()
bar = d.findChild(QScrollArea).verticalScrollBar()
d._start_btn.setEnabled(True); d._start_btn.setFocus()
bar.setValue(0); pump(0.05)
d._start_btn.setEnabled(False)
pump(0.1)
assert bar.maximum() > 0 and bar.value() == 0, bar.value()
""")


def test_ssh_fields_of_an_upgrade_show_in_a_short_window():
    windows("""
on_a_screen_of(640)
d = shown(install(), 900, 600)
assert seen(d.up_btn) and seen(d.up_ssh_manual_btn)
log = d.log_view.height()
d.up_ssh_enable_cb.setChecked(True); pump(0.3)
for field in (d.up_ssh_user, d.up_ssh_port, d.up_ssh_pw_rb, d.up_ssh_password, d.up_btn):
    # Now and then the layout takes one pixel of each.
    assert wait(lambda: seen(field, 1) and field.height() >= field.minimumSizeHint().height() - 1), (field, field.height())
# The answer of GitHub comes later, and its text is longer.
d._up_info_lbl.setText(d._up_info_lbl.text() + "<br>one<br>more"); pump(0.3)
assert wait(lambda: seen(d.up_ssh_password, 1)), "the last field is cut off"
bar = d._up_scroll.verticalScrollBar(); bar.setValue(0); pump(0.1)
d._up_info_lbl.setText(d._up_info_lbl.text() + "<br>and more"); pump(0.3)
assert bar.value() == 0, "the user had scrolled up"
# With room, the fields take what they need and the log has the rest.
d.resize(900, 780); pump(0.3)
with_fields = d.log_view.height()
d.up_ssh_enable_cb.setChecked(False); pump(0.3)
assert d.log_view.height() > with_fields > log, (d.log_view.height(), with_fields, log)
""")


def test_a_text_that_gets_shorter_gives_its_height_back():
    """The answer of GitHub replaces a longer text, and the fields below it
    were squeezed then, now and then."""
    windows("""
d = shown(install(), 900, 600)
d.up_ssh_enable_cb.setChecked(True); pump(0.5)
label, fields = d._up_info_lbl, d._up_ssh_form
text = label.text()
for longer in ("<br>one", "<br>one<br>more") * 8:
    label.setText(text + longer); pump(0.03)
    label.setText(text); pump(0.05)
    assert wait(lambda: label.height() <= label.heightForWidth(label.width()) + 2, 1), (label.height(), label.heightForWidth(label.width()))
    assert fields.height() >= fields.minimumSizeHint().height() - 1, fields.height()
""")


@pytest.mark.parametrize("name, happens, row", [
    ("rdma", "d._run_log = [{'rows': [{'bw_gbps': 90.0}]}]; d._render_results_card()",
     "_results_card"),
    ("topology", "d._run_log = [{'rows': [{'bw_gbps': 90.0}]}]; d._render_results_card()",
     "_results_card"),
    ("dpdk", "d._active_iface = 'ens1f0np0'; d._on_blast_started({'message': 'started'}, None)",
     "_stats_label"),
])
def test_what_a_run_brings_comes_into_view(name, happens, row):
    windows(f"""
on_a_screen_of(680)
d = shown({name}(), 1000, 450)
bar = d.findChild(QScrollArea).verticalScrollBar()
bar.setValue(0)
{happens}
pump(0.2)
assert seen(d.{row})
# Only the first time: the user may read something else by now.
bar.setValue(0)
{happens if name != "dpdk" else "d._stats_label.setText('more')"}
pump(0.2)
assert bar.value() == 0, bar.value()
""")


@pytest.mark.parametrize("name, first, default, later", [
    # This server says nothing about DPDK.
    ("dpdk", "d._hugepages", "Run All Steps", "Try again"),
    ("rdma", "d.findChildren(QComboBox)[0]", "Start", "Start"),
    ("topology", "d.findChildren(QRadioButton)[0]", "Start topology",
     "Start topology"),
])
def test_opens_in_its_first_field(name, first, default, later):
    """Not on a button: Return would press it, such as Unbind NIC."""
    windows(f"""
d = {name}(); d.show(); d.activateWindow()
def default():
    return [b.text() for b in d.findChildren(QPushButton) if b.isDefault()]
assert d.focusWidget() is {first}, d.focusWidget()
assert default() == [{default!r}], default()
pump(0.5)       # the server has answered
assert not isinstance(d.focusWidget(), QPushButton), d.focusWidget().text()
assert default() == [{later!r}], default()
""")


def test_dpdk_tells_in_view_what_went_wrong():
    windows("""
on_a_screen_of(695)
def told(text):
    assert wait(lambda: text in d._detail.toPlainText(), 5), d._detail.toPlainText()
    pump(0.1)
    assert seen(d._detail) and d._detail.verticalScrollBar().value() == 0
    lines = d._detail.document().size().height()
    assert lines <= d._detail.viewport().height(), (lines, d._detail.viewport().height())
STATUS = SERVERS[0].answers
STATUS["/api/dpdk/status"] = (500, {"error": "no answer from the cards"})
d = shown(dpdk()); told("no answer from the cards"); d.close()
STATUS["/api/dpdk/status"] = {"dpdk_installed": False, "interfaces": []}
STATUS["/api/dpdk/interfaces"] = {"interfaces": []}
STATUS["/api/dpdk/install"] = (500, {"error": "the disk is full"})
d = shown(dpdk()); told("Survey complete")
bar = d.findChild(QScrollArea).verticalScrollBar()
assert bar.maximum() > 0 and bar.value() == 0
assert seen(d._hugepages) and seen(d._rate_pps)     # the pane is low here
d._run_btn.click(); told("failed")
SERVERS[0].http.shutdown(); SERVERS[0].http.server_close()
d.close(); d = shown(dpdk()); told("Could not connect")
""")


def test_dpdk_pane_has_its_height_when_there_is_room():
    windows("""
on_a_screen_of(1400)
d = shown(dpdk())
assert d._detail.height() >= 180 and d._list.height() >= 180
low = d._detail.height()
d.resize(d.width(), d.height() + 150); pump(0.2)
assert d._detail.height() > low
""")


def test_return_presses_neither_unbind_nor_reboot():
    """While the steps run, Run All Steps is off and the focus moves on."""
    windows("""
d = shown(dpdk()); pump(0.3)
pressed = []
for b in (d._unbind_btn, d._reboot_btn):
    b.clicked.disconnect(); b.clicked.connect(lambda _=0, b=b: pressed.append(b.text()))
d.activateWindow(); d._run_btn.setEnabled(True); d._run_btn.setFocus()
d._run_btn.setEnabled(False); pump(0.1)
for b in (d.focusWidget(), d._unbind_btn, d._reboot_btn):
    b.setFocus(); QTest.keyClick(b, Qt.Key_Return); pump(0.05)
assert pressed == [], pressed
""")


def test_no_text_is_cut_off():
    """"ax no-drop pp", and the end of the fingerprint to copy."""
    windows("""
from PyQt5.QtCore import Qt
from widgets.rfc2544_dialog import Rfc2544Dialog
from widgets.license_dialog import LicenseDialog
def cut(table):
    head = table.horizontalHeader()
    return [table.horizontalHeaderItem(c).text() for c in range(table.columnCount())
            if head.sectionSize(c) < head.sectionSizeHint(c)]
d = shown(Rfc2544Dialog(w, URL), 760, 520); assert cut(d.results_table) == []
d.close(); d = shown(topology(), 820, 600); assert cut(d._stats_table) == []
for latency in (True, False):
    d._refresh_stats_column_headers(is_lat=latency); pump(0.1); assert cut(d._stats_table) == []
d.close(); d = shown(LicenseDialog(w))
for label in d.findChildren(QLabel):
    assert label.wordWrap() or label.width() >= label.sizeHint().width(), label.text()
assert "Restart" not in d._status_label.text()
""")
