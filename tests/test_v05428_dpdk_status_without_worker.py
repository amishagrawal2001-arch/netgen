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
