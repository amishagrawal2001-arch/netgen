"""The filter above the server tree: what it shows, and that nothing it hides
stays selected."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_stream_ports import run  # noqa: E402

HELP = '''
F = w._port_filter_input
def shown():
    """{server: (is it open, [its ports])} of what can be seen in the tree"""
    found = {}
    for n in range(tree.topLevelItemCount()):
        s = tree.topLevelItem(n)
        if not s.isHidden():
            found[f"TG {n}"] = [s.isExpanded(), [s.child(i).text(0) for i in range(s.childCount()) if not s.child(i).isHidden()]]
    return found
def typed(text): F.setText(text); pump(.4); return shown()
def picked():
    """What is selected, also when it is hidden: selectedItems() leaves that out"""
    items = [tree.itemFromIndex(i) for i in tree.selectionModel().selectedRows()]
    return sorted((f"TG {tree.indexOfTopLevelItem(i.parent())} - {i.text(0)}" if i.parent() else f"TG {tree.indexOfTopLevelItem(i)}" for i in items), key=lambda one: (" - " not in one, one))
def rebuild(): w.update_server_tree(); pump(.3)
'''
PORTS = ["ens1f0np0", "ens1f1np1", "ens2f0np0", "ens3f0"]


def test_it_finds_ports_and_servers():
    out = run(HELP + '''
tree.topLevelItem(1).setExpanded(True); before = shown()
address = SERVERS[1].url.split("//")[1]
say(before=before, port=typed("ENS1F"), one=typed("ens3"), server=typed("tg 1"), address=typed(address),
    both=typed("TG 0 - ens2"), none=typed("nowhere"), after=typed(""), text=F.placeholderText())
''')
    assert out["before"] == {"TG 0": [False, PORTS], "TG 1": [True, PORTS]}
    assert out["port"] == {f"TG {n}": [True, PORTS[:2]] for n in (0, 1)}
    assert out["one"] == {f"TG {n}": [True, ["ens3f0"]] for n in (0, 1)}
    assert out["server"] == out["address"] == {"TG 1": [True, PORTS]}
    assert out["both"] == {"TG 0": [True, ["ens2f0np0"]]}
    assert out["none"] == {}
    assert out["after"] == out["before"]
    assert out["text"] == "Port / server …"


def test_nothing_hidden_stays_selected():
    """Add Stream, Start and the others go by the selection."""
    out = run(HELP + '''
left("TG 0 - ens1f0np0", "TG 0 - ens3f0", "TG 1"); before = picked()
typed("ens3"); port = picked(), w._selected_port_names()
typed("ens2"); none = picked()
def click(item): tree.setCurrentItem(item); pump(.3)
typed(""); click(tree.topLevelItem(0).child(0)); typed("ens2"); again = [picked()]
rebuild(); again.append(picked())           # it selects the current one again
typed(""); again.append(picked()); rebuild(); again.append(picked()); click(tree.topLevelItem(1)); typed("tg 0"); server = [picked()]
rebuild(); server.append(picked())
typed(""); click(tree.topLevelItem(0).child(2)); typed("ens2"); rebuild(); kept = picked()
say(before=before, port=port, none=none, again=again, server=server, kept=kept)
''')
    assert out["before"] == ["TG 0 - ens1f0np0", "TG 0 - ens3f0", "TG 1"]
    assert out["port"] == [["TG 0 - ens3f0", "TG 1"], ["TG 0 - ens3f0"]]
    assert out["none"] == ["TG 1"]
    assert out["again"] == [[], [], [], []] and out["server"] == [[], []]
    assert out["kept"] == ["TG 0 - ens2f0np0"]


def test_a_hidden_port_is_not_selected_by_select_all():
    out = run(HELP + '''
typed("ens2"); tree.setFocus(); tree.selectAll(); pump(.3); say(all=picked())
''')
    assert out["all"] == ["TG 0 - ens2f0np0", "TG 1 - ens2f0np0", "TG 0", "TG 1"]


def test_it_holds_when_the_tree_is_built_again():
    """New servers, new ports, other states of the ports."""
    out = run(HELP + '''
tick = lambda: tree.itemWidget(tree.topLevelItem(0), 2).isChecked()
tree.itemWidget(tree.topLevelItem(0), 2).setChecked(True); pump(.3)
server = w.server_interfaces[0]
typed(SERVERS[1].url[-5:]); hidden = shown()
rebuild(); built = shown(); ticked = tick(), server in w.selected_servers
w.show_port_states(w.server_interfaces[1], cards(1)); pump(.1); states = shown()
SERVERS.append(Server())
w.server_interfaces.append({"tg_id": "2", "address": SERVERS[2].url, "online": True, "interfaces": cards(1)})
typed("ens3"); rebuild(); new = shown()
w.server_interfaces[1]["interfaces"].append(port("ens3f9")); rebuild(); more = shown()
say(hidden=hidden, built=built, ticked=ticked, states=states, new=new, more=more, after=typed(""), end=tick())
''')
    one = {"TG 1": [True, PORTS]}
    assert out["hidden"] == out["built"] == out["states"] == one
    assert out["ticked"] == [True, True] and out["end"]
    assert out["new"] == {f"TG {n}": [True, ["ens3f0"]] for n in (0, 1, 2)}
    assert out["more"]["TG 1"] == [True, ["ens3f0", "ens3f9"]]
    assert [is_open for is_open, _ in out["after"].values()] == [False] * 3


def test_refresh_and_a_retry_keep_the_filter():
    """The ports are asked for again: the server stays meanwhile."""
    out = run(HELP + '''
left("TG 1 - ens2f0np0"); typed("ens2"); seen = []
w.refresh_selected_server_interfaces(); seen.append(sorted(shown()))
wait(lambda: tree.topLevelItem(1).childCount()); pump(.3)
refreshed, now = shown(), picked()
w.retry_server_connection(w.server_interfaces[0]); pump(1)
say(seen=seen, refreshed=refreshed, now=now, retried=shown())
''')
    want = {f"TG {n}": [True, ["ens2f0np0"]] for n in (0, 1)}
    assert out["seen"] == [["TG 0", "TG 1"]]
    assert out["refreshed"] == out["retried"] == want
    assert out["now"] == ["TG 1"]           # as without a filter


def test_a_port_that_a_dialog_selects_is_shown():
    """After Add Device on a port that the filter hides, the tables and the
    tree show that port too."""
    out = run(HELP + '''
from widgets.port_picker import show_port_too
left("TG 0 - ens1f0np0"); typed("ens1")
show_port_too(w, "TG 1 - ens3f0"); pump(.3)
say(picked=picked(), text=F.text(), shown=shown())
''')
    assert out["picked"] == ["TG 0 - ens1f0np0", "TG 1 - ens3f0"]
    assert out["text"] == ""
    assert out["shown"] == {f"TG {n}": [True, PORTS] for n in (0, 1)}
