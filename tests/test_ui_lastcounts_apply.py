"""Apply restarts the running streams. The server first waits until all of them
have ended, for as long as at Stop, so the client waits longer too: it said
"failed" and showed the streams as stopped while they were sent."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import run  # noqa: E402


def test_apply_waits_as_long_as_the_server_may_need():
    out = run("""
limits = {}
from traffic_client import stream_logic
class Worker(stream_logic._TrafficPostWorker):
    def __init__(self, url, payload, timeout, parent=None):
        super().__init__(url, payload, timeout, parent)
        limits[url.split("/")[-1]] = timeout
stream_logic._TrafficPostWorker = Worker
for sid in "a1", "a2":
    T.selectRow(row(sid)); w.start_stream(); pump(.2)
w.apply_stream(); pump(.2)
T.selectRow(row("a1")); w.stop_stream(); pump(.2)
say(limits=limits, restart=sent("restart"), boxes=BOXES,
    a=[model(s)["status"] for s in ("a1", "a2")])
""")
    assert out["restart"] == [[0, ["a1", "a2"]]] and out["boxes"] == []
    assert out["a"] == ["stopped", "running"]
    connect, answer = out["limits"]["restart"]
    # The receiver of each may take 10 s, all senders together 12.
    assert answer == out["limits"]["stop"] + 10 + 2 * 10
    assert connect == 8, "a server that is away is told as soon as before"
