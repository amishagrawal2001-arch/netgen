"""Edit Device and Paste Device: the one port that the device goes to."""
import textwrap

import pytest

pytest.importorskip("PyQt5")
from tests.test_ui_ports_add import ADD  # noqa: E402
from tests.devices_window import run_devices  # noqa: E402


TWO = 'has(SERVERS[0], row("a1"), row("a2", iface="ens9f9"))\nhas(SERVERS[1])'


def run(code, servers=TWO):
    return run_devices(ADD + textwrap.dedent(code), textwrap.dedent(servers))


def test_edit_device_has_the_list_too():
    out = run("""
    left("TG 0")
    def look(box):
        box.iface_input.open_list(); found = box.iface_input._list
        say(start=box.iface_input.text(), at=found.list.currentItem().toolTip(0), first=found.list.topLevelItem(0).text(0)[:4])
        found._take(found._rows[OTHER]); say(closed=not found.isVisible())
    select("a1"); edit("a1", look)
    say(now=device("a1")["Interface"], on=[port for port, found in w.all_devices.items() if device("a1") in found])
    """)
    assert out["start"] == out["at"] == "TG 0 - ens1f0np0" and out["first"] == "TG 0" and out["closed"]
    assert out["now"] == "TG 1 - ens1f0np0" and out["on"] == ["TG 1 - ens1f0np0"]


def test_edit_keeps_a_port_that_is_gone_and_takes_one_only():
    out = run("""
    seen = []
    def try_it(box):
        box.device_name_input.setText("new"); box.validate_and_accept(); seen.append(box.result() == box.Accepted)
    left("TG 1"); edit("a2", try_it); say(kept=[device("a2")["Interface"], device("a2")["Device Name"]])
    def two(box):
        box.iface_input.setText(f"{A}, {B}"); box.validate_and_accept(); seen.append(box.result() == box.Accepted)
        box.iface_input.setText("bond0")            # on the server that the device is on
        box.validate_and_accept(); seen.append(box.iface_input.text())
    BOXES.clear(); edit("a2", two); say(seen=seen, said=BOXES[0][2], now=device("a2")["Interface"])
    """)
    assert out["kept"] == ["TG 0 - ens9f9", "new"]
    assert out["seen"] == [True, False, "TG 0 - bond0"] and out["now"] == "TG 0 - bond0"
    assert out["said"] == "A device is on one port only."


def test_paste_asks_for_the_port_when_none_is_selected():
    out = run("""
    left("TG 0"); d._select_cells({"a1": [0], "a2": [0]}); BOXES.clear(); d.copy_selected_device(); say(copied=BOXES[-1][2])
    def todo(box):
        title, text = box.windowTitle(), box.port_input.text()
        box.paste_button.click(); refused = BOXES[-1][2], box.isVisible(), box.focusWidget() is box.port_input
        box.port_input.setText(f"{A}, {OTHER}"); box.paste_button.click(); two = BOXES[-1][2]
        box.port_input.setText("Port: ens7f0"); box.paste_button.click()
        return title, text, refused, two
    say(seen=dialog(todo, d.paste_device_to_interface), said=BOXES[-1][2], shown=shown(), chosen=chosen(),
        on={port: len(found) for port, found in w.all_devices.items()})
    left(A, B); n = len(w.all_devices); say(two=dialog(lambda box: box.port_input.text(), d.paste_device_to_interface), left=len(w.all_devices) - n)
    """)
    assert "on the left, or you choose one" in out["copied"]
    title, text, refused, two = out["seen"]
    assert (title, text) == ("Paste 2 devices", "")
    assert refused == ["Choose the port for the device.", True, True]
    assert two == "A device is on one port only."
    assert out["on"] == {"TG 0 - ens1f0np0": 1, "TG 0 - ens9f9": 1, "TG 0 - ens7f0": 2}
    assert len(out["shown"]) == 4 and len(out["chosen"]) == 2 and not {"a1", "a2"} & set(out["chosen"])
    assert "They are selected. Click 'Apply'" in out["said"]
    assert (out["two"], out["left"]) == ("", 0)         # Cancel


def test_paste_goes_to_the_port_that_is_selected():
    out = run("""
    left("TG 0"); select("a1"); d.copy_selected_device(); left(OTHER); BOXES.clear()
    d.paste_device_to_interface()
    say(on=[one["Interface"] for one in w.all_devices[OTHER]], shown=shown(), chosen=chosen(), said=BOXES[-1][2])
    w.server_interfaces.clear(); w.update_server_tree(); BOXES.clear(); d.paste_device_to_interface(); say(none=[text for _, _, text in BOXES])
    """)
    assert out["on"] == ["TG 1 - ens1f0np0"] and len(out["shown"]) == 1 and out["chosen"] == out["shown"]
    assert "It is selected." in out["said"] and len(out["none"]) == 1 and "server" in out["none"][0].lower()


def test_a_pasted_device_runs_its_protocols_on_its_own_port():
    """They stayed on the port of the device that was copied."""
    out = run("""
    left("TG 0"); d._select_cells({"a1": [0], "a2": [0]}); d.copy_selected_device(); left(OTHER); d.paste_device_to_interface()
    say(on={one["VLAN"]: [one[f"{p}_config"]["interface"] for p in ("ospf", "isis", "dhcp")] for one in w.all_devices[OTHER]},
        former=device("a1")["ospf_config"]["interface"])
    """, """
    def on(iface): return dict(protocols=["OSPF", "IS-IS", "DHCP"], ospf_config=dict(OSPF, interface=iface),
        isis_config=dict(ISIS, interface=iface), dhcp_config=dict(mode="server", interface=iface), dhcp_mode="server")
    has(SERVERS[0], row("a1", **on("TG 0 - ens1f0np0")), row("a2", vlan="7", **on("vlan7")))
    """)
    assert out["on"] == {"0": ["TG 1 - ens1f0np0"] * 3, "7": ["vlan7"] * 3}
    assert out["former"] == "TG 0 - ens1f0np0"


def test_the_filter_of_the_table_knows_the_ports():
    """It said Interface, but the table has no such column: no device was left."""
    out = run("""
    left("TG 0"); seen = {}
    for text in ("ENS1", "tg 1", "nothing", "a2", ""):
        d._device_filter_input.setText(text)
        seen[text] = sorted(row[0] for i, row in enumerate(rows(d.devices_table)) if not d.devices_table.isRowHidden(i))
    say(seen=seen)
    """, """
    has(SERVERS[0], row("a1"), row("a2", iface="ens7f0")); has(SERVERS[1], row("b3"))
    """)
    assert out["seen"] == {"ENS1": ["a1", "b3"], "tg 1": ["b3"], "nothing": [], "a2": ["a2"], "": ["a1", "a2", "b3"]}
