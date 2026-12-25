"""Off-UI-thread snapshot of the server's device database for the protocol
tables (BGP / OSPF / ISIS status columns).

The tables used to call GET /api/device/database/devices/<id> (or
/api/ospf/status/database/<id>) once per device or neighbor, on the UI
thread, every 20-30 s, freezing the client for N x server-latency. Now one
bulk GET runs in a QThread and the tables render from the cached rows.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable, Dict, Hashable, Optional, Tuple

from PyQt5.QtCore import QObject, QThread, pyqtSignal

from utils.devices_tab_rows import device_key

logger = logging.getLogger(__name__)

PENDING = "pending"
FOUND = "found"
MISSING = "missing"

# A table render triggers a background re-fetch when the snapshot is older.
FRESH_SEC = 2.0
# One failed fetch keeps the last rows (transient blip); more drop them so an
# unreachable server reads as Unknown/Down, as the per-device calls did.
_KEEP_ROWS_ON_FAILURES = 1
_FETCH_TIMEOUT = 10
# DeviceDatabase.get_all_devices() default LIMIT.
_SERVER_ROW_CAP = 1000
# Past the cap, per-device GETs for the rest stop after this long in all.
_TAIL_DEADLINE_SEC = 15.0
# A render skipped because a cell editor is open is retried this often.
_DEFER_MS = 1000
# Keyed re-renders keep the selection / scroll of these DevicesTab tables.
# A row is re-selected by its identity columns (a device owns several rows:
# one per BGP neighbor, per OSPF/ISIS address family, per VXLAN tunnel).
# Only columns the renders fill from config: a status-filled column (e.g.
# OSPF Interface, which shows FRR's ifaceName once adjacent) changes under
# a selected row and would silently drop it.
_TABLE_FOR_KEY = {
    "bgp": ("bgp_table", (0, 2, 3)),        # Device, Neighbor Type, Neighbor IP
    "ospf": ("ospf_table", (0, 2, 3)),      # Device, Area ID, Neighbor Type
    "isis": ("isis_table", (0, 2, 4)),      # Device, Neighbor Type, Interface (config)
    "vxlan": ("vxlan_table", (0, 5)),       # Device, VNI
}
_PROTOCOL_MARKERS = ("BGP", "OSPF", "ISIS", "IS-IS", "VXLAN")


def _uses_protocol_tables(device: Dict[str, Any]) -> bool:
    """True if a protocol/VXLAN table looks this device up."""
    if any(device.get(k) for k in ("bgp_config", "ospf_config", "isis_config",
                                   "is_is_config", "vxlan_config")):
        return True
    protos = device.get("protocols") or device.get("Protocols") or ""
    text = protos if isinstance(protos, str) else json.dumps(protos, default=str)
    return any(m in text.upper() for m in _PROTOCOL_MARKERS)


def _row_key(table, row, cols):
    # Column 0 is the device: by its id, two servers can have one of the same name
    return tuple(device_key(table, row) if c == 0 else table.item(row, c).text() if table.item(row, c) else None
                 for c in cols)


def _capture_view(table, cols):
    """Identities of the selected rows and of the current cell (the Shift+click
    anchor), and the scroll offset, of a QTableWidget."""
    try:
        rows = {i.row() for i in table.selectedIndexes()}
        cur = table.currentIndex()
        current = (_row_key(table, cur.row(), cols), cur.column()) if cur.isValid() else None
        return {_row_key(table, r, cols) for r in rows}, table.verticalScrollBar().value(), current
    except Exception:  # noqa: BLE001 — table gone or not a QTableWidget
        return None


def _restore_view(table, view, cols) -> None:
    """Re-select rows whose identity was selected (wherever they moved), in ONE
    selection change: per-row select() fires selectionChanged per row."""
    if not view:
        return
    keys, scroll, current = view
    try:
        from PyQt5.QtCore import QItemSelection, QItemSelectionModel
        model, last = table.model(), table.columnCount() - 1
        if keys:
            qsel, start = QItemSelection(), None
            for r in range(table.rowCount() + 1):
                hit = r < table.rowCount() and _row_key(table, r, cols) in keys
                if hit and start is None:
                    start = r
                elif not hit and start is not None:
                    qsel.select(model.index(start, 0), model.index(r - 1, last))
                    start = None
            if not qsel.isEmpty():
                table.selectionModel().select(qsel, QItemSelectionModel.Select)
        if current is not None:
            key, col = current
            for r in range(table.rowCount()):
                if _row_key(table, r, cols) == key:
                    idx = model.index(r, col)
                    if idx != table.currentIndex():
                        # Signals blocked: the view's currentChanged would focus a
                        # cell widget (OSPF checkboxes -> every render then bails
                        # as "editor open"), scroll to the cell (undoing the user's
                        # horizontal scroll), or scroll to it on the next Show.
                        sm = table.selectionModel()
                        was = sm.blockSignals(True)
                        try:
                            sm.setCurrentIndex(idx, QItemSelectionModel.NoUpdate)
                        finally:
                            sm.blockSignals(was)
                    break
        table.verticalScrollBar().setValue(scroll)
    except Exception:  # noqa: BLE001
        pass


class _SnapshotWorker(QThread):
    done = pyqtSignal(object)

    def __init__(self, server_url: str, want_ids):
        super().__init__()
        self._server = server_url
        self._want = list(want_ids)

    def run(self):
        out: Dict[str, Any] = {"server": self._server, "rows": {}, "ok": False, "error": ""}
        try:
            # Module-level requests.get, never a Session: run_tgen_client wraps
            # requests.get/post/... to add the server's bearer token, and a
            # Session bypasses that (every fetch 401s on an auth server).
            import requests
            r = requests.get(f"{self._server}/api/device/database/devices", timeout=_FETCH_TIMEOUT)
            if r.status_code != 200:
                out["error"] = f"HTTP {r.status_code}"
            else:
                devices = (r.json() or {}).get("devices") or []
                rows = {d["device_id"]: d for d in devices
                        if isinstance(d, dict) and d.get("device_id")}
                unreached = []
                if len(devices) >= _SERVER_ROW_CAP:
                    # The list endpoint is capped: fetch the protocol devices it
                    # left out, within a deadline; a dead server ends the tail.
                    # Ids not reached are reported, so their state isn't lost.
                    deadline = time.monotonic() + _TAIL_DEADLINE_SEC
                    tail = [did for did in self._want if did not in rows]
                    for i, did in enumerate(tail):
                        left = deadline - time.monotonic()
                        if left <= 0:
                            logger.debug("[DEVICE DB SNAPSHOT] row-cap tail hit its deadline")
                            unreached.extend(tail[i:])
                            break
                        try:
                            rr = requests.get(f"{self._server}/api/device/database/devices/{did}",
                                              timeout=min(_FETCH_TIMEOUT, left))
                            if rr.status_code == 200:
                                rows[did] = rr.json()
                        except (requests.ConnectionError, requests.Timeout):
                            unreached.extend(tail[i:])
                            break
                        except (requests.RequestException, ValueError):
                            unreached.append(did)
                out["rows"] = rows
                out["unreached"] = unreached
                out["ok"] = True
        except Exception as exc:  # noqa: BLE001 — unreachable, timeout, bad JSON
            out["error"] = exc.__class__.__name__
        self.done.emit(out)


class DeviceDbSnapshot(QObject):
    """Owned by DevicesTab. All methods run on the UI thread."""

    def __init__(self, devices_tab):
        super().__init__(devices_tab)
        self._tab = devices_tab
        self._server: Optional[str] = None
        self._rows: Dict[str, Dict[str, Any]] = {}
        self._fetched_at: Optional[float] = None
        self._stale = False
        self._fail_streak = 0
        self._worker: Optional[_SnapshotWorker] = None
        self._discard_inflight = False
        self._callbacks: Dict[Hashable, Callable[[], Any]] = {}
        self._delivering = False
        self._deferred: set = set()
        # Row-cap tail ids the last fetch didn't reach, in tail order: never
        # seen -> PENDING; they go first, in that order, in the next fetch
        # (so a tail longer than one deadline works as a ring, none starve).
        self._pending_ids: set = set()
        self._unreached: list = []

    def _server_url(self) -> Optional[str]:
        try:
            return self._tab.get_server_url(silent=True)
        except Exception:  # noqa: BLE001
            return None

    def lookup(self, device_id) -> Tuple[str, Optional[Dict[str, Any]]]:
        """(PENDING|FOUND|MISSING, row). Never touches the network. PENDING
        until the first fetch for the current server has landed."""
        server = self._server_url()
        if not server or not device_id:
            return MISSING, None
        if self._fetched_at is None or server != self._server or device_id in self._pending_ids:
            return PENDING, None
        row = self._rows.get(device_id)
        return (FOUND, row) if row is not None else (MISSING, None)

    def rows(self) -> list:
        """Every row of the current server's snapshot (empty while PENDING)."""
        if self._fetched_at is None or self._server_url() != self._server:
            return []
        return list(self._rows.values())

    def is_fresh(self, max_age: float = FRESH_SEC) -> bool:
        return (not self._stale and self._fetched_at is not None
                and self._server_url() == self._server
                and time.monotonic() - self._fetched_at <= max_age)

    def is_fetching(self) -> bool:
        return self._worker is not None

    def invalidate(self, forget_rows: bool = False) -> None:
        """Make the next render re-fetch. forget_rows: every device reads as
        MISSING until then (e.g. right after Clear All on the server)."""
        self._stale = True
        if forget_rows and self._fetched_at is not None:
            self._rows = {}
        if self._worker is not None:
            # The fetch in flight started before the rows went stale.
            self._discard_inflight = True

    def ensure_fresh(self, key: Hashable, callback: Callable[[], Any],
                     max_age: float = FRESH_SEC) -> None:
        """Call at the top of a table render: the caller renders now from the
        cache; if that is stale, a background fetch re-runs callback when it
        lands (by then the snapshot is fresh, so it doesn't fetch again)."""
        if not self.is_fresh(max_age):
            self.request_refresh(key, callback)

    def refresh_after_write(self, key: Hashable, callback: Callable[[], Any]) -> None:
        """After a server-side change (start/stop, apply): drop the cached rows'
        freshness and any fetch already in flight, and run callback once a fetch
        that started after this call has landed. Nothing stale is painted."""
        self.refresh_after_write_all({key if key is not None else callback: callback})

    def refresh_after_write_all(self, renders: Dict[Hashable, Callable[[], Any]]) -> None:
        """refresh_after_write for several tables changed by ONE write: one
        invalidate, one fetch (separate calls would discard each other's)."""
        self.invalidate()
        if not self._server_url():
            # No server to fetch from: render now (devices read MISSING),
            # don't drop the renders with the callbacks.
            self._deliver(dict(renders))
            return
        self._callbacks.update(renders)
        if self._worker is None:
            self._start_fetch()

    def is_delivering(self) -> bool:
        """True while a render queued on a fetch (or a deferred retry) is running."""
        return self._delivering

    def defer(self, key: Hashable, callback: Callable[[], Any]) -> None:
        """A delivered render had to bail (e.g. a cell editor is open): retry it
        shortly, and keep retrying while it bails, so it isn't lost."""
        if key in self._deferred:
            return
        self._deferred.add(key)

        def _retry():
            self._deferred.discard(key)
            if self._server_url() and (self._stale or self._worker is not None):
                # A write since, or a fetch in flight: render when it lands.
                self.request_refresh(key, callback)
            else:
                self._deliver({key: callback})

        from PyQt5.QtCore import QTimer
        QTimer.singleShot(_DEFER_MS, _retry)

    def request_refresh(self, key: Hashable = None, callback: Optional[Callable[[], Any]] = None,
                        max_age: float = 0.0) -> None:
        """Fetch a new snapshot off the UI thread, then run callback on the UI
        thread. One fetch in flight at a time; callbacks are keyed, so a burst
        of requests re-renders each table once. If the snapshot is younger
        than max_age, run callback now instead."""
        if callback is not None and max_age > 0 and self.is_fresh(max_age):
            self._deliver({key if key is not None else callback: callback})
            return
        if callback is not None:
            self._callbacks[key if key is not None else callback] = callback
        if self._worker is None:
            self._start_fetch()

    def _start_fetch(self) -> None:
        server = self._server_url()
        if not server:
            self._callbacks.clear()
            return
        want = []
        try:
            for devs in (getattr(self._tab.main_window, "all_devices", None) or {}).values():
                want.extend(d["device_id"] for d in devs
                            if isinstance(d, dict) and d.get("device_id") and _uses_protocol_tables(d))
        except Exception:  # noqa: BLE001
            pass
        rank = {did: i for i, did in enumerate(self._unreached)}
        want.sort(key=lambda did: rank.get(did, len(rank)))  # stable: missed ones first
        worker = _SnapshotWorker(server, want)
        worker.done.connect(self._on_done)
        try:
            from utils.qthread_keepalive import keep
            keep(worker)
        except Exception:  # noqa: BLE001
            pass
        self._worker = worker
        worker.start()

    def _on_done(self, out: Dict[str, Any]) -> None:
        self._worker = None
        if self._discard_inflight:
            # Predates an invalidate(): fetch again; queued renders wait for it.
            self._discard_inflight = False
            self._start_fetch()
            return
        server = out.get("server")
        if out.get("ok"):
            rows = out.get("rows") or {}
            unreached = list(out.get("unreached") or ())
            if server == self._server and not self._stale:
                # Past the row cap and not reached this time: keep what we had
                # (never rows from before an invalidate(), i.e. a write).
                for did in unreached:
                    if did not in rows and did in self._rows:
                        rows[did] = self._rows[did]
            self._pending_ids = {did for did in unreached if did not in rows}
            self._unreached = unreached
            self._rows = rows
            self._fail_streak = 0
        else:
            self._fail_streak += 1
            # Rows known to predate a write (invalidate() since they landed) are
            # never repainted as current, even on a first, transient failure.
            if (server != self._server or self._fail_streak > _KEEP_ROWS_ON_FAILURES
                    or self._stale):
                self._rows = {}
                self._pending_ids = set()
            logger.debug("[DEVICE DB SNAPSHOT] fetch from %s failed: %s", server, out.get("error"))
        self._server = server
        self._fetched_at = time.monotonic()
        self._stale = False
        callbacks, self._callbacks = self._callbacks, {}
        self._deliver(callbacks)

    def _deliver(self, callbacks: Dict[Hashable, Callable[[], Any]]) -> None:
        """Run queued renders; a table's selection and scroll survive its rebuild."""
        outer, self._delivering = self._delivering, True
        try:
            for key, cb in callbacks.items():
                name, cols = _TABLE_FOR_KEY.get(key, (None, ())) if isinstance(key, str) else (None, ())
                table = getattr(self._tab, name, None) if name else None
                view = _capture_view(table, cols) if table is not None else None
                self._run(cb)
                if table is not None:
                    _restore_view(table, view, cols)
        finally:
            self._delivering = outer

    @staticmethod
    def _run(cb: Callable[[], Any]) -> None:
        try:
            cb()
        except Exception as exc:  # noqa: BLE001
            logger.error("[DEVICE DB SNAPSHOT] render callback failed: %s", exc)


def ospf_status_from_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """The `ospf_status` dict GET /api/ospf/status/database/<id> builds, from a
    device row of the bulk list."""
    neighbors = row.get("ospf_neighbors")
    if isinstance(neighbors, str):
        try:
            neighbors = json.loads(neighbors) if neighbors else []
        except ValueError:
            neighbors = []
    if not isinstance(neighbors, list):
        neighbors = []
    return {
        "ospf_established": row.get("ospf_established", False),
        "ospf_state": row.get("ospf_state", "Unknown"),
        "ospf_ipv4_running": row.get("ospf_ipv4_running", False),
        "ospf_ipv6_running": row.get("ospf_ipv6_running", False),
        "ospf_ipv4_established": row.get("ospf_ipv4_established", False),
        "ospf_ipv6_established": row.get("ospf_ipv6_established", False),
        "ospf_ipv4_uptime": row.get("ospf_ipv4_uptime"),
        "ospf_ipv6_uptime": row.get("ospf_ipv6_uptime"),
        "last_ospf_check": row.get("last_ospf_check"),
        "neighbors": neighbors,
    }
