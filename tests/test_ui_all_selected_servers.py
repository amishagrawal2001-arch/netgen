"""With two servers selected, the DHCP table and the interface statistics
show both, as the other tables do."""
from datetime import datetime, timezone

import pytest

pytest.importorskip("PyQt5")
from tests.ui_stream_ports import run  # noqa: E402

HELP = '''
DT = w.devices_tab; H = DT.dhcp_handler
w.main_tabs.setCurrentWidget(DT) if hasattr(w, "main_tabs") else None
sub = [i for i in range(DT.tab_widget.count()) if DT.tab_widget.tabText(i) == "DHCP"][0]; DT.tab_widget.setCurrentIndex(sub)
def device(n, **more): return dict({"device_id": f"d{n}", "device_name": f"dev{n}", "interface": "ens1f0np0", "vlan": 7, "mode": ["server", "client"][n],
                             "state": "Running", "last_check": "2026-12-28T10:19:27.594021+00:00"}, **more)
def answer(n, value): SERVERS[n].answers["/api/device/dhcp/status"] = value
for n in (0, 1): answer(n, {"devices": [device(n)]}); SERVERS[n].answers["/api/dhcp/monitor/force-check"] = {}
def rows(): t = DT.dhcp_table; return [(t.item(r, 0).text(), t.item(r, 0).data(Qt.UserRole)["server_url"] == SERVERS[int(t.item(r, 0).text()[-1])].url) for r in range(t.rowCount())]
def refresh(): H.refresh_dhcp_status(); wait(lambda: not H._dhcp_refresh_in_flight); pump(.3); return rows()
'''


def test_the_dhcp_table_has_the_devices_of_all_selected_servers():
    out = run(HELP + '''
left("TG 0", "TG 1"); both = refresh(); cell = DT.dhcp_table.item(0, DT.DHCP_COL["Last Check"]).text()
left("TG 1 - ens1f0np0"); one = refresh(); left("TG 0", "TG 1")
answer(1, (500, {"error": "busy"})); kept = refresh(); del SERVERS[0].answers["/api/device/dhcp/status"]
say(both=both, one=one, kept=kept, cell=cell)
''')
    assert out["both"] == [["dev0", True], ["dev1", True]]
    assert out["one"] == [["dev1", True]]
    assert out["kept"] == [["dev0", True], ["dev1", True]]      # not an empty table
    at = datetime(2026, 12, 28, 10, 19, 27, tzinfo=timezone.utc).astimezone()
    assert out["cell"] == at.strftime("%Y-%m-%d %H:%M:%S")


def test_the_dhcp_table_is_filled_when_it_is_opened():
    """It was empty until Refresh, when the servers were selected before."""
    out = run(HELP + '''
from PyQt5.QtWidgets import QTabWidget
for t in w.findChildren(QTabWidget):
    for i in range(t.count()):
        if t.widget(i).isAncestorOf(DT) or t.widget(i) is DT: t.setCurrentIndex(i)
DT.tab_widget.setCurrentIndex(0); left("TG 0", "TG 1"); wait(lambda: not H._dhcp_refresh_in_flight); DT.dhcp_table.setRowCount(0)
before = rows(); DT.tab_widget.setCurrentIndex(sub); wait(lambda: len(rows()) == 2, 5); say(before=before, after=rows())
''')
    assert out["before"] == [] and out["after"] == [["dev0", True], ["dev1", True]]


def test_the_dhcp_table_follows_the_selection():
    out = run(HELP + '''
import threading
from PyQt5.QtWidgets import QTabWidget
for t in w.findChildren(QTabWidget):
    for i in range(t.count()):
        if t.widget(i).isAncestorOf(DT) or t.widget(i) is DT: t.setCurrentIndex(i)
left("TG 0"); wait(lambda: rows() and not H._dhcp_refresh_in_flight); first = rows(); seen = DT.dhcp_table.isVisible()
left("TG 1"); wait(lambda: rows() != first, 5); second = rows()
gate = threading.Event(); answer(1, lambda request: gate.wait(5) and {"devices": [device(1)]})
H.refresh_dhcp_status(); pump(.2); left("TG 0"); gate.set()         # chosen while the other one is asked
wait(lambda: rows() == first, 5); say(first=first, second=second, third=rows(), seen=seen)
''')
    assert out["seen"]
    assert out["first"] == out["third"] == [["dev0", True]]
    assert out["second"] == [["dev1", True]]


def test_the_statistics_have_the_ports_of_all_selected_servers():
    out = run(HELP + '''
S = w.statistics_table
def servers(): return sorted({S.horizontalHeaderItem(c).text().split(" - ")[0] for c in range(S.columnCount())})
def look():
    w._pending_stats_data = {s.url: {"server": w.server_interfaces[n], "interfaces": cards(n), "streams": []} for n, s in enumerate(SERVERS)}
    w._on_stats_fetch_finished(); return servers()
w.selected_servers.clear(); left("TG 0", "TG 1"); both = look(); left("TG 1 - ens1f0np0"); one = look(); say(both=both, one=one)
''')
    assert (out["both"], out["one"]) == (["TG 0", "TG 1"], ["TG 1"])


def test_a_refresh_after_the_window_is_gone_does_nothing():
    """The timer of the DHCP table still ran, and ended the program."""
    out = run('''
from PyQt5 import sip
from types import SimpleNamespace
from PyQt5.QtWidgets import QTreeWidget
tab, tree = w.devices_tab, QTreeWidget()
sip.delete(tree); real = tab.main_window
tab.main_window = SimpleNamespace(server_tree=tree)
say(asked=tab.get_server_urls()); tab.dhcp_handler.refresh_dhcp_status(); tab.main_window = real
''')
    assert out["asked"] == []
