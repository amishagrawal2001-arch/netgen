"""An RDMA window that is closed before a server has answered."""
import sys

import pytest

pytest.importorskip("PyQt5")
from PyQt5 import sip  # noqa: E402
from PyQt5.QtWidgets import QApplication, QDialog, QLabel  # noqa: E402

import widgets.rdma_blast_flow_dialog as blast  # noqa: E402
import widgets.rdma_preflight_dialog as preflight  # noqa: E402


@pytest.fixture
def raised(monkeypatch):
    """Errors in what a signal calls. Without this hook PyQt ends the program."""
    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda _kind, error, _where: errors.append(str(error)))
    return errors


def ask_with(ask, monkeypatch):
    """The window, and the worker that has its answer ready"""
    from traffic_client.dpdk_menu_actions import _DpdkApiWorker
    workers = []
    monkeypatch.setattr(_DpdkApiWorker, "start", lambda worker: workers.append(worker))
    window = QDialog()
    window.label = QLabel(window)
    ask(window, lambda data, error: window.label.setText(error or data["text"]))
    return window, workers[0]


ASK = {
    "get": lambda window, then: blast._get_async(window, "http://192.0.2.1", then),
    "post": lambda window, then: blast._post_async(window, "http://192.0.2.1", {}, then),
    "preflight": lambda window, then: preflight._request_async(window, "GET", "http://192.0.2.1", None, then),
}


@pytest.mark.parametrize("ask", ASK.values(), ids=ASK)
def test_an_answer_that_comes_after_the_window_is_gone(ask, raised, monkeypatch):
    app = QApplication.instance() or QApplication([])   # noqa: F841
    window, worker = ask_with(ask, monkeypatch)
    worker.done.emit({"text": "ready"}, "")
    assert window.label.text() == "ready" and not window._rdma_workers
    window, worker = ask_with(ask, monkeypatch)
    sip.delete(window)
    worker.done.emit(None, "no answer")
    assert raised == [] and not window._rdma_workers
