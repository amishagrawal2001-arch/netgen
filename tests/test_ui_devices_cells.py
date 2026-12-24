"""Typing in a cell of the Devices table."""
import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402

ONE = 'has(SERVERS[0], row("a1")); has(SERVERS[1])'


def test_gateways_and_loopbacks_are_stored_and_sent():
    out = run_devices('''
    for column, text in (("IPv4 Gateway", "10.0.1.7"), ("IPv6 Gateway", "2001:db8:1::7"),
                         ("Loopback IPv4", "192.0.2.5"), ("Loopback IPv6", "2001:db8:ff::5")):
        cell("a1", d.COL[column]).setText(text); pump(.1)
    one = device("a1")
    say(stored=[one.get(k) for k in ("IPv4 Gateway", "Gateway", "IPv6 Gateway", "Loopback IPv4", "Loopback IPv6")],
        mark=bool(one.get("_needs_apply")))
    select("a1"); d.apply_selected_device_with_arp_chain()
    wait(lambda: posts(SERVERS[0], "/apply"))
    body = posts(SERVERS[0], "/apply")[0][1]
    say(sent=sorted(str(v) for v in body.values() if v in ("10.0.1.7", "2001:db8:1::7", "192.0.2.5", "2001:db8:ff::5")))
    ''', ONE)
    assert out["stored"] == ["10.0.1.7", "10.0.1.7", "2001:db8:1::7", "192.0.2.5", "2001:db8:ff::5"]
    assert out["mark"]
    assert set(out["sent"]) == {"10.0.1.7", "192.0.2.5", "2001:db8:1::7", "2001:db8:ff::5"}


def test_a_value_that_is_not_taken_is_said():
    out = run_devices('''
    said = {}
    for column, text in (("IPv4", "10.0.1.999"), ("IPv4 Gateway", "10.9.9.9"),
                         ("Loopback IPv4", "none"), ("VLAN", "5000")):
        cell("a1", d.COL[column]).setText(text); pump(.1)
        said[column] = [cell("a1", d.COL[column]).text(), w.statusBar().currentMessage()]
    say(said=said, mark=bool(device("a1").get("_needs_apply")))
    ''', ONE)
    assert out["said"] == {
        "IPv4": ["10.0.1.1", "IPv4: '10.0.1.999' is not valid, kept '10.0.1.1'"],
        "IPv4 Gateway": ["10.0.1.254", "IPv4 Gateway: '10.9.9.9' is not in the subnet of this device, kept '10.0.1.254'"],
        "Loopback IPv4": ["", "Loopback IPv4: 'none' is not valid, kept ''"],
        "VLAN": ["0", "VLAN: '5000' is not valid, kept '0'"]}
    assert not out["mark"]


def test_a_changed_device_is_orange_and_its_name_stays_as_typed():
    """No mark is written into the name: it would not be a valid name."""
    out = run_devices('''
    cell("a1", d.COL["VLAN"]).setText("7"); pump(.1)
    cell("a1", d.COL["Device Name"]).setText("edge-1"); pump(.1)
    say(cell=cell("a1", d.COL["Device Name"]).text(), name=device("a1")["Device Name"],
        colour=cell("a1", d.COL["Device Name"]).foreground().color().name(), said=w.statusBar().currentMessage())
    ''', ONE)
    assert out["cell"] == out["name"] == "edge-1"
    assert out["colour"] == "#ff8c00" and out["said"] == ""
