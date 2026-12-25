"""v0.5.155: Parallel workers + 🚀 Max BW for true single-HCA BW
scaling.

Operator: "how can we add parallel cpus for BW scale ?"
       → "go max" (Layer 2 + Layer 3 in one ship).

perftest is single-threaded, so single-process QP scaling tops out
on one CPU core. v0.5.155 spawns N independent perftest processes
per side, each pinned to a different core via
`numactl --cpunodebind --membind taskset -c <N>`. Pinning all
workers to the HCA's home NUMA node aligns CPU + RAM + PCIe path
(avoids the cross-NUMA penalty from v0.5.131).

Three layers (all in this one ship):
  1. Server cpu_pin + numa_pin params on /api/rdma/perftest/start.
  2. /api/rdma/host_info route exposing NUMA topology.
  3. Client "Parallel workers" spinbox + "🚀 Max BW" button that
     auto-picks the NUMA-local CPU count.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


SRC_SERVER = (REPO / "run_tgen_server.py").read_text()
SRC_DLG = (REPO / "widgets" / "rdma_blast_flow_dialog.py").read_text()


# ───── Layer 2: server cpu_pin + numa_pin ────────────────────────────────


def test_a_worker_is_bound_to_its_cpu_and_node(monkeypatch):
    """numactl does both. With taskset in front it came last, and opened
    all CPUs of the node again."""
    from utils import rdma_perf
    monkeypatch.setattr(rdma_perf.shutil, "which", lambda name: f"/usr/bin/{name}")

    def bound(**opts):
        return rdma_perf._bound_to_cpu(["perftest"], opts)[0]
    assert bound(cpu_pin=3, numa_pin=1) == [
        "numactl", "--physcpubind=3", "--membind=1", "--", "perftest"]
    assert bound(numa_pin=1) == [
        "numactl", "--cpunodebind=1", "--membind=1", "--", "perftest"]
    assert bound(cpu_pin=3) == ["taskset", "-c", "3", "perftest"]
    assert bound() == ["perftest"]


# ───── Layer 2: host_info helper + route ─────────────────────────────────


def test_host_info_module_exists():
    """The pure helper at utils/rdma_host_info.py imports cleanly
    and exposes the three primary functions."""
    from utils.rdma_host_info import (
        host_info, pick_workers_for_hca, _parse_cpu_list,
    )
    assert callable(host_info)
    assert callable(pick_workers_for_hca)


def test_parse_cpu_list_ranges_and_singletons():
    from utils.rdma_host_info import _parse_cpu_list
    assert _parse_cpu_list("0-3") == [0, 1, 2, 3]
    assert _parse_cpu_list("0,2,4") == [0, 2, 4]
    assert _parse_cpu_list("0-3,8,10-12") == [0, 1, 2, 3, 8, 10, 11, 12]
    assert _parse_cpu_list("") == []


def test_pick_workers_uses_numa_local_cores():
    """Given an HCA on NUMA node 0 with 12 cores, the picker
    returns 12 workers pinned to node 0."""
    from utils.rdma_host_info import pick_workers_for_hca
    info = {
        "cpu_count": 24,
        "numa_nodes": [
            {"node_id": 0, "cpus": list(range(12))},
            {"node_id": 1, "cpus": list(range(12, 24))},
        ],
        "hca_numa": {"mlx5_0": 0, "mlx5_1": 1},
    }
    pick = pick_workers_for_hca("mlx5_0", info=info)
    assert pick["worker_count"] == 12
    assert pick["numa_pin"] == 0
    assert pick["cpus"] == list(range(12))


def test_pick_workers_falls_back_when_hca_unknown():
    """HCA name not in hca_numa → no NUMA pin, use a flat list."""
    from utils.rdma_host_info import pick_workers_for_hca
    info = {
        "cpu_count": 8,
        "numa_nodes": [{"node_id": 0, "cpus": list(range(8))}],
        "hca_numa": {},
    }
    pick = pick_workers_for_hca("rocep_unknown", info=info)
    assert pick["worker_count"] >= 1
    assert pick["numa_pin"] is None


def test_pick_workers_caps_at_16():
    """Past 16 the marginal BW return drops sharply and HCA QP
    context cache thrashes. v0.5.155 caps at 16."""
    from utils.rdma_host_info import pick_workers_for_hca
    info = {
        "cpu_count": 64,
        "numa_nodes": [{"node_id": 0, "cpus": list(range(64))}],
        "hca_numa": {"mlx5_0": 0},
    }
    pick = pick_workers_for_hca("mlx5_0", info=info)
    assert pick["worker_count"] == 16


def test_pick_workers_respects_requested_below_cap():
    """If the operator asks for N workers and N <= NUMA-local
    CPU count, honor it."""
    from utils.rdma_host_info import pick_workers_for_hca
    info = {
        "cpu_count": 24,
        "numa_nodes": [{"node_id": 0, "cpus": list(range(12))}],
        "hca_numa": {"mlx5_0": 0},
    }
    pick = pick_workers_for_hca("mlx5_0", requested=4, info=info)
    assert pick["worker_count"] == 4
    assert pick["cpus"] == [0, 1, 2, 3]


def test_host_info_route_exists():
    """GET /api/rdma/host_info is wired."""
    assert '@app.route("/api/rdma/host_info"' in SRC_SERVER
    assert "def api_rdma_host_info" in SRC_SERVER


def test_host_info_route_returns_default_on_failure():
    """Sysfs missing should never raise — route returns the safe
    {cpu_count:1, numa_nodes:[], hca_numa:{}} skeleton."""
    body = re.search(
        r"def api_rdma_host_info\(\):.*?(?=\n@app\.route)",
        SRC_SERVER, flags=re.DOTALL,
    )
    assert body is not None
    text = body.group(0)
    assert '"cpu_count": 1' in text
    assert '"numa_nodes": []' in text


# ───── Layer 3: client UI ────────────────────────────────────────────────


def test_parallel_workers_spinbox_added():
    """New `_parallel_workers_spin` next to QP count."""
    assert "self._parallel_workers_spin = QSpinBox()" in SRC_DLG
    # Range 1-64 (the dialog cap; actual runtime cap = host cpu_count).
    assert "self._parallel_workers_spin.setRange(1, 64)" in SRC_DLG


def test_max_bw_button_added():
    """🚀 Max BW button next to the spinbox."""
    assert "🚀 Max BW" in SRC_DLG
    assert "_max_bw_btn.clicked.connect(self._on_max_bw_clicked)" in SRC_DLG


def test_max_bw_handler_calls_host_info_then_picker():
    """The handler queries /api/rdma/host_info and feeds the
    result into pick_workers_for_hca."""
    body = _extract_method(SRC_DLG, "_on_max_bw_clicked")
    assert "/api/rdma/host_info" in body
    assert "pick_workers_for_hca" in body


# ───── helpers ──────────────────────────────────────────────────────────


def _extract_method(src: str, name: str) -> str:
    pat = re.compile(
        rf"(    )?def {re.escape(name)}\s*\([^)]*\)[^:]*:[^\n]*\n"
        rf"(?:.*?(?=\n(?:    )?def \w|\nclass \w|\Z))",
        flags=re.DOTALL,
    )
    m = pat.search(src)
    assert m is not None, f"def {name}(...) not found"
    return m.group(0)
