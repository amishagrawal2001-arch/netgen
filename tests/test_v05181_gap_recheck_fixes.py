"""v0.5.181 gap-recheck batch: B-1/B-2/B-3 + P-1 + G-1/G-4.

After the v0.5.181 release-candidate audit caught:

  B-1  Sweep checkbox unticked when Run-all advanced from a
       *_bw test to a *_lat test — the auto-untick fired on the
       intermediate BW combo change, losing the operator's intent.
  B-2  Stop during the 1.5 s inter-test pause didn't cancel the
       QTimer.singleShot — the next test fired anyway.
  B-3  Blast `iters_sum` always summed to zero because no row in
       Blast's _append_run_log_entry carried `iters`. Report's
       Σ Iters column always showed `—`.
  P-1  Topology Max-BW button printed the worker math but NOT the
       picked cpus + numa pin (sibling-parity gap with Blast).
  G-1  Run-all progress text was "5 more in queue" — opaque vs
       "Test 2/6 done".
  G-4  Topology summary had no `pairs_attempted` analog to Blast's
       `workers_attempted` — "N of M pairs reported" couldn't
       render for multi-pair runs with partial data.

All six fix in v0.5.181-rc batch.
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
REPORT_SRC = (REPO / "utils" / "rdma_report.py").read_text()


# ───────────────────── B-1: sweep preservation ─────────────────────


def test_blast_sweep_visibility_skips_untick_during_run_all():
    body_start = BLAST_SRC.index("def _refresh_sweep_visibility")
    body_end = BLAST_SRC.index("\n    def ", body_start)
    body = BLAST_SRC[body_start:body_end]
    # The B-1 guard: don't auto-untick when the queue is running.
    assert "run_all_active" in body
    assert "not self._run_all_check.isEnabled()" in body


def test_topology_sweep_visibility_skips_untick_during_run_all():
    body_start = TOPO_SRC.index("def _refresh_sweep_visibility")
    body_end = TOPO_SRC.index("\n    def ", body_start)
    body = TOPO_SRC[body_start:body_end]
    assert "run_all_active" in body
    assert "not self._run_all_check.isEnabled()" in body


def test_blast_sweep_preserved_under_run_all_smoke():
    """Functional smoke: simulate Run-all pumping the combo
    from a *_lat (sweep checked) → *_bw → *_lat. Sweep must
    still be checked at the end."""
    from PyQt5.QtWidgets import QApplication
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(sys.argv)
    from widgets.rdma_blast_flow_dialog import RdmaBlastFlowDialog
    dlg = RdmaBlastFlowDialog(server_tg_url='http://x:5050')
    # Start on send_lat, tick sweep.
    for i in range(dlg._test_combo.count()):
        if dlg._test_combo.itemData(i) == "send_lat":
            dlg._test_combo.setCurrentIndex(i)
            break
    dlg._sweep_sizes_check.setChecked(True)
    assert dlg._sweep_sizes_check.isChecked()
    # Simulate Run-all queue active.
    dlg._run_all_check.setChecked(True)
    dlg._maybe_populate_run_all_queue()
    # Combo pumps through write_bw at some point. Trigger it.
    for i in range(dlg._test_combo.count()):
        if dlg._test_combo.itemData(i) == "write_bw":
            dlg._test_combo.blockSignals(True)
            dlg._test_combo.setCurrentIndex(i)
            dlg._test_combo.blockSignals(False)
            dlg._refresh_sweep_visibility()
            break
    # Sweep should STILL be checked (Run-all is active).
    assert dlg._sweep_sizes_check.isChecked(), \
        "B-1 regression: sweep was unticked during Run-all"


# ───────────────────── G-4: pairs_attempted parity ─────────────────────


def test_report_headline_uses_pairs_attempted_for_sum_pairs():
    # The headline names the pairs that were tried, not the workers.
    from utils.rdma_report import headline
    big = headline({"rows": [], "summary": {
        "bw_avg_gbps": 90.0, "samples": 3, "pairs_attempted": 4,
        "workers_attempted": 9, "aggregation_mode": "sum_pairs"}})
    assert big["tail"][0] == "total across 3 of 4 pairs"


def test_report_bw_summary_uses_pairs_attempted_for_sum_pairs():
    # _render_bw_summary's Samples cell selects unit by mode.
    body_start = REPORT_SRC.index(
        "v0.5.181 G-4: sum_pairs mode (Topology)")
    body_end = body_start + 500
    body = REPORT_SRC[body_start:body_end]
    assert 's.get("pairs_attempted")' in body
    assert 'unit = "pairs"' in body


def test_full_report_topology_sum_pairs_renders_n_of_m_pairs():
    """End-to-end: a 4-pair Topology run with 3 reporting must
    render `total X · 3 of 4 pairs`, mirroring Blast's worker
    behaviour."""
    from utils.rdma_report import build_html_report
    rows = []
    for p in range(3):
        rows.append({
            "label": f"#0.{p}",
            "state": "rc=0",
            "bw_gbps": 50.0,
            "msgrate_mpps": 0.10,
            "iters": 1000000,
        })
    rows.append({
        "label": "#0.3",
        "state": "FAILED",
        "bw_gbps": None,
        "msgrate_mpps": None,
    })
    summary = {
        "samples": 3, "bw_avg_gbps": 150.0,
        "bw_min_gbps": 50.0, "bw_max_gbps": 50.0,
        "msgrate_avg_mpps": 0.30,
        "msgrate_min_mpps": 0.10,
        "msgrate_max_mpps": 0.10,
        "iters_sum": 3000000,
        "aggregation_mode": "sum_pairs",
        "pairs_attempted": 4,
    }
    run = {
        "kind": "topology", "test": "send_bw",
        "started_at": "2026-06-17T15:00:00",
        "params": {"shape": "mesh"},
        "endpoints": {},
        "rows": rows, "summary": summary,
    }
    html = build_html_report(
        title="pairs_attempted parity",
        runs=[run],
        generated_at="2026-06-17T15:05:00",
    )
    # Headline shows "total across 3 of 4 pairs"
    assert "total across 3 of 4 pairs" in html
    # Σ row Samples cell shows "3 of 4 pairs"
    assert "3 of 4 pairs" in html
    # BW total
    assert ">150.00<" in html or "total 150.00" in html
