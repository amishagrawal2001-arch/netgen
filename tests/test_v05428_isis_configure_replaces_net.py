"""v0.5.428 review follow-up: a NET / System ID change must actually
reach FRR on a device that already runs IS-IS.

Pre-fix ``_configure_isis_neighbor_locked`` emitted only
``router isis CORE`` / ``net <new NET>``. Nothing removed the NET already
running, so FRR either rejected the new NET (different System ID:
"% Configuration failed ... System ID must not change when defining
additional area addresses" -> configure returned False -> the GUI showed
"HTTP 500 - Failed to configure ISIS") or, for an area-only change,
silently added a second area address. That is exactly how an operator
would fix the colliding default NETs (49.0001.0000.0000.0001.00) that
v0.5.428 is about: edit the System ID, click Apply ISIS Configuration.

Fix locked in here: configure reads the NETs FRR has under this
device's ``router isis CORE[ vrf X]`` block (running config, falling
back to the DB's last-applied ``isis_net`` when it cannot be read) and
emits ``no net <old>`` before ``net <new>`` in the same router block.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

os.environ.setdefault(
    "NETGEN_DB_PATH",
    str(Path(tempfile.gettempdir()) / f"netgen_v05428_isis_cfgnet_{os.getpid()}.db"),
)

OLD = "49.0001.0000.0000.0001.00"
NEW = "49.0001.1921.6800.1002.00"


class _ExecResult:
    def __init__(self, exit_code=0, output=b""):
        self.exit_code = exit_code
        self.output = output


def _hex(net):
    return net.replace(".", "").lower()


class _FakeFrr:
    """Tiny model of isisd's area-address rules, driven by the vtysh
    here-doc configure sends: NETs live per `router isis` instance; a
    `net` whose System ID differs from the existing ones is rejected
    (as FRR does); `no net` removes one."""

    def __init__(self, nets, router="router isis CORE", show_rc=0):
        self.router = router
        self.nets = list(nets)
        self.show_rc = show_rc
        self.heredocs = []

    def running_config(self):
        lines = ["frr version 8.4", "!"]
        if self.nets:
            lines.append(self.router)
            lines.append(" is-type level-2-only")
            lines.extend(f" net {n}" for n in self.nets)
            lines.append("exit")
            lines.append("!")
        # An unrelated instance whose NET must never be touched.
        lines += ["router isis OTHER", " net 49.0002.aaaa.bbbb.cccc.00", "exit", "!"]
        return "\n".join(lines) + "\n"

    def exec_run(self, cmd, *a, **kw):
        if isinstance(cmd, list) and cmd[:2] == ["bash", "-c"]:
            self.heredocs.append(cmd[2])
            return _ExecResult(0, self._apply(cmd[2]).encode())
        if "show running-config" in str(cmd):
            if self.show_rc:
                return _ExecResult(self.show_rc, b"% daemon not reachable")
            return _ExecResult(0, self.running_config().encode())
        return _ExecResult(0, b"")

    def _apply(self, heredoc):
        out = []
        in_router = False
        for line in heredoc.splitlines():
            s = line.strip()
            if s.startswith("router isis "):
                in_router = s == self.router
                continue
            if s == "exit":
                in_router = False
                continue
            if not in_router:
                continue
            if s.startswith("no net "):
                tgt = _hex(s[len("no net "):])
                self.nets = [n for n in self.nets if _hex(n) != tgt]
            elif s.startswith("net "):
                new = s[len("net "):]
                if any(_hex(n) == _hex(new) for n in self.nets):
                    continue
                if self.nets and _hex(self.nets[0])[-14:-2] != _hex(new)[-14:-2]:
                    out.append(
                        "% Configuration failed.\n\nError type: validation\n"
                        "Error description: System ID must not change when "
                        "defining additional area addresses"
                    )
                    continue
                self.nets.append(new)
        return "\n".join(out)


def _configure(frr, area_id, *, device_row=None, vrf_suffix=""):
    from utils import isis

    container = MagicMock()
    container.status = "running"
    container.exec_run.side_effect = frr.exec_run
    mgr = MagicMock()
    mgr._get_container_name.side_effect = (
        lambda device_id, device_name=None, dhcp_mode=None: f"ostg-frr-{device_id}"
    )
    mgr.client.containers.get.return_value = container
    db = MagicMock()
    db.get_device.return_value = device_row or {
        "device_id": "dev-1", "interface": "ens4np0", "vlan": "0",
        "ipv4_address": "10.0.0.1", "ipv6_address": "", "isis_net": OLD,
    }
    with patch("utils.frr_docker.FRRDockerManager", return_value=mgr), \
         patch("utils.device_database.DeviceDatabase", return_value=db), \
         patch("utils.isis._isis_vrf_suffix", return_value=vrf_suffix):
        ok = isis.configure_isis_neighbor(
            "dev-1",
            {"area_id": area_id, "interface": "ens4np0", "level": "Level-2"},
            "d1", ipv4="10.0.0.1", ipv6="",
        )
    return ok


def _router_block(heredoc, router="router isis CORE"):
    lines = heredoc.splitlines()
    start = lines.index(router)
    end = lines.index("exit", start)
    return lines[start + 1:end]


def test_system_id_change_on_running_device_replaces_net():
    frr = _FakeFrr([OLD])
    assert _configure(frr, NEW) is True, frr.heredocs
    assert frr.nets == [NEW]
    block = _router_block(frr.heredocs[-1])
    assert f"no net {OLD}" in block
    assert block.index(f"no net {OLD}") < block.index(f"net {NEW}")


def test_area_change_does_not_leave_a_second_area_address():
    new_area = "49.0002.0000.0000.0001.00"
    frr = _FakeFrr([OLD])
    assert _configure(frr, new_area) is True
    assert frr.nets == [new_area]


def test_all_stale_area_addresses_are_removed():
    extra = "49.0003.0000.0000.0001.00"  # left over from an earlier area edit
    frr = _FakeFrr([OLD, extra])
    assert _configure(frr, NEW) is True
    assert frr.nets == [NEW]
    heredoc = frr.heredocs[-1]
    assert f"no net {OLD}" in heredoc and f"no net {extra}" in heredoc
    assert "49.0002.aaaa.bbbb.cccc.00" not in heredoc  # other instance untouched


def test_unchanged_net_emits_no_removal():
    frr = _FakeFrr([NEW])
    assert _configure(frr, NEW) is True
    assert "no net" not in frr.heredocs[-1]
    assert frr.nets == [NEW]


def test_fresh_device_emits_no_removal():
    frr = _FakeFrr([])
    row = {"device_id": "dev-1", "interface": "ens4np0", "vlan": "0",
           "ipv4_address": "10.0.0.1", "ipv6_address": ""}
    assert _configure(frr, NEW, device_row=row) is True
    assert "no net" not in frr.heredocs[-1]
    assert frr.nets == [NEW]


def test_vrf_scoped_instance_is_matched():
    frr = _FakeFrr([OLD], router="router isis CORE vrf vrf-dev-1")
    assert _configure(frr, NEW, vrf_suffix=" vrf vrf-dev-1") is True
    assert frr.nets == [NEW]
    block = _router_block(frr.heredocs[-1], "router isis CORE vrf vrf-dev-1")
    assert block.index(f"no net {OLD}") < block.index(f"net {NEW}")


def test_unreadable_running_config_falls_back_to_db_isis_net():
    frr = _FakeFrr([OLD], show_rc=1)
    assert _configure(frr, NEW) is True
    assert frr.nets == [NEW]
    assert re.search(rf"^no net {re.escape(OLD)}$", frr.heredocs[-1], re.M)
