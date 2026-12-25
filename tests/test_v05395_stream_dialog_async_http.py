"""v0.5.395 — Add Stream dialog: 5 sync HTTP GETs → async worker.

  L1  _recommend_tx_cores DPDK button.
  L2  populate_stream_fields dst-MAC prefill.
  L3  _fetch_rx_engine_advice lazy-cache converted to async.
  L4  _on_autopopulate_dst_mac.
  L5  _fetch_iface_mac_from_server + _on_autopopulate_src_mac.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))


def _read(rel: str) -> str:
    return (_REPO / rel).read_text()


def _strip_comments(src: str) -> str:
    """Drop full-line python comments so 'requests.get' in a
    comment doesn't create false positives when we assert the
    absence of sync HTTP calls."""
    return "\n".join(
        _line for _line in src.split("\n")
        if not _line.lstrip().startswith("#")
    )


# ─── AST sanity ───


def test_stream_dialog_ast_parses():
    ast.parse(_read("widgets/stream_dialog.py"))


# ─── Marker + helper ───


def test_marker_present():
    src = _read("widgets/stream_dialog.py")
    assert "v0.5.395 (audit dialogs L1-L5)" in src


def test_async_helper_defined():
    src = _read("widgets/stream_dialog.py")
    assert "def _stream_async_get(self, url, on_ok, on_err=None, timeout=3.0):" in src
    assert "def _stream_dialog_workers_set(self):" in src
    # Uses _DpdkApiWorker from dpdk_menu_actions (no new QThread subclass)
    assert "from traffic_client.dpdk_menu_actions import _DpdkApiWorker" in src
    assert '_DpdkApiWorker("GET"' in src


def test_helper_pins_worker_and_strips_meta_status():
    src = _read("widgets/stream_dialog.py")
    _idx = src.index("def _stream_async_get(self, url, on_ok")
    body = src[_idx:_idx + 4500]
    # Worker pinned + released
    assert "_live.add(_w)" in body
    assert "_live.discard(_w)" in body
    # Its signal comes while the thread still runs, so deleteLater there ends
    # the client. The keepalive lets go of it later.
    assert "keep(_w)" in body
    assert "deleteLater" not in body
    # Reads _status_code from worker metadata
    assert '_status_code' in body


# ─── L1 ───


def test_l1_marker_and_worker_use():
    src = _read("widgets/stream_dialog.py")
    assert "v0.5.395 (audit dialogs L1)" in src
    _idx = src.index("v0.5.395 (audit dialogs L1)")
    body = src[_idx:_idx + 3000]
    assert "urlencode" in body
    assert "self._stream_async_get(" in body
    assert "_rec_ok" in body
    assert "_rec_err" in body


def test_l1_no_lingering_sync_get_in_recommend_body():
    src = _read("widgets/stream_dialog.py")
    _idx = src.index("def _recommend_tx_cores")
    _end = src.index("def _show_dpdk_usage_guide", _idx)
    body = _strip_comments(src[_idx:_end])
    assert "requests.get(" not in body, (
        "sync requests.get(...) still lives inside _recommend_tx_cores"
    )


# ─── L2 to L5: the MACs and the advice of a port ───


@pytest.fixture
def dialog(qapp, monkeypatch):
    """A new stream of one port. `asked` has each request about a port that
    waits for its answer: (url, on_ok, on_err)."""
    from widgets.stream_dialog import AddStreamDialog
    asked = []

    def get(self, url, on_ok, on_err=None, timeout=3.0):
        if not url.endswith("/api/dpdk/status"):
            asked.append((url.partition("/api/")[2], on_ok, on_err))
    monkeypatch.setattr(AddStreamDialog, "_stream_async_get", get)
    dlg = AddStreamDialog(interface="TG 0 - Port: ens1f0", server_interfaces=[
        {"tg_id": 0, "address": "http://192.0.2.1:5050", "ports": ["ens2f0"]}])
    dlg.asked = asked
    yield dlg
    dlg.close()


def test_no_request_of_the_dialog_blocks_the_window():
    """Every GET goes through _stream_async_get; only its own way out without
    the worker is a direct one."""
    src = _strip_comments(_read("widgets/stream_dialog.py"))
    body = src[src.index("class AddStreamDialog(QDialog):"):]
    assert body.count("requests.get(") == 0
    assert body.count("_req.get(") == 1
    helper = body.index("def _stream_async_get(")
    assert helper < body.index("_req.get(") < body.index("\n    def ", helper + 1)


def test_l2_a_late_mac_does_not_replace_what_was_typed(dialog):
    (url, answer, _), = dialog.asked
    assert url == "interfaces/ens1f0/mac"
    dialog._ports_changed()
    assert len(dialog.asked) == 1, "one request at a time"
    dialog.mac_source_address.setText("02:aa:00:00:00:01")
    dialog.mac_source_address.textEdited.emit("02:aa:00:00:00:01")
    answer({"mac_address": "02:00:00:00:00:0A"})
    assert dialog.mac_source_address.text() == "02:aa:00:00:00:01"
    dialog._on_autopopulate_src_mac()       # the button takes the port's after all
    assert dialog.mac_source_address.text() == "02:00:00:00:00:0a"
    assert len(dialog.asked) == 1, "it is known now"


def test_l3_the_advice_is_asked_once_and_kept(dialog):
    del dialog.asked[:]
    dialog.engine_combo.setCurrentIndex(dialog.engine_combo.findData("dpdk"))
    dialog.rx_port_dropdown.setCurrentText("TG 0 - ens2f0")
    dialog._refresh_rx_engine_advice()
    (answer,) = [ok for url, ok, _ in dialog.asked if url == "interfaces/ens2f0/rx_engine_advice"]
    assert dialog.rx_engine_combo.currentData() == "scapy"
    answer({"recommended": "dpdk", "_status_code": 200})
    assert dialog.rx_engine_combo.currentData() == "dpdk"
    assert dialog._fetch_rx_engine_advice("TG 0 - ens2f0") == {"recommended": "dpdk"}
    assert len([1 for url, *_ in dialog.asked if "advice" in url]) == 1


@pytest.mark.parametrize("click, port", [
    ("_on_autopopulate_src_mac", "ens1f0"), ("_on_autopopulate_dst_mac", "ens2f0")])
def test_l4_l5_a_failed_request_says_so_and_ends(dialog, click, port):
    for _, _, failed in dialog.asked:
        failed("away")          # that of the open dialog
    dialog.rx_port_dropdown.setCurrentText("TG 0 - ens2f0")
    for _, _, failed in dialog.asked[1:]:
        failed("away")
    assert dialog._mac_mismatch_label.isHidden()
    del dialog.asked[:]
    getattr(dialog, click)()
    (url, _, failed), = dialog.asked
    assert url == f"interfaces/{port}/mac"
    failed("HTTP 500")
    assert len(dialog.asked) == 1, "it must not ask again and again"
    assert not dialog._mac_mismatch_label.isHidden()
    assert f"Could not get the MAC of TG 0 - {port}: HTTP 500" in dialog._mac_mismatch_label.text()


# ─── version guard ───


def test_pyproject_at_least_0595():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 395)


# ─── regression guards ───


def test_v0394_k1_rfc2544_worker_intact():
    src = _read("widgets/rfc2544_dialog.py")
    assert "class _RfcHttpWorker(QThread):" in src


def test_v0394_k5_stop_stream_by_id_ok_gate_intact():
    src = _read("traffic_client/stream_logic.py")
    assert "v0.5.394 (audit streams K5)" in src


def test_v0393_j1_server_counter_trust_intact():
    src = _read("run_tgen_server.py")
    assert "v0.5.393 (audit streams J1)" in src


def test_v0392_h1_row_reresolve_intact():
    src = _read("traffic_client/stream_control.py")
    assert "v0.5.392 (audit streams H1)" in src
