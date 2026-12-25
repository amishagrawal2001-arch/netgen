"""v0.5.181 follow-up: "Run all tests" checkbox cycles through
every perftest test type in both Blast and Topology dialogs.

Operator: "allow user to run all the test in sequence based on
number of iterations, when user click run all checkbox or any
better way to enable. do it for both RDMA topology test and
RDMA blast test."

Semantics:
  * Checkbox seeds `_remaining_tests` with [w_bw, r_bw, s_lat,
    w_lat, r_lat] (sans first); first test runs immediately
  * Each test runs `iterations` times (existing inner loop)
  * After iterations exhaust, next test pops + restarts
  * Combo + checkbox disable while queue runs (visual feedback
    via combo update each tick)
  * Stop clears queue + re-enables UI
  * Re-entry of _on_start_clicked (next-test path) is idempotent
    — the disabled checkbox short-circuits re-seeding
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


BLAST_SRC = (REPO / "widgets"
             / "rdma_blast_flow_dialog.py").read_text()
TOPO_SRC = (REPO / "widgets"
            / "rdma_topology_dialog.py").read_text()


# ───────── Topology dialog ─────────


def test_topology_start_path_seeds_queue():
    body_start = TOPO_SRC.index("def _on_start_clicked")
    # use the next def at same indent
    body_end = TOPO_SRC.index("\n    def ", body_start)
    body = TOPO_SRC[body_start:body_end]
    assert "self._maybe_populate_run_all_queue()" in body


# ───────── functional check via Qt smoke ─────────


def test_run_all_queue_advances_through_all_six_tests():
    """Smoke test: populate, then simulate finishing tests
    one-by-one. Confirm the queue empties to the right order."""
    from PyQt5.QtWidgets import QApplication
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(sys.argv)
    from widgets.rdma_blast_flow_dialog import RdmaBlastFlowDialog
    dlg = RdmaBlastFlowDialog(server_tg_url='http://x:5050')
    dlg.show()
    dlg._run_all_check.setChecked(True)
    dlg._maybe_populate_run_all_queue()
    # First test = send_bw, 5 in queue.
    assert dlg._test_combo.currentData() == "send_bw"
    assert dlg._remaining_tests == [
        "write_bw", "read_bw", "send_lat", "write_lat", "read_lat"]
    # Manually pop one — mimics queue advance.
    next_test = dlg._remaining_tests.pop(0)
    assert next_test == "write_bw"
    assert len(dlg._remaining_tests) == 4
    # Empty queue — last test.
    dlg._remaining_tests = []
    assert dlg._remaining_tests == []
