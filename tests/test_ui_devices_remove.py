"""Remove: a device goes from the list when its server has removed it."""
import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402

HAVE = '''
has(SERVERS[0], row("a1", bgp_config=BGP, protocols=["BGP"]), row("a3")); has(SERVERS[1], row("b2"))
'''
HELP = '''
def ids(): return sorted(one["device_id"] for one in devices())
def remove(*wanted):
    BOXES.clear(); d.devices_table.clearSelection()
    d.devices_table.setSelectionMode(QAbstractItemView.MultiSelection)
    for id in wanted: d.devices_table.selectRow(line(id))
    d.remove_selected_device()
    wait(lambda: d._remove_worker is None); pump(.3)
    return [box for box in BOXES if box[1] != "Confirm Device Removal"]
REMOVE = ("POST", "/api/device/remove")
'''


def test_what_the_server_did_not_remove_stays_with_its_protocols():
    out = run_devices(HELP + '''
SERVERS[0].answers[REMOVE] = (500, {"error": "the container does not stop"})
say(refused=remove("a1"), after=ids(), bgp=device("a1").get("bgp_config") == BGP,
    tip=cell("a1", d.COL["Status"]).toolTip(), rows=len(rows(d.bgp_table)))
SERVERS[0].answers[REMOVE] = {"status": "partial", "database_removed": False}
say(partial=remove("a1"), after_partial=ids())
SERVERS[0].answers[REMOVE] = lambda ask: ({"status": "removed", "database_removed": True}
                                          if ask.body["device_id"] == "a3" else (500, {"error": "busy"}))
say(mixed=remove("a1", "a3", "b2"), left=ids())
SERVERS[0].answers[REMOVE] = {"status": "removed", "database_removed": True}
say(gone=remove("a1"), none=ids(), table=rows(d.devices_table), bgp_rows=len(rows(d.bgp_table)))
''', HAVE)
    (kind, title, text), = out["refused"]
    assert (kind, title) == ("results", "Remove Failed")
    assert "a1: the container does not stop" in text and "stay in the list" in text
    assert out["after"] == ["a1", "a3", "b2"] and out["bgp"] and out["rows"] == 3
    assert "Remov" not in out["tip"]
    assert "a1: the server removed only a part of it" in out["partial"][0][2]
    assert out["after_partial"] == ["a1", "a3", "b2"]
    (kind, _title, text), = out["mixed"]
    assert "Removed 2 device(s)" in text and "a1: busy" in text and out["left"] == ["a1"]
    assert out["gone"] == [["information", "Device Removed", "Removed 1 device(s): a1."]]
    assert out["none"] == [] and out["table"] == [] and out["bgp_rows"] == 0


def test_the_window_does_not_wait_for_the_server():
    out = run_devices(HELP + '''
def slow(_ask):
    time.sleep(1.5)
    return {"status": "removed", "database_removed": True}
SERVERS[0].answers[REMOVE] = slow
select("a1"); start = time.monotonic(); d.remove_selected_device(); took = time.monotonic() - start
pump(.3)
tip = cell("a1", d.COL["Status"]).toolTip()
BOXES.clear(); select("a3"); d.remove_selected_device(); again = [title for _, title, _ in BOXES]
wait(lambda: not device("a1"))
say(took=took, tip=tip, again=again, left=ids())
''', HAVE)
    assert out["took"] < .5 and "Removing" in out["tip"]
    assert out["again"] == ["Remove Still Running"] and out["left"] == ["a3", "b2"]


def test_a_server_that_is_not_reached():
    out = run_devices(HELP + '''
SERVERS[1].http.shutdown(); SERVERS[1].http.server_close()
QMessageBox.question = staticmethod(lambda _p, title, text, *_a: (BOXES.append(("question", title, text)),
    QMessageBox.Yes if title == "Confirm Device Removal" else QMessageBox.No)[1])
say(asked=remove("b2"), kept=ids())
QMessageBox.question = staticmethod(lambda _p, title, text, *_a: QMessageBox.Yes)
say(yes=remove("b2"), left=ids())
# Never applied: the server does not have it, so there is nothing to ask
device("a1").update(_is_new=True, _needs_apply=True)
SERVERS[0].http.shutdown(); SERVERS[0].http.server_close()
QMessageBox.question = staticmethod(lambda _p, title, text, *_a: (BOXES.append(("question", title, text)), QMessageBox.Yes)[1])
say(new=remove("a1"), end=ids())
''', HAVE)
    (kind, title, text), = out["asked"]
    assert (kind, title) == ("question", "Server Not Reached")
    assert "b2: could not reach the server" in text and "keeps running on the server" in text
    assert out["kept"] == ["a1", "a3", "b2"] and out["left"] == ["a1", "a3"]
    assert [title for _, title, _ in out["new"]] == ["Device Removed"] and out["end"] == ["a3"]


def test_a_device_whose_server_was_taken_out_of_the_client():
    """No other server is asked for it."""
    out = run_devices(HELP + '''
w.server_interfaces[:] = [s for s in w.server_interfaces if s["address"] != SERVERS[1].url]
said = remove("b2")
say(said=said, asked=[len(posts(s, "/remove")) for s in SERVERS], left=ids())
''', HAVE)
    assert out["asked"] == [0, 0] and out["left"] == ["a1", "a3"]
    assert out["said"][0][1] == "Server Not Reached"


def test_what_is_said_about_many_devices_fits_a_small_screen():
    out = run_devices(HELP + '''
QMessageBox.question = staticmethod(lambda _p, title, text, *_a: (BOXES.append(("question", title, text)), QMessageBox.No)[1])
_tab.MultiDeviceResultsDialog.open = lambda box: (_results(box), box.show(), pump(.1), say(dialog=box.height()))
many = [(one["device_id"], one["Device Name"], one) for one in devices()]
def answer(problem, reached):
    BOXES.clear(); d._on_devices_removed(many, [(id, problem, reached) for id, _, _ in many]); pump(.1)
    (_kind, title, text), = BOXES
    box = QMessageBox(QMessageBox.Question, title, text, QMessageBox.Yes | QMessageBox.No); box.show(); pump(.1)
    return [text, box.height()]
say(asked=answer("could not reach the server", False), refused=answer("the container does not stop " * 7, True),
    kept=len(devices()), gone=answer("", True))
''', '''
has(SERVERS[0], *[row(f"a{n}", f"router-in-the-first-rack-{n}") for n in range(1, 61)]); has(SERVERS[1])
''')
    text, height = out["asked"]
    assert height < 600 and "and 40 more: could not reach the server" in text
    assert out["dialog"] < 600 and out["refused"][0].count("❌") == out["kept"] == 60    # it scrolls
    text, height = out["gone"]
    assert height < 600 and text.startswith("Removed 60 device(s): ") and "and 40 more." in text
