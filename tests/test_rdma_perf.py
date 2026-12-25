"""Tests for utils/rdma_perf.py — v0.3.12.

Mocks all OS interactions (sysfs reads, shutil.which, subprocess.Popen)
so the suite runs on macOS / Linux without RDMA hardware or rdma-core.
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from unittest import mock
from unittest.mock import patch

import pytest

from utils import rdma_perf


# ─────────────────────────────────────────── argv builder

def test_build_perftest_cmd_server_minimal():
    cmd = rdma_perf._build_perftest_cmd(
        "/usr/bin/ib_send_bw", "server", "send_bw", 18515, {},
    )
    assert cmd[0] == "/usr/bin/ib_send_bw"
    assert "-p" in cmd and cmd[cmd.index("-p") + 1] == "18515"
    assert "-i" in cmd and cmd[cmd.index("-i") + 1] == "1"
    # No peer addr on server side
    assert all(not c.startswith("10.") for c in cmd[-3:])


def test_build_perftest_cmd_client_full_opts():
    opts = {
        "device": "mlx5_1", "ib_port": 2, "gid_index": 3,
        "msg_size": 65536, "qp_count": 4, "duration": 60,
        "mtu": 5, "tx_depth": 256, "rx_depth": 256,
        "bidirectional": True, "use_event": True, "inline": 0,
        "cq_mod": 64, "cpu_util": True, "report_gbits": True,
        "peer_addr": "10.0.0.99",
    }
    cmd = rdma_perf._build_perftest_cmd(
        "/usr/bin/ib_write_bw", "client", "write_bw", 18999, opts,
    )
    # Verify presence of every flag we set
    assert "-d" in cmd and cmd[cmd.index("-d") + 1] == "mlx5_1"
    assert "-i" in cmd and cmd[cmd.index("-i") + 1] == "2"
    assert "-x" in cmd and cmd[cmd.index("-x") + 1] == "3"
    assert "-s" in cmd and cmd[cmd.index("-s") + 1] == "65536"
    assert "-q" in cmd and cmd[cmd.index("-q") + 1] == "4"
    assert "-D" in cmd and cmd[cmd.index("-D") + 1] == "60"
    # perftest takes bytes; 5 is the code of the windows for 4096.
    assert "-m" in cmd and cmd[cmd.index("-m") + 1] == "4096"
    assert "-t" in cmd and cmd[cmd.index("-t") + 1] == "256"
    assert cmd[cmd.index("--rx-depth") + 1] == "256"
    assert "-b" in cmd  # bidirectional, valid for _bw
    assert "-e" in cmd
    assert "--cpu_util" in cmd
    assert "--report_gbits" in cmd
    # Client → peer addr is the last positional arg.
    assert cmd[-1] == "10.0.0.99"


def test_build_perftest_cmd_lat_rejects_bidirectional_flag():
    """Bidirectional is meaningless for *_lat — the builder must not
    pass -b even if the operator ticked the box."""
    cmd = rdma_perf._build_perftest_cmd(
        "/usr/bin/ib_send_lat", "client", "send_lat", 18000,
        {"peer_addr": "10.0.0.2", "bidirectional": True},
    )
    assert "-b" not in cmd


def test_build_perftest_cmd_duration_over_iterations():
    """When both are set, duration wins (perftest rejects both together)."""
    cmd = rdma_perf._build_perftest_cmd(
        "/usr/bin/ib_send_bw", "server", "send_bw", 18000,
        {"duration": 30, "iterations": 1000},
    )
    assert "-D" in cmd
    assert "-n" not in cmd


# ─────────────────────────────────────────── validation

def test_start_perftest_rejects_bad_role():
    r = rdma_perf.start_perftest("observer", "send_bw", {})
    assert r["status"] == "error"
    assert "role" in r["error"]


def test_start_perftest_rejects_bad_test():
    r = rdma_perf.start_perftest("server", "send_potato", {})
    assert r["status"] == "error"
    assert "test must be one of" in r["error"]


def test_start_perftest_client_requires_peer_addr():
    r = rdma_perf.start_perftest("client", "send_bw", {"device": "mlx5_0"})
    assert r["status"] == "error"
    assert "peer_addr" in r["error"]


def test_start_perftest_surfaces_missing_install():
    """When perftest is not installed, start returns an actionable error
    instead of crashing on shutil.which → None."""
    with patch("utils.rdma_perf.perftest_installed",
               return_value={"installed": False, "tools": {}, "version": None}):
        r = rdma_perf.start_perftest("client", "send_bw",
                                     {"peer_addr": "10.0.0.2"})
    assert r["status"] == "error"
    assert "perftest not installed" in r["error"]


# ─────────────────────────────────────────── perftest_installed probe

def test_perftest_installed_all_missing(monkeypatch):
    monkeypatch.setattr(rdma_perf.shutil, "which", lambda _: None)
    out = rdma_perf.perftest_installed()
    assert out["installed"] is False
    assert all(v is None for v in out["tools"].values())
    assert out["version"] is None


# ─────────────────────────────────────────── _parse_active_mtu (v0.3.13 fix)

@pytest.mark.parametrize("raw,expected", [
    # Modern kernel (5.x+) bare IB MTU enum — the format we saw on srv01.
    # The v0.3.12 \d{3,5} regex returned 0 for these and produced "mtu: 0"
    # on every Mellanox NIC in the /api/rdma/devices response.
    ("1",          256),
    ("2",          512),
    ("3",          1024),
    ("4",          2048),
    ("5",          4096),
    # Older kernel "enum: bytes" format (still seen on some out-of-tree drivers).
    ("3: 1024",    1024),
    ("5: 4096",    4096),
    ("4: 2048",    2048),
    # Driver-wrote-bytes-directly variant.
    ("1024",       1024),
    ("4096",       4096),
    # Defensive: perftest-style "[B]" suffix.
    ("4096[B]",    4096),
    # Whitespace / newlines (sysfs reads strip but defend anyway).
    ("  3\n",      1024),
    # Unparseable / empty.
    ("",           0),
    (None,         0),
    ("foo",        0),
    # Bare-enum out of range (vendor-specific) — pick from candidates fallback.
    ("9",          0),
])
def test_parse_active_mtu(raw, expected):
    assert rdma_perf._parse_active_mtu(raw) == expected


# ─────────────────────────────────────────── _extract_version_from_blob

@pytest.mark.parametrize("blob,expected", [
    # Apt/dpkg-style version strings on older perftest builds.
    ("perftest 6.2-1\n",                "6.2-1"),
    ("perftest-6.10\n",                 "6.10"),
    ("Perftest version 6.2.0",          "6.2.0"),
    # Bare-version forks.
    ("\n6.10\n",                        "6.10"),
    ("6.2-1",                           "6.2-1"),
    # No version present (the case observed on srv01 — perftest --version
    # output empty / unhelpful, drives the dpkg/rpm fallbacks).
    ("",                                None),
    ("usage: ib_send_bw ...",           None),
])
def test_extract_version_from_blob(blob, expected):
    assert rdma_perf._extract_version_from_blob(blob) == expected


def test_probe_perftest_version_falls_through_to_dpkg(monkeypatch):
    """When perftest --version returns nothing useful (observed on srv01's
    perftest build), the dpkg/rpm/apk fallback chain must kick in. Pin
    the order so a regression doesn't silently break version display."""
    tools = {"send_bw": "/usr/bin/ib_send_bw"}

    # All perftest --version / -V calls return empty banner.
    def fake_run(cmd, **kw):
        class R:
            stdout = ""
            stderr = ""
            returncode = 0
        # dpkg -s perftest → simulate a successful Debian lookup.
        if cmd[:2] == ["dpkg", "-s"] and cmd[2] == "perftest":
            R.stdout = (
                "Package: perftest\n"
                "Status: install ok installed\n"
                "Priority: optional\n"
                "Version: 24.04.0-0.41\n"
                "Architecture: amd64\n"
            )
        return R()
    monkeypatch.setattr(rdma_perf.subprocess, "run", fake_run)

    v = rdma_perf._probe_perftest_version(tools)
    assert v == "24.04.0-0.41"


# ─────────────────────────────────────────── _parse_ibv_devinfo (v0.3.15)

_IBV_DEVINFO_SAMPLE = """hca_id: mlx5_0
        transport:                      InfiniBand (0)
        fw_ver:                         28.36.1010
        node_guid:                      8c91:3a03:0045:2f92
        sys_image_guid:                 8c91:3a03:0045:2f92
        vendor_id:                      0x02c9
        vendor_part_id:                 4129
        hw_ver:                         0x0
        board_id:                       MT_0000000838
        phys_port_cnt:                  1
        max_mr_size:                    0xffffffffffffffff
        page_size_cap:                  0xfffffffffffff000
        max_qp:                         262144
        max_qp_wr:                      32768
        device_cap_flags:               0x00121c36
        max_sge:                        30
        max_sge_rd:                     30
        max_cq:                         16777216
        max_cqe:                        4194303
        max_mr:                         16777216
        max_pd:                         8388608
        atomic_cap:                     ATOMIC_HCA (1)
"""


def test_parse_ibv_devinfo_extracts_caps():
    out = rdma_perf._parse_ibv_devinfo(_IBV_DEVINFO_SAMPLE)
    assert out["max_qp"] == 262144
    assert out["max_qp_wr"] == 32768
    assert out["max_cq"] == 16777216
    assert out["max_cqe"] == 4194303
    assert out["max_mr"] == 16777216
    assert out["max_pd"] == 8388608
    assert out["max_sge"] == 30


def test_parse_ibv_devinfo_ignores_hex_bitfields():
    """max_mr_size + page_size_cap are 0x... bitfields, not counts —
    parser must skip them rather than mis-interpret as ints."""
    out = rdma_perf._parse_ibv_devinfo(_IBV_DEVINFO_SAMPLE)
    # These keys are NOT in the extraction list at all
    assert "max_mr_size" not in out
    assert "page_size_cap" not in out


def test_parse_ibv_devinfo_handles_decorated_values():
    """Some libibverbs builds tag values with '(decoration)' — strip."""
    blob = "        max_qp:                         262144 (special)"
    out = rdma_perf._parse_ibv_devinfo(blob)
    assert out["max_qp"] == 262144


def test_parse_ibv_devinfo_empty_returns_all_none():
    out = rdma_perf._parse_ibv_devinfo("")
    assert all(v is None for v in out.values())
    out = rdma_perf._parse_ibv_devinfo(None)  # type: ignore
    assert all(v is None for v in out.values())


def test_parse_ibv_devinfo_missing_fields_stay_none():
    """Only max_qp present in blob → other fields stay None, not 0."""
    blob = "        max_qp:                         100\n"
    out = rdma_perf._parse_ibv_devinfo(blob)
    assert out["max_qp"] == 100
    assert out["max_qp_wr"] is None
    assert out["max_cq"] is None
    assert out["max_mr"] is None


def test_query_ibv_devinfo_graceful_when_binary_missing(monkeypatch):
    """ibv_devinfo isn't installed on macOS / minimal containers —
    must return all-None instead of raising."""
    monkeypatch.setattr(rdma_perf.shutil, "which", lambda _: None)
    out = rdma_perf._query_ibv_devinfo("mlx5_0")
    assert all(v is None for v in out.values())


def test_query_ibv_devinfo_graceful_when_empty_device_name():
    out = rdma_perf._query_ibv_devinfo("")
    assert all(v is None for v in out.values())


def test_query_ibv_devinfo_graceful_when_subprocess_raises(monkeypatch):
    """ibv_devinfo can hang on broken HCAs — subprocess timeout
    must NOT propagate."""
    monkeypatch.setattr(rdma_perf.shutil, "which",
                        lambda _: "/usr/bin/ibv_devinfo")

    def boom(*args, **kw):
        raise subprocess.TimeoutExpired(cmd="ibv_devinfo", timeout=5)
    monkeypatch.setattr(rdma_perf.subprocess, "run", boom)
    out = rdma_perf._query_ibv_devinfo("mlx5_0")
    assert all(v is None for v in out.values())


def test_query_ibv_devinfo_parses_partial_output_on_nonzero_rc(monkeypatch):
    """Even on rc != 0, partial stdout should be parsed — some HCA
    failure modes still print useful fields before failing a probe."""
    monkeypatch.setattr(rdma_perf.shutil, "which",
                        lambda _: "/usr/bin/ibv_devinfo")

    class FakeRes:
        returncode = 1
        stdout = "        max_qp:                         42\n"
        stderr = ""
    monkeypatch.setattr(rdma_perf.subprocess, "run",
                        lambda *a, **kw: FakeRes())
    out = rdma_perf._query_ibv_devinfo("mlx5_0")
    assert out["max_qp"] == 42


def test_list_rdma_devices_includes_max_qp_when_ibv_devinfo_available(
    tmp_path, monkeypatch,
):
    """End-to-end: synthetic sysfs + mocked ibv_devinfo →
    list_rdma_devices populates max_qp etc. on the RdmaDevice
    dataclass."""
    fake_root = tmp_path / "infiniband"
    fake_root.mkdir()
    dev = fake_root / "mlx5_99"
    dev.mkdir()
    (dev / "board_id").write_text("MT_TEST\n")
    (dev / "fw_ver").write_text("99.99\n")
    (dev / "node_guid").write_text("0000:0000:0000:0001\n")
    port = dev / "ports" / "1"
    port.mkdir(parents=True)
    (port / "state").write_text("4: ACTIVE\n")
    (port / "phys_state").write_text("5: LinkUp\n")
    (port / "link_layer").write_text("Ethernet\n")
    (port / "rate").write_text("400 Gb/sec\n")
    (port / "active_mtu").write_text("5\n")
    (port / "lid").write_text("0x0\n")
    (port / "gids").mkdir()

    monkeypatch.setattr(rdma_perf, "_IB_SYSFS_ROOT", str(fake_root))
    monkeypatch.setattr(rdma_perf, "_query_ibv_devinfo",
                        lambda _name: {
                            "max_qp": 262144,
                            "max_qp_wr": 32768,
                            "max_cq": 16777216,
                            "max_cqe": 4194303,
                            "max_mr": 16777216,
                            "max_pd": 8388608,
                            "max_sge": 30,
                        })
    devs = rdma_perf.list_rdma_devices()
    assert len(devs) == 1
    d = devs[0]
    assert d.name == "mlx5_99"
    assert d.max_qp == 262144
    assert d.max_qp_wr == 32768
    assert d.max_cq == 16777216
    assert d.max_pd == 8388608


def test_list_net_ifaces_picks_up_attached_netdevs(tmp_path, monkeypatch):
    """Synth /sys/class/infiniband/<dev>/device/net/<ifname> and
    verify _list_net_ifaces walks it correctly.

    v0.3.16+: operator-visible field used to label the device combo
    in Tools → RDMA → Blast a RDMA Flow. Without this, operators
    saw abstract `mlx5_N` IDs and had to manually cross-reference
    each HCA against `ip link` to know which port carries their
    test traffic. Surfaces the netdev names like `enp4s0f0np0` so
    the combo label reads `mlx5_0 [..., iface=enp4s0f0np0]`."""
    fake_root = tmp_path / "infiniband"
    fake_root.mkdir()
    dev = fake_root / "mlx5_test"
    dev.mkdir()
    # The lookup walks <dev>/device/net/
    net_dir = dev / "device" / "net"
    net_dir.mkdir(parents=True)
    (net_dir / "enp4s0f0np0").mkdir()
    (net_dir / "enp4s0f1np1").mkdir()

    monkeypatch.setattr(rdma_perf, "_IB_SYSFS_ROOT", str(fake_root))
    out = rdma_perf._list_net_ifaces("mlx5_test")
    assert out == ["enp4s0f0np0", "enp4s0f1np1"], (
        f"expected both netdevs in sorted order, got {out}"
    )


def test_list_net_ifaces_returns_empty_when_dir_missing(tmp_path, monkeypatch):
    """Containerised /sys mount often strips /device. Helper must
    return [] rather than crash so the rest of list_rdma_devices
    can continue."""
    fake_root = tmp_path / "infiniband"
    fake_root.mkdir()
    (fake_root / "mlx5_test").mkdir()
    monkeypatch.setattr(rdma_perf, "_IB_SYSFS_ROOT", str(fake_root))
    assert rdma_perf._list_net_ifaces("mlx5_test") == []


def test_list_net_ifaces_filters_hidden_entries(tmp_path, monkeypatch):
    """Defensive: skip dotfiles. None expected in real sysfs but
    keeps the helper robust against unusual mount overlays."""
    fake_root = tmp_path / "infiniband"
    fake_root.mkdir()
    net_dir = fake_root / "mlx5_test" / "device" / "net"
    net_dir.mkdir(parents=True)
    (net_dir / ".hidden").mkdir()
    (net_dir / "real_iface").mkdir()
    monkeypatch.setattr(rdma_perf, "_IB_SYSFS_ROOT", str(fake_root))
    assert rdma_perf._list_net_ifaces("mlx5_test") == ["real_iface"]


def test_rdma_device_dataclass_has_net_ifaces_field():
    """The RdmaDevice dataclass must carry net_ifaces so the field
    survives the dataclass.asdict() serialisation that
    /api/rdma/devices uses."""
    from dataclasses import fields
    field_names = {f.name for f in fields(rdma_perf.RdmaDevice)}
    assert "net_ifaces" in field_names, (
        "RdmaDevice missing net_ifaces field — the API response "
        "won't include kernel netdev names and the dialog combo "
        "label can't surface them."
    )


def test_list_rdma_devices_includes_net_ifaces_end_to_end(tmp_path, monkeypatch):
    """End-to-end: synth a full sysfs HCA + monkeypatch ibv_devinfo
    + verify the RdmaDevice constructor lands net_ifaces correctly."""
    fake_root = tmp_path / "infiniband"
    fake_root.mkdir()
    dev = fake_root / "mlx5_99"
    dev.mkdir()
    (dev / "board_id").write_text("MT_TEST\n")
    (dev / "fw_ver").write_text("99.99\n")
    (dev / "node_guid").write_text("0:0:0:1\n")
    port = dev / "ports" / "1"
    port.mkdir(parents=True)
    (port / "state").write_text("4: ACTIVE\n")
    (port / "phys_state").write_text("5: LinkUp\n")
    (port / "link_layer").write_text("Ethernet\n")
    (port / "rate").write_text("400 Gb/sec\n")
    (port / "active_mtu").write_text("5\n")
    (port / "lid").write_text("0x0\n")
    (port / "gids").mkdir()
    # The new piece: /device/net/<ifname>
    (dev / "device" / "net" / "enp4s0f0np0").mkdir(parents=True)

    monkeypatch.setattr(rdma_perf, "_IB_SYSFS_ROOT", str(fake_root))
    monkeypatch.setattr(rdma_perf, "_query_ibv_devinfo",
                        lambda _: {k: None for k in rdma_perf._IBV_DEVINFO_INT_FIELDS})

    devs = rdma_perf.list_rdma_devices()
    assert len(devs) == 1
    assert devs[0].net_ifaces == ["enp4s0f0np0"], (
        f"expected ['enp4s0f0np0'], got {devs[0].net_ifaces}"
    )


def test_list_rdma_devices_max_qp_stays_none_when_ibv_devinfo_missing(
    tmp_path, monkeypatch,
):
    """ibv_devinfo binary missing → max_qp etc. land as None;
    device list still returns successfully."""
    fake_root = tmp_path / "infiniband"
    fake_root.mkdir()
    dev = fake_root / "mlx5_99"
    dev.mkdir()
    (dev / "board_id").write_text("MT_TEST\n")
    (dev / "ports" / "1").mkdir(parents=True)

    monkeypatch.setattr(rdma_perf, "_IB_SYSFS_ROOT", str(fake_root))
    monkeypatch.setattr(rdma_perf.shutil, "which", lambda _: None)

    devs = rdma_perf.list_rdma_devices()
    assert len(devs) == 1
    assert devs[0].max_qp is None
    assert devs[0].max_cq is None


# ─────────────────────────────────────────── continue (perftest version fall-through)

def test_probe_perftest_version_returns_none_when_all_probes_fail(monkeypatch):
    """No --version, no dpkg, no rpm, no apk → return None (don't error;
    the GUI should render 'perftest installed' without a version suffix)."""
    tools = {"send_bw": "/usr/bin/ib_send_bw"}

    def fake_run(cmd, **kw):
        class R:
            stdout = ""
            stderr = ""
            returncode = 1  # all probes fail
        return R()
    monkeypatch.setattr(rdma_perf.subprocess, "run", fake_run)

    assert rdma_perf._probe_perftest_version(tools) is None


def test_perftest_installed_partial(monkeypatch):
    """Some tools present, some not — installed=True, version probed."""
    def fake_which(name):
        return f"/usr/bin/{name}" if name in ("ib_send_bw", "ib_write_bw") else None
    monkeypatch.setattr(rdma_perf.shutil, "which", fake_which)

    def fake_run(*a, **kw):
        class FakeRes:
            stdout = "perftest 6.2-1\n"
            stderr = ""
        return FakeRes()
    monkeypatch.setattr(rdma_perf.subprocess, "run", fake_run)

    out = rdma_perf.perftest_installed()
    assert out["installed"] is True
    assert out["tools"]["send_bw"] == "/usr/bin/ib_send_bw"
    assert out["tools"]["read_lat"] is None
    assert out["version"] == "6.2-1"


# ─────────────────────────────────────────── device discovery

def test_list_rdma_devices_empty_when_no_sysfs():
    """On macOS / containers without /sys/class/infiniband, returns []."""
    with patch("os.path.isdir", return_value=False):
        out = rdma_perf.list_rdma_devices()
    assert out == []


def test_list_rdma_devices_mocked_mellanox(tmp_path, monkeypatch):
    """Synthesize a one-port mlx5_0 under tmp_path and verify parsing."""
    fake_root = tmp_path / "infiniband"
    fake_root.mkdir()
    dev = fake_root / "mlx5_0"
    dev.mkdir()
    (dev / "board_id").write_text("MT_0000000838\n")
    (dev / "fw_ver").write_text("28.36.1010\n")
    (dev / "node_guid").write_text("0x9803:9b03:00d0:1234\n")
    port = dev / "ports" / "1"
    port.mkdir(parents=True)
    (port / "state").write_text("4: ACTIVE\n")
    (port / "phys_state").write_text("5: LinkUp\n")
    (port / "link_layer").write_text("Ethernet\n")
    (port / "rate").write_text("100 Gb/sec (4X EDR)\n")
    (port / "active_mtu").write_text("5: 4096\n")
    (port / "lid").write_text("0x0001\n")
    gids = port / "gids"
    gids.mkdir()
    (gids / "0").write_text("0000:0000:0000:0000:0000:0000:0000:0000\n")
    (gids / "1").write_text("fe80:0000:0000:0000:9803:9bff:fe03:1234\n")
    (gids / "3").write_text("0000:0000:0000:0000:0000:ffff:0a00:0001\n")

    monkeypatch.setattr(rdma_perf, "_IB_SYSFS_ROOT", str(fake_root))
    devs = rdma_perf.list_rdma_devices()
    assert len(devs) == 1
    d = devs[0]
    assert d.name == "mlx5_0"
    assert d.vendor.startswith("MT_")
    assert d.fw_version == "28.36.1010"
    assert len(d.ports) == 1
    p = d.ports[0]
    assert p.port == 1
    assert p.state == "ACTIVE"
    assert p.link_layer == "Ethernet"
    assert p.mtu == 4096
    assert p.lid == 1
    # Zero GID skipped, two valid GIDs picked up.
    assert len(p.gids) == 2


# ─────────────────────────────────────────── reader-thread parsing

class _FakeProc:
    """Minimal subprocess.Popen substitute that feeds lines + waits."""
    def __init__(self, lines, returncode=0):
        self._lines = list(lines)
        self.returncode = returncode
        self._pid = 0
        self.stdout = self  # iter over self yields lines

    def __iter__(self):
        return iter(self._lines)

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


def test_reader_thread_parses_bw_data_row():
    job = rdma_perf.PerftestJob(
        job_id="t1", role="client", test="send_bw", tool="/u/x",
        device="mlx5_0", ib_port=1, listen_port=18515, peer_addr="10.0.0.2",
        cmd=[], pid=1, started_at=time.time(), finished_at=None,
        returncode=None, error=None,
    )
    lines = [
        " local address: LID 0x0001 QPN 0x000014 PSN 0x9b8a5f",
        " remote address: LID 0x0002 QPN 0x000015 PSN 0x88af3c",
        " #bytes     #iterations    BW peak[Gb/sec]    BW average[Gb/sec]   MsgRate[Mpps]",
        " 65536      1000           96.43              96.40                0.18",
        "---------------------------------------------------------------------------------",
    ]
    proc = _FakeProc(lines)
    rdma_perf._reader_thread(job, proc)
    assert job.local_qpn == "0x000014"
    assert job.local_psn == "0x9b8a5f"
    assert job.remote_qpn == "0x000015"
    assert job.final_msg_size_bytes == 65536
    assert job.final_iterations == 1000
    assert job.final_bw_peak_gbps == 96.43
    assert job.final_bw_avg_gbps == 96.40
    assert job.final_msg_rate_mpps == 0.18
    assert job.finished_at is not None
    assert job.returncode == 0


def test_a_peak_that_was_not_measured_is_no_zero():
    """With a duration perftest prints 0.00 as the peak."""
    job = rdma_perf.PerftestJob(
        job_id="t1", role="client", test="send_bw", tool="/u/x",
        device="mlx5_0", ib_port=1, listen_port=18515, peer_addr="10.0.0.2",
        cmd=[], pid=1, started_at=time.time(), finished_at=None,
        returncode=None, error=None,
    )
    rdma_perf._reader_thread(job, _FakeProc([
        " #bytes     #iterations    BW peak[Gb/sec]    BW average[Gb/sec]   MsgRate[Mpps]",
        " 65536      21328            0.00               5.59                0.010665"]))
    assert (job.final_bw_peak_gbps, job.final_bw_avg_gbps) == (None, 5.59)


def test_reader_thread_parses_lat_data_row():
    job = rdma_perf.PerftestJob(
        job_id="t2", role="client", test="send_lat", tool="/u/x",
        device="mlx5_0", ib_port=1, listen_port=18516, peer_addr="10.0.0.2",
        cmd=[], pid=1, started_at=time.time(), finished_at=None,
        returncode=None, error=None,
    )
    lines = [
        " #bytes     #iterations    t_min[usec]   t_max[usec]   t_typical[usec]   t_avg[usec]   t_stdev[usec]   99% percentile[usec]   99.9% percentile[usec]",
        " 2          1000           1.50          15.20         1.80              2.10          0.45            3.20                  4.50",
    ]
    proc = _FakeProc(lines)
    rdma_perf._reader_thread(job, proc)
    assert job.final_msg_size_bytes == 2
    assert job.final_iterations == 1000
    assert job.final_lat_min_us == 1.50
    assert job.final_lat_max_us == 15.20
    assert job.final_lat_avg_us == 2.10
    assert job.final_lat_p99_us == 3.20


def test_reader_thread_records_error_on_nonzero_rc():
    job = rdma_perf.PerftestJob(
        job_id="t3", role="server", test="send_bw", tool="/u/x",
        device="mlx5_0", ib_port=1, listen_port=18517, peer_addr=None,
        cmd=[], pid=1, started_at=time.time(), finished_at=None,
        returncode=None, error=None,
    )
    lines = [
        "Failed to bind addr: Address already in use",
        "FATAL: bind failed",
    ]
    proc = _FakeProc(lines, returncode=1)
    rdma_perf._reader_thread(job, proc)
    assert job.returncode == 1
    assert job.error is not None
    assert "rc=1" in job.error


# ─────────────────────────────────────────── job registry lifecycle

def test_job_registry_round_trip(monkeypatch):
    # Stub perftest_installed so start_perftest doesn't reject for missing.
    monkeypatch.setattr(rdma_perf, "perftest_installed",
                        lambda: {"installed": True,
                                 "tools": {"send_bw": "/usr/bin/ib_send_bw"},
                                 "version": "6.2"})

    # Stub Popen so we don't actually fork.
    class FakePopen:
        def __init__(self, *a, **kw):
            self.pid = 12345
            self.stdout = iter([])  # no output
            self.returncode = 0
        def wait(self, timeout=None):
            return 0
        def kill(self):
            pass

    monkeypatch.setattr(rdma_perf.subprocess, "Popen", FakePopen)

    r = rdma_perf.start_perftest("client", "send_bw",
                                 {"peer_addr": "10.0.0.2", "device": "mlx5_0",
                                  "listen_port": 19000})
    assert r["status"] == "started"
    jid = r["job_id"]
    # Visible in list + get
    jobs = rdma_perf.list_perftest_jobs()
    assert any(j["job_id"] == jid for j in jobs)
    j = rdma_perf.get_perftest_job(jid)
    assert j is not None
    assert j["test"] == "send_bw"
    # Wait briefly for the reader thread to finish (it has nothing to read).
    time.sleep(0.2)
    # Stop returns noop (already finished from no output) — but also
    # should not crash.
    out = rdma_perf.stop_perftest(jid)
    assert out["status"] in ("stopped", "noop")
    # Unknown job → error
    out = rdma_perf.stop_perftest("not-a-job")
    assert out["status"] == "error"
