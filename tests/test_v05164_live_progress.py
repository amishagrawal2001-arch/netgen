"""v0.5.164: live progress visualization in Blast + Topology.

Operator: "see the visualization during test running" — Live stats
was just spamming ~270 identical "running" lines with no progress
indicator. Added a QProgressBar + label strip between the action
row and the Live stats / Results panel.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


SRC_BLAST = (REPO / "widgets" / "rdma_blast_flow_dialog.py").read_text()
SRC_TOPO = (REPO / "widgets" / "rdma_topology_dialog.py").read_text()


def test_progress_widget_hidden_by_default():
    """Idle dialog should NOT show the progress bar until at
    least one running poll has come back."""
    assert "self._progress_widget.setVisible(False)" in SRC_BLAST
    assert "self._progress_widget.setVisible(False)" in SRC_TOPO
