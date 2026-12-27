"""Operator-bite caught on srv06 (Jun 11 2026): TWO bugs hit at
once on a Mellanox ConnectX-6 bifurcated DPDK stream launch:

1. mlx5_net: ingress mlx5dv_dr_create_domain failed
   mlx5_net: probe of PCI device 0000:2b:00.0 aborted —
     Cannot allocate memory

   Root cause: systemd unit had no LimitMEMLOCK setting. Default
   was the ~64 KiB system cap; the mlx5 PMD needs to mlock NIC
   queue + flow-table memory and bailed.

2. /usr/local/bin/tx_worker: unrecognized option '--tx-cores'

   Root cause: the binary at /usr/local/bin/ was built by the
   previous wheel's install_dpdk.sh (Jun 8). The new wheel's
   launcher (utils/dpdk_tx_worker.py) passes --tx-cores; the
   stale binary doesn't know it.

Both fixes ship in netgen-install / netgen-upgrade for the
next release:

- netgen-install systemd unit gains LimitMEMLOCK=infinity,
  LimitNOFILE=1048576, LimitNPROC=infinity.
- netgen-upgrade builds netgen's DPDK programs again. If that
  fails, it warns and continues (tests/test_netgen_upgrade.py).
"""
from __future__ import annotations

import re
from pathlib import Path


_REPO = Path(__file__).resolve().parents[1]
_INSTALL = _REPO / "scripts" / "tarball" / "netgen-install"
_UPGRADE = _REPO / "resources" / "tarball" / "netgen-upgrade"


# ─── Systemd unit gets the Mellanox rlimits ───


def test_install_unit_has_limit_memlock_infinity():
    """Without LimitMEMLOCK=infinity, Mellanox mlx5 PMD probe
    fails with 'Cannot allocate memory'."""
    src = _INSTALL.read_text()
    assert "LimitMEMLOCK=infinity" in src, (
        "netgen-install systemd unit doesn't set LimitMEMLOCK=infinity"
        " — Mellanox mlx5 PMD will fail with 'Cannot allocate memory'"
    )


def test_install_unit_has_limit_nofile_bump():
    """Mellanox 200G NICs can want 1k+ fds for per-queue
    structures. Default 1024 hits EMFILE."""
    src = _INSTALL.read_text()
    m = re.search(r"LimitNOFILE=(\d+)", src)
    assert m, "netgen-install unit doesn't bump LimitNOFILE"
    assert int(m.group(1)) >= 65536, (
        f"LimitNOFILE={m.group(1)} too low for high-queue NICs"
    )


def test_install_unit_has_limit_nproc_infinity():
    """tx_worker spawns N worker threads per stream. Without
    NPROC=infinity, multi-instance launches hit fork() EAGAIN."""
    src = _INSTALL.read_text()
    assert "LimitNPROC=infinity" in src


def test_install_unit_documents_mellanox_bite():
    """Tomorrow's maintainer should know WHY these rlimits are
    there. Anchor on the operator-visible error string so the
    grep-from-error path works."""
    src = _INSTALL.read_text()
    assert "mlx5dv_dr_create_domain" in src or "Cannot allocate memory" in src, (
        "Missing operator-visible error string in the rlimit "
        "comment — future maintainers won't connect the dots"
    )


# ─── v0.5.102: rlimits drop-in for wheel-upgraded servers ───


def test_upgrade_ensures_rlimits_dropin():
    """v0.5.101 added LimitMEMLOCK=infinity to the netgen-install
    systemd unit (fresh installs only). Wheel-upgrades skipped
    /etc/systemd/system/netgen-server.service entirely, so
    pre-v0.5.101 servers upgraded via wheel still hit the
    Mellanox 'Cannot allocate memory' bite. Fix: netgen-upgrade
    drops in /etc/systemd/system/netgen-server.service.d/
    10-netgen-rlimits.conf."""
    src = _UPGRADE.read_text()
    assert "_ensure_rlimits_dropin" in src, (
        "netgen-upgrade doesn't ensure rlimits drop-in — "
        "wheel-upgraded servers won't get the Mellanox fix"
    )


def test_rlimits_dropin_path_correct():
    """Drop-in must live at the canonical systemd path so the
    main unit file isn't touched."""
    src = _UPGRADE.read_text()
    assert "/etc/systemd/system/netgen-server.service.d/" in src
    # 10- prefix so this drop-in is processed before any
    # operator-named drop-ins (alphabetic order).
    assert "10-netgen-rlimits.conf" in src


def test_rlimits_dropin_contains_memlock_infinity():
    """The drop-in content must include the Mellanox-required
    LimitMEMLOCK=infinity."""
    src = _UPGRADE.read_text()
    assert "LimitMEMLOCK=infinity" in src, (
        "Drop-in content missing LimitMEMLOCK=infinity"
    )


def test_rlimits_dropin_is_idempotent():
    """Repeated runs of netgen-upgrade should be safe — no
    duplicate writes, no permission churn."""
    src = _UPGRADE.read_text()
    import re
    m = re.search(
        r"def _ensure_rlimits_dropin[\s\S]+?(?=\ndef [a-z_])",
        src,
    )
    assert m, "_ensure_rlimits_dropin not found"
    body = m.group(0)
    # Idempotency: content-equality check before writing.
    assert "already current" in body or "== RLIMITS_DROPIN_CONTENT" in body
    # mkdir parents=True, exist_ok=True
    assert "exist_ok=True" in body


# ─── v0.5.103: self-update before main install ───


def test_upgrade_has_self_update_function():
    """v0.5.102 fixed the rebuild logic but operators upgrading
    v0.5.101 → v0.5.102 ran v0.5.101's BROKEN netgen-upgrade
    (still on disk; self-heal only fires at next server startup,
    AFTER the upgrade). v0.5.103 self-updates from the wheel
    BEFORE running the main install, so new logic takes effect
    on the FIRST upgrade attempt."""
    src = _UPGRADE.read_text()
    assert "_maybe_self_update_and_reexec" in src, (
        "netgen-upgrade lacks self-update — operators will keep "
        "hitting stale-script bugs on every release that touches "
        "netgen-upgrade"
    )


def test_self_update_compares_bytes_before_replacing():
    """If the wheel's copy matches what's already on disk, no
    write + no re-exec (avoids unnecessary churn + re-exec
    loops)."""
    src = _UPGRADE.read_text()
    import re
    m = re.search(
        r"def _maybe_self_update_and_reexec[\s\S]+?(?=\ndef [A-Z_])",
        src,
    )
    body = m.group(0)
    # Bytewise comparison before deciding to write.
    assert "new_bytes == current_bytes" in body or "current_bytes == new_bytes" in body


def test_self_update_reexec_passes_no_self_update_flag():
    """After re-execing, the new script must NOT try to
    self-update again (already up to date by construction).
    Pass --no-self-update to short-circuit."""
    src = _UPGRADE.read_text()
    assert "--no-self-update" in src
    import re
    m = re.search(
        r"def _maybe_self_update_and_reexec[\s\S]+?(?=\ndef [A-Z_])",
        src,
    )
    body = m.group(0)
    assert "os.execv" in body


