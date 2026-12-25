"""v0.5.156 Slice A: Topology dialog gains Blast's v0.5.152-155
quality features.

Operator: "go A first then B, and then C"

Audit findings v0.5.155 surfaced two Topology blockers vs Blast:
  #1 — Topology fires perftest immediately without same-subnet
       / DOWN port / missing-IP detection. Operator hits QP→RTR
       with no recovery path.
  #2 — Topology has no Parallel workers / 🚀 Max BW. Operator
       can't push past single-CPU line rate.

v0.5.156 Slice A imports Blast's `_detect_start_blockers` +
`_StartBlockerConfirmDialog` for #1, and adds a per-pair
parallel-worker spinbox + Max BW button for #2.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


SRC = (REPO / "widgets" / "rdma_topology_dialog.py").read_text()


# ───── #2: Parallel workers + 🚀 Max BW ─────────────────────────────────


def test_parallel_workers_spinbox_added():
    assert "self._parallel_workers_spin = QSpinBox()" in SRC
    assert "self._parallel_workers_spin.setRange(1, 64)" in SRC


def test_max_bw_button_added():
    assert "🚀 Max BW" in SRC
    assert "self._max_bw_btn.clicked.connect(self._on_max_bw_clicked)" in SRC


def test_max_bw_divides_by_pair_count():
    """Topology's twist: each pair gets N workers, so the picker
    must divide NUMA-local CPU count by pair_count to avoid
    oversubscribing the host."""
    body = _extract_method(SRC, "_on_max_bw_clicked")
    assert "pair_count" in body
    assert "// _pair_count" in body or "/ _pair_count" in body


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
