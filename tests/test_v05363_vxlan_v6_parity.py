"""v0.5.363 — VXLAN v6 parity: a fix for a family-blind code path
in `utils/vxlan.py`.

A4 — `configure_vxlan_arp_fdb_from_evpn` remote SVI derivation
    Pre-fix, `remote_svi_obj = IPv4Address(int(local_svi) + 1)`.
    Three defects hidden behind the outer `except Exception:
    return False` swallow:
      1. Hardcoded IPv4 — dual-stack overlay with v6 SVI raised
         IPv4Address(int) construction error → silent False return
         → ARP+FDB never installed.
      2. No bounds check — local SVI at `.255` produced `.256`
         which IPv4Address rejects.
      3. Point-to-point assumption — 3-VTEP fabric with two remote
         peers still only derived one candidate.
    Fix: `ipaddress.ip_address` (family-aware) + explicit overflow
    check per-family max + optional `remote_peer_svi_ips` config
    map for explicit peer→SVI mapping. Multi-candidate list is
    logged for future extension; current shape returns the first
    candidate to preserve backward-compat.

A6 — the address on veth<vni> is gone: tests/test_vxlan_evpn.py
"""
from __future__ import annotations

import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))


def _vxlan_src():
    return (_REPO / "utils" / "vxlan.py").read_text()


def test_all_markers_present():
    src = _vxlan_src()
    assert "v0.5.363 (audit vxlan-remote-svi-derive-v4-only, A4)" in src


# --- A4: family-aware remote SVI derivation ---


def test_A4_uses_ip_address_not_ipv4address():
    """The pre-fix `ipaddress.IPv4Address(int(local_svi) + 1)`
    line must be gone. Post-fix must use the family-aware
    `ipaddress.ip_address(...)` for local SVI parsing."""
    src = _vxlan_src()
    marker_idx = src.index("v0.5.363 (audit vxlan-remote-svi-derive-v4-only, A4)")
    body = src[marker_idx:marker_idx + 4000]
    # Strip comment lines so the fix's own docstring/context
    # references to the buggy form don't false-positive.
    _code_only = "\n".join(
        _l for _l in body.splitlines()
        if not _l.lstrip().startswith("#")
    )
    assert "ipaddress.ip_address(local_svi_ip_str)" in _code_only
    # The family-appropriate max is picked at runtime via a
    # `local_svi_obj.version == 4` branch (v6 implicit else).
    assert "local_svi_obj.version == 4" in _code_only


def test_A4_explicit_peer_svi_map_honored_first():
    """The fix must honor an operator-supplied
    `remote_peer_svi_ips` dict on `config` BEFORE falling into
    the +1 derivation. That's the escape hatch for multi-VTEP
    fabrics where `+1` is ambiguous."""
    src = _vxlan_src()
    marker_idx = src.index("v0.5.363 (audit vxlan-remote-svi-derive-v4-only, A4)")
    body = src[marker_idx:marker_idx + 4000]
    assert 'config.get("remote_peer_svi_ips")' in body


def test_A4_overflow_bounded_per_family():
    """`+1` on `.255` (v4 max) or `ffff:...` (v6 max) must not
    raise IPv4Address/IPv6Address; instead return False with a
    diagnostic warning."""
    src = _vxlan_src()
    marker_idx = src.index("v0.5.363 (audit vxlan-remote-svi-derive-v4-only, A4)")
    body = src[marker_idx:marker_idx + 4000]
    assert '_max = (' in body
    assert 'IPv4Address("255.255.255.255"' in body
    assert 'ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff' in body
    assert 'if _next_int > _max' in body


def test_A4_no_bare_ipv4address_int_plus_one():
    """The pre-fix `IPv4Address(int(local_svi_obj) + 1)`
    construction MUST be gone as live code. Comment mentions of
    the buggy form for context are fine (strip comment lines)."""
    src = _vxlan_src()
    fn_idx = src.index("configure_vxlan_arp_fdb_from_evpn")
    body = src[fn_idx:]
    _code_only = "\n".join(
        _l for _l in body.splitlines()
        if not _l.lstrip().startswith("#")
    )
    assert "IPv4Address(int(local_svi_obj) + 1)" not in _code_only


# --- Regression guards ---


def test_v0_5_263_ipv6_evpn_path_still_intact():
    """Regression guard so v0.5.263 markers stay in the file."""
    src = _vxlan_src()
    assert "v0.5.263" in src


def test_ast_parses():
    import ast
    ast.parse(_vxlan_src())
