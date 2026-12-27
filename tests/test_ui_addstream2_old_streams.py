"""Edit of a stream that an earlier window saved: what is not changed stays,
also what the window shows in another way now, or not at all."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

pytest.importorskip("PyQt5")
from tests.ui_old_streams import KINDS, old_stream  # noqa: E402
from tests.ui_stream_ports import run  # noqa: E402


def old(kinds):
    return f"""
STREAMS["TG 0 - Port: ens1f0np0"] = json.loads({json.dumps([old_stream(one) for one in kinds])!r})
write_session()
"""


# The session has the values of the first tab also on their own, or only once.
FLAT = """
def flat(s):
    s = {k: v for k, v in s.items() if k not in ("tx_rate", "rx_rate")}
    return json.loads(json.dumps({**s.pop("protocol_selection"), **s}))
def differ(a, b, way=""):
    if isinstance(a, dict) and isinstance(b, dict):
        return [one for k in sorted(set(a) | set(b)) for one in differ(a.get(k, "-"), b.get(k, "-"), way + "." + k)]
    return [] if a == b else [[way[1:], a, b]]
"""
EDIT = FLAT + """
QMessageBox.exec_ = lambda box: QMessageBox.Save        # "Save Anyway"
out = {}
for kind in [s["stream_id"] for s in everything()]:
    before = flat(model(kind)); got = {}
    def look(d):
        now = flat(d.get_stream_details())
        got["shown"] = differ({k: v for k, v in before.items() if k in now}, now)
    got["closed"] = edit(kind, look)
    got["same"], got["marked"] = differ(before, flat(model(kind))), sorted(w._dirty_streams())
    def other(d): d.details_field.setText("other")
    edit(kind, other)
    got["one"] = differ(before, {k: v for k, v in flat(model(kind)).items() if k in before})
    w.clear_dirty_streams()
    out[kind] = dict(got, boxes=BOXES[:])
say(**out)
"""


@pytest.fixture(scope="module")
def edits():
    parts = [list(KINDS)[n::3] for n in range(3)]       # at the same time
    with ThreadPoolExecutor(3) as pool:
        return {kind: got for part in pool.map(lambda kinds: run(EDIT, old(kinds)), parts)
                for kind, got in part.items()}


# The window had no field for the port of the peer: it is the usual one, which
# the server takes as well when a stream has none.
NEW = {"rdma": [["rdma.peer_port", "-", "18515"]]}


@pytest.mark.parametrize("kind", KINDS)
def test_save_without_a_change_changes_nothing(edits, kind):
    got = edits[kind]
    assert got["closed"], got["boxes"]
    assert got["shown"] == NEW.get(kind, []) and got["same"] == [] and got["marked"] == []


@pytest.mark.parametrize("kind", KINDS)
def test_a_change_changes_only_that(edits, kind):
    assert edits[kind]["one"] == [
        ["details", "two words", "other"], *NEW.get(kind, [])], edits[kind]["boxes"]


def test_the_window_shows_what_is_stored():
    """The TCP numbers were those of a new stream, a port of the user became
    that of the preset, and the DSCP was not there after a look at TOS."""
    kinds = ["tcp", "dns to another port", "udp"]
    out = run("""
def look(d):
    d.tos_dscp_custom_mode.setCurrentText("DSCP")
    return ([f.text() for f in (d.sequence_number_field, d.acknowledgement_number_field, d.window_field)],
            d.udp_destination_port_field.text(), d.dscp_dropdown.currentText())
say(got=[dialog(lambda: (select(kind), w.edit_selected_stream()), look)[0] for kind in %r])
""" % kinds, old(kinds))
    tcp, dns, udp = out["got"]
    assert tcp[0] == ["5000", "6000", "2048"] and dns[1] == "5353" and udp[2] == "af21"


def test_a_number_of_cores_that_is_not_in_the_list():
    """Edit showed 1 for a stream with 3, and 1 could not be chosen."""
    out = run("""
QMessageBox.exec_ = lambda box: QMessageBox.Save        # DPDK leaves out some of its values
def cores(d): box = d.dpdk_tx_cores_combo; return box.currentText(), [box.itemText(n) for n in range(box.count())]
def seen(): return dialog(lambda: (select("dpdk"), w.edit_selected_stream()), cores)[0]
got = [seen()]
def one(d): d.dpdk_tx_cores_combo.setCurrentText("2"); d.dpdk_tx_cores_combo.setCurrentText("1")
closed = edit("dpdk", one); say(closed=closed, stored=model("dpdk")["dpdk_tx_cores"], got=got + [seen()])
""", old(["dpdk"]))
    assert out["got"] == [["3", ["Automatic", "1", "2", "3", "4", "8", "12", "16", "24", "32"]],
                          ["1", ["Automatic", "1", "2", "4", "8", "12", "16", "24", "32"]]]
    assert out["closed"] and out["stored"] == 1
