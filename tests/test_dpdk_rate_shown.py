"""The rate of a DPDK stream is what tx_worker sends. It was the difference
between two looks at a count that rises once a second: a stream at 94 Mpps was
shown with 103, one at 235 with 128, both on a link that was full."""
import os
import tempfile

import pytest

os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(), "n.db"))
import run_tgen_server as srv  # noqa: E402
from multithreaded_traffic_gen import StreamTracker  # noqa: E402
from utils.dpdk_tx_worker import _Progress  # noqa: E402


def test_the_pace_is_that_of_the_last_seconds():
    progress = _Progress("ens2f0", 0, set())
    assert progress.pace(50, 10.0) is None
    assert progress.pace(1050, 11.0) == 1000
    assert progress.pace(3050, 12.0) == 1500
    assert progress.pace(5050, 13.0) == pytest.approx(5000 / 3)
    assert progress.pace(7050, 14.0) == 2000        # the first second is gone
    assert progress.pace(7050, 14.1) == pytest.approx(4000 / 2.1)


def test_two_lines_at_once_are_no_rate():
    progress = _Progress("ens2f0", 0, set())
    progress.pace(1000, 10.0)
    assert progress.pace(2000, 10.01) is None


def test_a_sender_that_stands_still_has_the_rate_0():
    progress = _Progress("ens2f0", 0, set())
    for second in range(6):
        rate = progress.pace(4000, 10.0 + second)
    assert rate == 0


@pytest.mark.parametrize("field,told", [({"worker_rate": 94e6}, 94e6), ({"worker_rate": 0.0}, 0.0), ({}, None),
                                        ({"tx_rate": {"pps": 5}}, None)])
def test_the_database_gets_it(monkeypatch, field, told):
    tracker, kept = StreamTracker(), []
    tracker.add_stream({"stream_id": "s1", "stream_name": "s1", "interface": "ens2f0"})
    for key, value in field.items():
        tracker.set_stream_field("ens2f0", "s1", key, value)

    class Database:
        def update_stream_statistics(self, **said):
            kept.append(said)

        def get_all_streams(self, status=None):
            return []
    monkeypatch.setattr(srv, "stream_tracker", tracker)
    monkeypatch.setattr(srv, "stream_db", Database())
    srv._save_stream_counts()
    assert [one["tx_rate"] for one in kept] == [told]
