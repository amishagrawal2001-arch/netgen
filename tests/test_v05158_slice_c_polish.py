"""v0.5.158 Slice C: dead-alias cleanup + fallback warning surface.

Operator: "go A first then B, and then C" — final slice.

Two items the Slice B audit flagged as polish:

  1. v0.5.153 left `_SameSubnetTrapConfirmDialog =
     _StartBlockerConfirmDialog` as a back-compat alias. Nothing
     else in the codebase imported the old name; drop it so a new
     reader doesn't think the alias is load-bearing.

  2. When `_host_info_cache` is empty OR `pick_workers_for_hca`
     can't find the HCA in the NUMA map, the worker spawn loop
     silently fell back to `list(range(N))` — cross-NUMA RAM
     access caps aggregate BW and operators get no signal. Now
     both Blast and Topology surface a `[workers] ⚠ no host_info
     cached …` (or per-pair equivalent) line to `_stats_view`.
"""
from __future__ import annotations

import sys
from pathlib import Path
import re

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


SRC_BLAST = (REPO / "widgets" / "rdma_blast_flow_dialog.py").read_text()
SRC_TOPO = (REPO / "widgets" / "rdma_topology_dialog.py").read_text()


# ───── #1: dead alias gone ───────────────────────────────────────────────


def test_dead_alias_removed():
    """v0.5.153 added an alias; v0.5.158 drops it (no callers)."""
    assert "_SameSubnetTrapConfirmDialog = _StartBlockerConfirmDialog" \
        not in SRC_BLAST
    assert "_SameSubnetTrapConfirmDialog =" not in SRC_BLAST


def test_canonical_class_still_present():
    """Drop the alias, not the real class."""
    assert "class _StartBlockerConfirmDialog(" in SRC_BLAST
