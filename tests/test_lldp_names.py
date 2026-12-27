"""The names in LLDP frames are those of the server that sends them. They were
the name of the computer on which the client runs, the same for all servers."""
import pytest

from utils import l2_protocols


@pytest.fixture
def names(monkeypatch):
    """What each session that is started would show."""
    seen = []

    def session(config, **_kw):
        seen.append((config["chassis_id"], config["system_name"]))
        raise RuntimeError("far enough")

    monkeypatch.setattr("socket.gethostname", lambda: "tgen-a.example.net")
    monkeypatch.setattr(l2_protocols, "_iface_mac", lambda _iface: "02:00:5e:10:00:01")
    monkeypatch.setattr(l2_protocols, "_SCALE_DEFAULTS", {
        **l2_protocols._SCALE_DEFAULTS, "lldp": {"chassis_id": "tgen-a", "system_name": "tgen-a"}})
    monkeypatch.setattr(l2_protocols, "_Session", session)
    return seen


@pytest.mark.parametrize("asked,shown", [
    ({}, ("tgen-a", "tgen-a")), ({"chassis_id": None, "system_name": None}, ("tgen-a", "tgen-a")),
    ({"chassis_id": "c1", "system_name": "s1"}, ("c1", "s1")), ({"system_name": ""}, ("tgen-a", ""))])
def test_a_server_shows_its_own_name(names, asked, shown):
    with pytest.raises((RuntimeError, ValueError)):
        l2_protocols.start_scaled("lldp", "ens2f0", 1, dict(asked))
    assert names == [shown]


def test_several_on_one_port_have_a_number(names):
    with pytest.raises((RuntimeError, ValueError)):
        l2_protocols.start_scaled("lldp", "ens2f0", 2, {"chassis_id": None})
    assert names == [("tgen-a", "tgen-a"), ("tgen-a-2", "tgen-a-2")]
