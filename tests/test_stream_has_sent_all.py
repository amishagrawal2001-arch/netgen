"""A stream that has sent its last packet still runs for some seconds: a card
can need five to close, and the last packets are still counted. Meanwhile the
table showed the old rate, so there was a warning that the wire drops all, and
a loss of up to 66 % where none was.
"""
import os
import tempfile
from types import SimpleNamespace

import pytest

pytest.importorskip("flask")
os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(), "n.db"))
import run_tgen_server as srv                       # noqa: E402
from traffic_client.statistics_section import StreamLoss  # noqa: E402
from utils.stream_database import StreamDatabase    # noqa: E402


@pytest.fixture
def told(tmp_path, monkeypatch):
    """What the server tells of a stream with these fields and counts"""
    monkeypatch.setattr(srv, "stream_db", StreamDatabase(str(tmp_path / "s.db")))
    monkeypatch.setattr(srv.stream_tracker, "active_streams", [])
    monkeypatch.setattr(srv.stream_tracker, "_stream_keys", set())
    monkeypatch.setattr(srv.stream_tracker, "_rows", {})
    srv.stream_db.register_stream("s1", "web", "eth0", rx_interface="eth1",
                                  flow_tracking_enabled=True)
    srv.stream_tracker.add_stream({"stream_id": "s1", "stream_name": "web", "interface": "eth0",
                                   "rx_interface": "eth1", "flow_tracking_enabled": True})

    def told(saved, tx, rate, asked="", **fields):
        srv.stream_db.update_stream_statistics("s1", saved, 0, tx_rate=rate, rx_rate=0.0)
        row = srv.stream_tracker.find_stream_by_id("eth0", "s1")
        row.update(tx_count=tx, **fields)
        with srv.app.test_client() as client:
            return client.get("/api/streams/stats" + asked).get_json()["active_streams"][0]
    return told


def test_the_wire_is_not_blamed_when_all_is_sent(told):
    sends = told(5000, 5000, 1000.0)
    assert "wire is dropping" in sends["wire_delivery_warning"]["summary"]
    assert "all_sent" not in sends
    ended = told(6000, 6000, 1000.0, all_sent=True)
    assert ended["status"] == "Running" and ended["tx_rate"] == 0 and ended["all_sent"]
    assert "wire_delivery_warning" not in ended


def test_it_is_not_said_with_an_older_count(told):
    """The count of the database is up to 2 s old. With that one the loss would
    be too small."""
    assert "all_sent" not in told(5000, 6000, 1000.0, all_sent=True)


def test_the_loss_comes_down_to_the_real_one():
    loss, says = StreamLoss("1"), []
    row = {"started_at": "1", "status": "Running", "rx_engine": "dpdk", "dpdk_enable": True}
    for t, (tx, rx) in enumerate([(2000, 1000), (4000, 3000), (6000, 4500)]):
        loss.read(dict(row, tx_rate=1000.0, _asked_at=t), tx, rx)
    for t, rx in enumerate([4500, 5400, 5994, 6000], 10):
        says.append(loss.read(dict(row, tx_rate=0.0, all_sent=True, _asked_at=t), 6000, rx))
    assert [round(said[0], 2) for said in says] == [25.0, 10.0, .1, 0]
    assert [said[1] for said in says] == [False, False, False, True], "it can be less, but not at 0"
    assert "may still be counted" in says[0][2] and "may still be counted" not in says[-1][2]
    ended = loss.read(dict(row, status="Stopped", tx_rate=0.0, _asked_at=20), 6000, 6000)
    assert ended[:2] == (0, True)


def test_an_exact_loss_stays_exact():
    """The receiver of this server knows which numbers are missing."""
    loss = StreamLoss("1")
    row = {"started_at": "1", "status": "Running", "rx_engine": "scapy", "all_sent": True}
    said = loss.read(dict(row, tx_rate=0.0, seq_expected=5000, seq_missing=50), 6000, 4950)
    assert said[:2] == (1.0, True)


def test_the_loss_is_not_guessed_while_it_ends(told, monkeypatch):
    """Two counts of one moment are compared. The sender ends first, so there
    was nothing to compare until the older counts had come from the database."""
    far = SimpleNamespace(engine="dpdk", came_when=[(9.5, 9500)], clock=SimpleNamespace(unsure=0),
                          trouble=None, last={}, name="B")
    monkeypatch.setattr(srv, "_far_of", lambda _row: far)
    monkeypatch.setattr(srv.time, "time", lambda: 10.2)
    counts = {"sent_when": [(n, n * 1000) for n in range(5, 11)]}
    first = told(8000, 10000, 1000.0, **counts)["at_once"]
    assert first[:2] == [9500, 9500]
    far.came_when = [(10.5, 10500), (11.5, 11000)]
    ends = told(8000, 11000, 1000.0, all_sent=True, **counts)
    assert "all_sent" not in ends and ends["at_once"] == first
    assert told(11000, 11000, 0.0, all_sent=True, **counts)["at_once"] == first


def test_the_count_of_the_receiver_is_older_than_that_of_the_sender():
    """At the end "≤ 2.65%" came after "≤ 0.13%", and then 0.01%."""
    row = {"started_at": "1", "status": "Running", "rx_engine": "dpdk", "dpdk_enable": True, "tx_rate": 0.0,
           "all_sent": True, "at_once": [9500, 9500, 10]}
    share, sure, text = StreamLoss("1").read(row, 11000, 10000)
    assert (round(share, 2), sure) == (.11, False) and "may still be counted" in text
    assert StreamLoss("1").read(row, 11000, 11000)[:2] == (0, True), "all have come"
    lost = StreamLoss("1").read(dict(row, at_once=[9500, 7600, 10]), 11000, 8000)
    assert lost[:2] == (20.0, True)


def test_the_vlan_is_named_when_nothing_arrives(told):
    """A switch that does not carry the VLAN takes all its packets, and that
    was not among the causes."""
    def causes(vlan):
        srv.stream_db.register_stream(
            "s1", "web", "eth0", rx_interface="eth1", flow_tracking_enabled=True,
            stream_config={"protocol_selection": {"VLAN": vlan},
                           "protocol_data": {"vlan": {"vlan_id": "3910"}}})
        return told(5000, 5000, 1000.0)["wire_delivery_warning"]["summary"].split("causes: ")[1]
    assert "VLAN" not in causes("Untagged") and causes("Untagged").startswith("(1) switch storm-control")
    tagged = causes("Tagged")
    assert tagged.startswith("(1) the switch ports do not carry VLAN 3910") and "(4) destination MAC" in tagged


def test_the_console_sees_a_stream_that_another_server_counts(told, monkeypatch):
    """It asks for what runs. That answer failed, and what came instead did not
    say "Running": no traffic, said the console, before it stopped five streams."""
    far = SimpleNamespace(engine="dpdk", came_when=[(9.5, 9500)], clock=SimpleNamespace(unsure=0),
                          trouble=None, last={}, name="B")
    monkeypatch.setattr(srv, "_far_of", lambda _row: far)
    counts = {"sent_when": [(n, n * 1000) for n in range(5, 11)], "asked": "?status=Running"}
    runs = told(8000, 10000, 1000.0, **counts)
    assert runs["status"] == "Running" and runs["at_once"] and runs["frame_size"]
    monkeypatch.setattr(srv.stream_db, "get_all_streams", lambda **_: 1 / 0)
    assert told(8000, 10000, 1000.0, **counts)["status"] == "Running", "when the database can't be read"
