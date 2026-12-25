"""v0.5.165: post-run results summary card in Blast + Topology.

Operator: "post run complete visualizaiton, this is also not good."
After a run finishes the dialog should not just dump raw rc=0/BW
lines at the bottom of Live stats. Both dialogs now grow a green
pill card with the headline BW + MsgRate so operators see the
result without scrolling through the per-pair grid.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


SRC_BLAST = (REPO / "widgets" / "rdma_blast_flow_dialog.py").read_text()
SRC_TOPO = (REPO / "widgets" / "rdma_topology_dialog.py").read_text()


def test_both_dialogs_hide_card_by_default():
    """The card is for completed runs only — must be hidden until
    a run actually settles."""
    assert "self._results_card.setVisible(False)" in SRC_BLAST
    assert "self._results_card.setVisible(False)" in SRC_TOPO


def test_topology_uses_html_escape_import():
    """Topology dialog must import escape — render helper depends on it."""
    assert "from html import escape" in SRC_TOPO
