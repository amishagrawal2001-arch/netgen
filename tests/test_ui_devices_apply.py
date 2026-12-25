"""Apply in a protocol tab without a selected row goes to every device: that
is asked first, unless there is only one."""
import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402

FULL = '''
FULL = dict(bgp_config=BGP, ospf_config=OSPF, isis_config=ISIS, protocols=["BGP", "OSPF", "IS-IS"])
'''
HELP = '''
ANSWER = [QMessageBox.No]
QMessageBox.question = staticmethod(lambda _p, title, text, *_a: (BOXES.append(("question", title, text)), ANSWER[0])[1])
TABS = {"bgp": (d.bgp_table, d.apply_bgp_configurations), "ospf": (d.ospf_table, d.apply_ospf_configurations),
        "isis": (d.isis_table, d.apply_isis_configurations)}
def apply(name, wanted=0):
    """[what was asked, [devices that were applied]]"""
    BOXES.clear()
    for s in SERVERS: s.asked.clear()
    TABS[name][1]()
    path = name + "/configure"
    wait(lambda: sum(len(posts(s, path)) for s in SERVERS) >= wanted, 4 if wanted else .5)
    if wanted: told()
    pump(.3)
    return [[text for kind, _t, text in BOXES if kind == "question"],
            sorted(b["device_id"] for s in SERVERS for _, b in posts(s, path))]
'''


def test_all_devices_are_asked_for_once():
    out = run_devices(HELP + '''
for name, (table, _) in TABS.items():
    ANSWER[0] = QMessageBox.No; table.clearSelection()
    no = apply(name)
    ANSWER[0] = QMessageBox.Yes; table.clearSelection()
    yes = apply(name, 2)
    select("b2", table); one = apply(name, 1)
    say(**{name: [no, yes, one]})
say(urls=[s.url for s in SERVERS])
''', FULL, 'has(SERVERS[0], row("a1", **FULL)); has(SERVERS[1], row("b2", **FULL))')
    for name in ("bgp", "ospf", "isis"):
        (asked, sent), (asked_yes, sent_yes), (asked_one, sent_one) = out[name]
        assert len(asked) == len(asked_yes) == 1 and sent == [] and sent_yes == ["a1", "b2"], name
        assert "Apply to all 2 devices?" in asked[0]
        assert all(url in asked[0] for url in out["urls"])
        assert asked_one == [] and sent_one == ["b2"], name


def test_nothing_is_asked_for_one_device_and_the_servers_are_named_only_for_several():
    out = run_devices(HELP + '''
ANSWER[0] = QMessageBox.No
say(one=apply("ospf", 1), two=apply("bgp"), url=SERVERS[0].url)
''', FULL, '''
has(SERVERS[0], row("a1", **FULL), row("a3", bgp_config=BGP, protocols=["BGP"])); has(SERVERS[1])
''')
    assert out["one"] == [[], ["a1"]]
    (asked,), sent = out["two"]
    assert "Apply to all 2 devices?" in asked and out["url"] not in asked and sent == []


def test_the_devices_tab_applies_without_a_question():
    out = run_devices(HELP + '''
d.devices_table.selectAll(); d.apply_selected_device_with_arp_chain()
wait(lambda: sum(len(posts(s, "/apply")) for s in SERVERS) >= 2); pump(.3)
say(asked=[b for b in BOXES if b[0] == "question"], sent=[len(posts(s, "/apply")) for s in SERVERS])
''', FULL, 'has(SERVERS[0], row("a1", **FULL)); has(SERVERS[1], row("b2", **FULL))')
    assert out["asked"] == [] and out["sent"] == [1, 1]
