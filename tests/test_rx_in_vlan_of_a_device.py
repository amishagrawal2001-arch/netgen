"""A stream is counted on a card where a device has the same VLAN.

Linux allows one port for each VLAN of a card. The device had it as vlan3902,
so the receiver could not make its own ens2f0.3902. It did not notice, and
looked at a port that was not there.
"""
import subprocess
import types

import pytest

import multithreaded_traffic_gen as gen

CONFIG = """VLAN Dev name    | VLAN ID
Name-Type: VLAN_NAME_TYPE_RAW_PLUS_VID_NO_PAD
vlan3902       | 3902  | ens2f0
vlan390        | 390  | ens3f0
"""


@pytest.fixture
def linux(tmp_path, monkeypatch):
    (tmp_path / "config").write_text(CONFIG)
    monkeypatch.setattr(gen, "_VLAN_CONFIG", str(tmp_path / "config"), raising=False)
    monkeypatch.setattr(gen, "_VLAN_SUBIF_REFS", {})
    monkeypatch.setattr(gen, "_VLAN_SUBIF_EXISTING", set())
    linux = types.SimpleNamespace(ports={"vlan3902", "vlan390"}, asked=[], taken={("ens2f0", "3902"), ("ens3f0", "390")})

    def run(cmd, **_how):
        linux.asked.append(" ".join(cmd[2:]))
        rc = 0
        if cmd[2] == "show":
            rc = cmd[3] not in linux.ports
        elif cmd[2] == "add":
            key = cmd[4], cmd[-1]
            rc = 2 if key in linux.taken else 0
            if not rc:
                linux.ports.add(cmd[6])
        elif cmd[2] == "delete":
            linux.ports.discard(cmd[3])
        return types.SimpleNamespace(returncode=int(rc), stdout="", stderr="RTNETLINK answers: File exists")
    monkeypatch.setattr(subprocess, "run", run)
    return linux


def test_the_port_of_the_device_is_used_and_stays(linux):
    assert [gen._ensure_vlan_rx_visible("ens2f0", 3902) for _ in range(2)] == ["vlan3902"] * 2
    assert not any(cmd.startswith("add") for cmd in linux.asked)
    gen._release_vlan_subif("vlan3902")
    gen._release_vlan_subif("vlan3902")
    assert "vlan3902" in linux.ports, "the device needs it"


@pytest.mark.parametrize("card,vlan", [("ens3f0", 3902), ("ens2f0", 390), ("ens2f0", 39)])
def test_another_vlan_or_card_gets_a_port_of_its_own(linux, card, vlan):
    name = f"{card}.{vlan}"
    assert gen._ensure_vlan_rx_visible(card, vlan) == name and name in linux.ports
    gen._release_vlan_subif(name)
    assert name not in linux.ports


def test_a_port_that_can_not_be_made_is_not_used(linux, caplog):
    """The receiver looks at the card itself then, which sees the packets too."""
    linux.taken.add(("ens2f0", "77"))
    assert gen._ensure_vlan_rx_visible("ens2f0", 77) is None
    assert gen._VLAN_SUBIF_REFS == {} and "File exists" in caplog.text


def test_without_any_vlan(linux, monkeypatch):
    monkeypatch.setattr(gen, "_VLAN_CONFIG", "/not/there")
    assert gen._ensure_vlan_rx_visible("ens2f0", 100) == "ens2f0.100"


def test_a_restart_during_a_stream_leaves_nothing(linux, tmp_path, monkeypatch):
    """The server ended while it received. Its port counted as the operator's
    then: it stayed, and no device could have that VLAN on that card."""
    monkeypatch.setattr(gen, "_NET", str(tmp_path / "net"))
    for name, alias in (("ens2f0", ""), ("ens2f0.77", ""), ("ens2f0.78", "uplink of the lab")):
        (tmp_path / "net" / name).mkdir(parents=True)
        (tmp_path / "net" / name / "ifalias").write_text(alias)
    assert gen._ensure_vlan_rx_visible("ens2f0", 77) == "ens2f0.77"
    mark, = [cmd for cmd in linux.asked if " alias " in cmd]
    assert mark == "set dev ens2f0.77 alias netgen receiver"
    (tmp_path / "net" / "ens2f0.77" / "ifalias").write_text("netgen receiver\n")
    linux.ports.add("ens2f0.78")

    gen._VLAN_SUBIF_REFS.clear()                                        # the next server
    assert gen._ensure_vlan_rx_visible("ens2f0", 77) == "ens2f0.77"     # a stream came before the cleanup
    assert gen._ensure_vlan_rx_visible("ens2f0", 78) == "ens2f0.78"
    gen._release_vlan_subif("ens2f0.77")
    gen._release_vlan_subif("ens2f0.78")
    assert "ens2f0.77" not in linux.ports and "ens2f0.78" in linux.ports
    linux.ports.add("ens2f0.77")
    assert gen.remove_left_receiver_vlans() == ["ens2f0.77"]
    assert "ens2f0.77" not in linux.ports and "ens2f0.78" in linux.ports
