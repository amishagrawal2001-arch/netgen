"""v0.5.428 (streams bug 1) — /api/streams/stats must base "Running" on
real liveness, not on cumulative packet counters.

Pre-fix, the v0.5.393 J1 branch and the v0.5.396 M3 branch reported
status="Running" whenever ``tx_count > 0 or rx_count > 0``. Those
counters are CUMULATIVE and ``stream_db.stop_stream`` keeps them (only
the rates are zeroed), so every finished stream that ever sent a packet
read "Running" at 0 pps forever, and the server logged a WARNING for
every such stream on every poll (RFC2544 polls status=all every 250 ms).

Liveness source: every row in the streams DB is created by
/api/traffic/start AFTER ``launch_single_stream`` has added the
(interface, stream_id) pair to ``stream_tracker``, and the pair stays in
the tracker for as long as the Scapy thread / DPDK tx_worker
(single or multi-instance) runs — ``on_stream_stopped`` and the
stop/restart endpoints are the only removers. /api/traffic/restart
re-launches through the same ``launch_single_stream``. The DB counters
only advance while the stream is in the tracker (the poll thread
iterates the tracker, and ``update_stream_statistics`` only writes
Running rows), so "advancing counters" carries no liveness signal that
tracker membership doesn't already carry. The fix therefore trusts the
tracker alone.

These are behavioural tests against ``app.test_client()`` with
``stream_db.get_all_streams`` monkeypatched and the real
``stream_tracker``.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))
os.environ.setdefault("NETGEN_DB_PATH", "/tmp/netgen-test-v05428-stats.db")


@pytest.fixture(scope="module")
def srv():
    pytest.importorskip("flask")
    import run_tgen_server as s
    s.app.config["TESTING"] = True
    return s


def _row(sid, *, status, tx=0, rx=0, tx_rate=0.0, rx_rate=0.0,
         iface="ngt0", updated_at=None):
    return {
        "stream_id": sid,
        "stream_name": f"s-{sid[:6]}",
        "interface": iface,
        "rx_interface": "ngt1",
        "tx_count": tx,
        "rx_count": rx,
        "tx_rate": tx_rate,
        "rx_rate": rx_rate,
        "status": status,
        "tg_id": 1,
        "stream_config": {},
        "updated_at": updated_at or datetime.now(timezone.utc).isoformat(),
    }


def _patch_db(monkeypatch, srv, rows_by_status):
    """rows_by_status: {status_filter_or_None: [rows]}."""
    def _fake(status=None, tg_id=None, **_kw):
        if status is None:
            return list(rows_by_status.get(None, []))
        return list(rows_by_status.get(status, []))
    monkeypatch.setattr(srv.stream_db, "get_all_streams", _fake)


def _get(srv, query="status=all"):
    with srv.app.test_client() as c:
        r = c.get(f"/api/streams/stats?{query}")
    assert r.status_code == 200
    return {(s["interface"], s["stream_id"]): s
            for s in r.get_json()["active_streams"]}


def _track(srv, sid, iface="ngt0"):
    srv.stream_tracker.add_stream({
        "interface": iface,
        "stream_id": sid,
        "stream_name": f"s-{sid[:6]}",
        "stop_event": threading.Event(),
    })


def _untrack(srv, sid, iface="ngt0"):
    srv.stream_tracker.remove_stream_by_id(iface, sid)


def _warnings_for(caplog, sid):
    return [r for r in caplog.records
            if r.levelno >= logging.WARNING and sid in r.getMessage()]


# ─── finished streams: DB Stopped, counters > 0, not in tracker ───


def test_finished_stream_with_counters_reports_stopped(srv, monkeypatch):
    """The live srv01 case: 30 s / 100 pps scapy stream finished with
    tx=3025, tracker has no row, DB says Stopped. Pre-fix: 'Running'
    forever."""
    sid = str(uuid.uuid4())
    row = _row(sid, status="Stopped", tx=3025, rx=3025)
    _patch_db(monkeypatch, srv, {None: [row]})
    got = _get(srv)[("ngt0", sid)]
    assert got["status"] == "Stopped"
    assert got["tx_rate"] == 0.0 and got["rx_rate"] == 0.0
    # Historical totals are still reported for the final tally.
    assert got["tx_count"] == 3025
    assert got["rx_count"] == 3025


def test_finished_stream_does_not_log_drift_warning_each_poll(
        srv, monkeypatch, caplog):
    sid = str(uuid.uuid4())
    _patch_db(monkeypatch, srv,
              {None: [_row(sid, status="Stopped", tx=3025)]})
    caplog.set_level(logging.WARNING)
    for _ in range(5):
        _get(srv)
    assert _warnings_for(caplog, sid) == []


# ─── J1 path: DB Running, not in tracker, counters > 0 ───


def test_db_running_not_in_tracker_is_corrected_to_stopped_even_with_counters(
        srv, monkeypatch):
    """Window between on_stream_stopped dropping the tracker row and the
    2 s poll thread writing Stopped (or the poll thread being dead):
    pre-fix the J1 branch kept reporting Running because tx_count > 0."""
    sid = str(uuid.uuid4())
    _patch_db(monkeypatch, srv, {
        None: [_row(sid, status="Running", tx=3025, tx_rate=100.0)],
    })
    got = _get(srv)[("ngt0", sid)]
    assert got["status"] == "Stopped"
    assert got["tx_rate"] == 0.0 and got["rx_rate"] == 0.0


def test_db_running_not_in_tracker_warning_is_rate_limited(
        srv, monkeypatch, caplog):
    sid = str(uuid.uuid4())
    _patch_db(monkeypatch, srv, {
        None: [_row(sid, status="Running", tx=10)],
    })
    caplog.set_level(logging.WARNING)
    for _ in range(5):
        _get(srv)
    warns = _warnings_for(caplog, sid)
    assert len(warns) == 1, [w.getMessage() for w in warns]
    assert "correcting to 'Stopped'" in warns[0].getMessage()


def test_db_running_zero_counters_not_in_tracker_still_stopped(
        srv, monkeypatch):
    sid = str(uuid.uuid4())
    _patch_db(monkeypatch, srv, {None: [_row(sid, status="Running")]})
    assert _get(srv)[("ngt0", sid)]["status"] == "Stopped"


# ─── tracker membership is the liveness source ───


def test_db_running_and_in_tracker_reports_running(srv, monkeypatch):
    sid = str(uuid.uuid4())
    _patch_db(monkeypatch, srv, {
        None: [_row(sid, status="Running", tx=500, tx_rate=100.0)],
    })
    _track(srv, sid)
    try:
        got = _get(srv)[("ngt0", sid)]
    finally:
        _untrack(srv, sid)
    assert got["status"] == "Running"
    assert got["tx_rate"] == 100.0


def test_restart_reuse_db_stopped_in_tracker_reports_running_warns_once(
        srv, monkeypatch, caplog):
    """/api/traffic/restart reuses the stream_id and re-adds the tracker
    row without re-registering in the DB, so the DB can stay 'Stopped'
    while the stream runs. The M3 tracker half must keep working, and
    the drift WARNING must fire once per state change, not per poll."""
    sid = str(uuid.uuid4())
    _patch_db(monkeypatch, srv, {
        None: [_row(sid, status="Stopped", tx=0, tx_rate=0.0)],
    })
    caplog.set_level(logging.WARNING)
    _track(srv, sid)
    try:
        for _ in range(4):
            assert _get(srv)[("ngt0", sid)]["status"] == "Running"
        assert len(_warnings_for(caplog, sid)) == 1
        # Stream ends -> tracker row gone -> consistent Stopped, no
        # further warning.
        _untrack(srv, sid)
        for _ in range(3):
            assert _get(srv)[("ngt0", sid)]["status"] == "Stopped"
        assert len(_warnings_for(caplog, sid)) == 1
        # Restarted again -> drift again -> one new warning.
        _track(srv, sid)
        for _ in range(3):
            assert _get(srv)[("ngt0", sid)]["status"] == "Running"
        assert len(_warnings_for(caplog, sid)) == 2
    finally:
        _untrack(srv, sid)


def test_same_stream_id_on_two_interfaces_both_running(srv, monkeypatch):
    """stream_tracker.get_stream_stats() de-dups by stream_id, so a sid
    tracked on two interfaces used to expose only ONE (iface, sid) key;
    with zero counters the second interface was painted Stopped. The
    liveness lookup must use every tracked (interface, stream_id) pair
    now that the counter fallback is gone."""
    sid = str(uuid.uuid4())
    _patch_db(monkeypatch, srv, {None: [
        _row(sid, status="Running", iface="ngt0"),
        _row(sid, status="Running", iface="ngt2"),
    ]})
    _track(srv, sid, "ngt0")
    _track(srv, sid, "ngt2")
    try:
        got = _get(srv)
    finally:
        _untrack(srv, sid, "ngt0")
        _untrack(srv, sid, "ngt2")
    assert got[("ngt0", sid)]["status"] == "Running"
    assert got[("ngt2", sid)]["status"] == "Running"


# ─── default status=Running query: recently-stopped fallback ───


def test_default_query_fallback_returns_recently_stopped_as_stopped(
        srv, monkeypatch, caplog):
    """No Running rows -> the handler returns streams stopped within the
    last 300 s. Its own comment says they come back with
    status='Stopped'; pre-fix M3 flipped every one with tx_count > 0 to
    'Running' (and warned)."""
    sid = str(uuid.uuid4())
    _patch_db(monkeypatch, srv, {
        "Running": [],
        "Stopped": [_row(sid, status="Stopped", tx=3025)],
    })
    caplog.set_level(logging.WARNING)
    got = _get(srv, query="")  # default status=Running
    assert ("ngt0", sid) in got
    assert got[("ngt0", sid)]["status"] == "Stopped"
    assert got[("ngt0", sid)]["tx_rate"] == 0.0
    assert _warnings_for(caplog, sid) == []


def test_a_stopped_stream_stays_while_another_one_runs(srv, monkeypatch):
    """Its row went away and came back when the other one ended."""
    ran, done = str(uuid.uuid4()), str(uuid.uuid4())
    _patch_db(monkeypatch, srv, {
        "Running": [_row(ran, status="Running", tx=10)],
        "Stopped": [_row(done, status="Stopped", tx=3025, rx=3025),
                    _row(ran, status="Stopped", tx=5)],
    })
    monkeypatch.setattr(srv.stream_tracker, "active_keys",
                        lambda: {("ngt0", ran)})
    got = _get(srv, query="")
    assert {sid: (r["status"], r["tx_count"]) for (_i, sid), r in got.items()} == {
        ran: ("Running", 10), done: ("Stopped", 3025)}
    # Who asks for the running ones gets those.
    assert list(_get(srv, query="status=Running")) == [("ngt0", ran)]
