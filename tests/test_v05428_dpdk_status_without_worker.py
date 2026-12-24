"""v0.5.428: /api/dpdk/status on a server that has no DPDK worker.

srv01, fresh install: 500 "local variable 'tx_worker_path_found' referenced
before assignment", so the client's DPDK page showed an error where it
should say "not installed"."""
import os
import tempfile
from unittest.mock import patch

import pytest

# Before run_tgen_server opens its database at import.
os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(prefix="ng_dpdk_status_"), "t.db"))

from utils import dpdk_tx_worker    # noqa: E402

REAL_EXISTS = os.path.exists


@pytest.fixture
def status():
    import run_tgen_server as srv

    def _get(resolver):
        with patch.object(dpdk_tx_worker, "_resolve_tx_worker_bin", side_effect=resolver), \
             patch("os.path.exists", side_effect=lambda p: False if "tx_worker" in str(p) and "tmp" not in str(p) else REAL_EXISTS(p)):
            answer = srv.app.test_client().get("/api/dpdk/status")
        return answer.status_code, answer.get_json()
    return _get


def _broken():
    raise ImportError("no resolver")


@pytest.mark.parametrize("resolver", [lambda: None, lambda: "/nowhere/tx_worker", _broken])
def test_no_worker_is_an_answer_not_an_error(status, resolver):
    code, body = status(resolver)
    assert code == 200, body
    assert body["tx_worker_exists"] is False
    assert body["tx_worker_built"] is None


def test_worker_there_reports_when_it_was_built(status, tmp_path):
    worker = tmp_path / "tmp_worker"
    worker.write_text("")
    os.utime(worker, (1_700_000_000, 1_700_000_000))
    code, body = status(lambda: str(worker))
    assert code == 200 and body["tx_worker_exists"] is True
    assert body["tx_worker_built"].startswith("2023-11-1")


@pytest.fixture
def client(monkeypatch, tmp_path):
    import run_tgen_server as srv
    from utils import hugepages
    monkeypatch.setattr(hugepages, "SYS_DIR", str(tmp_path))
    return srv, srv.app.test_client(), tmp_path


@pytest.mark.parametrize("part", [
    "_resolve_dpdk_bind_script", "_get_interfaces_from_sys", "_mark_cards",
    "admin_status.iommu_state", "admin_status.reboot_reasons"])
def test_one_missing_part_does_not_take_the_answer_with_it(client, monkeypatch, part):
    """A client that gets an error here can't set the server up at all."""
    srv, c, _ = client

    def broken(*_a, **_k):
        raise RuntimeError("not on this server")
    monkeypatch.setattr(f"run_tgen_server.{part}", broken)
    answer = c.get("/api/dpdk/status")
    assert answer.status_code == 200, answer.get_json()
    assert {"dpdk_installed", "iommu_enabled", "interfaces", "reboot_needed"} <= set(answer.get_json())


@pytest.mark.parametrize("pages, says", [
    ({2048: 0, 1048576: 16}, (True, 16, "1GB")),
    ({2048: 1024, 1048576: 16}, (True, 1024, "2MB")),
    ({2048: 0, 1048576: 0}, (False, 0, "2MB")),
    ({}, (False, 0, "N/A"))])
def test_memory_in_pages_of_1_gb_counts(client, pages, says):
    """The installer and the admin page take them; the client asked for more."""
    _, c, sys_dir = client
    for size, n in pages.items():
        (sys_dir / f"hugepages-{size}kB").mkdir()
        (sys_dir / f"hugepages-{size}kB" / "nr_hugepages").write_text(f"{n}\n")
    d = c.get("/api/dpdk/status").get_json()
    assert (d["hugepages_configured"], d["hugepages_available"], d["hugepage_size"]) == says


def test_the_cards_say_which_one_is_the_management_card(client, monkeypatch):
    srv, c, _ = client
    card = {"name": "eno1", "pci": "0000:01:00.0", "driver": "tg3",
            "has_interface": True, "pmd_supported": False}
    monkeypatch.setattr(srv, "_resolve_dpdk_bind_script", lambda: "/nowhere")
    monkeypatch.setattr(srv, "_get_interfaces_from_sys", lambda: [dict(card)])
    monkeypatch.setattr(srv, "_management_ifaces", lambda: {"eno1": "it has the default route"})
    row = c.get("/api/dpdk/status").get_json()["interfaces"][0]
    assert row["management"] is True and row["usable"] is False
