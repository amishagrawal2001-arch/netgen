"""v0.5.160: Topology dialog UI polish + N-run iteration loop.

Operator: "UI polish is needed for RDMA topology test also,
Shared workload input section can be more compact, increase stats
section vertical size, add number of iterations to run in the
shared workload section so that when user start topology test it
iterate through and record the results in the per pair stats
section #0, #1.. etc."

Two distinct asks:
  1. UI polish — compact workload (vertical 8 → 4) + bigger stats
     table (160 → 360 min height).
  2. Iterations feature — new spinbox in Shared workload that
     drives N full topology runs. Each iteration appends one row
     per pair to the table labeled "#<iter>.<pair>"; after every
     iteration finishes, a Σ summary row shows avg/min/max BW
     across the (iter, pair) samples.

Local commit only — operator said "do not generate new rel till
asked".
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


SRC = (REPO / "widgets" / "rdma_topology_dialog.py").read_text()


# ───── #1: UI polish ────────────────────────────────────────────────────


SRC_BLAST = (REPO / "widgets" / "rdma_blast_flow_dialog.py").read_text()


def test_workload_grid_vertical_spacing_compacted():
    """Operator wanted "more compact" — back to 4 (the v0.5.156
    baseline) from the v0.5.159 bump to 8."""
    assert "tg.setVerticalSpacing(4)" in SRC


def test_stats_table_minimum_height_bumped():
    """v0.5.160 bumped 160 → 360; the compaction pass landed on
    200 (enough for ~8 rows; the stretch=1 below claims any freed
    vertical room when there are more)."""
    assert "self._stats_table.setMinimumHeight(200)" in SRC
    # Old values gone.
    assert "self._stats_table.setMinimumHeight(160)" not in SRC
    assert "self._stats_table.setMinimumHeight(360)" not in SRC


def test_blast_test_params_vertical_spacing_reverted():
    """v0.5.159's bump to 8 added whitespace; v0.5.160 reverts to
    v0.5.152's 2."""
    assert "tg.setVerticalSpacing(2)" in SRC_BLAST
    assert "tg.setVerticalSpacing(8)" not in SRC_BLAST


def test_blast_button_heights_capped():
    """The fix for button-bearing rows being visibly taller than
    bare-spinbox rows: cap the buttons to 28 px (matches QSpinBox
    height on macOS)."""
    assert "self._qp_verify_btn.setMaximumHeight(28)" in SRC_BLAST
    assert "self._max_bw_btn.setMaximumHeight(28)" in SRC_BLAST


def test_topology_max_bw_button_height_capped():
    assert "self._max_bw_btn.setMaximumHeight(28)" in SRC


# ───── #3: Blast also gains the Iterations field + loop ─────────────────


def test_blast_iterations_spinbox_added():
    """Operator: "also don't see number of iterations input" —
    Blast now has its own Iterations spinbox in the Test
    parameters section."""
    assert "self._iterations_spin = QSpinBox()" in SRC_BLAST
    assert "self._iterations_spin.setRange(1, 1000)" in SRC_BLAST


# ───── #2a: Iterations spinbox ──────────────────────────────────────────


def test_iterations_spinbox_added():
    assert "self._iterations_spin = QSpinBox()" in SRC
    assert "self._iterations_spin.setRange(1, 1000)" in SRC


def test_iterations_spinbox_placed_in_workload_grid():
    """Lives on row 4 next to Parallel workers."""
    assert 'tg.addWidget(QLabel("Iterations:"), 4, 2' in SRC
    assert "tg.addWidget(self._iterations_spin, 4, 3)" in SRC


# ───── #2b: iteration loop ──────────────────────────────────────────────


def test_run_one_iteration_method_exists():
    assert "def _run_one_iteration(" in SRC


def test_skeleton_appends_per_iteration_rows():
    body = _extract_method(SRC, "_populate_stats_table_skeleton")
    # Label uses iter.pair format for multi-iteration runs.
    assert "_iteration_idx" in body
    assert "_iterations_total" in body
    # Row index relative to base, not pair_index alone.
    assert "base + p.pair_index" in body


# ───── helpers ──────────────────────────────────────────────────────────


def _extract_method(src: str, name: str) -> str:
    pat = re.compile(
        rf"(    )?def {re.escape(name)}\s*\([^)]*\)[^:]*:[^\n]*\n"
        rf"(?:.*?(?=\n(?:    )?def \w|\nclass \w|\Z))",
        flags=re.DOTALL,
    )
    m = pat.search(src)
    assert m is not None, f"def {name}(...) not found"
    return m.group(0)
