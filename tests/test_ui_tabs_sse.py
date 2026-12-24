"""Ending the live event stream: at once, also when the server is quiet."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402


@pytest.mark.parametrize("answers_after", [0, .8])
def test_a_quiet_stream_ends_at_once(answers_after):
    """stop() waited for the next byte. One that was still connecting read
    on after it."""
    out = run_client("""
    from utils.sse_client import SSEWorker
    worker = SSEWorker(SERVERS[0].url + "/quiet"); worker.start(); pump(.4)
    start = time.monotonic(); worker.stop(); took = time.monotonic() - start
    say(took=took, ended=worker.wait(3000))
    """, before=f"""
    def quiet(h):
        time.sleep({answers_after}); h.send_response(200); h.end_headers()
        h.wfile.flush(); time.sleep(8); return {{}}
    SERVERS[0].answers["/quiet"] = quiet
    """)
    assert out["took"] < .5 and out["ended"]
