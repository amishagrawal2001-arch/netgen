"""v0.5.428 (streams bug 7) — /api/traffic/stop returned HTTP 500 on a
wrong body shape.

The handler iterated ``data["streams"]`` and called ``entry.get(...)``:
a dict (the /api/traffic/start shape ``{"streams": {"TG 1 - Port: ngt0":
[...]}}``) iterates string keys -> AttributeError -> 500;
``streams: null`` -> TypeError -> 500. There is no Flask errorhandler.

Now: 400 with a clear error unless the body is a dict, ``streams`` is a
list and every entry is a dict. Entries missing interface/stream_id are
still skipped with a warning (unchanged). The response also carries a
``not_found`` list of requested stream_ids that matched nothing, next to
the existing ``stopped`` key (the client treats resp.ok as success, so
an extra key is compatible).
"""
from __future__ import annotations

import os
import sys
import threading
import types
import uuid
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))
os.environ.setdefault("NETGEN_DB_PATH", "/tmp/netgen-test-v05428-stop.db")


@pytest.fixture
def srv(monkeypatch):
    pytest.importorskip("flask")
    import run_tgen_server as s
    # Surface unhandled exceptions as HTTP 500 (what a real client sees)
    # instead of re-raising them into the test.
    monkeypatch.setitem(s.app.config, "PROPAGATE_EXCEPTIONS", False)
    # No real pgrep/pkill, DB writes or rx_worker teardown.
    import subprocess
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: types.SimpleNamespace(
            returncode=1, stdout="", stderr=""),
    )
    stopped_in_db = []
    monkeypatch.setattr(s.stream_db, "stop_stream",
                        lambda sid: stopped_in_db.append(sid) or True)
    monkeypatch.setattr(s, "_maybe_stop_dpdk_rx_for_stream",
                        lambda **kw: None)
    s._test_stopped_in_db = stopped_in_db
    return s


def _post(srv, **kw):
    with srv.app.test_client() as c:
        return c.post("/api/traffic/stop", **kw)


# ─── wrong shapes -> 400, never 500 ───


@pytest.mark.parametrize("body", [
    # /api/traffic/start shape (dict keyed by port label)
    {"streams": {"TG 1 - Port: ngt0": [
        {"interface": "ngt0", "stream_id": "abc"}]}},
    {"streams": None},
    {"streams": "ngt0"},
    {"streams": 42},
    {"streams": ["ngt0"]},
    {"streams": [{"interface": "ngt0", "stream_id": "abc"}, None]},
    {"streams": [["ngt0", "abc"]]},
], ids=["start-dict-shape", "null", "string", "int",
        "list-of-str", "list-with-null", "list-of-list"])
def test_wrong_streams_shape_is_400(srv, body):
    r = _post(srv, json=body)
    assert r.status_code == 400, (r.status_code, r.get_data(as_text=True))
    err = (r.get_json() or {}).get("error", "")
    assert "streams" in err


@pytest.mark.parametrize("body", [
    [{"interface": "ngt0", "stream_id": "abc"}],
    "streams",
    {},
    {"stream": []},
], ids=["top-level-list", "top-level-string", "empty-dict",
        "missing-streams"])
def test_wrong_top_level_body_is_400(srv, body):
    r = _post(srv, json=body)
    assert r.status_code == 400
    assert (r.get_json() or {}).get("error")


def test_invalid_json_is_400(srv):
    r = _post(srv, data="{not json", content_type="application/json")
    assert r.status_code == 400


# ─── list shape keeps working ───


def test_unknown_stream_is_reported_not_found(srv):
    sid = str(uuid.uuid4())
    r = _post(srv, json={"streams": [
        {"interface": "TG 1 - Port: ngt0", "stream_id": sid}]})
    assert r.status_code == 200
    body = r.get_json()
    assert body["stopped"] == []
    assert body["not_found"] == [sid]


def test_entry_missing_fields_is_skipped_not_rejected(srv):
    r = _post(srv, json={"streams": [{"interface": "ngt0"}, {}]})
    assert r.status_code == 200
    body = r.get_json()
    assert body["stopped"] == []
    assert body["not_found"] == []


def test_tracked_stream_is_stopped(srv):
    sid = str(uuid.uuid4())
    ev = threading.Event()
    srv.stream_tracker.add_stream({
        "interface": "ngt0", "stream_id": sid,
        "stream_name": "stop-me", "stop_event": ev,
    })
    try:
        other = str(uuid.uuid4())
        r = _post(srv, json={"streams": [
            # client label shape, normalised server-side
            {"interface": "TG 1 - Port: ngt0", "stream_id": sid,
             "stream_name": "stop-me"},
            {"interface": "ngt0", "stream_id": other},
        ]})
    finally:
        srv.stream_tracker.remove_stream_by_id("ngt0", sid)
    assert r.status_code == 200
    body = r.get_json()
    assert body["stopped"] == [{"interface": "ngt0", "stream_id": sid}]
    assert body["not_found"] == [other]
    assert ev.is_set()
    assert srv.stream_tracker.find_stream_by_id("ngt0", sid) is None
    assert sid in srv._test_stopped_in_db
