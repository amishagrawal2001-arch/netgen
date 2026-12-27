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
