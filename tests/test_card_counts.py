"""Packets that reached the server and got lost there. The client said how many
were missing, and blamed the network."""
import types

import pytest

pytest.importorskip("flask")
from tests.test_loss_between_servers import (       # noqa: E402,F401
    STREAM, call, row, srv, start, there, until, wire)
from utils import card_counts                       # noqa: E402
from utils.udp_ports import goes_to_rdma           # noqa: E402


@pytest.fixture
def port(tmp_path, monkeypatch):
    """A port "eth1" with counts that the test sets"""
    monkeypatch.setattr(card_counts, "STATISTICS", str(tmp_path / "{}-{}"))
    monkeypatch.setattr(card_counts, "KEEP_SECS", 0)
    card_counts._seen.clear()
    said = {}

    def ethtool(command, **_how):
        lines = [f"     {name}: {n}" for name, n in said.items()]
        return types.SimpleNamespace(returncode=0 if lines else 1, stderr="",
                                     stdout="\n".join(["NIC statistics:", *lines]))
    monkeypatch.setattr(card_counts.subprocess, "run", ethtool)

    def counts(linux=None, no_room=0, **card):
        said.clear()
        said.update(card)
        if linux is not None:
            (tmp_path / "eth1-rx_packets").write_text(f"{linux}\n")
            (tmp_path / "eth1-rx_missed_errors").write_text(f"{no_room}\n")
    return counts


def test_the_counts_since_a_stream_began(port):
    port(linux=1000, no_room=5, rx_packets_phy=2000, rx_discards_phy=7, rx_out_of_buffer=5)
    counts = card_counts.CardCounts("eth1")
    port(linux=1100, no_room=8, rx_packets_phy=2500, rx_discards_phy=107)
    assert counts.since() == {"linux": 100, "no_room": 3, "came": 500, "dropped": 100}
    port(linux=0)       # the driver was loaded again
    assert counts.since() is None
    port(linux=10, frames_rx_ok=50)
    counts = card_counts.CardCounts("eth1")
    port(linux=10, frames_rx_ok=950)
    assert counts.since() == {"linux": 0, "no_room": 0, "came": 900}
    assert card_counts.CardCounts("gone0").since() is None
    assert card_counts.CardCounts("eth1", rdma=True).since()["rdma"] is True


@pytest.mark.parametrize("l4, to, rdma", [("UDP", "4791", True), ("UDP", "5001", False), ("UDP", None, False),
                                          ("RoCEv2", "0", True), ("UEC", "0", True), ("TCP", "4791", False)])
def test_the_port_that_an_rdma_card_keeps(l4, to, rdma):
    stream = {"protocol_selection": {"L4": l4}, "protocol_data": {"udp": {"udp_destination_port": to}}}
    assert goes_to_rdma(stream) is rdma and goes_to_rdma({**stream, "L4": "ICMP"}) is False


@pytest.mark.parametrize("card, sent, received, says", [
    ({"came": 1000, "linux": 0, "no_room": 0}, 1000, 0, "gave Linux none"),
    ({"came": 1000, "linux": 3, "no_room": 0}, 1000, 0, "gave Linux only 3"),
    ({"came": 1000, "linux": 0, "rdma": True}, 1000, 0, "UDP port 4791"),   # not "switch off the power"
    ({"came": 1000, "rdma": True}, 1000, 0, "a card with RDMA keeps"),
    ({"came": 1000, "linux": 1000, "rdma": True}, 1000, 1000, ""),
    ({"came": 1000, "linux": 990}, 1000, 0, ""),        # they came, but as other packets
    ({"came": 3, "linux": 0}, 1000, 0, ""),             # some LLDP
    ({"came": 1000}, 1000, 0, ""),                      # DPDK has the port
    ({"came": 1000, "linux": 0}, 1000, 990, ""),
    ({"came": 900, "dropped": 90, "no_room": 10, "linux": 900}, 1000, 900, "no room for 100 frames"),
    ({"came": 900, "dropped": 90}, 1000, 1000, ""),     # of another stream
    (None, 1000, 0, "")])
def test_what_they_mean(card, sent, received, says):
    said = card_counts.explain(card, "eth1", sent, received)
    assert says in said and bool(said) == bool(says)


def test_the_server_that_sends_knows_them_too(there, wire, port):      # noqa: F811
    port(linux=100, rx_packets_phy=100)
    start(there)
    port(linux=100, rx_packets_phy=100100)
    assert until(lambda: (row().get("rx_card") or {}).get("came") == 100000)
    call("post", "/api/traffic/stop", json={"streams": [{"interface": "eth0", "stream_id": "s1"}]})
    assert until(lambda: row()["status"] == "Stopped") and row()["rx_card"]["came"] == 100000
    assert not srv._card_counts, "and it is not kept"


def test_not_the_wire_is_blamed(wire, port, monkeypatch):               # noqa: F811
    port(linux=100, rx_packets_phy=100)
    monkeypatch.setattr(srv, "start_rx_counter", lambda *a, **kw: None)     # nothing is counted
    call("post", "/api/traffic/start", json={"streams": {"TG 0 - Port: eth0": [
        {**STREAM, "rx_port": "TG 0 - Port: eth1", "flow_tracking_enabled": True}]}})
    port(linux=100, rx_packets_phy=100100)
    srv._save_stream_counts()
    srv.stream_db.update_stream_statistics("s1", 5000, 0, tx_rate=5000, rx_rate=0)
    warning = next(iter(call("get", "/api/streams/stats")[1]["active_streams"]))["wire_delivery_warning"]
    assert warning["reason"] == "card" and "gave Linux none" in warning["summary"]
    # with a DPDK receiver Linux gets nothing, and that is right
    monkeypatch.setattr("utils.dpdk_bind_safety.pci_of_iface", lambda _i: "0000:01:00.0")
    monkeypatch.setattr("utils.dpdk_rx_manager.registry", lambda: types.SimpleNamespace(on_card=lambda _b: ["x"]))
    assert srv._since_start_on_card("s1") == {"no_room": 0, "came": 100000}
