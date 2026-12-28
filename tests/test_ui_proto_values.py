"""What the BGP, OSPF and IS-IS tables say about a session that is up."""
import json

import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402
from utils.isis import _level_name  # noqa: E402
from utils.local_time import clock_time  # noqa: E402

HELP = '''
def refresh(): d.reload_devices_from_server(); wait(lambda: not d._reload_running); pump(.4)
def values(t, *cols): return [[t.item(r, c).text() for c in cols] for r in range(t.rowCount())]
def bgp(*neighbors):
    SERVERS[0].answers[DEVICES]["devices"][0]["bgp_neighbors"] = json.dumps(neighbors)
    d.device_db_snapshot.invalidate() if hasattr(d.device_db_snapshot, "invalidate") else None
    d.update_bgp_table(); pump(1); d.update_bgp_table(); pump(.4); t = d.bgp_table
    return {t.item(r, 3).text(): [t.item(r, 7).text(), t.item(r, 8).text(), t.item(r, 8).toolTip()] for r in range(t.rowCount())}
'''


def test_the_routes_of_a_bgp_session_are_shown():
    """The column said 0 for each session, whatever the neighbor had sent."""
    out = run_devices(HELP + '''
say(got=bgp({"neighbor_ip": "10.0.1.254", "state": "Established", "prefixes_received": 3, "prefixes_sent": 100},
            {"neighbor_ip": "10.0.1.9", "state": "Established"},
            {"neighbor_ip": "2001:db8:1::fe", "state": "Active", "prefixes_received": None}))
''', '''
has(SERVERS[0], row("a1", bgp_config=BGP, protocols=["BGP"]))
''')["got"]
    assert out["10.0.1.254"] == ["Established", "3 in / 100 out", "3 routes accepted from 10.0.1.254, 100 sent to it."]
    assert out["10.0.1.9"][:2] == ["Established", ""]       # an older server
    assert out["2001:db8:1::fe"] == ["Active", "0", ""]


def test_the_isis_table_has_the_area_and_the_net_of_the_device():
    neighbor = {"state": "Up", "interface": "eth0", "area": "CORE", "level": "Level-1-2",
                "net": "49.0002", "system_id": "r2"}
    out = run_devices(HELP + '''
refresh(); d.update_isis_table(); pump(1); d.update_isis_table(); pump(.4)
say(got=values(d.isis_table, 3, 5, 6, 7), tip=d.isis_table.item(0, 6).toolTip())
''', f'''
has(SERVERS[0], row("a1", isis_config=ISIS, protocols=["IS-IS"], isis_running=1, isis_established=1, isis_state="Established",
                    isis_neighbors={json.dumps(json.dumps([neighbor]))}))
''')
    assert out["got"] == [["r2", "49.0002", "Level-1", "49.0001.0000.0000.0001.00"]] * 2
    assert out["tip"] == "The adjacency is Level-1-2."


@pytest.mark.parametrize("number, name", [("1", "Level-1"), (2, "Level-2"), ("3", "Level-1-2"), (None, "Level-2"), ("", "Level-2")])
def test_there_is_no_level_3(number, name):
    assert _level_name(number) == name


@pytest.mark.parametrize("said, shown", [
    ("22m07s", "00:22:07"), ("1h02m03s", "01:02:03"), ("38.241s", "00:00:38"), ("38241", "00:00:38"), ("40", "40"),
    ("00:22:04", "00:22:04"), ("1d02h03m", "1d02h03m"), ("N/A", "N/A"), ("", ""), (None, "")])
def test_ospf_times_have_one_format(said, shown):
    assert clock_time(said) == shown
