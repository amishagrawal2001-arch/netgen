"""What the stream statistics of the window show for an RDMA test."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import run  # noqa: E402

SERVER = """
ROWS = [("runs", dict(status="Running", tx_count=0, tx_rate=None)),
        ("bw", dict(rdma_result={"bw_avg_gbps": 95.4})),
        ("lat", dict(rdma_result={"lat_avg_us": 2.79}, rdma={"test": "read_lat"})),
        ("bad", dict(tx_count=0, last_error="Couldn't connect to 192.0.2.2:19000"))]
SERVERS[1].answers["/api/streams/stats"] = {"active_streams": [dict({
    "stream_id": sid, "stream_name": sid, "interface": "ens1f0np0", "status": "Stopped",
    "tx_count": 5000, "rx_count": 0, "tx_rate": 0.0, "rx_rate": 0.0, "frame_size": 4096,
    "engine": "rdma", "rdma": {"test": "send_bw"}, "runtime_engine": "rdma"}, **more)
    for sid, more in ROWS]}
"""
LOOK = """
S = w.stream_statistics_table
w.server_tree.itemWidget(w.server_tree.topLevelItem(1), 2).setChecked(True)
wait(lambda: S.rowCount() == len(ROWS)); pump(.3)
head = [S.horizontalHeaderItem(c).text() for c in range(S.columnCount())]
say(rows={S.item(n, 0).text(): {name: [S.item(n, c).text(), S.item(n, c).toolTip()]
                                for c, name in enumerate(head)} for n in range(S.rowCount())})
"""


def test_an_rdma_test_shows_its_result_and_why_it_failed():
    rows = run(LOOK, SERVER)["rows"]
    latency = next(name for name in rows["bw"] if name.startswith("Latency"))
    # perftest tells the rate at its end: 0 looked as if nothing was sent.
    assert rows["runs"]["TX Rate"][0] == "—" and rows["runs"]["Engine"][0] == "RDMA Send"
    assert rows["bw"]["TX Bit Rate"] == ["95.40 Gbps", "Average of the RDMA test"]
    assert rows["bw"][latency][0] == "off"
    # Nor was nothing received.
    assert [rows["bw"][name][0] for name in ("RX Count", "RX Rate", "RX Bit Rate")] == ["—"] * 3
    assert "one result for both ends" in rows["bw"]["RX Count"][1]
    assert rows["lat"][latency] == ["2.79", "Average of the RDMA test"]
    assert "Couldn't connect" in rows["bad"]["Status"][1] and "⚠" in rows["bad"]["Engine"][0]
