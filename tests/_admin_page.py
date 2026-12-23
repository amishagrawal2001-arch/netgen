"""Helpers for tests of the admin page.

`run_page()` runs the page's own script in node against a small stand-in for
the browser (_admin_page_dom.js), with answers given by the test. Nothing is
sent anywhere. Tests that need it are skipped when node is not installed.
"""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_DOM = Path(__file__).with_name("_admin_page_dom.js")


def page() -> str:
    """The admin page as the server sends it."""
    src = (REPO / "run_tgen_server.py").read_text()
    start = src.index('_ADMIN_HTML = r"""') + len('_ADMIN_HTML = r"""')
    return src[start:src.index('"""', start)]


def script() -> str:
    html = page()
    return html[html.index("<script>") + 8:html.index("</script>")]


HEALTH = {
    "hostname": "srv", "netgen_server": {"port": 5050},
    "netgen_version": "1.2.3", "netgen_running_version": "1.2.3",
    "netgen_restart_pending": False, "auth_required": False,
    "summary": {"level": "ok", "text": "Ready"}, "problems": [], "issues": [],
    "engine": {
        "docker_ok": True, "docker_version": "28.1", "docker_error": "",
        "frr_image": {"present": True, "created": "2026-12-20T10:00:00Z"},
        "containers": {"running": 1, "stopped": 0},
        "containerd": {"active": True, "restarts": 0, "since": None,
                       "restarting": False},
        "docker_service": {"active": True, "restarts": 0, "since": None,
                           "restarting": False},
    },
    "disks": [{"name": "Main disk", "path": "/", "free_mb": 204800,
               "total_mb": 409600, "free_percent": 50, "level": "ok"}],
    "build": {"commit": "abcdef1234567", "date": "2026-12-23T09:12:00Z"},
    "busy": {"kind": "", "text": "", "since": ""}, "last_install": None,
    "dpdk": {"installed": True, "version": "24.11.1",
             "target_version": "24.11.1", "version_mismatch": False,
             "vendor_copy": None, "ready": True, "next_step": ""},
    "iommu": {"enabled": True},
    "vfio": {"vfio_loaded": True, "vfio_pci_loaded": True},
    "hugepages": {"total": 1024, "free": 1000, "mounted": True,
                  "per_size": {"2MB": 1024}, "per_node": {}},
    "tx_worker": {"present": True, "path": "/opt/netgen-server/bin/tx_worker"},
    "install_running": False, "rdma_install_running": False,
    "upgrade_running": False, "reboot_needed": False, "reboot_reasons": [],
    "service": {"active": True, "pid": 100, "uptime_sec": 90, "mem_mb": 200},
    "system": {
        "kernel": "6.8", "distro": "Ubuntu 24.04", "arch": "x86_64",
        "host_uptime_sec": 1000,
        "cpu": {"model": "Intel(R) Xeon(R) Gold 5418Y", "cores_physical": 48,
                "cores_logical": 96, "load_avg": [0.5, 0.5, 0.7]},
        "memory": {"total_mb": 65536, "used_mb": 8192, "available_mb": 57344,
                   "free_mb": 50000, "swap_total_mb": 0, "swap_free_mb": 0},
    },
    "disk": {"tmp": None, "var_lib_netgen": None, "opt_netgen": None,
             "mounts": [], "block_devices": []},
    "rdma": {"perftest_installed": True, "tools": {},
             "modules_loaded": {"ib_uverbs": True, "rdma_cm": True},
             "hca_count": 2, "ports_active": 2, "ports_total": 2},
    "degraded": False, "health": "ok",
}


def health(**changes) -> dict:
    """A good health answer; dicts are merged one level deep, None removes."""
    out = copy.deepcopy(HEALTH)
    for key, value in changes.items():
        if value is None:
            out.pop(key, None)
        elif isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key].update(value)
        else:
            out[key] = value
    return out


def card(name="ens2f0", pci="0000:3b:00.0", driver="bnxt_en", **more) -> dict:
    return {"name": name, "pci": pci, "driver": driver,
            "kernel_driver": driver, "vendor": "Broadcom",
            "status": "unbound", **more}


def stream(name="s", interface="ens2f0", status="Running", **more) -> dict:
    return {"stream_id": name, "stream_name": name, "interface": interface,
            "rx_interface": "", "status": status, "tx_count": 10,
            "rx_count": 5, "tx_rate": 2, "rx_rate": 1, "dpdk_enable": False,
            "flow_tracking_enabled": True, **more}


def routes(health_answer=None, cards=(), streams=(), ips=None, containers=(),
           devices=(), extra=None) -> dict:
    out = {
        "GET /api/admin/health": {"json": health_answer or health()},
        "GET /api/health": {"json": {
            "status": "ok", "auth_required": False, "netgen_version": "1.2.3",
            "running_version": "1.2.3", "restart_pending": False}},
        "GET /api/dpdk/interfaces": {"json": {"interfaces": list(cards)}},
        "GET /api/admin/bind_history": {"json": {"history": {}}},
        "GET /api/admin/interface_ips": {"json": {"interfaces": ips or {}}},
        "GET /api/streams/stats": {"json": {"active_streams": list(streams)}},
        "GET /api/admin/containers": {"json": {
            "containers": list(containers), "count": len(containers)}},
        "GET /api/device/database/devices": {"json": {
            "devices": list(devices)}},
        "GET /api/admin/deps": {"json": {"packages": [
            {"name": "ethtool", "binary": "ethtool", "purpose": "x",
             "criticality": "recommended", "installed": True}]}},
        "POST /api/admin/bind_history": {"json": {"ok": True}},
    }
    out.update(extra or {})
    return out


def run_page(test: str, setup: str = "", **answers):
    """Load the page, run `test` (JavaScript, may use await) and return its
    result. `t` holds the helpers; the page's own names are visible too."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    done = subprocess.run(
        [node, str(_DOM)], capture_output=True, text=True, timeout=60,
        input=json.dumps({"page": page(), "routes": routes(**answers),
                          "test": test, "setup": setup}))
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)
