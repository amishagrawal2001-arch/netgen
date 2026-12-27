"""v0.5.87 — LLDP parser handles HYBRID list-of-single-key-dicts +
collapsible System Info / Disks / Block Devices + UI polish.

Operator on srv06 (Jun 10 2026):

  "lldp neighbor is still not seen after upgrading to 5.86, and
   provide collapse view for System info, and Disk(mounted),
   Block Devices, also make it more professional look."

The v0.5.86 raw-dump diagnostic (`/api/admin/lldp_raw`) revealed
srv06's lldpd actually emits a THIRD shape neither v0.5.82 nor
v0.5.86 handled:

    "lldp": {
      "interface": [
        {"ens10f0": {"via": "LLDP", "chassis": {...}, "port": {...}}},
        {"ens2f0np0": {"via": "LLDP", "chassis": {...}, "port": {...}}}
      ]
    }

A LIST where each element is a single-key dict whose key is the
iface name. v0.5.86's list branch did `entry.get("name")` which
returned None on all 11 rows → silent (no LLDP) every row.

Fix: when a list element is a single-key dict and the key isn't
a known entry field (name/chassis/port/via/rid/age/ttl), treat
the key as the iface name and the value as the entry.

Plus operator-requested UI changes:

  * The three sub-sections of the System Info card (Host hardware,
    Disks mounted, Block devices) wrapped in native <details>
    elements. Host hardware open by default; Disks + Block
    Devices collapsed.

  * Each summary line carries a one-line meta hint (e.g.
    "64 cores · 252 GiB RAM · Ubuntu" / "3 mounts" / "4 disks,
    14 devices") so the operator can read state without
    expanding.

  * `.collapse` CSS — borderless rotating chevron, hover
    background, no native disclosure triangle. Reads professional.

  * Slight type/spacing tweaks across cards: h2 gets a faint
    bottom border, slate-700 text, -0.1px tracking. Cards get a
    second-layer shadow for depth.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests._admin_page import health, page, run_page


_REPO = Path(__file__).resolve().parents[1]
_SERVER = _REPO / "run_tgen_server.py"


def _src() -> str:
    return _SERVER.read_text()


def _load_helpers():
    src = _src()
    ns = {}
    for m in re.finditer(
        r"^def (_lldp_extract_id_value|_lldp_normalise_chassis|_lldp_normalise_port)\("
        r"[\s\S]+?(?=^def [a-z_]|\Z)",
        src, re.MULTILINE,
    ):
        exec(m.group(0), ns)
    return ns


# ─── LLDP hybrid shape (srv06 actual) ───


def test_every_shape_of_the_lldp_output_is_understood():
    """The shape depends on the version of lldpd, and one neighbour looks
    different from several."""
    import json
    import run_tgen_server as srv
    entry = {"via": "LLDP", "age": "0 day, 00:12:05",
             "chassis": {"switch-1.example.net": {
                 "id": {"type": "mac", "value": "02:00:00:00:00:aa"},
                 "descr": "Example switch", "mgmt-ip": "192.0.2.7"}},
             "port": {"id": {"type": "local", "value": "690"},
                      "descr": "et-0/0/1"}}
    old = {"via": "LLDP", "age": "0 day, 00:12:05",
           "chassis": [{"name": "switch-1.example.net", "descr": "Example switch",
                        "id": "02:00:00:00:00:aa", "mgmt-ip": ["192.0.2.7"]}],
           "port": [{"id": "690", "descr": "et-0/0/1"}]}
    want = {"sys_name": "switch-1.example.net", "sys_descr": "Example switch",
            "chassis_id": "02:00:00:00:00:aa", "port_id": "690",
            "port_descr": "et-0/0/1", "mgmt_ips": ["192.0.2.7"],
            "via": "LLDP", "age": "0 day, 00:12:05"}
    for ifaces in ({"ens2f0": entry, "ens2f1": entry},
                   [{"ens2f0": entry}, {"ens2f1": entry}],
                   [{"name": "ens2f0", **old}, {"name": "ens2f1", **old}]):
        text = json.dumps({"lldp": {"interface": ifaces}})
        assert srv._lldp_neighbors(text) == [("ens2f0", want), ("ens2f1", want)]
    one = {"lldp": [{"interface": [{"name": "ens2f0", **old}]}]}
    assert srv._lldp_neighbors(json.dumps(one)) == [("ens2f0", want)]
    one = {"lldp": {"interface": {"name": "ens2f0", **entry}}}
    assert srv._lldp_neighbors(json.dumps(one)) == [("ens2f0", want)]
    for nobody in ("", "{}", '{"lldp": {}}', '{"lldp": [{}]}'):
        assert srv._lldp_neighbors(nobody) == []


def test_lldp_parser_extracts_juniper_neighbor_from_real_srv06_shape():
    """Round-trip the actual JSON shape we dumped from srv06."""
    ns = _load_helpers()
    SRV06 = {
        "lldp": {
            "interface": [
                {"ens2f0np0": {
                    "via": "LLDP",
                    "chassis": {"ny-q5130-03.englab.juniper.net": {
                        "id": {"type": "mac", "value": "20:ed:47:10:b4:7d"},
                        "descr": "Juniper Networks qfx5130",
                        "mgmt-ip": "10.83.6.63",
                    }},
                    "port": {
                        "id": {"type": "local", "value": "690"},
                        "descr": "et-0/0/29:1",
                    },
                }},
            ]
        }
    }
    # Mirror what _refresh_lldp_cache's walker does.
    pairs = []
    outer = SRV06["lldp"]
    ifaces = outer.get("interface", outer)
    _entry_keys = {"name", "chassis", "port", "via",
                   "rid", "age", "ttl"}
    if isinstance(ifaces, list):
        for entry in ifaces:
            if (isinstance(entry, dict) and len(entry) == 1
                    and next(iter(entry.keys())) not in _entry_keys
                    and isinstance(next(iter(entry.values())), dict)):
                _n, _e = next(iter(entry.items()))
                pairs.append((_n, _e))
    assert len(pairs) == 1
    name, entry = pairs[0]
    assert name == "ens2f0np0"
    chassis = ns["_lldp_normalise_chassis"](entry["chassis"])
    port = ns["_lldp_normalise_port"](entry["port"])
    assert chassis["sys_name"] == "ny-q5130-03.englab.juniper.net"
    assert chassis["id"] == "20:ed:47:10:b4:7d"
    assert chassis["mgmt_ips"] == ["10.83.6.63"]
    assert port["id"] == "690"
    assert port["descr"] == "et-0/0/29:1"


# ─── Collapsibles ───


def test_admin_html_uses_details_collapse_for_three_sections():
    """Long lists are in sections that start closed."""
    html = page()
    for section in ("card-system-info", "card-mounts", "card-blockdev"):
        assert f'<details class="collapse" id="{section}">' in html


def test_collapse_css_styles_defined():
    """The browser's own triangle shows that a section opens."""
    html = page()
    assert "details.collapse > summary { cursor: pointer;" in html
    assert "::-webkit-details-marker" not in html


def test_admin_js_populates_summary_meta():
    """A closed section already tells the most important part."""
    out = run_page("""
        return [t.text('#p-sys-summary'), t.text('#p-sys-disks-meta'), t.text('#p-sys-blockdev-meta')];
    """, health_answer=health(disk={
        "mounts": [{"mountpoint": "/", "device": "/dev/sda1", "fstype": "ext4",
                    "total_mb": 1000, "free_mb": 500, "used_pct": 50}],
        "block_devices": [
            {"name": "sda", "parent": None, "type": "disk", "size_bytes": 1},
            {"name": "sda1", "parent": "sda", "type": "part",
             "size_bytes": 1}]}))
    assert out == ["96 cores, 64 GB memory, Ubuntu 24.04", "1", "1 drive"]


# ─── Professional polish ───


def test_pyproject_version_at_least_0587():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 87)
