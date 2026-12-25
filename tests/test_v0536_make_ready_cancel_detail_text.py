"""v0.5.36 — Make DPDK Ready detail pane updates on NIC-pick cancel.

Operator screenshot (Jun 8 2026) from srv06 showed the Make DPDK
Ready dialog after a successful run with the NIC bind cancelled:

  Action list:
    ✓ Load vfio + vfio-pci kernel modules
    ✓ Allocate 1024 × 2MB hugepages
    — Bind a NIC to vfio-pci (GUI prompts for which one)
      — cancelled by operator     ← correct

  Detail pane below:
    Running: Bind a NIC to vfio-pci (GUI prompts for which one)…
                                  ← STALE — still says "Running"

The action ROW updated correctly via `row.set_state("skip", ...)`
but the `_detail` text (the wider status area below the action
list) was set to "Running: <label>…" when the action started and
never updated when the cancel/no-selection paths fired. Result:
operator sees the dialog reporting "Running" indefinitely after
they've cancelled, when in fact no action is in progress.

Both the row and the detail pane must say that no card was chosen, and how
to go on.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

pytest.importorskip("PyQt5")
from tests.test_dpdk_only_what_the_card_needs import (  # noqa: E402
    INSTALLED, INTEL, Dialog, FakeServer,
)


@pytest.fixture
def cancelled(qapp, monkeypatch):
    """The window after Cancel in the list of cards."""
    from PyQt5.QtWidgets import QDialog
    monkeypatch.setattr(QDialog, "exec_", lambda _d: QDialog.Rejected)
    server = FakeServer({**INSTALLED, "iommu_enabled": True}, [INTEL])
    d = Dialog("dialog", server, monkeypatch)
    d.run()
    assert server.posts == []
    yield d
    d.w.close()
    d.w.deleteLater()


def test_cancel_updates_detail_text(cancelled):
    assert "Running" not in cancelled.text()
    assert "No card was chosen" in cancelled.text()


def test_cancel_detail_text_points_at_recovery_path(cancelled):
    """They may still want to bind a card later: the text names the button
    that asks for it again, and that button works."""
    button = cancelled.w._run_btn
    assert button.isEnabled() and button.text() in cancelled.text()


def test_cancel_still_skips_action_row(cancelled):
    assert cancelled.rows()[-1].strip().startswith("—")
    assert "no card chosen" in cancelled.rows()[-1]


def test_nothing_to_choose_from_can_not_be_accepted(qapp, monkeypatch):
    from PyQt5.QtWidgets import QDialog, QDialogButtonBox
    from widgets.dpdk_cards import choose_card
    seen = []

    def exec_(dialog):
        box = dialog.findChild(QDialogButtonBox)
        seen.append(box.button(QDialogButtonBox.Ok).isEnabled())
        return QDialog.Accepted
    monkeypatch.setattr(QDialog, "exec_", exec_)
    assert choose_card(None, [{"name": "lo", "driver": ""}]) is None
    assert seen == [False]


def test_pyproject_version_at_least_0536():
    pyproject = (
        Path(__file__).resolve().parents[1] / "pyproject.toml"
    ).read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 36), (
        f"Version {m.group(1)} < 0.5.36"
    )
