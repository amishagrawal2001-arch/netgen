"""v0.5.82 — LLDP neighbor support.

Operator (Jun 10 2026):

  "also enable lldp in on the server and lldp package should be
   part tar.tgz fresh installer. also allow admin console to see
   the lldp neighbor in the network interface table"

Three changes:

  1. `scripts/tarball/netgen-install` — new `_setup_lldpd()` step
     that installs lldpd, writes `/etc/lldpd.d/netgen-server.conf`
     (TX + RX, sane intervals), enables + starts the service.
     Best-effort: failure logged + skipped (does NOT abort
     install).

  2. `resources/dpdk/install_dpdk.sh` — added `lldpd` to the
     apt-get install deps list so existing servers running
     "Make DPDK Ready" pick up lldpd too.

  3. `run_tgen_server.py`:
     - `_LLDP_CACHE` (30s TTL, threading.Lock guarded) caches
       the parsed `lldpcli show neighbors -f json` output sliced
       per-iface. Avoids forking lldpcli per-row on every
       interfaces poll.
     - `_refresh_lldp_cache()` runs lldpcli with 4s timeout,
       parses the lldpd JSON (handles both flat and wrapped
       shapes across lldpd versions), and stashes per-iface
       summaries (sys_name, chassis_id, port_id, port_descr,
       mgmt_ips).
     - `_get_lldp_neighbor(iface)` — convenience accessor.
     - `/api/dpdk/interfaces` items now include `lldp_neighbor`
       (or None when lldpd isn't installed / no neighbor).
     - Admin JS adds a "LLDP neighbor" column between "IP
       addresses" and "TX queues". Shows switch name on top,
       port descr/id + mgmt IP on the muted second line, with
       full chassis/port/sys details on hover.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests._admin_page import card, run_page

_NEIGHBOR = {"sys_name": "leaf-1", "chassis_id": "aa:bb", "port_id": "513",
             "port_descr": "et-0/0/29:1", "mgmt_ips": ["192.0.2.5"]}


def _connected_to(**row):
    return run_page("""
        return [t.all('#iface-table-wrap th').map(h => h.textContent),
                t.text('td[data-label="Connected to"]')];
    """, cards=[card(**row)])


_REPO = Path(__file__).resolve().parents[1]
_SERVER = _REPO / "run_tgen_server.py"
_INSTALLER = _REPO / "scripts" / "tarball" / "netgen-install"
_DPDK_SH = _REPO / "resources" / "dpdk" / "install_dpdk.sh"


def _src() -> str:
    return _SERVER.read_text()


# ─── Installer step ───


def test_installer_has_setup_lldpd_step():
    src = _INSTALLER.read_text()
    assert "def _setup_lldpd(" in src, (
        "Installer missing _setup_lldpd step"
    )
    # Called from main() before _build_frr_image.
    m = re.search(
        r"_preflight\([^)]+\)\s*\n\s*_setup_lldpd\(\)",
        src,
    )
    assert m, "_setup_lldpd not wired into main()"


def test_installer_lldpd_step_installs_via_apt():
    src = _INSTALLER.read_text()
    body = re.search(
        r"def _setup_lldpd[\s\S]+?(?=\ndef [a-z_])",
        src,
    ).group(0)
    assert '"lldpd"' in body and "apt-get" in body
    assert "systemctl" in body and "enable" in body, (
        "lldpd setup doesn't enable the service"
    )
    # Failure is non-fatal.
    assert "check=False" in body, (
        "_setup_lldpd should be best-effort — install failure "
        "must not abort netgen-install"
    )


def test_installer_writes_lldpd_config_file():
    src = _INSTALLER.read_text()
    body = re.search(
        r"def _setup_lldpd[\s\S]+?(?=\ndef [a-z_])",
        src,
    ).group(0)
    assert "/etc/lldpd.d" in body, (
        "Installer doesn't write the lldpd config file"
    )
    assert "configure system" in body or "configure lldp" in body


# ─── install_dpdk.sh ───


def test_install_dpdk_apt_deps_includes_lldpd():
    """v0.5.256 (drift): v0.5.192 split the apt batch into
    `deps_required` + `deps_optional`. lldpd lives in
    `deps_required` (it's tiny + not universe-gated). Match the
    variable holding the actual package list, not the
    `deps_install_cmd=$apt_common $deps_required` variable-ref."""
    sh = _DPDK_SH.read_text()
    m = re.search(r'deps_required=["\']([^"\']+)["\']', sh)
    assert m and "lldpd" in m.group(1), (
        "install_dpdk.sh deps_required list missing lldpd"
    )


# ─── Backend cache + helpers ───


def test_lldp_cache_constants_defined():
    src = _src()
    assert "_LLDP_CACHE" in src
    assert "_LLDP_CACHE_TTL" in src
    assert "_LLDP_CACHE_LOCK" in src, (
        "Missing thread-lock around LLDP cache"
    )


def test_refresh_lldp_cache_uses_lldpcli_json():
    src = _src()
    m = re.search(
        r"def _refresh_lldp_cache\(\)[\s\S]+?(?=\ndef [a-z_])",
        src,
    )
    assert m
    body = m.group(0)
    assert '"lldpcli"' in body
    assert '"-f", "json"' in body or "'json'" in body
    assert "show" in body and "neighbors" in body
    # Timeout to prevent Flask worker stall.
    assert "timeout=" in body


def test_refresh_lldp_cache_gracefully_handles_missing_binary():
    """lldpcli isn't installed on every box — the helper must
    catch FileNotFoundError so iface table still renders."""
    src = _src()
    m = re.search(
        r"def _refresh_lldp_cache\(\)[\s\S]+?(?=\ndef [a-z_])",
        src,
    )
    body = m.group(0)
    assert "FileNotFoundError" in body, (
        "Missing FileNotFoundError catch for absent lldpcli"
    )


def test_get_lldp_neighbor_helper_defined():
    src = _src()
    assert "def _get_lldp_neighbor(" in src


# ─── /api/dpdk/interfaces field ───


def test_iface_response_includes_lldp_neighbor():
    src = _src()
    idx = src.find('"card_model": _detect_nic_model(pci)')
    assert idx > 0
    post = src[idx:idx + 2000]
    assert '"lldp_neighbor"' in post, (
        "iface entry missing lldp_neighbor field"
    )
    assert "_get_lldp_neighbor(iface)" in post


# ─── JS column ───


def test_iface_table_header_has_lldp_column():
    assert "Connected to" in _connected_to()[0]


def test_iface_table_row_renders_lldp_cell():
    """Switch, port and management address, whatever the server calls the
    field."""
    want = "leaf-1et-0/0/29:1, 192.0.2.5"
    assert _connected_to(lldp_neighbor=_NEIGHBOR)[1] == want
    assert _connected_to(lldp=_NEIGHBOR)[1] == want


def test_lldp_cell_fallback_when_no_neighbor():
    """"Looked and saw nobody" is not the same as "did not look"."""
    assert _connected_to(lldp_neighbor=None)[1] == "nobody seen"
    assert _connected_to()[1] == "not known"


def test_lldp_cell_falls_back_to_chassis_and_port_id():
    """A switch without a name or port text is still told apart."""
    assert _connected_to(lldp_neighbor={
        "chassis_id": "aa:bb", "port_id": "513"})[1] == "aa:bb513"


# ─── Version ───


def test_pyproject_version_at_least_0582():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 82)
