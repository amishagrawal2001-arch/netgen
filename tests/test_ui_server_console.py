"""The console of a server opens from the list on the left: with the button
below it, or with a right-click on the server."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import UNTICKED, run  # noqa: E402

HELP = """
OPENED, WORKS, ICONS = [], [True], []
def opened():
    found = [n for url in OPENED for n, s in enumerate(SERVERS) if url == s.url + "/admin"]
    assert len(found) == len(OPENED), OPENED
    del OPENED[:]
    return found
from widgets import server_console
from utils.devices_tab_icons import menu_icon
from utils.qicon_loader import r_icon
class Desktop:
    @staticmethod
    def openUrl(url):
        OPENED.append(url.toString())
        return WORKS[0]
server_console.QDesktopServices = Desktop
tree = w.server_tree
def select(*items):
    tree.clearSelection()
    for item in items:
        item.setSelected(True)
    pump(.3)
server = tree.topLevelItem
def press():
    del BOXES[:]
    w.server_console_button.click(); pump(.2)
    return [opened(), BOXES[0][2] if BOXES else ""]
"""


def test_the_button_opens_the_console_of_what_is_selected():
    out = run(HELP + """
say(tip=w.server_console_button.toolTip(), icon=not w.server_console_button.icon().isNull(),
    row=w.server_console_button.parent() is w.reset_interface_button.parent())
select(); say(nothing=press())
select(server(1)); say(server=press())
select(server(0).child(1)); say(port=press())
select(server(0), server(1), server(1).child(0)); say(both=press())
select(); tree.itemWidget(server(1), 2).setChecked(True); pump(.3); say(ticked=press())
""", UNTICKED)
    assert out["tip"] == "Open Server Console in your browser" and out["icon"] and out["row"]
    assert out["nothing"] == [
        [], "Open Server Console needs a server. Click one in the list on the left."]
    assert out["server"] == [[1], ""]
    assert out["port"] == [[0], ""]
    assert out["both"] == [[0, 1], ""]
    assert out["ticked"] == [[1], ""]


def test_a_right_click_opens_the_console_of_that_server():
    """Not of the one that is selected. The name is a widget of its own in the
    row, the address is not."""
    out = run(HELP + """
def menu(widget, at, press=True):
    seen = []
    def look():
        popup = QApplication.activePopupWidget()
        if popup:
            seen.extend(a.text() for a in popup.actions() if a.text())
            ICONS.extend(not a.icon().isNull() for a in popup.actions() if "Console" in a.text())
            if press:
                popup.actions()[0].trigger()
            popup.close()
    QTimer.singleShot(200, look)
    QApplication.sendEvent(widget, QContextMenuEvent(
        QContextMenuEvent.Mouse, at, widget.mapToGlobal(at)))
    pump(.4)
    return seen
def on(item, column):
    return menu(tree.viewport(), tree.visualRect(tree.indexFromItem(item, column)).center(), item.parent() is None)
select(server(0))
say(address=[on(server(1), 1), opened()])
name = tree.itemWidget(server(1), 0).findChild(QLabel, "serverName")
say(name=[menu(name, name.rect().center()), opened()], icons=ICONS)
server(0).setExpanded(True); pump(.3)
say(port=[on(server(0).child(0), 0), opened()])
say(empty=[menu(tree.viewport(), QPoint(30, tree.viewport().height() - 5)), opened()])
""")
    assert out["address"] == out["name"] == [["Open Server Console", "Refresh Interface List", "Add Deleted Ports..."], [1]]
    assert out["icons"] == [True, True]
    assert out["port"][0][:2] == ["Online", "Offline"] and out["port"][1] == []
    assert out["empty"] == [[], []]


def test_the_icon_of_the_menu_is_seen_in_dark_mode_too():
    out = run(HELP + """
def colours(text):
    menu = QMenu(); look = menu.palette(); look.setColor(QPalette.WindowText, QColor(text)); menu.setPalette(look)
    image = menu_icon(menu, QIcon(r_icon("icons/console.png"))).pixmap(64, 64).toImage()
    return sorted({QColor(image.pixel(x, y)).name() for x in range(64) for y in range(64)
                   if image.pixelColor(x, y).alpha() == 255})
say(dark=colours("#ffffff"), light=colours("#000000"))
""")
    assert out["dark"] == ["#ffffff"] and out["light"] == ["#000000"]


def test_without_a_browser_the_address_is_shown():
    out = run(HELP + """
WORKS[0] = False
texts = []
def look():
    box = QApplication.activeModalWidget()
    texts.append([box.text(), bool(box.textInteractionFlags() & Qt.TextSelectableByMouse)])
    box.close()
QTimer.singleShot(400, look)
select(server(0), server(1)); w.server_console_button.click(); pump(.2)
say(texts=texts, opened=opened(), url=SERVERS[0].url)
""")
    assert out["opened"] == [0], "one message is enough"
    (text, can_copy), = out["texts"]
    assert out["url"] + "/admin" in text and can_copy


def test_the_button_of_add_tgen_chassis_opens_the_same_page():
    out = run(HELP + """
from widgets.add_tgen_dialog import AddTGenDialog
d = AddTGenDialog(w); d.show(); pump(.2)
d.table.clearSelection()
d.address_in.setText(SERVERS[1].url); d.open_admin_btn.click(); pump(.2)
say(text=d.open_admin_btn.text(), opened=opened(), said=d.status_lbl.text(), url=SERVERS[1].url)
d.close()
""")
    assert out["text"] == "Open Server Console" and out["opened"] == [1]
    assert out["said"] == f"Opened {out['url']}/admin in your default browser."


@pytest.mark.parametrize("address, url", [
    ("http://tgen-1:5050", "http://tgen-1:5050/admin"),
    ("https://tgen-1:5050/", "https://tgen-1:5050/admin"),
    ("tgen-1:5050", "http://tgen-1:5050/admin"),
    (" http://[2001:db8::1]:5050 ", "http://[2001:db8::1]:5050/admin")])
def test_the_address_of_the_console(address, url):
    from widgets.server_console import console_url
    assert console_url(address) == url
