"""The help text of a latency, and the data folder."""
import pytest

pytest.importorskip("PyQt5")
from traffic_client.statistics_section import latency_tip  # noqa: E402

FULL = {"window_samples": 10000, "min_us": 6.42, "avg_us": 10.88, "p50_us": 9.57, "p95_us": 19.71,
        "p99_us": 29.14, "max_us": 36.3, "samples_decoded": 31400, "samples_skipped": 0}


def test_it_has_all_values_in_plain_words():
    tip = latency_tip(FULL)
    for part in ("last 10,000 packets", "lowest   6.42 µs", "average  10.88 µs", "p95      19.71 µs",
                 "p99      29.14 µs", "highest  36.30 µs", "Measured so far: 31,400 packets."):
        assert part in tip
    assert "NLAT" not in tip and "without a time" not in tip and "clocks" not in tip


def test_an_old_server_and_odd_packets():
    old = {k: v for k, v in FULL.items() if k != "p95_us"}
    assert "p95" not in latency_tip(old)
    tip = latency_tip({**FULL, "samples_skipped": 1200, "samples_impossible_latency": 3, "max_us": None})
    assert "1,200 other packets came without a time." in tip
    assert "3 packets had a time that can't be" in tip and "highest  —" in tip


def test_the_data_folder_knows_no_ones_home():
    import inspect
    from utils import path_utils
    assert "/Users/" not in inspect.getsource(path_utils)
