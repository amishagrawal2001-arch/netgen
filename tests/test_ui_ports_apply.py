"""Apply needs no server selected on the left: each device has its own."""
import pytest

pytest.importorskip("PyQt5")
from tests.devices_window import run_devices  # noqa: E402


def test_apply_works_with_nothing_selected_on_the_left():
    """As after the start of the client: it asked for a server."""
    out = run_devices("""
    w.server_tree.clearSelection(); w.server_url = None
    d._select_cells({"a1": [0], "b2": [0]}); BOXES.clear()
    d.apply_selected_device_with_arp()
    wait(lambda: BOXES or all(posts(s, "device/apply") for s in SERVERS))
    say(sent=[[body["device_name"] for _, body in posts(s, "device/apply")] for s in SERVERS], said=BOXES)
    """, 'has(SERVERS[0], row("a1"))\nhas(SERVERS[1], row("b2"))')
    assert (out["sent"], out["said"]) == ([["a1"], ["b2"]], [])
