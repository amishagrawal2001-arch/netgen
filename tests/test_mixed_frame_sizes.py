"""The bit rate of a stream with frames of several sizes.

It was counted as if each frame had the size of the field that such a stream
does not use, 64 bytes: a stream of 990 frames a second with 100 to 1400 bytes
each showed 0.5 Mbit/s. A target of 100 Mbit/s sent too many frames.
"""
import os
import tempfile

import pytest

os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(), "n.db"))
import multithreaded_traffic_gen as gen  # noqa: E402
from utils.generic import mean_frame_size, next_frame_size  # noqa: E402

RANDOM = {"frame_type": "Random", "frame_min": "100", "frame_max": "1400", "frame_size": "64"}
IMIX = {"frame_type": "IMIX", "frame_size": "64"}


@pytest.mark.parametrize("stream,size", [
    (RANDOM, 750), (IMIX, 364), ({"frame_type": "Fixed", "frame_size": "512", "frame_min": "9000"}, 512),
    ({**RANDOM, "frame_min": "1400", "frame_max": "100"}, 750), ({}, 64), ({"frame_size": "x"}, 64)])
@pytest.mark.parametrize("place", ["top", "protocol_selection"])
def test_the_average(stream, size, place):
    assert mean_frame_size(stream if place == "top" else {"protocol_selection": stream}) == size


@pytest.mark.parametrize("stream", [RANDOM, IMIX])
def test_it_is_what_the_frames_really_have(stream):
    stream = {**stream, "random_seed": 7, "stream_id": "s"}
    sizes = [next_frame_size(stream) for _ in range(20000)]
    assert sum(sizes) / len(sizes) == pytest.approx(mean_frame_size(stream), rel=0.03)


def rate(stream, kind, **values):
    interval, batch = gen.calculate_interval(kind, {**stream, "stream_rate_control": values})
    return batch / interval


@pytest.mark.parametrize("stream,size", [(RANDOM, 750), (IMIX, 364), ({"frame_size": "64"}, 64)])
def test_a_target_in_bits_goes_by_the_average(stream, size):
    assert rate(stream, "Bit Rate", stream_bit_rate="100") == pytest.approx(1e8 / ((size + 20) * 8), rel=0.02)
    # The speed of the port is not known here: 1 Gbit/s.
    assert rate(stream, "Load (%)", stream_load_percentage="10") == pytest.approx(1e8 / ((size + 20) * 8), rel=0.02)


@pytest.mark.parametrize("stream,size", [(RANDOM, 750), (IMIX, 364)])
def test_the_statistics_get_it(stream, size, monkeypatch):
    import run_tgen_server as srv
    added = []
    monkeypatch.setattr(srv.stream_tracker, "add_stream", lambda row: added.append(row) or None)
    monkeypatch.setattr(srv.executor, "submit", lambda *_a, **_k: None)
    monkeypatch.setattr(srv, "is_interface_up", lambda _name: True)
    try:
        srv.launch_single_stream({**stream, "stream_id": "s1", "name": "mixed", "interface": "ens2f0"}, "ens2f0")
    except Exception:
        assert added
    assert added[0]["frame_size"] == size
