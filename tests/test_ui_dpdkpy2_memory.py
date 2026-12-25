"""Hugepages that other programs have: DPDK can't start, and all was green."""
import os
import tempfile

import pytest

pytest.importorskip("flask")
os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(), "n.db"))
import run_tgen_server as server            # noqa: E402


def test_all_hugepages_in_use_is_not_ready(monkeypatch, tmp_path):
    from utils import hugepages
    from utils.dpdk_orchestrator import (
        hugepages_set, is_dpdk_ready, missing_parts, missing_software)
    from widgets.dpdk_readiness_chip import classify_dpdk_status
    pages = tmp_path / "hugepages-2048kB"
    pages.mkdir()
    (pages / "nr_hugepages").write_text("8192\n")
    (pages / "free_hugepages").write_text("0\n")
    monkeypatch.setattr(hugepages, "SYS_DIR", str(tmp_path))
    with server.app.test_client() as client:
        status = client.get("/api/dpdk/status").get_json()
    assert (status["hugepages_available"], status["hugepages_free"]) == (8192, 0)
    ready = {**status, "dpdk_installed": True, "tx_worker_exists": True, "interfaces": [
        {"name": "ens1f0", "driver": "mlx5_core", "vendor": "0x15b3", "pci": "0000:01:00.0"}]}
    assert missing_parts(ready) == ["free hugepages (8192 set, 0 free)"]
    assert not is_dpdk_ready(ready) and "0 free" in hugepages_set(ready)
    assert missing_software(ready) == [], "Setup DPDK would not help"
    state, title, details = classify_dpdk_status(ready)
    assert "8192 set, 0 free" in details and "no free memory" in title
    # An older server doesn't say it, and then nothing changes.
    del ready["hugepages_free"]
    assert missing_parts(ready) == [] and is_dpdk_ready(ready)
    assert "0 free" not in hugepages_set(ready)
    assert classify_dpdk_status(ready) == classify_dpdk_status({**ready, "hugepages_free": 9})
