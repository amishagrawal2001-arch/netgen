"""The stream table while a server is away: the user can work in it, and is
told what did not reach the server."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import LIVE, run  # noqa: E402

OFFLINE = LIVE + """
def offline(*numbers):
    '''These servers stop answering, and the client notices.'''
    for n in numbers:
        away(SERVERS[n])
    w.poll_server_health(); pump(.4); w.poll_server_health()
    return wait(lambda: not any(w.server_interfaces[n]["online"] for n in numbers))
def save(change=lambda d: None):
    '''Press Save in the dialog that opens next.'''
    def go():
        d = app.activeModalWidget()
        if d is None:
            return QTimer.singleShot(20, go)
        change(d)
        next(b for b in d.findChildren(QPushButton) if "Save" in b.text()).click()
    QTimer.singleShot(0, go)
"""
MORE = """
STREAMS["TG 1 - Port: ens2f0np0"] += [
    stream(f"x{i}", f"flow-{i}") for i in range(30)]
write_session()
"""


def test_the_table_stays_as_it_is_while_no_server_answers():
    """It was built again every 2 s: slow, and the user lost the place."""
    out = run("""
SERVERS[1].answers["/api/streams/stats"] = live("b1")
T.selectRow(row("b1")); w.start_stream(); pump(.3)
say(before=w._stream_count_chip.text(), gone=offline(0, 1)); pump(.6)
built = []
real = w._do_update_stream_table
w._do_update_stream_table = lambda: (built.append(1), real())
bar = T.verticalScrollBar()
T.setCurrentCell(row("x20"), 2); T.scrollToItem(T.item(row("x25"), 2)); pump(.1)
def place():
    return [bar.value(), T.currentRow(),
            [i.row() for i in T.selectionModel().selectedRows()]]
at = place(); pump(4.5)
say(built=len(built), at=at, after=place(), dots=[dot("b1"), dot("a1")],
    chip=w._stream_count_chip.text())
w.streams["TG 1 - Port: ens2f0np0"].pop(); w.update_stream_table(); pump(.7)
say(rows=T.rowCount())
""", OFFLINE + MORE, rows=35)
    assert out["gone"] and "<b>1</b> running" in out["before"]
    assert out["built"] == 0
    assert out["at"][0] > 0 and out["at"] == out["after"]
    assert out["dots"] == ["Server offline"] * 2
    assert "<b>0</b> running · 35 total" in out["chip"]
    assert out["rows"] == 34
