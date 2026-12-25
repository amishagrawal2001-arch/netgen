"""Start and Stop of a protocol without a selected row go to every device: only
once the user agreed."""
import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402

BEFORE = '''
CONFIGS = dict(protocols=["BGP", "OSPF", "IS-IS"], ospf_config=OSPF, isis_config=ISIS,
               bgp_config=dict(BGP, bgp_neighbor_ipv4="10.0.1.254", bgp_neighbor_ipv6=""))
has(SERVERS[0], row("a1", **CONFIGS), row("a2", **CONFIGS))
has(SERVERS[1], row("b3", **CONFIGS))
for one in SERVERS:
    for slug in ("bgp", "ospf", "isis"):
        for act in ("start", "stop"):
            one.answers[("POST", f"/api/device/{slug}/{act}")] = {"status": "ok"}
'''


@pytest.mark.parametrize("act", ["start", "stop"])
@pytest.mark.parametrize("slug, name", [("bgp", "BGP"), ("ospf", "OSPF"), ("isis", "IS-IS")])
def test_it_asks_before_it_goes_to_every_device(slug, name, act):
    out = run_devices(f"T, act, path = d.{slug}_table, d.{act}_{slug}_protocol, '/api/device/{slug}/{act}'" + '''
def sent():
    pump(.4)
    return sorted(b["device_id"] for s in SERVERS for p, b in posts(s, path) if p == path)
wait(lambda: line("b3", T) is not None)
answer = [QMessageBox.No]
def question(_p, title, text, *_a):
    BOXES.append(("question", title, text)); return answer[0]
QMessageBox.question = staticmethod(question)
T.clearSelection(); act()
say(no=sent(), asked=BOXES[:])
answer[0] = QMessageBox.Yes; act()
say(yes=sent())
BOXES.clear(); [s.asked.clear() for s in SERVERS]
select("a2", T); act()
say(one=sent(), one_asked=BOXES[:])
''', BEFORE)
    assert out["no"] == [] and out["yes"] == ["a1", "a2", "b3"]
    (_, title, text), = out["asked"]
    verb = act.capitalize()
    assert title == f"{verb} {name}" and f"{verb} {name} on all 3 devices?" in text
    assert "TG 0" in text and "TG 1" in text and "To " + act in text
    assert out["one"] == ["a2"] and out["one_asked"] == []


def test_it_does_not_ask_about_the_only_device():
    out = run_devices('''
wait(lambda: line("a1", d.bgp_table) is not None)
d.bgp_table.clearSelection(); d.stop_bgp_protocol(); pump(.4)
say(boxes=BOXES, sent=[p for p, _ in posts(SERVERS[0], "bgp/stop")])
''', '''
has(SERVERS[0], row("a1", protocols=["BGP"], bgp_config=dict(BGP, bgp_neighbor_ipv4="10.0.1.254", bgp_neighbor_ipv6="")))
has(SERVERS[1])
SERVERS[0].answers[("POST", "/api/device/bgp/stop")] = {"status": "ok"}
''')
    assert out["boxes"] == [] and out["sent"] == ["/api/device/bgp/stop"]
