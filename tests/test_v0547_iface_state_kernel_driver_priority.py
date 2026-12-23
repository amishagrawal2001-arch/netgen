"""v0.5.47 — admin-console ifaceState() routes kernel-driven NICs to
the Bind-to-DPDK action, not the dangerous Unbind action.

Operator-reported on srv06 (Jun 8 2026) via admin console screenshot:
the Broadcom NICs ens10f3 / ens10f1 (kernel driver tg3) showed up
labelled "Unbound" with an "Unbind" button. Two bugs:

  1. **Wrong label.** A NIC bound to tg3 is NOT unbound — it has a
     kernel driver attached. The label should reflect that.

  2. **Dangerous action.** Clicking "Unbind" would hit
     /api/dpdk/unbind, which detaches the NIC from its current
     driver. For a tg3-managed NIC, that breaks the interface
     (no replacement driver to take over). The button should be
     "Bind to DPDK", which does the safe unbind-from-current +
     bind-to-vfio-pci dance.

Cause: the pre-fix `ifaceState()` checked `status === 'unbound'`
BEFORE the kernel-bound default case. `/api/dpdk/interfaces`
returns `status: 'unbound'` for ANY NIC not bound to
vfio-pci/uio_pci_generic — that includes kernel-bound NICs.
So tg3/bnxt_en/ixgbe/i40e etc all tripped the "Unbound" branch.

v0.5.47 reorders the checks:

  1. KERNEL_DRIVER_OK (mlx5_core, mlx4_core, idxd, ioatdma) →
     bifurcated DPDK-ready, no action
  2. vfio-pci / uio_pci_generic / status='dpdk-bound' →
     DPDK-bound, Unbind action
  3. ANY other real kernel driver → Kernel ({driver}), Bind action
  4. Truly unbound (no driver at all) → Unbound (no driver),
     Bind action (NOT unbind — can't unbind nothing)

Plus a no-PMD warning hint for tg3/e1000/e100 chips that don't
have a stock DPDK PMD: the row says that DPDK cannot use them, and there is
no Bind button. The server still takes a forced bind for people with
their own DPDK build.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from tests._admin_page import card, run_page


def _state(row):
    return run_page(f"return ifaceState({json.dumps(row)}, true)")


def test_kernel_driven_nic_gets_bind_action_not_unbind():
    """A card with a Linux driver gets Bind, never Unbind. Pre-fix the
    operator's Broadcom cards showed Unbind buttons; clicking them would
    have detached the card from its driver and broken the interface."""
    for driver in ("bnxt_en", "ixgbe", "i40e", "ice"):
        assert _state(card(driver=driver))["action"] == "bind", driver


def test_unbound_status_no_longer_routes_to_unbind():
    """`status: "unbound"` only means "not with DPDK", so it never leads to
    Unbind."""
    for driver in ("bnxt_en", "tg3", "mlx5_core", "unknown", None):
        got = _state(card(driver=driver, status="unbound"))
        assert got["action"] != "unbind", driver


def test_kernel_driver_wins_over_unbound_status():
    """The server also reports cards with a Linux driver as "unbound". They
    are in use by Linux, not without a driver."""
    assert _state(card())["label"] == "In use by Linux"
    only_kernel = card(driver="unknown", kernel_driver="bnxt_en")
    assert _state(only_kernel)["label"] == "In use by Linux"


def test_truly_unbound_gets_bind_not_unbind():
    """You can't unbind a card that has no driver at all."""
    got = _state(card(name="N/A", driver="unknown", kernel_driver=None))
    assert (got["label"], got["action"]) == ("No driver", "bind")


def test_no_dpdk_driver_is_said_before_any_click():
    """DPDK has no driver for tg3 / e1000 cards. The row says so, and there
    is no Bind button to try."""
    for driver in ("tg3", "e1000", "e100"):
        got = _state(card(driver=driver))
        assert got["note"] == "Cannot be used with DPDK.", driver
        assert got["action"] is None, driver


def test_note_is_shown_in_the_row():
    """The reason is plain text in the row, not a tooltip: a phone has no
    hover."""
    out = run_page("return t.text('#iface-table-wrap tbody tr')",
                   cards=[card(driver="tg3")])
    assert "Cannot be used with DPDK." in out


def test_unbind_button_still_renders_for_vfio_pci_nics():
    """A card that DPDK has can still be given back."""
    out = run_page("return t.all('button[data-act]').map(b => b.dataset.act)",
                   cards=[card(name="N/A (no interface)", driver="vfio-pci",
                               status="dpdk-bound")])
    assert out == ["unbind"]


def test_pyproject_version_at_least_0547():
    pyproject = (
        Path(__file__).resolve().parents[1] / "pyproject.toml"
    ).read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 47), (
        f"Version {m.group(1)} < 0.5.47"
    )
