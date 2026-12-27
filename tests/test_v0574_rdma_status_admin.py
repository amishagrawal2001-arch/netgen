"""v0.5.74 — RDMA status in admin console + auth + strict bool.

Audit findings F1 + F3 + F6 from the RDMA audit. Operator
explicitly asked for the admin console to show RDMA status,
which is exactly F6's recommendation.

F1: 3 destructive RDMA endpoints (/perftest/start, /perftest/stop,
/handshakes/<id> DELETE) had no @require_role. Mirrors v0.5.68
DPDK gating.

F3: bidirectional/use_event/cpu_util/report_gbits/forget_pair
flags used truthy coercion — "false" (string) enabled them.
Mirrors v0.5.68 strict bool fix.

F6: /api/admin/health had ZERO RDMA state. Adds
out["rdma"]={perftest_installed, tools, modules_loaded,
hca_count, ports_active, ports_total} + degraded-state issues
("RDMA installed but kernel modules missing", "0/N ports
active"). Admin HTML gets a new RDMA Stack card.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests._admin_page import health, run_page


_REPO = Path(__file__).resolve().parents[1]
_SERVER = _REPO / "run_tgen_server.py"
_PERF = _REPO / "utils" / "rdma_perf.py"


def _src() -> str:
    return _SERVER.read_text()


def _health_body() -> str:
    src = _src()
    m = re.search(      # with its slow parts, which stand before it
        r"def _dpdk_libraries\(\)[\s\S]+?return\s+jsonify\(out\)",
        src,
    )
    assert m
    return m.group(0)


# ──────────────── F1: auth ────────────────


def test_rdma_destructive_endpoints_gated():
    src = _src()
    for route in (
        "/api/rdma/perftest/start",
        "/api/rdma/perftest/stop",
        "/api/rdma/handshakes/<handshake_id>",
    ):
        assert re.search(
            r'@app\.route\("' + re.escape(route)
            + r'"[\s\S]{0,200}?@require_role\([\s"\']*operator',
            src,
        ), (
            f"{route} not protected by @require_role(\"operator\")"
        )


# ──────────────── F3: strict bool ────────────────


def test_perftest_cmd_uses_strict_true_for_bools():
    """The argv builder in utils/rdma_perf.py must check
    booleans with `is True`, not truthy coercion."""
    src = _PERF.read_text()
    # Find the _build_perftest_cmd function.
    m = re.search(
        r"def _build_perftest_cmd[\s\S]+?(?=\ndef [a-z_])",
        src,
    )
    assert m
    body = m.group(0)
    # Helper `_opt_true(v)` or inline `is True` checks for the
    # flag fields.
    assert re.search(
        r"_opt_true\(opts\.get\([\"']bidirectional",
        body,
    ) or re.search(
        r"opts\.get\([\"']bidirectional[\"']\)\s+is\s+True",
        body,
    ), (
        "bidirectional doesn't use strict bool check — string "
        "'false' still enables -b"
    )


def test_stop_endpoint_strict_bool_on_forget_pair():
    """The stop endpoint reads forget_pair from the JSON body.
    Must use _strict_true."""
    src = _src()
    stop = re.search(
        r"def perftest_stop\(\)|@app\.route\([\"']/api/rdma/perftest/stop[\"'][\s\S]+?(?=\n@app\.route|\ndef [a-z_])",
        src,
    )
    # Look for _strict_true on forget_pair.
    assert re.search(
        r"_strict_true\(body\.get\([\"']forget_pair",
        src,
    ), (
        "stop endpoint doesn't use _strict_true on forget_pair"
    )


# ──────────────── F6: RDMA in /api/admin/health ────────────────


def test_health_includes_rdma_block():
    body = _health_body()
    assert '"perftest_installed"' in body
    assert '"modules_loaded"' in body
    assert '"hca_count"' in body
    assert '"ports_active"' in body
    assert '"ports_total"' in body


def test_health_probes_perftest_tools():
    """The tools dict should at least probe ib_send_bw — the
    minimum DPDK-class workhorse perftest binary."""
    body = _health_body()
    assert "ib_send_bw" in body, (
        "RDMA tools probe doesn't include ib_send_bw"
    )


def test_health_probes_rdma_kernel_modules():
    """All canonical RDMA modules (matches v0.5.62 install_rdma.sh
    set) should be probed: ib_uverbs, rdma_cm, rdma_ucm, ib_umad,
    iw_cm."""
    body = _health_body()
    for mod in ("ib_uverbs", "rdma_cm", "rdma_ucm", "ib_umad", "iw_cm"):
        assert f'"{mod}"' in body, (
            f"/api/admin/health doesn't probe {mod}"
        )


def test_health_reads_sysfs_for_hca_ports():
    body = _health_body()
    assert "/sys/class/infiniband" in body, (
        "/api/admin/health doesn't enumerate /sys/class/infiniband"
    )


def test_health_issues_list_flags_missing_rdma_modules():
    body = _health_body()
    assert "RDMA installed but kernel modules missing" in body, (
        "issues list doesn't flag missing RDMA modules"
    )


def test_a_port_without_a_cable_is_no_problem_of_the_server():
    """RDMA was installed and the only port had no cable: the card said "No
    active port", the server "Ready, but", and the client showed it yellow."""
    from utils import admin_status
    rdma = {"perftest_installed": True, "usable": True, "hca_count": 1,
            "ports_active": 0, "ports_total": 1, "modules_loaded": {"ib_uverbs": True}}
    assert list(admin_status._rdma_problems(rdma)) == []
    assert "ports active" not in _health_body()


def test_admin_js_renders_rdma_card_from_health_response():
    def shown(**rdma):
        return run_page("return [t.text('#card-rdma'), t.$('#p-rdma').className, "
                        "t.text('#btn-install-rdma')]", health_answer=health(rdma=rdma))
    text, pill, button = shown(hca_count=1, ports_active=0, ports_total=2)
    for part in ("1 card, 0 of 2 ports active", "Test toolsInstalled", "All loaded", "Ready"):
        assert part in text
    assert "ok" in pill and button == "Reinstall RDMA tools"
    text = shown(hca_count=1, ports_active=0, ports_total=1, ports_down=[
        {"name": "ens5np0", "why": "no cable"}])[0]
    assert "1 card, 0 of 1 port active (ens5np0: no cable)" in text
    text = shown(hca_count=5, ports_active=0, ports_total=5, ports_down=[
        {"name": f"p{n}", "why": "turned off"} for n in range(5)])[0]
    assert "(p0: turned off, p1: turned off, p2: turned off, and 2 more)" in text


def test_why_an_rdma_port_is_down(monkeypatch):
    import io
    import run_tgen_server as srv
    flags = {"ens5np0": "0x1003", "ens6np0": "0x1002"}
    said = {"ens5np0": "\tSpeed: Unknown!\n\tLink detected: no (No cable)\n",
            "ens6np0": "", "ens7np0": "\tLink detected: no\n"}
    nets = {"mlx5_0": ["ens5np0"], "mlx5_1": ["ens6np0"], "mlx5_2": ["ens7np0"], "ib0": []}
    monkeypatch.setattr(srv.os, "listdir", lambda path: nets[path.split("/")[4]])
    monkeypatch.setattr(srv, "open", lambda path, *_: io.StringIO(
        flags.get(path.split("/")[4], "0x1003")), raising=False)
    monkeypatch.setattr(srv, "_ETHTOOL_CACHE", {})
    monkeypatch.setattr(srv.subprocess, "run", lambda cmd, **_: srv.subprocess.CompletedProcess(
        cmd, 0, said[cmd[1]], ""))
    assert [srv._rdma_port_down(hca, "1") for hca in nets] == [
        {"name": "ens5np0", "why": "no cable"}, {"name": "ens6np0", "why": "turned off"},
        {"name": "ens7np0", "why": "no link"}, {"name": "ib0 port 1", "why": "no link"}]
    assert srv._ethtool_link_fallback("ens5np0")["carrier"] is False


def test_pyproject_version_at_least_0574():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 74), (
        f"Version {m.group(1)} < 0.5.74"
    )
