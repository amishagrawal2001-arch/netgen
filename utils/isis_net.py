"""ISIS Network Entity Title (NET) validation (v0.2.86).

Per RFC 1195 + ISO 8348, an ISIS NET is an OSI network address with
this shape:

    AFI (1 byte)  +  Area ID (1-13 bytes)  +  System ID (6 bytes)  +  NSEL (1 byte)

Total: 8-20 bytes. The NSEL byte (last byte) MUST be 0x00 for IS-IS
proper (a non-zero NSEL would indicate an OSI NSAP for a transport
service, not the routing protocol itself).

The dotted-hex display convention varies by vendor but typically
groups by 2 hex chars (1 byte) on the AFI + NSEL boundaries and
4 hex chars (2 bytes) in the middle:

    49.0001.0000.0000.0001.00          ← 10-byte NET (most common)
    49.0001.0002.0000.0000.0000.0001.00 ← 14-byte NET (longer area)

Our validator accepts any number of dots (it strips them before
counting bytes), so a paste from a router config in either grouping
style works.

Pure function — no Qt, no I/O. Easy to unit-test exhaustively.
"""

from __future__ import annotations

import re
from typing import Optional


_HEX_ONLY = re.compile(r"^[0-9A-Fa-f]+$")


def validate_isis_net(
    net_id: str,
    *,
    allow_short_area: bool = False,
) -> Optional[str]:
    """Return ``None`` if ``net_id`` is a valid ISIS NET, or a short
    human-readable reason string explaining why not.

    With ``allow_short_area=True`` the Add Device dialog's "AFI.Area"
    shortcut (e.g. ``"49.0001"``) is accepted — that dialog pads
    short input to a full 10-byte NET at submit time. The inline-edit
    path expects a full NET, so it leaves the default off.

    The check is bytewise: dots are stripped, the hex content is
    required to be all-hex-digits and an even number of chars, total
    byte length must be in [8, 20], and the last byte must be ``00``
    (NSEL — ISIS requires zero per RFC 1195 §3.1).
    """
    if net_id is None or not str(net_id).strip():
        return "NET is empty"
    raw = str(net_id).strip()

    # Strip dots — operators paste in either Cisco's 4-char-group form
    # or Juniper's nibble form; we don't care which.
    hex_part = raw.replace(".", "")
    if not hex_part:
        return "NET is just dots — no hex content"

    # Hex-only check.
    if not _HEX_ONLY.match(hex_part):
        # Find the first non-hex char to make the error actionable.
        for i, ch in enumerate(hex_part):
            if ch not in "0123456789ABCDEFabcdef":
                return (f"non-hex character {ch!r} at position "
                        f"{i + 1} of {raw!r}")
        return f"non-hex characters in {raw!r}"

    # Even number of hex chars (bytes don't split).
    if len(hex_part) % 2 != 0:
        return (f"odd hex-character count ({len(hex_part)}) in "
                f"{raw!r} — each byte is 2 hex chars")
    byte_len = len(hex_part) // 2

    # Short-area shortcut: the Add Device dialog allows "AFI.Area"
    # (1 byte AFI + 1-13 bytes area = 2-14 bytes total) and pads to a
    # full NET on submit. Min 2 bytes (1-byte AFI + 1-byte area), max
    # 14 bytes (1-byte AFI + 13-byte area). Anything in that range
    # bypasses the NSEL check.
    if allow_short_area:
        if 2 <= byte_len <= 14:
            return None  # short form OK
        # Otherwise fall through to the full-NET check.

    # Full NET: 8-20 bytes total (AFI=1 + Area=1-13 + SysID=6 + NSEL=1).
    if byte_len < 8:
        return (f"NET too short: {byte_len} bytes (minimum 8 — "
                f"AFI+Area(1+)+SysID(6)+NSEL)")
    if byte_len > 20:
        return (f"NET too long: {byte_len} bytes (maximum 20 — "
                f"AFI+Area(13)+SysID(6)+NSEL)")

    # NSEL — last byte must be 00 for IS-IS routing protocol per
    # RFC 1195 §3.1. A non-zero NSEL is an OSI NSAP for a transport
    # service (e.g. CLNS), not the routing protocol.
    nsel = hex_part[-2:].upper()
    if nsel != "00":
        return (f"NSEL must be 00 for IS-IS (got {nsel}); a non-zero "
                f"NSEL indicates an OSI transport service, not the "
                f"routing protocol")

    return None


def is_short_area_form(net_id: str) -> bool:
    """Helper for callers that want to know whether the user gave
    short "AFI.Area" form (which the Add Device dialog then pads
    to a full NET) vs the full NET. Doesn't validate — just classifies.
    Pure function."""
    if not net_id:
        return False
    hex_part = str(net_id).strip().replace(".", "")
    if not hex_part or len(hex_part) % 2 != 0:
        return False
    return (len(hex_part) // 2) <= 7  # less than the 8-byte full-NET minimum


# ─────────────────────────────────────────────────────────────────────
# v0.5.428: System ID <-> NET helpers.
#
# Pre-fix the System ID never reached FRR: the server emitted only
# `net {area_id}` and stored `system_id` in the DB alone, and the Add
# Device dialog padded a short area with a FIXED `.0000.0000.0001.00`
# so every default device got the same NET. These helpers are the
# single place that splits / composes NETs; all pure functions.
# ─────────────────────────────────────────────────────────────────────

_SYSTEM_ID_RE = re.compile(r"^[0-9A-Fa-f]{4}\.[0-9A-Fa-f]{4}\.[0-9A-Fa-f]{4}$")


def is_valid_system_id(system_id) -> bool:
    """True for a dotted 6-byte System ID such as ``1921.6800.1001``."""
    if system_id is None:
        return False
    return bool(_SYSTEM_ID_RE.match(str(system_id).strip()))


def _format_system_id(hex12: str) -> str:
    return f"{hex12[0:4]}.{hex12[4:8]}.{hex12[8:12]}"


def _format_net_hex(hex_part: str) -> str:
    """Canonical dotted NET from bare hex: AFI byte, then 4-hex groups.

    FRR's NET parser wants a dot after the AFI and then every 5
    characters (``49.0001.0000.0000.0001.00``), so an area with an odd
    number of bytes re-groups across the System ID rather than gluing
    ``area.sysid.00`` together (which FRR would reject)."""
    rest = hex_part[2:]
    groups = [rest[i:i + 4] for i in range(0, len(rest), 4)]
    return ".".join([hex_part[:2]] + groups)


def _is_short_area(value) -> bool:
    return (
        bool(value)
        and is_short_area_form(value)
        and validate_isis_net(value, allow_short_area=True) is None
    )


def system_id_from_net(net_id) -> Optional[str]:
    """System ID embedded in a valid full NET (6 bytes before NSEL)."""
    if validate_isis_net(net_id) is not None:
        return None
    hex_part = str(net_id).strip().replace(".", "")
    return _format_system_id(hex_part[-14:-2])


def _area_hex(area_or_net) -> Optional[str]:
    """AFI+Area hex of a valid full NET, or of a short ``AFI.Area``."""
    if area_or_net is None:
        return None
    raw = str(area_or_net).strip()
    if validate_isis_net(raw) is None:
        return raw.replace(".", "")[:-14]
    if _is_short_area(raw):
        return raw.replace(".", "")
    return None


def isis_net_area(area_or_net) -> Optional[str]:
    """Dotted AFI+Area of a valid full NET or a short ``AFI.Area``
    (``49.0001.1921.6800.1001.00`` -> ``49.0001``). None if invalid."""
    area_hex = _area_hex(area_or_net)
    return _format_net_hex(area_hex) if area_hex else None


def compose_isis_net(area, system_id) -> Optional[str]:
    """Build a full NET from a short ``AFI.Area`` and a System ID.
    Returns None when either part is invalid."""
    if not _is_short_area(area) or not is_valid_system_id(system_id):
        return None
    area_hex = str(area).strip().replace(".", "")
    sid_hex = str(system_id).strip().replace(".", "")
    return _format_net_hex(area_hex + sid_hex + "00")


def replace_net_system_id(area_or_net, system_id) -> Optional[str]:
    """Keep the AFI+Area of ``area_or_net`` (a full NET or a short
    area) and put ``system_id`` in. Returns None when either part is
    invalid -- callers then leave the existing NET alone."""
    area_hex = _area_hex(area_or_net)
    if not area_hex or not is_valid_system_id(system_id):
        return None
    sid_hex = str(system_id).strip().replace(".", "")
    return _format_net_hex(area_hex + sid_hex + "00")


def system_id_from_ipv4(ipv4) -> Optional[str]:
    """``192.168.1.1`` -> ``1921.6800.1001`` (each octet zero-padded to
    3 digits, regrouped by 4 -- the common router-id convention)."""
    if not ipv4:
        return None
    octets = str(ipv4).strip().split("/")[0].split(".")
    if len(octets) != 4:
        return None
    try:
        values = [int(o) for o in octets]
    except ValueError:
        return None
    if any(v < 0 or v > 255 for v in values):
        return None
    return _format_system_id("".join(f"{v:03d}" for v in values))


def system_id_from_mac(mac) -> Optional[str]:
    """``aa:bb:cc:dd:ee:ff`` -> ``aabb.ccdd.eeff``."""
    if not mac:
        return None
    hex_part = re.sub(r"[:.\-]", "", str(mac).strip())
    if len(hex_part) != 12 or not _HEX_ONLY.match(hex_part):
        return None
    return _format_system_id(hex_part)


def derive_isis_system_id(loopback_ipv4="", ipv4="", mac="", taken=()) -> Optional[str]:
    """Per-device System ID from the device's own addresses: loopback
    IPv4 first (router-id convention), then interface IPv4, then MAC.
    The first candidate not already in ``taken`` wins; when all are
    taken the first candidate is returned. None if nothing usable."""
    taken_norm = {str(t).upper() for t in (taken or ()) if t}
    candidates = [
        c for c in (
            system_id_from_ipv4(loopback_ipv4),
            system_id_from_ipv4(ipv4),
            system_id_from_mac(mac),
        ) if c
    ]
    for cand in candidates:
        if cand.upper() not in taken_norm:
            return cand
    return candidates[0] if candidates else None


def rederive_isis_system_id(isis_config, *, loopback_ipv4="", ipv4="", mac="", taken=()):
    """Copy of ``isis_config`` whose System ID (and the NET's System ID
    part) is re-derived from this device's own addresses. Used by the
    multi-device Add path, which otherwise copies device 1's
    auto-assigned System ID onto every device. Returns the config
    unchanged (as a copy) when nothing usable can be derived."""
    cfg = dict(isis_config or {})
    sid = derive_isis_system_id(loopback_ipv4, ipv4, mac, taken)
    net = replace_net_system_id(cfg.get("area_id"), sid) if sid else None
    if net:
        cfg["area_id"] = net
        cfg["system_id"] = sid
    return cfg
