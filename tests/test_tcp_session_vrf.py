"""v0.5.432: a stateful TCP session on the address of a device finds the
device's VRF by itself."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from utils import stateful_tcp as tcp

ADDRESSES = [
    {"ifname": "eth7", "addr_info": [{"local": "198.51.100.1"}, {"local": "2001:db8::1"}]},
    {"ifname": "vlan100", "master": "vrf-a", "addr_info": [{"local": "192.0.2.1"}, {"local": "2001:db8:1::1"}]},
    {"ifname": "eth8", "master": "br0", "addr_info": [{"local": "192.0.2.9"}]},
    {"ifname": "vlan200", "master": "vrf-b", "addr_info": [{"local": "198.51.100.1"}]}, {}]


@pytest.fixture
def linux(monkeypatch):
    def run(command, **_kw):
        rows = [{"ifname": "vrf-a"}, {"ifname": "vrf-b"}] if "vrf" in command else ADDRESSES
        return SimpleNamespace(stdout=json.dumps(rows))
    monkeypatch.setattr(tcp.subprocess, "run", run)


@pytest.mark.parametrize("address, expected", [
    ("192.0.2.1", "vrf-a"), ("2001:DB8:1:0::1", "vrf-a"),
    ("198.51.100.1", None),     # the server has it as well
    ("192.0.2.9", None),        # a bridge is no VRF
    ("192.0.2.77", None), ("0.0.0.0", None), ("::", None), ("", None), (None, None), ("a-name", None)])
def test_the_vrf_of_an_address(linux, address, expected):
    assert tcp.vrf_of_address(address) == expected


@pytest.mark.parametrize("fails", [
    FileNotFoundError("ip"), subprocess.CalledProcessError(1, "ip"), subprocess.TimeoutExpired("ip", 5)])
def test_no_answer_is_no_vrf(monkeypatch, fails):
    def run(*_a, **_kw):
        raise fails
    monkeypatch.setattr(tcp.subprocess, "run", run)
    assert tcp.vrf_of_address("192.0.2.1") is None


@pytest.fixture
def config(linux, monkeypatch):
    """The config of a session that is not run."""
    kept = {}

    class Session:
        def __init__(self, session_id, role, config):
            kept.update(config)
            raise InterruptedError
    monkeypatch.setattr(tcp, "_Session", Session)

    def start(which, **kw):
        with pytest.raises(InterruptedError):
            which(**kw)
        return kept["vrf"]
    return start


def test_a_session_takes_the_vrf_of_its_address(config):
    server = dict(listen_port=7001)
    client = dict(dst_ip="192.0.2.2", dst_port=7001)
    assert config(tcp.start_server, listen_ip="192.0.2.1", **server) == "vrf-a"
    assert config(tcp.start_client, src_ip="192.0.2.1", **client) == "vrf-a"
    assert config(tcp.start_client, **client) is None
    assert config(tcp.start_client, src_ip="192.0.2.1", vrf="vrf-b", **client) == "vrf-b"
