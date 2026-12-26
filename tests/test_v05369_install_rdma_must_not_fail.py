"""v0.5.369 — a broken package source must not stop install_rdma.sh.

Operator on svl-d-ai-srv04 2026-09-20 clicked "Install RDMA…" on
/admin. The Mellanox DOCA apt repo the host had configured was
broken:

  1) GPG signing key `DC726C5E41B9CC50` no longer available
     (`NO_PUBKEY` error on `apt-get update`).
  2) `Release` file still advertises package version `2601.0.7-1`
     for a stack of aux packages (ibverbs-utils, python3-pyverbs,
     mstflint, opensm, etc.) but the actual `.deb` files 404.

`install_rdma.sh` bailed at Step 1 (`apt install`) with `exit 2`
even though `rdma-core` — the ONLY package that owns the RDMA
kernel modules (ib_uverbs, ib_umad, rdma_cm, rdma_ucm, iw_cm) —
was already installed at that version. Step 2 (modprobe) never
ran; admin console reported "install failed".

Operator directive: "make sure to install should not fail for any
reason".

### Fix (v0.5.369)

Step 1 becomes three-tier + tolerant:

  a) Full core install with `--fix-missing` — 404 fetches get
     skipped instead of aborting.
  b) Per-package retry for the essentials only (rdma-core,
     libibverbs-dev, librdmacm-dev, perftest, rdmacm-utils).
  c) Post-condition via `dpkg-query -W -f='${Status}' rdma-core`.
     If rdma-core is installed, Step 1 succeeds; aux-package
     failures become warnings only.

Step 2 gets a "N/M modules loaded" summary. Step 4's `exit 3`
(when `ibv_devices` missing) is downgraded to a warning — the
kernel modules Step 2 loaded ARE the RDMA plane; ibv_devices is
a diagnostic, not the essential path. mlx5 install is wrapped in
`set +e` so an optional Mellanox userspace lib failure can't
abort. All resilient sections toggle `set +e`/`set -e` so bash's
strict `pipefail` doesn't turn one 404 into an immediate exit.

### Since the release after 0.5.428

The install still goes on whatever is missing, but its end is honest: without
the test tools it exits 1 and says why. It said "complete" with 11 packages
missing, and the admin console showed "finished" next to "not installed".
What the script does is tested in test_install_rdma_unattended.py; here is
only what other parts of netgen rely on.
"""
from __future__ import annotations

import re
from pathlib import Path


_REPO = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO / "resources" / "dpdk" / "install_rdma.sh"


def _src() -> str:
    return _SCRIPT.read_text()


# ─── marker + structural ───


def test_bash_syntax_valid():
    """`bash -n` must accept the script — malformed `set +e`
    blocks or unclosed if/fi would break the install invocation."""
    import subprocess
    r = subprocess.run(
        ["bash", "-n", str(_SCRIPT)],
        capture_output=True, text=True,
    )
    assert r.returncode == 0, (
        f"bash -n failed:\n{r.stderr}"
    )


# ─── Step 2 summary ───


def test_step2_reports_module_count():
    """Step 2 must emit "N/M loaded" so the log stream matches
    the admin console's RDMA card shape."""
    src = _src()
    assert "_mods_loaded" in src
    assert "_mods_total" in src
    assert "RDMA kernel modules:" in src
    assert re.search(
        r"modules?:\s+\$\{_mods_loaded\}/\$\{_mods_total\}\s+loaded",
        src,
    ), "Missing N/M module summary line in Step 2"


# ─── regression guards ───


def test_v0562_persistent_modules_load_file_intact():
    """v0.5.62's per-boot module persistence write must survive
    — regression guard because v0.5.369 also touched Step 2."""
    src = _src()
    assert "/etc/modules-load.d/netgen-rdma.conf" in src
    assert "modules_load_file" in src


def test_v0555_apt_log_capture_intact():
    """v0.5.55's tee to /tmp/rdma_deps_install.log must survive."""
    src = _src()
    assert "RDMA_APT_LOG=/tmp/rdma_deps_install.log" in src


def test_v0528_module_set_intact():
    """v0.5.28's canonical 5-module set must still be the
    modprobe list — regression guard against Step 2 rewrite
    accidentally dropping a module."""
    src = _src()
    m = re.search(
        r'rdma_modules=\(([^)]+)\)',
        src,
    )
    assert m
    modules = m.group(1).split()
    for _mod in ('"ib_uverbs"', '"rdma_cm"', '"rdma_ucm"',
                 '"ib_umad"', '"iw_cm"'):
        assert _mod in modules, (
            f"Module {_mod} dropped from rdma_modules array"
        )


def test_v0574_admin_health_still_probes_all_modules():
    """v0.5.74 F6 registered the canonical 5-module set for
    /api/admin/health probing. Not touched by v0.5.369, but
    regression guard so a future edit here + there stays in
    lockstep."""
    server = (_REPO / "run_tgen_server.py").read_text()
    for _mod in ("ib_uverbs", "rdma_cm", "rdma_ucm",
                 "ib_umad", "iw_cm"):
        assert f'"{_mod}"' in server


def test_pyproject_version_at_least_0569():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 369), (
        f"Version {m.group(1)} < 0.5.369"
    )
