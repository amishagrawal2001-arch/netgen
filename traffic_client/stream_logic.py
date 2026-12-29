# stream_logic.py
import logging
import os
import uuid
import requests

logger = logging.getLogger(__name__)
from PyQt5.QtWidgets import QMessageBox
from PyQt5.QtCore import QTimer, QSize, Qt, QThread
from PyQt5.QtWidgets import QApplication
from PyQt5.QtGui import QIcon
from PyQt5.QtWidgets import QTableWidgetItem
from utils.qicon_loader import r_icon
from traffic_client.start_notes import StartNotes
from utils.stream_ports import counted_elsewhere, for_server, split_port
from utils.wait_for_worker import run_and_wait


def _normalize_interface(text: str) -> str:
    """Strip "TG N - ", "Port: ", surrounding whitespace, and any trailing junk.
    Returns just the bare interface name (e.g. "ens5np0").
    """
    if not text:
        return ""
    s = str(text).strip().strip('"').rstrip(",")
    if " - " in s:
        s = s.split(" - ", 1)[-1].strip()
    if "Port:" in s:
        s = s.replace("Port:", "").strip()
    if ":" in s:
        s = s.rsplit(":", 1)[-1].strip()
    parts = s.split()
    return parts[-1] if parts else s


def find_port_key(streams: dict, port_text: str):
    """Resolve a UI/table port string to the actual key in `streams`.

    self.streams is keyed by labels like "TG 0 - Port: ens5np0", but the table
    column may carry just "ens5np0" or "Port: ens5np0". This is the single source
    of truth for that mapping — every start/stop/edit path should call it instead
    of reinventing the normalization, which has historically drifted between sites.

    With several servers it says "TG 1 - ens5np0", and then only that one is
    meant. A bare name counts when one server alone has it.
    """
    tg, name = split_port(port_text)
    same = [key for key in streams if name and split_port(key)[1] == name
            and (not tg or split_port(key)[0] in ("", tg))]
    return same[0] if len({split_port(key)[0] for key in same}) == 1 else None


def _why_refused(server_url: str, resp) -> str:
    """What the user reads when a server did not do what it was asked. A 409
    says in words which stream did not start, and why."""
    try:
        error = resp.json().get("error") if resp.status_code == 409 else ""
    except Exception:
        error = ""
    return str(error or f"{server_url}: HTTP {resp.status_code} {(resp.text or '').strip()[:300]}")


def _some(names: list, most: int = 3) -> str:
    """The names for a message that must stay short: one, two, three and
    29 more."""
    more = f" and {len(names) - most} more" if len(names) > most else ""
    return ", ".join(names[:most]) + more


def _restarted_in(resp):
    """The streams that the answer to Restart says it has restarted."""
    try:
        return [e for e in resp.json().get("restarted_streams") or [] if isinstance(e, dict)]
    except Exception:       # an older server, or no JSON
        return []


def _started_in(resp) -> set:
    """The ids of the streams that the server has started."""
    try:
        return {row.get("stream_id") for row in resp.json()["started_streams"]
                if not row.get("error")}
    except (ValueError, KeyError, TypeError, AttributeError):
        return set()


def _split_refused(resp, streams: list) -> tuple:
    """(the streams that the server did not refuse, {why: those it did}), for
    the answer to a start or a restart. A port that DPDK has is a reason."""
    try:
        why = {row["stream_id"]: row["error"]
               for row in resp.json().get("refused_streams") or ()}
    except Exception:
        why = {}
    others, refused = [], {}
    for stream in streams:
        if stream.get("stream_id") in why:
            refused.setdefault(why[stream["stream_id"]], []).append(stream)
        else:
            others.append(stream)
    return others, refused


def _ended_in(resp) -> set:
    """The streams that a restart has ended and could not start again. Any
    other one that was refused runs on."""
    try:
        return {row["stream_id"] for row in resp.json().get("refused_streams") or ()
                if row.get("ended")}
    except Exception:
        return set()


def _names_of(streams: list) -> str:
    return _some([s.get("name") or s.get("protocol_selection", {}).get("name", "")
                  for s in streams])


def _pcap_of(stream: dict) -> dict:
    """The PCAP settings of a stream. An older Edit left them only inside
    protocol_selection."""
    return (stream.get("pcap_stream")
            or stream.get("protocol_selection", {}).get("pcap_stream") or {})


class _Together:
    """Streams that are started with one click, on one server or on several.

    What starts on a card takes some packets from the streams that it counts
    already. A server has all its receivers and senders ready before one sends,
    and when it is asked more than once or there are others, it waits until
    all of them are ready. An older server knows nothing of that and sends at
    once."""

    def __init__(self, client, several):
        self._client, self._several = client, several
        self._asked, self._ids = [], set()

    def start(self, server_url, payload):
        return self._post(server_url, "start", payload, (10, 15),
                          [one for some in payload["streams"].values() for one in some])

    def restart(self, server_url, payload):     # it ends them first
        return self._post(server_url, "restart", payload, (8, 25), payload["streams"])

    def _post(self, server_url, action, payload, timeout, streams):
        self._ids.update(one.get("stream_id") for one in streams)
        if self._several:
            payload["hold"] = uuid.uuid4().hex
            self._asked.append((server_url, payload["hold"]))
        # Its receiver takes a stream two seconds, and ten at most.
        return self._client._post_traffic_async(
            server_url, action, payload, timeout=(timeout[0], timeout[1] + 10 * len(streams)))

    def go(self):
        for server_url, hold in self._asked:
            try:
                self._client._post_async(f"{server_url}/api/traffic/go", {"hold": hold}, 5)
            except Exception as e:      # it sends without it, a little later
                logger.warning(f"[START] {server_url} was not told to send: {e}")
        if self._asked:                 # their time begins now
            for stream_id, timer in getattr(self._client, "_stop_timers", {}).items():
                if stream_id in self._ids:
                    timer.start()


class _TrafficPostWorker(QThread):
    """One-shot QThread that runs requests.post off the UI thread.

    Used by TrafficGenClientStreamLogic._post_traffic_async() to wrap the
    /api/traffic/{start,stop} POST calls. Without this, a slow server
    (which is normal under load — start/stop touches the database, the
    DPDK launcher fork, and tx_worker handshake) would block the UI for
    up to 10–15 seconds while the click handler waits for the response,
    freezing the entire app including the live stats chart.

    The worker stores the requests.Response (or the exception) on
    instance attributes; the caller pumps a local QEventLoop until our
    finished signal fires, then reads the result. Net effect: the call
    site reads as a blocking POST but the UI keeps repainting.
    """

    def __init__(self, url, payload, timeout, parent=None):
        super().__init__(parent)
        self._url = url
        self._payload = payload
        self._timeout = timeout
        self.response = None
        self.error = None

    def run(self):
        try:
            self.response = requests.post(
                self._url, json=self._payload, timeout=self._timeout
            )
        except Exception as e:
            self.error = e


class _HttpGetWorker(QThread):
    """One-shot QThread mirror of _TrafficPostWorker for GET requests.

    Used by _get_async() to fetch /api/interfaces (and similar) without
    freezing the UI. The Edit Stream and Add Stream dialogs need a list
    of available RX ports per server, and the previous code did one
    sync requests.get(timeout=5) per online TG on the UI thread —
    opening Edit on a chassis with one offline TG cost a 5s freeze
    while that GET timed out.
    """

    def __init__(self, url, timeout, parent=None):
        super().__init__(parent)
        self._url = url
        self._timeout = timeout
        self.response = None
        self.error = None

    def run(self):
        try:
            self.response = requests.get(self._url, timeout=self._timeout)
        except Exception as e:
            self.error = e


class _PcapUploadWorker(QThread):
    """One-shot QThread for streaming PCAP file uploads.

    Same pattern as _TrafficPostWorker / _HttpGetWorker but for
    multipart file uploads. Opens the file inside run() (i.e. on the
    worker thread) so the local file handle is closed before we read
    the response back, and the UI thread never owns the descriptor.

    Previously upload_pcap_to_server did a synchronous
    requests.post(files=..., timeout=15) on the UI thread, so the app
    froze for the full upload duration whenever the user started a
    PCAP-replay stream — which can be tens of seconds for moderately
    large captures over a slow link, and the 15s socket timeout
    silently truncated bigger ones.
    """

    def __init__(self, url, local_path, timeout, parent=None):
        super().__init__(parent)
        self._url = url
        self._local_path = local_path
        self._timeout = timeout
        self.response = None
        self.error = None

    def run(self):
        try:
            filename = os.path.basename(self._local_path)
            with open(self._local_path, "rb") as f:
                files = {"file": (filename, f)}
                self.response = requests.post(
                    self._url, files=files, timeout=self._timeout
                )
        except Exception as e:
            self.error = e


class TrafficGenClientStreamLogic:
    # ---------- helpers ----------

    def _take_out_refused(self, resp, per_port):
        """({port: the streams that were not refused}, what to tell the user
        about the others). Those are not running, and are painted so."""
        rows = {s.get("stream_id"): row for items in per_port.values() for s, row in items}
        left, told = {}, []
        for port, items in per_port.items():
            others, refused = _split_refused(resp, [s for s, _row in items])
            if others:
                left[port] = [(s, rows[s.get("stream_id")]) for s in others]
            for why, streams in refused.items():
                told.append(f"{_names_of(streams)}: {why}")
                for s in streams:
                    sid = s["stream_id"]
                    if rows[sid] is not None:
                        self.update_stream_status(rows[sid], "red", stream_id=sid)
                    self._streams_in_flight().discard(sid)
        return left, told

    def _post_traffic_async(self, server_url, action, payload, timeout=15):
        """Synchronous-looking wrapper around requests.post that runs the
        actual HTTP call in a background QThread.

        Behaves identically to ``requests.post(...)`` from the caller's
        perspective: returns a Response on HTTP completion, raises on
        transport error. The difference is that while the POST is in
        flight, this method pumps a local QEventLoop so the UI thread
        keeps processing paint events, timers, and (importantly) the
        live throughput chart's polling tick. No more multi-second
        freezes when the user clicks Start or Stop.

        Re-entrance protection (a user clicking Start/Stop again while
        we're pumping the loop) is handled by the existing
        _streams_in_flight() set in start_stream / stop_stream and by
        button.setDisabled() on the Start/Stop-ALL toggle.
        """
        sent = self._take_edits(
            s.get("stream_id") for some in payload["streams"].values() for s in some
        ) if action == "start" else set()
        try:
            resp = self._post_async(f"{server_url}/api/traffic/{action}", payload, timeout)
            sent -= _started_in(resp)
        finally:
            if sent:
                self._give_back_edits(sent)
        # 409: some streams were refused, others have been restarted.
        if action in ("stop", "restart") and (resp.ok or resp.status_code == 409):
            self.count_ended_runs(server_url, resp)
        return resp

    def _post_async(self, url, payload, timeout):
        """See _post_traffic_async()"""
        worker = _TrafficPostWorker(url, payload, timeout)
        run_and_wait(worker)
        resp = worker.response
        err = worker.error
        # Permanent keepalive instead of an immediate deleteLater. On
        # PyQt5 5.15.11 + Python 3.14, returning from this function drops
        # the only ref to `worker` before Qt's scheduled deleteLater
        # runs; PyQt's wrapper destructor then deletes the C++ QThread
        # while Qt's post-run() teardown is still settling → SIGABRT.
        # _keepalive_worker holds the ref and trims it safely later.
        # (self may be a non-keepalive context in rare reuse; guard it.)
        if hasattr(self, "_keepalive_worker"):
            self._keepalive_worker(worker)
        if err is not None:
            raise err
        return resp

    def _get_async(self, url, timeout=5):
        """Synchronous-looking wrapper around requests.get that runs the
        actual HTTP call in a background QThread.

        Used by Edit Stream and Add Stream when they need to fetch the
        list of available RX ports per server. Same pattern as
        _post_traffic_async — pumps a local QEventLoop so the UI stays
        responsive while the GET is in flight, then returns the real
        requests.Response (or raises on transport error). Critical when
        a TG is unreachable: previously the sync GET timed out on the
        UI thread for ~5s, freezing the app before the dialog opened.
        """
        worker = _HttpGetWorker(url, timeout)
        run_and_wait(worker)
        resp = worker.response
        err = worker.error
        # Permanent keepalive — see _post_traffic_async / _keepalive_worker.
        if hasattr(self, "_keepalive_worker"):
            self._keepalive_worker(worker)
        if err is not None:
            raise err
        return resp

    def _streams_in_flight(self) -> set:
        """Set of stream_ids that currently have a start/stop request outstanding.

        Lazy-initialised so the mixin works regardless of when the host class's
        __init__ runs. Used to refuse a second start/stop on the same stream
        while the previous request is in flight, eliminating the start-vs-stop
        race that previously left stream state up to server-side ordering.
        """
        if not hasattr(self, "_in_flight_stream_ids"):
            self._in_flight_stream_ids = set()
        return self._in_flight_stream_ids


    def _prepare_tx_rate(self, stream: dict) -> dict:
        """
        Normalize the selected rate into a canonical dict the server can consume.
        Prefers top-level keys and falls back to protocol_selection keys.
        Returns one of:
          {"mode":"line"}
          {"mode":"pps","pps":int}
          {"mode":"bps","bps":int}          # bits per second
          {"mode":"load","percent":float}   # 1..100
        """
        ps = stream.get("protocol_selection", {})

        rt = (stream.get("stream_rate_type")
              or ps.get("stream_rate_type")
              or "Packets Per Second (PPS)").strip()

        def _get(key, default):
            return (stream.get(key) or ps.get(key) or default)

        if rt == "Line Rate":
            return {"mode": "line"}

        if rt.startswith("Packets Per Second"):
            pps_raw = _get("stream_pps_rate", "1000")
            pps = int(str(pps_raw) or "1000")
            logger.debug(f"[RATE DEBUG] PPS mode - stream.get('stream_pps_rate')={stream.get('stream_pps_rate')}, ps.get('stream_pps_rate')={ps.get('stream_pps_rate')}, resolved={pps}")
            return {"mode": "pps", "pps": max(1, pps)}

        if rt.startswith("Bit Rate"):
            # value provided in Mbps from the dialog
            mbps_str = str(_get("stream_bit_rate", "100")) or "100"
            mbps = float(mbps_str)
            bps = int(mbps * 1_000_000)
            return {"mode": "bps", "bps": max(1, bps)}

        if rt.startswith("Load"):
            pct = float(str(_get("stream_load_percentage", "50")) or "50")
            pct = max(1.0, min(100.0, pct))
            return {"mode": "load", "percent": pct}

        # fallback (legacy/default)
        pps = int(str(_get("stream_pps_rate", "1000")) or "1000")
        return {"mode": "pps", "pps": max(1, pps)}

    # inside TrafficGenClientStreamLogic

    def _prepare_duration(self, stream):
        """
        Returns a dict with {mode, seconds, continuous} using top-level or protocol_selection values.
        Mode: "Continuous" or "Seconds".
        """
        ps = stream.get("protocol_selection", {})
        mode = (stream.get("stream_duration_mode")
                or ps.get("stream_duration_mode")
                or "Continuous")
        mode = str(mode).strip()

        # seconds may be stored as str; normalize to int
        sec_raw = (stream.get("stream_duration_seconds")
                   or ps.get("stream_duration_seconds")
                   or 0)
        try:
            seconds = int(sec_raw)
        except Exception:
            seconds = 0
        seconds = max(0, seconds)

        return {
            "mode": mode,
            "seconds": seconds,
            "continuous": (mode.lower() == "continuous")
        }

    def _find_port_key_for_stream(self, stream_id):
        """Find the self.streams dict key (e.g. 'TG 0 - eth1') for a given stream_id."""
        for port_key, stream_list in self.streams.items():
            for s in stream_list:
                if s.get("stream_id") == stream_id:
                    return port_key
        return None

    def _port_key_of_row(self, name_item, port_text):
        """The key in self.streams for a row of the table. The name of the
        port decides only for a row without a stream_id."""
        sid = name_item.data(Qt.UserRole) if name_item else None
        if sid:
            return self._find_port_key_for_stream(sid)
        return find_port_key({key: 1 for key, streams in self.streams.items() if streams},
                             port_text)

    def _pcap_was_sent(self, stream, server_path):
        """Remember where the server keeps the PCAP file of this stream."""
        if not hasattr(self, "_pcap_on_server"):
            self._pcap_on_server = {}  # { stream_id: (user's file, server's file) }
        self._pcap_on_server[stream["stream_id"]] = (
            _pcap_of(stream).get("pcap_file_path"), server_path)

    def _pcap_there(self, stream):
        """Where the server has the PCAP file of this stream, "" when it does
        not have it."""
        pcap = _pcap_of(stream)
        local, path = getattr(self, "_pcap_on_server", {}).get(
            stream.get("stream_id"), (None, None))
        return path if pcap.get("pcap_enabled") and local == pcap.get("pcap_file_path") else ""

    def _cannot_send_with_dpdk(self, server_url):
        """Whether the server says that it has no DPDK. Asked now: it may have
        been installed a moment ago. False when the server does not say."""
        from traffic_client.dpdk_menu_actions import (
            cache_dpdk_status, get_cached_dpdk_status, lacks_dpdk)
        from utils.dpdk_orchestrator import with_true_iommu
        try:
            answer = self._get_async(f"{server_url.rstrip('/')}/api/dpdk/status", timeout=5)
            if answer.ok:
                cache_dpdk_status(server_url, with_true_iommu(answer.json()))
        except Exception as why:
            logger.debug(f"[START] {server_url} does not say how DPDK is: {why}")
        return lacks_dpdk(get_cached_dpdk_status(server_url, ttl_s=120))

    def _receiver_there(self, port):
        """How the server that sends has this port of another one count: with
        a ticket for it. Or why it can't."""
        tg, name = split_port(port)
        server = next((one for one in self.server_interfaces or ()
                       if str(one.get("tg_id")) == tg and one.get("address")), None)
        if server is None:
            return {"not_counted": f"TG {tg} is not in the list of servers"}
        url = server["address"].rstrip("/")
        try:
            answer = self._post_async(f"{url}/api/receive/ticket", {}, timeout=5)
        except requests.RequestException as why:
            logger.warning(f"[START] no ticket from {url}: {why}")
            return {"not_counted": f"TG {tg} does not answer"}
        try:
            said = answer.json()
            return {"url": url, "ticket": said["ticket"], "at": said.get("at"),
                    "interface": name, "name": f"TG {tg}"}
        except (ValueError, KeyError, TypeError):
            logger.warning(f"[START] no ticket from {url}: HTTP {answer.status_code}")
            return {"not_counted": f"TG {tg} runs an older netgen that can't count for another "
                                   "server. Upgrade it" if answer.status_code in (404, 405) else
                                   f"TG {tg} refuses it (HTTP {answer.status_code})"}

    def _for_server(self, stream, port, receivers=None):
        """The stream as the server gets it: with the path of its PCAP file
        there. The stream itself keeps the user's file, for the next start.
        ``receivers``: {port of another server: how it counts}, for all
        streams of one request."""
        there, receivers = counted_elsewhere(stream, port), {} if receivers is None else receivers
        if there and there not in receivers:
            receivers[there] = self._receiver_there(there)
        path = self._pcap_there(stream)
        sent = for_server(stream, port, receivers.get(there))
        return dict(sent, pcap_stream=dict(_pcap_of(stream), pcap_file_path=path)) if path else sent

    def _count_from_zero(self, started):
        """The server counts a stream from 0 when it starts it, so what Clear
        Stats took off the last run no longer holds. ``started``: its answer."""
        baselines = getattr(self, "_stream_baselines", None) or {}
        for entry in started or []:
            if not entry.get("error"):
                baselines.pop(entry.get("stream_id"), None)

    def _stop_stream_by_id(self, server_url, interface, stream_id, row_idx=None):
        """POST a stop for a single stream_id, update UI + local state (do NOT flip 'enabled').
        Returns "" when it is stopped, else why not.

        Used by both the duration-expiry auto-stop QTimer and any other
        single-stream stop callsite. Participates in `_streams_in_flight()`
        so a user-initiated Stop click that lands while this method is
        pumping the QEventLoop (via _post_traffic_async) can't fire a
        second /stop for the same stream — the audit flagged this as a
        timer-vs-user race that produced "Could not reach" log noise the
        user couldn't trace.
        """

        # ⏹️ Cancel any pending auto-stop timer for this stream_id
        try:
            if hasattr(self, "_stop_timers"):
                t = self._stop_timers.pop(stream_id, None)
                if t:
                    t.stop()
        except Exception:
            pass

        # Reserve the in-flight slot so a parallel user-click on Stop for
        # the same stream_id is rejected. start_stream / stop_stream both
        # check this set before firing.
        in_flight = self._streams_in_flight()
        if stream_id in in_flight:
            logger.info(
                f"[AUTO-STOP] Skipping {stream_id} on {server_url} — "
                f"another stop is already in flight"
            )
            return "another request for it is on its way"
        in_flight.add(stream_id)

        try:
            # Look up stream_name for the payload — kept here for
            # consistency with Stop Selected / Stop All so the server
            # can fall back on name matching if stream_id misses
            # (audit LOW #16). Best-effort; missing it isn't fatal.
            sname = ""
            for s in self.streams.get(self._find_port_key_for_stream(stream_id) or "", []):
                if s.get("stream_id") == stream_id:
                    sname = (s.get("name")
                             or s.get("protocol_selection", {}).get("name")
                             or "")
                    break
            payload = {"streams": [{
                "interface": interface,
                "stream_id": stream_id,
                "stream_name": sname,
            }]}
            resp = self._post_traffic_async(server_url, "stop", payload, timeout=15)
            ok = resp.ok
            why = "" if ok else _why_refused(server_url, resp)
        except Exception as e:
            logger.error(f"[AUTO-STOP] {server_url} stream_id={stream_id}: {e}")
            ok, why = False, f"{server_url} did not answer ({e})"
        finally:
            in_flight.discard(stream_id)

        # v0.5.394 (audit streams K5): the pre-fix code always mutated
        # local status to "stopped" and painted the row red regardless
        # of whether the server actually confirmed the stop. Same
        # non-authoritative-signal problem class as the v0.5.393 J1/J2
        # fixes: if the stop POST failed (network error, server 5xx),
        # the tx_worker is likely STILL running and the DB still says
        # Running — but the client is now lying to the UI saying it
        # stopped. On the next stats poll, J2's counter-advance
        # override would flip it back to green, causing a red→green
        # flicker AND leaving the operator confused about whether
        # their stop request landed. Now: only paint red + mark
        # stopped when the server confirmed (`ok`). On failure, log
        # a warning and leave the row's status hint alone — the next
        # poll cycle will resolve it authoritatively (green if still
        # running, red if the tx_worker actually died anyway).
        if ok:
            port_key = self._find_port_key_for_stream(stream_id)
            if port_key and port_key in self.streams:
                for s in self.streams[port_key]:
                    if s.get("stream_id") == stream_id:
                        s["status"] = "stopped"
                        break

            # v0.5.405 (audit stats-W2): pin the stop so the next
            # poll's J2 counter-advance override can't flip us back
            # to green if one final in-flight stats batch arrives.
            try:
                if hasattr(self, "_pin_client_stop"):
                    self._pin_client_stop(stream_id)
            except Exception:
                pass
            if row_idx is not None:
                self.update_stream_status(row_idx, "red", stream_id=stream_id)
            self.update_stream_table()
            logger.info(f"[AUTO-STOP OK] stream_id={stream_id} on {server_url}")
        else:
            logger.warning(
                f"[AUTO-STOP WARN] stream_id={stream_id} on {server_url} "
                f"— stop request did NOT confirm; leaving local status "
                f"alone. Next stats poll will resolve authoritatively."
            )
        return why

    def _schedule_stream_auto_stop(self, server_url, port_label, stream_obj, row_idx, engine=None):
        """
        If duration mode is 'Seconds' (>0), schedule a one-shot timer to stop this stream_id.
        ``engine``: what sends it, if the server said it. DPDK ends a stream by itself, when
        all its packets are out; its time begins only when the port has a link. So this timer
        is late then, for a stream that did not end.
        """
        # lazy-init dict of timers
        if not hasattr(self, "_stop_timers"):
            self._stop_timers = {}

        d = (stream_obj.get("tx_duration")
             or self._prepare_duration(stream_obj))
        mode = str(d.get("mode", "Continuous"))
        seconds = int(d.get("seconds", 0) or 0)
        if mode.lower() != "seconds" or seconds <= 0:
            return  # nothing to schedule
        if engine == "dpdk":
            seconds += 15

        sid = stream_obj.get("stream_id")
        if not sid:
            return

        # cancel any previous timer for this stream_id
        old = self._stop_timers.pop(sid, None)
        if old and isinstance(old, QTimer):
            try:
                old.stop()
            except Exception:
                pass

        # resolve interface the backend expects in /stop
        interface = stream_obj.get("interface")
        if not interface:
            try:
                interface = port_label.split(" - ")[1].strip()
            except Exception:
                interface = port_label

        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(
            lambda sid=sid, url=server_url, iface=interface, r=row_idx:
            self._stop_stream_by_id(url, iface, sid, row_idx=r)
        )
        timer.start(seconds * 1000)
        self._stop_timers[sid] = timer
        logger.info(f"[AUTO-STOP] Scheduled in {seconds}s for stream_id={sid}")

    def _cancel_all_auto_stop_timers(self):
        """Cancel every pending auto-stop QTimer.

        Called from the session-reload paths (load_session and friends in
        menu_actions.py) which reset self.streams = {}. Without this, any
        timer scheduled for a stream that's about to vanish from
        self.streams keeps firing — _stop_stream_by_id then can't find
        the port_key, the local update silently no-ops, and the server
        gets an orphan /stop POST against the OLD server_url+stream_id
        pair that the user can't correlate to any action they took.
        Audit LOW #13.
        """
        timers = getattr(self, "_stop_timers", None)
        if not timers:
            return
        cancelled = 0
        for sid, t in list(timers.items()):
            try:
                if isinstance(t, QTimer):
                    t.stop()
                cancelled += 1
            except Exception:
                pass
        timers.clear()
        if cancelled:
            logger.info(f"[AUTO-STOP] Cancelled {cancelled} pending timer(s) on session reload")

    def _cancel_auto_stop_timer(self, stream_id):
        """Cancel any pending auto-stop QTimer for this stream_id.

        Called from edit_selected_stream / remove_selected_stream so a
        timer scheduled when a 10s-duration stream was started doesn't
        fire after the stream has been edited (potentially a different
        duration now) or removed (stream_id no longer exists locally).
        Without this, the timer fires _stop_stream_by_id with a stale
        stream_id and the server gets an orphan /stop POST that the
        user can't correlate to any action they took.
        """
        if not stream_id:
            return
        try:
            timers = getattr(self, "_stop_timers", None)
            if not timers:
                return
            t = timers.pop(stream_id, None)
            if t and isinstance(t, QTimer):
                t.stop()
                logger.debug(f"[AUTO-STOP] Cancelled pending timer for {stream_id}")
        except Exception as e:
            logger.debug(f"[AUTO-STOP] Cancel-timer error for {stream_id}: {e}")

    def _selected_stream_rows(self):
        """
        Return sorted, unique selected row indices even if the user selected individual cells.
        Works regardless of selection behavior/mode.
        """
        sel = self.stream_table.selectionModel()
        if not sel:
            return []
        # union of selected rows and indexes (covers cell selections too)
        rows = {i.row() for i in sel.selectedRows()}
        rows.update({i.row() for i in sel.selectedIndexes()})
        return sorted(rows)

    @staticmethod
    def _normalize_interface_label(port_label: str) -> str:
        # "TG 1 - eth0" -> "eth0"
        try:
            return port_label.split(" - ", 1)[1].strip()
        except Exception:
            return port_label

    def _server_for_port(self, port_label: str):
        """Find the server dict for a table 'Interface' label like 'TG 3 - eth1'."""
        try:
            tg_part = port_label.split(" - ", 1)[0]  # "TG 3"
            tg_id = tg_part.replace("TG", "").strip()
        except Exception:
            tg_id = None

        for srv in getattr(self, "server_interfaces", []):
            if str(srv.get("tg_id")) == str(tg_id):
                return srv
        return None

    # ---------- actions ----------


    def start_stream(self):
        """Start the selected streams (incl. PCAP), normalize rate/duration, update UI, and schedule auto-stop.
           Also updates the single Start/Stop-ALL toggle if anything starts."""
        # 1) gather selection - support both row and cell selection
        try:
            selection_model = self.stream_table.selectionModel()
            # Get selected rows (works with both SelectRows and SelectItems)
            selected_rows = selection_model.selectedRows()
            # If no rows selected, try getting rows from selected cells
            if not selected_rows:
                selected_rows = selection_model.selectedIndexes()
        except Exception:
            selected_rows = []

        # Ctrl+A also selects the rows that the filter hides.
        selected_rows = [idx for idx in selected_rows
                         if not self.stream_table.isRowHidden(idx.row())]
        if not selected_rows:
            QMessageBox.warning(self, "No Selection", "Please select one or more streams to start.")
            return
        
        # Extract unique row indices from selection
        self._start_rows(sorted(set(idx.row() for idx in selected_rows)))

    def _start_rows(self, selected_row_indices):
        """Start the streams of these rows, as start_stream() says."""
        if not getattr(self, "server_interfaces", []):
            QMessageBox.warning(self, "No Server Selected", "Please select a TG chassis from the server list.")
            return

        server_payload_map = {}  # { server_url: { port_label: [(stream_obj, row_idx), ...] } }
        disabled_streams = []  # [(port_label, stream_name), ...]
        stream_by_id = {}  # { stream_id: stream_obj }
        row_by_id = {}  # { stream_id: row_index }
        sid_to_port = {}  # { stream_id: port_label }

        # 2) collect and prepare payloads
        for row_idx in selected_row_indices:
            port_item = self.stream_table.item(row_idx, 1)
            name_item = self.stream_table.item(row_idx, 2)
            if not port_item or not name_item:
                continue

            port_text = port_item.text().strip()  # May be "ens5np0" or "Port: ens5np0"
            stream_name = name_item.text().strip()

            # Resolve the table's port string to the canonical key in self.streams
            port_key = self._port_key_of_row(name_item, port_text)
            if not port_key:
                logger.error(
                    f"[START] No matching port key found for '{port_text}'. "
                    f"Available keys: {list(self.streams.keys())}"
                )
                continue

            # v0.5.99: match by stream_id stashed in the table cell's
            # UserRole FIRST. Pre-fix the match was name-only, so two
            # streams with the same name on the same port would have
            # `next(...)` pick the WRONG one (first in the list, not
            # the one the operator selected). Combined with the sync
            # block below which cascaded the new stream_id onto every
            # same-name stream, this caused both rows to register as
            # running on stat-poll — exactly the operator's "both
            # streams start when only one selected" report.
            # `stop_stream` has used this pattern since v0.2.84.
            stream_id_from_table = name_item.data(Qt.UserRole)
            matched_stream = None
            if stream_id_from_table:
                for s in self.streams.get(port_key, []):
                    if s.get("stream_id") == stream_id_from_table:
                        matched_stream = s
                        break
            # Name fallback if the cell has no stream_id (rows added
            # before stream_id became required, or imported configs).
            if not matched_stream:
                matched_stream = next(
                    (s for s in self.streams.get(port_key, [])
                     if s.get("name") == stream_name
                     or s.get("protocol_selection", {}).get("name") == stream_name),
                    None
                )
            if not matched_stream:
                logger.error(
                    f"[START] Stream '{stream_name}' "
                    f"(stream_id={stream_id_from_table!r}) not found "
                    f"in port '{port_key}'"
                )
                continue

            # Check enabled flag - sync from table combo box first, then check both locations
            # Get enabled state from table combo box (column 3)
            enabled_widget = self.stream_table.cellWidget(row_idx, 3)
            if enabled_widget is not None:
                from traffic_client.server_section import _read_enabled_cell
                is_enabled_ui = _read_enabled_cell(enabled_widget)
                # Sync UI state to stream object
                matched_stream["enabled"] = is_enabled_ui
                if "protocol_selection" in matched_stream:
                    matched_stream["protocol_selection"]["enabled"] = is_enabled_ui
                enabled = is_enabled_ui
            else:
                # Fallback: check both locations in stream object
                enabled = matched_stream.get("enabled", False) or matched_stream.get("protocol_selection", {}).get("enabled", False)
            
            if not enabled:
                disabled_streams.append((port_key, stream_name))
                continue

            # ensure id/interface
            if not matched_stream.get("stream_id"):
                matched_stream["stream_id"] = str(uuid.uuid4())
            stream_id = matched_stream["stream_id"]

            # Refuse to fire a second action on a stream that's already mid-request.
            # Prevents the start/stop race where rapid clicks both reach the server.
            if stream_id in self._streams_in_flight():
                logger.info(
                    f"[START] Skipping '{stream_name}' on {port_key} — request already in flight"
                )
                continue

            normalized_interface = _normalize_interface(port_key) or port_text
            matched_stream["interface"] = normalized_interface
            matched_stream["port"] = port_key  # keep full label

            # v0.5.99: sync ONLY the matched stream — pre-fix this
            # block looped every same-name stream on the port and
            # forced them ALL to share the new stream_id. With two
            # rows for two streams that happened to share a name,
            # both rows then bound to the same server-side stream
            # and appeared to be running together. Now we mutate
            # only the matched object's identity fields.
            matched_stream["interface"] = normalized_interface
            matched_stream["stream_id"] = stream_id

            # find server for this TG
            try:
                tx_tg_id = port_key.split(" - ")[0].strip().replace("TG ", "")
            except Exception:
                tx_tg_id = ""
            tx_server = next((s for s in self.server_interfaces if str(s.get("tg_id")) == tx_tg_id), None)
            if not tx_server:
                logger.error(f"No TX server found for TG {tx_tg_id} from port_key '{port_key}'")
                continue

            server_url = tx_server["address"]
            stream_by_id[stream_id] = matched_stream
            row_by_id[stream_id] = row_idx
            sid_to_port[stream_id] = port_key

            # PCAP upload (if enabled)
            pcap_cfg = _pcap_of(matched_stream)
            if pcap_cfg.get("pcap_enabled", False):
                local_pcap = pcap_cfg.get("pcap_file_path")
                if not local_pcap or not os.path.isfile(local_pcap):
                    QMessageBox.warning(self, "Missing PCAP File",
                                        f"The PCAP file for stream '{stream_name}' is missing.")
                    continue

                server_pcap = self.upload_pcap_to_server(local_pcap, server_url)
                if not server_pcap:
                    QMessageBox.warning(self, "PCAP Upload Failed",
                                        f"Could not upload PCAP for stream '{stream_name}'.")
                    continue

                self._pcap_was_sent(matched_stream, server_pcap)

            # normalize transmit rate + duration
            try:
                matched_stream["tx_rate"] = self._prepare_tx_rate(matched_stream)
            except Exception as _e:
                logger.warning(f"[RATE] Could not normalize rate for '{stream_name}': {_e}")

            try:
                d = self._prepare_duration(matched_stream)
                matched_stream["tx_duration"] = d
                matched_stream["duration_mode"] = d.get("mode")
                matched_stream["duration_seconds"] = d.get("seconds")
                matched_stream["continuous"] = d.get("continuous")
            except Exception as _e:
                logger.warning(f"[DURATION] Could not normalize duration for '{stream_name}': {_e}")

            server_payload_map.setdefault(server_url, {}).setdefault(port_key, []).append((matched_stream, row_idx))

        # 3) notify about skipped disabled streams
        if disabled_streams:
            skipped = "\n".join([f"{name}  —  {port}" for port, name in disabled_streams])
            QMessageBox.information(
                self, "Disabled Streams Skipped",
                f"These streams were not started, because they are not enabled:\n\n{skipped}"
                "\n\nTick them in the Enabled column, then start them again.")

        # 4) send to servers and update UI
        any_started = False  # <-- track if anything actually started
        in_flight = self._streams_in_flight()
        # Mark all selected streams as in-flight + paint pending icon BEFORE sending,
        # so the user sees immediate feedback that their click was registered.
        for per_port in server_payload_map.values():
            for items in per_port.values():
                for st, r in items:
                    sid = st.get("stream_id")
                    if sid:
                        in_flight.add(sid)
                    self.update_stream_status(r, "yellow")

        errors_for_user = []  # collected and shown in a single dialog at the end
        notes = StartNotes(self)    # which engines the servers took, said at the end

        # v0.5.168: pre-flight orphan check. For each server, look up
        # any orphan tx/rx_worker on its interfaces in this batch.
        # If one is bound to a NIC we're about to start on, refuse
        # silently (after operator confirmation) — the orphan would
        # starve the new stream and tank throughput. Operator gets a
        # modal with "Reap & start" / "Cancel" per affected server.
        cancelled_servers: set = set()
        for server_url, per_port in server_payload_map.items():
            orphans = self._fetch_orphans(server_url)
            if not orphans:
                continue
            target_ifaces: set = set()
            for port_key, items in per_port.items():
                for st, _ in items:
                    iface = (st.get("interface")
                             or _normalize_interface(port_key))
                    if iface:
                        target_ifaces.add(iface)
            collisions: list = []
            for iface in target_ifaces:
                matching = self._orphans_touch_iface(orphans, iface)
                if matching:
                    collisions.extend(matching)
            # Dedupe by PID to avoid showing the same orphan twice.
            seen_pids = set()
            uniq_collisions = []
            for o in collisions:
                pid = o.get("pid")
                if pid in seen_pids:
                    continue
                seen_pids.add(pid)
                uniq_collisions.append(o)
            if not uniq_collisions:
                continue
            label = ", ".join(sorted(target_ifaces))
            if not self._confirm_reap_before_start(
                    server_url, label, uniq_collisions):
                # Operator cancelled — drop this server from the
                # start batch entirely so we don't half-fire.
                cancelled_servers.add(server_url)
                for items in per_port.values():
                    for st, r in items:
                        sid = st.get("stream_id")
                        if sid:
                            in_flight.discard(sid)
                        if r is not None:
                            try:
                                # v0.5.408 (audit stream-H7):
                                # pass stream_id= so the H1 row-
                                # reresolve finds the right row
                                # after mid-pump table shift.
                                self.update_stream_status(r, "red", stream_id=sid)
                            except Exception:
                                pass

        together = _Together(self, len(server_payload_map.keys() - cancelled_servers) > 1)
        for server_url, per_port in server_payload_map.items():
            if server_url in cancelled_servers:
                continue
            try:
                receivers = {}
                payload = {"streams": {p: [self._for_server(s, p, receivers) for (s, _) in items]
                                       for p, items in per_port.items()}}
                # Debug: Log what streams are being sent
                for port_label, stream_list in payload.get("streams", {}).items():
                    stream_names = [s.get("name") or s.get("protocol_selection", {}).get("name", "Unknown") for s in stream_list]
                    logger.debug(f"[START] Sending {len(stream_list)} stream(s) for port '{port_label}': {stream_names}")
                resp = together.start(server_url, payload)
                per_port, refused = self._take_out_refused(resp, per_port)
                errors_for_user += refused
                if refused and not per_port:
                    continue
                if not resp.ok and not refused:
                    err_msg = _why_refused(server_url, resp)
                    logger.error(f"[HTTP] Failed to start on {server_url}: {err_msg}")
                    errors_for_user.append(err_msg)
                    # Audit LOW #14: parse the response body even on
                    # non-OK and only red-flag streams the server did
                    # NOT report as started. The server's 4xx/5xx
                    # response can still carry a partial-success
                    # `started_streams` list (e.g. one stream out of
                    # five failed because its iface is down). Marking
                    # the whole batch red was misleading and made the
                    # user re-Start the four that were already running.
                    started_ids_partial = set()
                    try:
                        partial = resp.json().get("started_streams", []) or []
                        started_ids_partial = {
                            entry.get("stream_id") for entry in partial
                            if entry.get("stream_id")
                        }
                        self._count_from_zero(partial)
                        notes.take(partial, server_url)
                    except Exception:
                        pass
                    for items in per_port.values():
                        for st, r in items:
                            sid = st.get("stream_id")
                            if sid in started_ids_partial:
                                # This one DID start — green it.
                                # v0.5.392 (H1): pass stream_id so
                                # update_stream_status re-resolves
                                # the row against the current table.
                                # v0.5.405 (audit stats-W3): clear
                                # any prior client-stop pin so this
                                # restart can paint green without
                                # waiting for the grace window.
                                try:
                                    if hasattr(self, "_clear_client_stop"):
                                        self._clear_client_stop(sid)
                                except Exception:
                                    pass
                                if r is not None:
                                    self.update_stream_status(r, "green", stream_id=sid)
                                st["status"] = "running"
                                st["enabled"] = True
                                st.setdefault("protocol_selection", {})["enabled"] = True
                                any_started = True
                            else:
                                if r is not None:
                                    self.update_stream_status(r, "red", stream_id=sid)
                            if sid:
                                in_flight.discard(sid)
                    continue

                data = resp.json()
                started = data.get("started_streams", [])
                self._count_from_zero(started)
                notes.take(started, server_url)
                if started:
                    ids_started = set()
                    for entry in started:
                        sid = entry.get("stream_id")
                        if not sid:
                            continue
                        ids_started.add(sid)

                        r = row_by_id.get(sid)
                        st = stream_by_id.get(sid)
                        if r is not None:
                            # v0.5.392 (H1): re-resolve row by
                            # stream_id — the pump above may have
                            # invalidated the cached index.
                            # v0.5.407 (audit stats-Z2): parity
                            # with the partial-success branch —
                            # clear the client-stop pin so the
                            # Z1 sink gate lets green through.
                            try:
                                if hasattr(self, "_clear_client_stop"):
                                    self._clear_client_stop(sid)
                            except Exception:
                                pass
                            self.update_stream_status(r, "green", stream_id=sid)
                        if st:
                            st["status"] = "running"
                            st["enabled"] = True
                            st.setdefault("protocol_selection", {})["enabled"] = True
                            # schedule auto-stop if needed
                            self._schedule_stream_auto_stop(
                                server_url,
                                port_label=sid_to_port.get(sid, st.get("port", "")),
                                stream_obj=st,
                                row_idx=r,
                                engine=entry.get("actual_engine")
                            )
                            any_started = True
                        in_flight.discard(sid)

                    # final sync in self.streams
                    for port_key, stream_list in self.streams.items():
                        for i, s in enumerate(stream_list):
                            if s.get("stream_id") in ids_started:
                                self.streams[port_key][i]["status"] = "running"
                                self.streams[port_key][i]["enabled"] = True
                else:
                    # assume all sent are running
                    for port_label, items in per_port.items():
                        for st, r in items:
                            # v0.5.392 (H1): re-resolve row by sid.
                            # v0.5.407 (audit stats-Z2): clear pin
                            # so the Z1 sink gate lets green through.
                            _sid_z2 = st.get("stream_id")
                            try:
                                if _sid_z2 and hasattr(self, "_clear_client_stop"):
                                    self._clear_client_stop(_sid_z2)
                            except Exception:
                                pass
                            self.update_stream_status(r, "green", stream_id=_sid_z2)
                            st["status"] = "running"
                            st["enabled"] = True
                            st.setdefault("protocol_selection", {})["enabled"] = True
                            self._schedule_stream_auto_stop(
                                server_url,
                                port_label=port_label,
                                stream_obj=st,
                                row_idx=r
                            )
                            any_started = True
                            sid = st.get("stream_id")
                            if sid:
                                in_flight.discard(sid)

            except Exception as e:
                err_msg = f"{server_url}: {e}"
                logger.error(f"Could not reach {err_msg}")
                errors_for_user.append(err_msg)
                for items in per_port.values():
                    for st, r in items:
                        # v0.5.408 (audit stream-H7): pass
                        # stream_id= so H1 row-reresolve fires.
                        _sid_h7 = st.get("stream_id")
                        self.update_stream_status(r, "red", stream_id=_sid_h7)
                        if _sid_h7:
                            in_flight.discard(_sid_h7)

        together.go()

        # Surface HTTP / connection errors to the user in a single dialog so
        # they don't have to read logs to find out the start failed.
        if errors_for_user:
            QMessageBox.warning(
                self,
                "Failed to Start Streams",
                "Some streams could not be started:\n\n" + "\n\n".join(errors_for_user),
            )

        notes.show()

        # 5) refresh (session save removed - only save on explicit user action)
        self.update_stream_table()

        # 🔔 If anything started, flip the single Start/Stop-ALL toggle to the STOP icon now
        if any_started and hasattr(self, "update_all_streams_toggle_ui"):
            self.update_all_streams_toggle_ui()

    def stop_stream(self):
        """Stop only the selected streams. Do NOT toggle 'enabled'."""
        # Support both row and cell selection
        selection_model = self.stream_table.selectionModel()
        selected = selection_model.selectedRows()
        if not selected:
            # Fallback: get rows from selected cells
            selected = selection_model.selectedIndexes()
        # Ctrl+A also selects the rows that the filter hides.
        selected = [idx for idx in selected
                    if not self.stream_table.isRowHidden(idx.row())]
        if not selected:
            QMessageBox.warning(self, "No Selection", "Please select a stream to stop.")
            return
        # v0.5.409 (audit stream-diag): log entry with the selected
        # rows + their UserRole sids so we know exactly what the
        # button was asked to act on.
        try:
            _diag_selected = []
            for _idx_d in selected:
                _r_d = _idx_d.row()
                _n_d = self.stream_table.item(_r_d, 2)
                _sid_d = _n_d.data(Qt.UserRole) if _n_d else None
                _name_d = _n_d.text().strip() if _n_d else ""
                _diag_selected.append(f"row={_r_d} name={_name_d!r} sid={_sid_d}")
            logger.debug(
                f"[STATE-STOP] stop_stream ENTER selected={_diag_selected}"
            )
        except Exception as _e:
            logger.debug(f"[STATE-STOP] stop_stream ENTER (diag err: {_e})")

        # Build requests per server
        stop_requests = {}  # server_url -> [{"interface": "...", "stream_id": "..."}]
        selected_triplets = []  # (port, name, row_idx, stream_id)
        rows_being_stopped = []  # row indices to flip to "yellow" pending icon
        # v0.5.394 (audit streams K2): hoisted above the row loop so the
        # duplicate-name-refusal branch inside the loop can push its own
        # message alongside network errors from the send-requests block
        # below (there was a second `errors_for_user = []` there — merged).
        errors_for_user = []

        for idx in selected:
            row = idx.row()
            port_text = (self.stream_table.item(row, 1) or QTableWidgetItem("")).text().strip()
            name_item = self.stream_table.item(row, 2)
            if not port_text or not name_item:
                continue

            name = name_item.text().strip()
            if not name:
                continue

            # Get stream_id from table item UserRole (most reliable)
            stream_id_from_table = name_item.data(Qt.UserRole)
            selected_triplets.append((port_text, name, row, stream_id_from_table))

            port_key = self._port_key_of_row(name_item, port_text)
            if not port_key:
                logger.error(
                    f"[STOP] No matching port key found for '{port_text}'. "
                    f"Available keys: {list(self.streams.keys())}"
                )
                continue

            # Find the stream - prefer stream_id from table, then fallback to name matching
            matched = None
            if stream_id_from_table:
                # Match by stream_id (most reliable, especially after apply)
                for s in self.streams.get(port_key, []):
                    if s.get("stream_id") == stream_id_from_table:
                        matched = s
                        break
            
            # Fallback: match by name if stream_id not available or not found.
            # v0.5.394 (audit streams K2): the old `next(...)` returned the
            # FIRST match, which silently stopped the wrong stream when two
            # streams on the same port shared a name (rare — happens with
            # unsaved copies before their stream_id lands). Refuse to guess:
            # count matches, use the one when unambiguous, otherwise skip
            # and surface the ambiguity so the operator can save + retry.
            if not matched:
                _candidates = [
                    s for s in self.streams.get(port_key, [])
                    if s.get("name") == name
                    or s.get("protocol_selection", {}).get("name") == name
                ]
                if len(_candidates) == 1:
                    matched = _candidates[0]
                elif len(_candidates) > 1:
                    logger.warning(
                        f"[STOP] Refusing to stop '{name}' on '{port_key}' — "
                        f"{len(_candidates)} streams share this name and no "
                        f"stream_id is available to disambiguate. Save the "
                        f"streams so each gets a stable stream_id, then retry."
                    )
                    errors_for_user.append(
                        f"'{name}' on {port_key}: "
                        f"{len(_candidates)} streams share this name; "
                        f"save first to disambiguate."
                    )
                    continue

            if not matched:
                logger.error(f"[STOP] Stream '{name}' (stream_id: {stream_id_from_table}) not found in port '{port_key}'")
                continue

            # Extract TG ID from port key (e.g., "TG 0 - Port: ens5np0" -> "0")
            try:
                tg_id = port_key.split(" - ")[0].replace("TG", "").strip()
            except (IndexError, AttributeError):
                # Fallback: try to get from stream object
                tg_id = matched.get("tg_id", "")
                if not tg_id:
                    logger.error(f"[STOP] Could not extract TG ID from port key '{port_key}' or stream object")
                    continue
            
            server = next((s for s in self.server_interfaces if str(s.get("tg_id")) == tg_id), None)
            if not server:
                logger.error(f"[STOP] No server found for TG ID '{tg_id}'")
                continue

            # Single canonical normalization for the wire format the server expects
            interface = (
                _normalize_interface(matched.get("interface", ""))
                or _normalize_interface(port_key)
                or _normalize_interface(port_text)
            )

            # Use stream_id from matched stream (should match stream_id_from_table if available)
            sid = matched.get("stream_id")
            if not sid:
                logger.warning(f"[STOP] Stream '{name}' has no stream_id, skipping")
                continue

            # Refuse if a request for this stream is already in flight (avoids start/stop race)
            if sid in self._streams_in_flight():
                logger.info(
                    f"[STOP] Skipping '{name}' on {port_key} — request already in flight"
                )
                continue
            self._streams_in_flight().add(sid)
            rows_being_stopped.append(row)
            self.update_stream_status(row, "yellow")

            # Include stream name for fallback matching if stream_id doesn't match
            stream_name_for_stop = matched.get("name") or matched.get("protocol_selection", {}).get("name") or name

            stop_requests.setdefault(server["address"], []).append({
                "interface": interface,
                "stream_id": sid,
                "stream_name": stream_name_for_stop  # Include name for fallback matching
            })

        # Send stop requests
        # v0.5.394 (audit streams K2): `errors_for_user` moved to the top
        # of stop_stream so the duplicate-name refusal branch above can
        # also push to it. Don't re-initialize here.
        in_flight = self._streams_in_flight()
        stopped_ids = set()  # only these get the mark "stopped" below
        for server_url, items in stop_requests.items():
            try:
                r = self._post_traffic_async(server_url, "stop", {"streams": items}, timeout=15)
                if r.ok:
                    stopped_ids.update(item["stream_id"] for item in items)
                    logger.info(f"[STOP] Stopped {len(items)} stream(s) on {server_url}")
                else:
                    body = (r.text or "").strip()[:300]
                    err_msg = f"{server_url}: HTTP {r.status_code} {body}"
                    logger.error(f"[STOP] {err_msg}")
                    errors_for_user.append(err_msg)
            except Exception as e:
                err_msg = f"{server_url}: {e}"
                logger.error(f"[STOP] {err_msg}")
                errors_for_user.append(err_msg)
            finally:
                # Clear in-flight regardless of outcome — the request has completed
                # one way or the other; another click is now safe.
                for item in items:
                    sid = item.get("stream_id")
                    if sid:
                        in_flight.discard(sid)

        # Update ONLY status locally; DO NOT alter 'enabled'
        for port_text, name, _, stream_id_from_table in selected_triplets:
            if stream_id_from_table and stream_id_from_table not in stopped_ids:
                continue  # it is still sending
            port_key = (self._find_port_key_for_stream(stream_id_from_table)
                        if stream_id_from_table
                        else find_port_key(self.streams, port_text))
            if port_key:
                # Prefer matching by stream_id, then fallback to name
                updated = False
                if stream_id_from_table:
                    for s in self.streams.get(port_key, []):
                        if s.get("stream_id") == stream_id_from_table:
                            s["status"] = "stopped"
                            updated = True
                            # v0.5.405 (audit stats-W2): pin so
                            # J2 counter-advance can't flip us
                            # back to green mid-poll.
                            try:
                                if hasattr(self, "_pin_client_stop"):
                                    self._pin_client_stop(stream_id_from_table)
                            except Exception:
                                pass
                            # v0.5.408 (audit stream-M11): cancel
                            # the pending auto-stop QTimer so it
                            # doesn't fire minutes later on this
                            # sid (now stopped) and spam a redundant
                            # /stop the operator can't correlate.
                            try:
                                if hasattr(self, "_cancel_auto_stop_timer"):
                                    self._cancel_auto_stop_timer(stream_id_from_table)
                            except Exception:
                                pass
                            break

                # Fallback to name matching if stream_id didn't match.
                # v0.5.394 (audit streams K2): parity with the top-of-loop
                # refusal — don't mutate `status` on a duplicate-name
                # ambiguity; skip and log. Preserves the invariant that
                # if we refused to send the stop request above, we also
                # don't lie about local state.
                if not updated:
                    _local_matches = [
                        s for s in self.streams.get(port_key, [])
                        if s.get("name") == name
                        or s.get("protocol_selection", {}).get("name") == name
                    ]
                    if len(_local_matches) == 1:
                        _local_matches[0]["status"] = "stopped"
                    elif len(_local_matches) > 1:
                        logger.warning(
                            f"[STOP] Local state: {len(_local_matches)} "
                            f"streams share name '{name}' on '{port_key}' — "
                            f"not touching any status locally."
                        )

        if errors_for_user:
            QMessageBox.warning(
                self,
                "Failed to Stop Streams",
                "Some streams could not be stopped:\n\n" + "\n\n".join(errors_for_user),
            )

        self.update_stream_table()
        self.update_all_streams_toggle_ui()

    def _begin_button_feedback(self, button, *, busy_color=None, done_color=None, revert_delay_ms=800):
        """
        Optional visual feedback helper.
        - For the single Start/Stop-ALL toggle button, we *suppress* any color styling to avoid flicker.
        - If busy_color/done_color are None, we only disable/re-enable the button (no stylesheet changes).
        """
        if not button:
            return lambda: None

        # Don't style the unified toggle button (keep its icon steady)
        suppress_style = (hasattr(self, "all_streams_toggle_btn") and
                          button is self.all_streams_toggle_btn)

        original_style = button.styleSheet()
        button.setDisabled(True)

        if not suppress_style and busy_color:
            button.setStyleSheet(f"background-color: {busy_color}; color: white; border-radius: 6px;")
            QApplication.processEvents()

        def finish():
            try:
                if not suppress_style and done_color:
                    button.setStyleSheet(f"background-color: {done_color}; color: white; border-radius: 6px;")
                    QApplication.processEvents()
                    QTimer.singleShot(
                        revert_delay_ms,
                        lambda: (button.setStyleSheet(original_style), button.setDisabled(False))
                    )
                else:
                    if not suppress_style:
                        button.setStyleSheet(original_style)
                    button.setDisabled(False)
            finally:
                # Ensure the toggle icon/tooltip matches the current overall state
                try:
                    self.update_all_streams_toggle_ui()
                except Exception:
                    pass

        return finish

    def _any_stream_running(self) -> bool:
        """True if at least one stream is currently running, or a flow of a
        Blast a Flow window, which has no row in the table. One that could not
        be stopped does not count once the user was told: else Start All would
        be away until its server answers again."""
        if any(not flow.get("told")
               for flow in getattr(self, "blast_flows", list)()):
            return True
        for stream_list in getattr(self, "streams", {}).values():
            for s in stream_list:
                if s.get("status") == "running":
                    return True
        return False



    def _toggle_all_streams(self):
        """Click handler for the single toggle button."""
        if self._any_stream_running():
            # Will stop all
            self.stop_all_streams()
        else:
            # Will start all
            self.start_all_streams()
        # Safety: make sure icon reflects the *new* state
        self.update_all_streams_toggle_ui()

    def stop_all_streams(self):
        """
        Stop all RUNNING streams across all TGs/ports.
        - Does NOT change the 'enabled' flag of streams.
        - Updates per-row status icon to red.
        """
        finish = self._begin_button_feedback(
            getattr(self, "all_streams_toggle_btn", None),
            busy_color=None,
            done_color=None,
            revert_delay_ms=0
        )
        try:
            if not getattr(self, "server_interfaces", []):
                QMessageBox.warning(self, "No Server", "Please add/select at least one TG chassis.")
                return
            blast_flows = getattr(self, "blast_flows", list)()
            if not getattr(self, "streams", None) and not blast_flows:
                QMessageBox.information(self, "Nothing to Stop", "There are no streams loaded.")
                return

            # Key the row map by stream_id (stashed at Qt.UserRole on the
            # Name cell). The previous (port_lbl, name) key used col 1's BARE
            # iface ("eno8303"), while the lookup below uses the full port
            # label ("TG 0 - Port: eno8303") — they never matched, so the
            # per-row red-icon update on stop was silently skipped. stream_id
            # is the natural unique key and avoids the mismatch entirely.
            row_index_map = {}    # stream_id -> row
            try:
                for r in range(self.stream_table.rowCount()):
                    name_item = self.stream_table.item(r, 2)
                    if name_item:
                        sid = name_item.data(Qt.UserRole)
                        if sid:
                            row_index_map[sid] = r
            except Exception as _e:
                logger.warning(f"[STOP-ALL] Could not prebuild row map: {_e}")

            stop_requests = {}
            total_running = 0
            # v0.5.408 (audit stream-H1): mirror stop_stream's
            # errors_for_user list so non-OK responses + connection
            # exceptions surface as a QMessageBox at the end
            # instead of vanishing into the log.
            _stop_all_errors: list[str] = []

            for port_label, stream_list in getattr(self, "streams", {}).items():
                try:
                    tg_id = port_label.split(" - ")[0].strip().replace("TG ", "")
                    interface = port_label.split(" - ")[1].strip()
                except Exception:
                    continue

                server = next((s for s in self.server_interfaces if str(s.get("tg_id")) == tg_id), None)
                if not server:
                    continue

                server_url = server.get("address")

                for s in stream_list:
                    if s.get("status") != "running":
                        continue
                    sid = s.get("stream_id")
                    if not sid:
                        continue

                    s_name = s.get("protocol_selection", {}).get("name") or s.get("name") or ""
                    stop_requests.setdefault(server_url, []).append({
                        "interface": interface,
                        "stream_id": sid,
                        "port_label": port_label,
                        "stream_name": s_name
                    })
                    total_running += 1

            # v0.5.168: probe every known server for orphan
            # tx/rx_worker processes. Even if total_running == 0 the
            # operator may want to reap orphans (the whole point of
            # this feature — the GUI shows 0 streams but the host is
            # being eaten by an untracked worker).
            unique_server_urls = {
                str(s.get("address"))
                for s in (getattr(self, "server_interfaces", None) or [])
                if s.get("address")
            }
            unique_server_urls.update(stop_requests.keys())
            orphans_by_server = {}
            for srv_url in unique_server_urls:
                orphs = self._fetch_orphans(srv_url)
                if orphs:
                    orphans_by_server[srv_url] = orphs

            total_orphans = sum(len(v) for v in orphans_by_server.values())
            if total_running == 0 and total_orphans == 0 and not blast_flows:
                QMessageBox.information(
                    self, "Stop All",
                    "No running streams found to stop.")
                return

            if total_orphans > 0:
                if not self._confirm_stop_with_orphans(
                        total_running, orphans_by_server):
                    return  # operator cancelled

            if blast_flows:
                self.stop_blast_flows()

            for server_url, items in stop_requests.items():
                try:
                    # Audit LOW #16: include stream_name for parity with
                    # Stop Selected. The server's /api/traffic/stop uses
                    # it as fallback matching when stream_id misses (e.g.
                    # after a server restart that re-allocated tracker
                    # IDs). Inconsistent payload shape between Stop
                    # Selected vs Stop All / auto-stop was a latent
                    # bomb if the server ever started leaning on the
                    # field for matching.
                    payload = {
                        "streams": [
                            {
                                "interface": it["interface"],
                                "stream_id": it["stream_id"],
                                "stream_name": it.get("stream_name", ""),
                            }
                            for it in items
                        ]
                    }
                    resp = self._post_traffic_async(server_url, "stop", payload, timeout=15)
                    if resp.ok:
                        logger.info(f"[STOP-ALL] Stopped {len(items)} stream(s) on {server_url}")
                        for it in items:
                            port_lbl = it["port_label"]
                            sid = it["stream_id"]
                            s_name = it["stream_name"]

                            for i, s in enumerate(self.streams.get(port_lbl, [])):
                                if s.get("stream_id") == sid:
                                    self.streams[port_lbl][i]["status"] = "stopped"
                                    break

                            # v0.5.405 (audit stats-W2): pin the
                            # sid so the next poll's J2 override
                            # can't flip it back to green if a
                            # final in-flight stats batch arrives.
                            try:
                                if hasattr(self, "_pin_client_stop"):
                                    self._pin_client_stop(sid)
                            except Exception:
                                pass
                            # v0.5.408 (audit stream-M11): parity
                            # with stop_stream — cancel the auto-
                            # stop QTimer if any so it doesn't fire
                            # a stale /stop later.
                            try:
                                if hasattr(self, "_cancel_auto_stop_timer"):
                                    self._cancel_auto_stop_timer(sid)
                            except Exception:
                                pass
                            row_idx = row_index_map.get(sid)
                            if row_idx is not None:
                                try:
                                    self.update_stream_status(row_idx, "red", stream_id=sid)
                                except Exception as _e:
                                    logger.warning(f"[STOP-ALL] Row icon update failed: sid={sid} ({port_lbl}, {s_name}): {_e}")
                    else:
                        # v0.5.408 (audit stream-H1): surface HTTP
                        # failure to the operator instead of
                        # log-only. Do NOT paint red or pin — the
                        # request FAILED, streams are likely still
                        # running server-side; lying about that
                        # would repeat the K5 mistake.
                        body = (resp.text or "").strip()[:200]
                        err_msg = f"{server_url}: HTTP {resp.status_code} {body}"
                        logger.error(f"[STOP-ALL] {err_msg}")
                        _stop_all_errors.append(err_msg)
                except Exception as e:
                    # v0.5.408 (audit stream-H1): same as above
                    # for connection exceptions.
                    err_msg = f"{server_url}: {e}"
                    logger.error(f"[STOP-ALL] {err_msg}")
                    _stop_all_errors.append(err_msg)

            # v0.5.168: reap orphans on every server that had any.
            # The confirm dialog upstream gave the operator their
            # chance to cancel; getting here means they accepted.
            reap_failures: list = []
            for srv_url, orphs in orphans_by_server.items():
                pids = [o.get("pid") for o in orphs
                        if isinstance(o.get("pid"), int)]
                if not pids:
                    continue
                result = self._reap_orphans(srv_url, pids)
                failed = result.get("failed") or []
                if failed:
                    reap_failures.append((srv_url, failed))
                logger.info(
                    f"[ORPHANS] reaped on {srv_url}: "
                    f"terminated={result.get('terminated', [])} "
                    f"killed={result.get('killed', [])} "
                    f"failed={failed}"
                )
            if reap_failures:
                detail = "\n".join(
                    f"• {srv}: PIDs {pids}"
                    for srv, pids in reap_failures
                )
                QMessageBox.warning(
                    self, "Some orphans survived",
                    "Reap failed for these PIDs (check server log):\n\n"
                    + detail,
                )

            # Session save removed - only save on explicit user action (Save Session menu or Apply button)

            self.update_stream_table()
            # v0.5.408 (audit stream-H1): surface any per-server
            # failures collected above.
            if _stop_all_errors:
                QMessageBox.warning(
                    self,
                    "Stop All — some servers failed",
                    "The Stop All request failed on the following "
                    "server(s). Their streams may still be running:\n\n"
                    + "\n\n".join(f"  • {_e}" for _e in _stop_all_errors),
                )
        finally:
            finish()

    def _any_running(self) -> bool:
        """Return True if any stream has status == 'running'."""
        for stream_list in getattr(self, "streams", {}).values():
            for s in stream_list:
                if s.get("status") == "running":
                    return True
        return False

    def update_all_streams_toggle_ui(self):
        """Refresh the single Start/Stop ALL toggle button's icon + tooltip."""
        try:
            btn = getattr(self, "all_streams_toggle_btn", None)
            if not btn:
                return

            running = self._any_stream_running()

            icon_file = "icons/stopallstream.png" if running else "icons/startallstream.png"
            tip = "Stop ALL streams on all TGs / ports" if running else "Start all enabled streams in the table"
            text_fallback = "Stop All" if running else "Start All"

            icon = QIcon(r_icon(icon_file))
            btn.setToolTip(tip)
            btn.setIcon(icon)
            # Match the larger 20px icon size used by the rest of the action bar.
            btn.setIconSize(QSize(20, 20))

            # Swap the button's semantic color so it's instantly readable as
            # "click to stop everything" (red) vs "click to start" (green).
            # The styles are stashed by setup_stream_section above.
            if running:
                stop_style = getattr(self, "_all_btn_stop_style", None)
                if stop_style:
                    btn.setStyleSheet(stop_style)
            else:
                start_style = getattr(self, "_all_btn_start_style", None)
                if start_style:
                    btn.setStyleSheet(start_style)

            # If the icon can’t be found/loaded, show text so the button isn’t blank
            if icon.isNull():
                btn.setText(text_fallback)
            else:
                btn.setText("")
        except Exception as e:
            logger.error(f"[UI] update_all_streams_toggle_ui failed: {e}")

    def on_all_streams_toggle_clicked(self):
        """Click handler: stop all if any are running, else start all."""
        try:
            if self._any_running():
                self.stop_all_streams()
            else:
                self.start_all_streams()
        finally:
            # Make sure the button reflects the latest state
            self.update_all_streams_toggle_ui()

    def _is_stream_enabled(self, s: dict) -> bool:
        """Robust 'enabled' check from top-level or protocol_selection; accepts strings like 'Yes', 'true', '1'."""
        v = s.get("enabled", None)
        if v is None:
            v = s.get("protocol_selection", {}).get("enabled", None)
        if isinstance(v, str):
            v = v.strip().lower() in ("yes", "true", "1", "on")
        return bool(v)

    def start_all_streams(self):
        """Start all enabled streams that the table shows; skip stale/unknown ports cleanly."""
        # Use the single toggle button for feedback (amber → green)
        finish = (self._begin_button_feedback(
            getattr(self, "all_streams_toggle_btn", None),
            busy_color="#f0ad4e",  # amber while working
            done_color="#28a745",  # green on success
            revert_delay_ms=900
        ) if hasattr(self, "_begin_button_feedback") else (lambda: None))

        # v0.5.411 (audit stream-diag): trace Start All entry —
        # what streams exist locally, what the table shows.
        try:
            _n_streams_local = sum(len(v) for v in getattr(self, "streams", {}).values())
            _n_rows_table = self.stream_table.rowCount() if hasattr(self, "stream_table") and self.stream_table else 0
            logger.debug(
                f"[STATE-START-ALL] ENTER local_streams={_n_streams_local} "
                f"table_rows={_n_rows_table} "
                f"ports={list(getattr(self, 'streams', {}).keys())}"
            )
        except Exception as _e:
            logger.debug(f"[STATE-START-ALL] ENTER (diag err: {_e})")
        try:
            # --- Sanity ---
            if not getattr(self, "server_interfaces", []):
                QMessageBox.warning(self, "No Server Selected", "Please select/add at least one TG chassis.")
                return
            if not getattr(self, "streams", {}):
                QMessageBox.information(self, "No Streams", "There are no streams to start.")
                return
            
            # Ensure stream_table exists and is initialized
            # Note: This check should not prevent normal operation - stream_table should always exist
            # If it doesn't, something is wrong with initialization, but we'll try to continue
            if not hasattr(self, "stream_table") or self.stream_table is None:
                logger.warning("[START-ALL] Stream table not initialized, falling back to stream keys")
                # Don't return early - continue with fallback logic below

            # Build the set of valid, currently-visible port LABELS — i.e.,
            # the full self.streams keys ("TG 0 - Port: eno8303") whose
            # streams appear in the table right now.
            #
            # BUGFIX: previously this read the Interface cell's text (col 1),
            # which is the BARE iface ("eno8303"), and compared it to full
            # keys — they never matched, so every port went into unknown_ports
            # and Start All silently skipped *every* stream (user-reported,
            # log: "Skipped stale/unknown ports (not in current UI):
            # ['TG 0 - Port: eno8303']"). Resolve via the stream_id stashed
            # at Qt.UserRole on the Name cell — collect displayed stream_ids,
            # then walk self.streams to find which port_keys hold any of them.
            valid_ports = set()
            displayed_sids = set()
            hidden_sids = set()  # in the table, but hidden: the filter, or the server is not selected
            # Those of a server that went away are hidden too, and were wanted.
            lost = {f"TG {server.get('tg_id')}" for server in self.selected_servers
                    if not server.get("online", True) and not server.get("kept_offline")
                    } if not self._stream_filter_input.text().strip() else ()
            try:
                for r in range(self.stream_table.rowCount()):
                    name_item = self.stream_table.item(r, 2)
                    if name_item:
                        sid = name_item.data(Qt.UserRole)
                        if sid:
                            (hidden_sids if self.stream_table.isRowHidden(r)
                             and self._tg_of_row(r) not in lost
                             else displayed_sids).add(sid)
                if displayed_sids:
                    for port_key, stream_list in self.streams.items():
                        if any(s.get("stream_id") in displayed_sids for s in stream_list):
                            valid_ports.add(port_key)
            except Exception as e:
                # If table not ready, fall back to all keys
                logger.error(f"[START-ALL] Error reading stream table: {e}, falling back to stream keys")
                valid_ports = set(self.streams.keys())
            if hidden_sids and not displayed_sids:
                QMessageBox.information(self, "Start All", self._why_no_stream_is_shown())
                return
            selected_ports = self._selected_port_names()
            if not valid_ports and selected_ports:
                # Nothing is listed for the selected port. The others are not
                # what the user is looking at.
                wanted = {p.replace("Port: ", "") for p in selected_ports}
                valid_ports = {key for key, streams in self.streams.items()
                               if streams and key.replace("Port: ", "") in wanted}
                if not valid_ports:
                    QMessageBox.information(
                        self, "Start All", "There are no streams on the selected port.")
                    return
            # v0.5.411 (audit stream-BB1): if valid_ports came
            # out empty — because displayed_sids was empty (table
            # rebuild race, no rows at click time, UserRole not
            # stashed) OR because the sids in self.streams don't
            # match what's in the table's UserRole (session-load
            # sid reassignment, in-place edit didn't sync the
            # stash) — the intersection filter would drop EVERY
            # port and Start All would silently do nothing. Trust
            # the model in that case: any port key in self.streams
            # is a valid start target. The user's v0.5.409 trace
            # showed exactly this: 'TG 0 - Port: ens2f1np1' was
            # in self.streams (streams were being polled at that
            # sid pair) but was logged as "Skipped stale/unknown
            # ports" because displayed_sids didn't match.
            if not valid_ports and getattr(self, "streams", None):
                logger.warning(
                    "[START-ALL] valid_ports came out empty "
                    "(displayed_sids/table mismatch); falling back "
                    "to self.streams keys to avoid silent no-op"
                )
                valid_ports = set(self.streams.keys())

            server_payload_map = {}  # { server_url: { port_label: [(stream_obj, row_idx), ...] } }
            disabled_streams = []  # [(port_label, name)]
            stream_by_id = {}  # { stream_id: stream_obj }
            row_by_id = {}  # { stream_id: row_index }
            sid_to_port = {}  # { stream_id: port_label }
            unknown_ports = set()  # ports in self.streams but not in the current UI
            not_sent = {}  # { why streams of the table were left out: their names }

            # --- Collect & prepare payloads ---
            for port_label, stream_list in self.streams.items():
                # Skip ports not visible/known right now
                if port_label not in valid_ports:
                    unknown_ports.add(port_label)
                    continue

                # Resolve server for this TG
                try:
                    tx_tg_id = port_label.split(" - ")[0].strip().replace("TG ", "")
                except Exception:
                    tx_tg_id = ""
                tx_server = next((s for s in self.server_interfaces if str(s.get("tg_id")) == tx_tg_id), None)
                if not tx_server:
                    # v0.5.412 (audit stream-diag): trace this
                    # previously-silent skip — no server found
                    # for the port's TG id.
                    logger.warning(
                        f"[STATE-START-ALL] SKIP port={port_label} "
                        f"reason='no server found for tg_id={tx_tg_id!r}' "
                        f"known_tgs={[str(s.get('tg_id')) for s in self.server_interfaces]}"
                    )
                    continue

                server_url = tx_server["address"]
                server_online = tx_server.get("online", True)

                for s in list(stream_list):
                    if s.get("stream_id") in hidden_sids:
                        continue
                    # Name for logs/UI
                    name = s.get("protocol_selection", {}).get("name") or s.get("name", "")
                    _sid_diag = s.get("stream_id")
                    _en_diag = self._is_stream_enabled(s)
                    # v0.5.412 (audit stream-diag): per-stream
                    # enabled decision so we can tell if streams
                    # are silently dropped as disabled.
                    logger.debug(
                        f"[STATE-START-ALL] stream port={port_label} "
                        f"name={name!r} sid={_sid_diag} "
                        f"enabled_raw={s.get('enabled')} "
                        f"protocol_enabled={s.get('protocol_selection', {}).get('enabled')} "
                        f"is_stream_enabled={_en_diag} "
                        f"status={s.get('status')}"
                    )
                    if not _en_diag:
                        # Only mark disabled if this is a valid, current port
                        disabled_streams.append((port_label, name))
                        continue
                    if not server_online:
                        not_sent.setdefault(f"TG {tx_tg_id} is offline", []).append(name)
                        continue

                    # Ensure id/interface
                    if not s.get("stream_id"):
                        s["stream_id"] = str(uuid.uuid4())
                    s["interface"] = _normalize_interface(port_label)

                    # PCAP handling
                    pcap_cfg = _pcap_of(s)
                    if pcap_cfg.get("pcap_enabled", False):
                        local_pcap = pcap_cfg.get("pcap_file_path")
                        if not local_pcap or not os.path.isfile(local_pcap):
                            logger.error(f"[PCAP] Missing file for '{name}' on {port_label}")
                            not_sent.setdefault("The PCAP file is missing", []).append(
                                f"{name} on {port_label}")
                            continue
                        server_pcap = self.upload_pcap_to_server(local_pcap, server_url)
                        if not server_pcap:
                            logger.error(f"[PCAP] Upload failed for '{name}' on {port_label}")
                            not_sent.setdefault("The PCAP file could not be uploaded", []).append(
                                f"{name} on {port_label}")
                            continue
                        self._pcap_was_sent(s, server_pcap)

                    # Normalize rate/duration
                    try:
                        if hasattr(self, "_prepare_tx_rate"):
                            s["tx_rate"] = self._prepare_tx_rate(s)
                        if hasattr(self, "_prepare_duration"):
                            d = self._prepare_duration(s)
                            s["tx_duration"] = d
                            s["duration_mode"] = d.get("mode")
                            s["duration_seconds"] = d.get("seconds")
                            s["continuous"] = d.get("continuous")
                    except Exception as _e:
                        logger.warning(f"[RATE] Could not normalize rate/duration for '{name}': {_e}")

                    # v0.5.413 (audit stream-CC1): `_find_table_row`
                    # was called but never defined anywhere — the
                    # hasattr guard silently returned None for every
                    # stream, so row_by_id stayed empty and the
                    # success branch's `if r is not None:` gate
                    # blocked BOTH _clear_client_stop AND the green
                    # paint. The server would happily start the
                    # stream, but the row stayed red forever because
                    # the pin never cleared. Fix: inline the row
                    # lookup by stream_id (matches Z1 sink's H1
                    # re-resolve pattern — most reliable key).
                    row_idx = None
                    _sid_lookup = s.get("stream_id")
                    if _sid_lookup and hasattr(self, "stream_table") and self.stream_table:
                        try:
                            from PyQt5.QtCore import Qt as _Qt_cc1
                            for _r_cc1 in range(self.stream_table.rowCount()):
                                _it_cc1 = self.stream_table.item(_r_cc1, 2)
                                if _it_cc1 and _it_cc1.data(_Qt_cc1.UserRole) == _sid_lookup:
                                    row_idx = _r_cc1
                                    break
                        except Exception:
                            row_idx = None
                    stream_by_id[s["stream_id"]] = s
                    if row_idx is not None:
                        row_by_id[s["stream_id"]] = row_idx
                    sid_to_port[s["stream_id"]] = port_label

                    # Audit LOW #17: collapsed the per-stream MAC dump
                    # from three logger.debug calls into one. On a 64-
                    # stream Start All with LOG_LEVEL=DEBUG that was
                    # 192 lines per click; now it's a single line per
                    # stream with the full payload. Gated on at least
                    # one Increment/Decrement mode so Fixed-only setups
                    # stay completely quiet.
                    if logger.isEnabledFor(logging.DEBUG):
                        mac_data = s.get("protocol_data", {}).get("mac", {})
                        if mac_data:
                            src_mode = mac_data.get("mac_source_mode", "Fixed")
                            dst_mode = mac_data.get("mac_destination_mode", "Fixed")
                            if src_mode in ("Increment", "Decrement") or dst_mode in ("Increment", "Decrement"):
                                logger.debug(
                                    f"[MAC] '{name}' src={src_mode}/{mac_data.get('mac_source_address')}"
                                    f" step={mac_data.get('mac_source_step')} count={mac_data.get('mac_source_count')}"
                                    f"  dst={dst_mode}/{mac_data.get('mac_destination_address')}"
                                    f" step={mac_data.get('mac_destination_step')} count={mac_data.get('mac_destination_count')}"
                                )

                    server_payload_map.setdefault(server_url, {}).setdefault(port_label, []).append((s, row_idx))

            # Let the user know about disabled streams ONLY from valid/visible ports
            if disabled_streams:
                msg = "\n".join([f"{n}  —  {p}" for p, n in disabled_streams])
                QMessageBox.information(
                    self,
                    "Disabled Streams Skipped",
                    f"These streams were not started, because they are not enabled:\n\n{msg}"
                    "\n\nTick them in the Enabled column, then start them again."
                )

            # (Optional) Log stale/unknown ports — don't show a modal dialog
            if unknown_ports:
                logger.info(f"Skipped stale/unknown ports (not in current UI): {sorted(unknown_ports)}")

            # Reserve in-flight slots for every stream we're about to
            # start, BEFORE sending. The toggle button's setDisabled
            # alone isn't enough — a user could click a per-row Start
            # button while Start All is mid-pump and double-fire on
            # the same stream. Mirrors what start_stream does at the
            # equivalent point in its own flow. Audit MED #8.
            in_flight = self._streams_in_flight()
            in_flight_added_here = []
            for per_port in server_payload_map.values():
                for items in per_port.values():
                    for st, r in items:
                        sid = st.get("stream_id")
                        if sid and sid not in in_flight:
                            in_flight.add(sid)
                            in_flight_added_here.append(sid)
                        if r is not None:
                            self.update_stream_status(r, "yellow")

            # v0.5.408 (audit stream-M13): collect per-server
            # errors so the operator sees a single dialog at the
            # end instead of log-only failures.
            _start_all_errors: list[str] = [
                f"{why}: {len(names)} stream(s) not started ({_some(names)})"
                for why, names in not_sent.items()]
            # v0.5.412 (audit stream-diag): summary of what the
            # payload build produced. If server_payload_map is
            # empty but streams exist locally, the loop above
            # dropped everything for reasons we should see.
            try:
                _n_payload_streams = sum(
                    len(items) for per_port in server_payload_map.values()
                    for items in per_port.values()
                )
                logger.debug(
                    f"[STATE-START-ALL] payload_built "
                    f"servers={list(server_payload_map.keys())} "
                    f"total_streams={_n_payload_streams} "
                    f"disabled={len(disabled_streams)} "
                    f"unknown_ports={sorted(unknown_ports)}"
                )
            except Exception:
                pass
            notes = StartNotes(self)
            together = _Together(self, len(server_payload_map) > 1)
            # --- Send to servers & update UI ---
            for server_url, per_port in server_payload_map.items():
                try:
                    receivers = {}
                    payload = {"streams": {p: [self._for_server(s, p, receivers) for (s, _) in items]
                                           for p, items in per_port.items()}}
                    # v0.5.413 (audit stream-diag): trace the send
                    # + response boundary so a successful start
                    # leaves a footprint too — pre-fix, only the
                    # non-OK branch logged, so a silent OK reply
                    # with no downstream row-paint was invisible.
                    logger.debug(
                        f"[STATE-START-ALL] send server={server_url} "
                        f"payload_ports={list(payload.get('streams', {}).keys())} "
                        f"payload_streams={sum(len(v) for v in payload.get('streams', {}).values())}"
                    )
                    resp = together.start(server_url, payload)
                    logger.debug(
                        f"[STATE-START-ALL] recv server={server_url} "
                        f"http={getattr(resp, 'status_code', '?')} "
                        f"ok={getattr(resp, 'ok', '?')}"
                    )
                    per_port, refused = self._take_out_refused(resp, per_port)
                    _start_all_errors += refused
                    if refused and not per_port:
                        continue
                    if not resp.ok and not refused:
                        # v0.5.408 (audit stream-H5): mirror
                        # start_stream K5 — parse started_streams
                        # from the non-OK body so we only red-flag
                        # sids the server did NOT confirm as
                        # started. A 4xx/5xx that partially
                        # succeeded shouldn't paint five running
                        # streams red.
                        err_msg = _why_refused(server_url, resp)
                        logger.error(f"[HTTP] Failed to start on {server_url}: {err_msg}")
                        _start_all_errors.append(err_msg)
                        _started_partial: set = set()
                        try:
                            _partial = resp.json() or {}
                            self._count_from_zero(_partial.get("started_streams"))
                            notes.take(_partial.get("started_streams"), server_url)
                            for _entry in (_partial.get("started_streams") or []):
                                _psid = _entry.get("stream_id")
                                if _psid:
                                    _started_partial.add(_psid)
                        except Exception:
                            pass
                        for items in per_port.values():
                            for _st_h5, r in items:
                                _sid_h5 = _st_h5.get("stream_id")
                                if _sid_h5 in _started_partial:
                                    # This one DID start — green it.
                                    try:
                                        if _sid_h5 and hasattr(self, "_clear_client_stop"):
                                            self._clear_client_stop(_sid_h5)
                                    except Exception:
                                        pass
                                    if r is not None:
                                        self.update_stream_status(r, "green", stream_id=_sid_h5)
                                    _st_h5["status"] = "running"
                                    _st_h5["enabled"] = True
                                    _st_h5.setdefault("protocol_selection", {})["enabled"] = True
                                else:
                                    # v0.5.408 (audit stream-H7):
                                    # pass stream_id= so H1 row-
                                    # reresolve finds the correct
                                    # row after a mid-pump table
                                    # shift.
                                    if r is not None:
                                        self.update_stream_status(r, "red", stream_id=_sid_h5)
                                if _sid_h5:
                                    in_flight.discard(_sid_h5)
                        continue

                    data = resp.json()
                    started = data.get("started_streams", [])
                    self._count_from_zero(started)
                    notes.take(started, server_url)
                    if started:
                        ids_started = set()
                        for entry in started:
                            sid = entry.get("stream_id")
                            if not sid:
                                continue
                            ids_started.add(sid)

                            r = row_by_id.get(sid)
                            st = stream_by_id.get(sid)
                            # v0.5.413 (audit stream-CC2): clear the
                            # client-stop pin UNCONDITIONALLY on
                            # start success — the pin lives on the
                            # instance dict, not the row. Pre-fix
                            # this was gated by `if r is not None`
                            # (v0.5.407 Z2), so when the row lookup
                            # failed (v0.5.412 CC1) the pin never
                            # cleared and the row stayed red forever
                            # even though the server had started
                            # the stream successfully.
                            try:
                                if hasattr(self, "_clear_client_stop"):
                                    self._clear_client_stop(sid)
                            except Exception:
                                pass
                            if r is not None:
                                self.update_stream_status(r, "green", stream_id=sid)
                            # If r is None the pin is cleared above,
                            # so the next stats poll will _paint_green
                            # naturally (server says running + no
                            # pin override).
                            if st:
                                st["status"] = "running"
                                st["enabled"] = True
                                st.setdefault("protocol_selection", {})["enabled"] = True
                                # schedule auto-stop if needed
                                self._schedule_stream_auto_stop(
                                    server_url,
                                    port_label=sid_to_port.get(sid, st.get("port", "")),
                                    stream_obj=st,
                                    row_idx=r,
                                    engine=entry.get("actual_engine")
                                )

                        # Final sync into self.streams
                        for pkey, slist in self.streams.items():
                            for i, st in enumerate(slist):
                                if st.get("stream_id") in ids_started:
                                    self.streams[pkey][i]["status"] = "running"
                                    self.streams[pkey][i]["enabled"] = True
                                    self.streams[pkey][i].setdefault("protocol_selection", {})["enabled"] = True
                    else:
                        # Assume all we sent are running
                        for port_label, items in per_port.items():
                            for st, r in items:
                                # v0.5.413 (audit stream-CC2):
                                # unconditional pin-clear on start
                                # success. Pin is on the instance
                                # dict, not the row.
                                _sid_z2b = st.get("stream_id")
                                try:
                                    if _sid_z2b and hasattr(self, "_clear_client_stop"):
                                        self._clear_client_stop(_sid_z2b)
                                except Exception:
                                    pass
                                if r is not None:
                                    self.update_stream_status(r, "green", stream_id=_sid_z2b)
                                # If r is None the pin is cleared
                                # above, so the next poll paints
                                # green naturally.
                                st["status"] = "running"
                                st["enabled"] = True
                                st.setdefault("protocol_selection", {})["enabled"] = True
                                self._schedule_stream_auto_stop(
                                    server_url,
                                    port_label=port_label,
                                    stream_obj=st,
                                    row_idx=r
                                )

                except Exception as e:
                    # v0.5.408 (audit stream-H6 + M13 + H7):
                    # collect the error for the operator dialog,
                    # and pass stream_id= on the red paint so
                    # mid-pump row shifts don't paint the wrong row.
                    err_msg = f"{server_url}: {e}"
                    logger.error(f"Could not reach {err_msg}")
                    _start_all_errors.append(err_msg)
                    for items in per_port.values():
                        for _st_h6, r in items:
                            _sid_h6 = _st_h6.get("stream_id")
                            if r is not None:
                                self.update_stream_status(r, "red", stream_id=_sid_h6)
                            if _sid_h6:
                                in_flight.discard(_sid_h6)

            together.go()

            # Refresh, then sync the single toggle icon (session save removed - only save on explicit user action)
            self.update_stream_table()
            if hasattr(self, "update_all_streams_toggle_ui"):
                self.update_all_streams_toggle_ui()
            # v0.5.408 (audit stream-M13): show the operator a
            # single dialog listing per-server failures — matches
            # what start_stream already does.
            if _start_all_errors:
                QMessageBox.warning(
                    self,
                    "Start All — some servers failed",
                    "Start All could not start everything:\n\n"
                    + "\n\n".join(f"  • {_e}" for _e in _start_all_errors),
                )

        finally:
            # Release the in-flight reservations made above. Done in
            # `finally` so we always clear them even on exceptions; the
            # alternative would leak the lock and prevent any further
            # Start/Stop on those streams until the next session reload.
            try:
                if "in_flight_added_here" in locals():
                    in_flight_set = self._streams_in_flight()
                    for sid in in_flight_added_here:
                        in_flight_set.discard(sid)
            except Exception:
                pass
            finish()
        notes.show()        # it asks the servers, and Stop must work meanwhile

    def apply_stream(self):
        """Apply changes and restart the running streams that were edited (all
           of them when none was), including inline-edited values.
           Also normalize & send tx_rate and tx_duration for each restarted stream."""
        # Session save removed - only save on explicit user action (Save Session menu or Apply button)

        # Re-entrance guard. apply_stream pumps a local QEventLoop via
        # _post_traffic_async (sometimes for several seconds when running
        # streams need restart), and Qt keeps processing button clicks
        # while the loop pumps. Without this guard, two rapid clicks fire
        # two parallel /api/traffic/restart POSTs with identical payloads
        # — the audit flagged this as a real footgun. Also disable the
        # button + show busy cursor so the user gets visible feedback
        # that Apply is doing work.
        if getattr(self, "_apply_in_flight", False):
            logger.info("[APPLY] Skipping click — apply already in flight")
            return
        self._apply_in_flight = True
        from PyQt5.QtCore import Qt as _Qt
        from PyQt5.QtGui import QCursor as _QCursor
        btn = getattr(self, "apply_stream_button", None)
        if btn is not None:
            btn.setEnabled(False)
        QApplication.setOverrideCursor(_QCursor(_Qt.WaitCursor))
        try:
            self._apply_stream_body()
        finally:
            QApplication.restoreOverrideCursor()
            if btn is not None:
                btn.setEnabled(True)
            self._apply_in_flight = False

    def _apply_stream_body(self):
        """The actual Apply logic — wrapped by apply_stream() so the
        re-entrance guard, busy-cursor + button-disabled feedback can
        share a single try/finally without indenting the whole method."""
        # v0.5.408 (audit stream-H2 + M14): collect per-server
        # Apply failures so the operator sees a single QMessageBox
        # at the end. Pre-fix these were log-only, so an Apply on
        # 4 running streams that failed silently marked them as
        # "running" locally while their tx_workers may have died.
        self._apply_errors: list[str] = []
        self._apply_notes = StartNotes(self)    # as after Start: which engines the servers took
        together = _Together(self, several=True)    # one request for each port
        row_count = self.stream_table.rowCount()

        # 🔄 Sync inline-edited values from the table into self.streams
        for row in range(row_count):
            port_item = self.stream_table.item(row, 1)
            name_item = self.stream_table.item(row, 2)
            if not port_item or not name_item:
                continue

            port_text = port_item.text().strip()  # May be "ens5np0" or "Port: ens5np0"
            stream_name = name_item.text().strip()

            port_key = self._port_key_of_row(name_item, port_text)
            if not port_key or port_key not in self.streams:
                continue

            # Find stream - prefer stream_id from table item UserRole, then fallback to name matching
            matched_stream = None
            # name_item already retrieved above at line 1041, reuse it
            stream_id_from_table = None
            if name_item:
                stream_id_from_table = name_item.data(Qt.UserRole)
            
            if stream_id_from_table:
                # Match by stream_id (most reliable)
                for s in self.streams[port_key]:
                    if s.get("stream_id") == stream_id_from_table:
                        matched_stream = s
                        break
            
            # Fallback: match by name if stream_id not available
            if not matched_stream:
                for s in self.streams[port_key]:
                    ps = s.setdefault("protocol_selection", {})
                    stream_name_in_obj = ps.get("name") or s.get("name", "")
                    if stream_name_in_obj == stream_name:
                        matched_stream = s
                        break
            
            # Last resort: use row index (assumes table order matches stream list order).
            # v0.5.394 (audit streams K3): the row-index fallback silently
            # writes to `self.streams[port_key][row]` regardless of what
            # sort/filter the user has applied. After a header click or
            # after `_apply_stream_table_filter` (stream_control.py:355)
            # narrows the visible rows, the absolute table row no longer
            # maps to the same index in the underlying stream list — so
            # edits land on the WRONG stream. Gate the fallback on
            # (a) horizontal-header sort disabled AND
            # (b) no active filter,
            # both introspected from the widgets. If either is on, skip
            # the fallback and log — the user can retype after a save
            # (which populates stream_id and unblocks the reliable path).
            if (not matched_stream and not stream_id_from_table
                    and row < len(self.streams[port_key])):
                _table_sorted = False
                try:
                    _header = self.stream_table.horizontalHeader()
                    _table_sorted = bool(
                        _header is not None
                        and _header.isSortIndicatorShown()
                        and _header.sortIndicatorSection() >= 0
                    )
                except Exception:
                    _table_sorted = False
                _filter_active = False
                for _attr in ("_stream_filter_text",
                              "stream_search_field",
                              "_stream_table_filter"):
                    try:
                        _v = getattr(self, _attr, None)
                        if _v is None:
                            continue
                        # If it's a QLineEdit-like widget, read .text()
                        _val = _v.text() if hasattr(_v, "text") else _v
                        if isinstance(_val, str) and _val.strip():
                            _filter_active = True
                            break
                    except Exception:
                        continue
                if _table_sorted or _filter_active:
                    logger.warning(
                        f"[INLINE EDIT] Refusing row-index fallback at "
                        f"row {row} — table is "
                        f"{'sorted' if _table_sorted else 'filtered'}; "
                        f"row does not map deterministically to "
                        f"self.streams[{port_key!r}]. Save the stream "
                        f"first so it gets a stream_id."
                    )
                else:
                    matched_stream = self.streams[port_key][row]
                    logger.debug(f"[INLINE EDIT] Using row index fallback to find stream at row {row}")
            
            if matched_stream:
                ps = matched_stream.setdefault("protocol_selection", {})
                
                # CRITICAL: Preserve stream_id from table UserRole if available (most reliable source)
                # This ensures the stream_id matches what's in the table after edit
                if stream_id_from_table:
                    matched_stream["stream_id"] = stream_id_from_table
                    logger.debug(f"[INLINE EDIT] Preserved stream_id from table: {stream_id_from_table}")
                elif not matched_stream.get("stream_id"):
                    # If no stream_id in table and stream doesn't have one, generate it
                    import uuid
                    matched_stream["stream_id"] = str(uuid.uuid4())
                    logger.debug(f"[INLINE EDIT] Generated new stream_id: {matched_stream['stream_id']}")
                
                # Stream name (column 2) - editable text field (name_item already retrieved above)
                if name_item:
                    new_name = name_item.text().strip()
                    original_name = ps.get("name") or matched_stream.get("name", "")
                    if new_name and new_name != original_name:
                        ps["name"] = new_name
                        matched_stream["name"] = new_name
                        logger.debug(f"[INLINE EDIT] Updated stream name: '{original_name}' -> '{new_name}'")
                
                # Enabled cell (column 3) — now a checkbox, was previously a Yes/No combo
                enabled_widget = self.stream_table.cellWidget(row, 3)
                if enabled_widget is not None:
                    from traffic_client.server_section import _read_enabled_cell
                    is_enabled = _read_enabled_cell(enabled_widget)
                    ps["enabled"] = is_enabled
                    matched_stream["enabled"] = is_enabled

                # Frame size (column 8) - editable text field
                frame_size_item = self.stream_table.item(row, 8)
                if frame_size_item:
                    new_frame_size = frame_size_item.text().strip()
                    if new_frame_size:
                        try:
                            # Validate it's a number in valid range
                            frame_size_int = int(new_frame_size)
                            if 64 <= frame_size_int <= 9216:  # Valid Ethernet frame size range
                                # Normalize to string and update both protocol_selection and top-level for consistency
                                frame_size_str = str(frame_size_int)
                                ps["frame_size"] = frame_size_str
                                matched_stream["frame_size"] = frame_size_str
                                matched_stream.setdefault("protocol_selection", {})["frame_size"] = frame_size_str
                                logger.debug(f"[INLINE EDIT] Updated frame_size: {frame_size_str}")
                            else:
                                # Invalid range - revert to previous value
                                prev_frame_size = int(ps.get("frame_size") or matched_stream.get("frame_size") or 64)
                                frame_size_item.setText(str(prev_frame_size))
                                logger.warning(f"[INLINE EDIT] Invalid frame_size range: {new_frame_size}, reverted to {prev_frame_size}")
                        except ValueError:
                            # Invalid format - revert to previous value
                            prev_frame_size = int(ps.get("frame_size") or matched_stream.get("frame_size") or 64)
                            frame_size_item.setText(str(prev_frame_size))
                            logger.warning(f"[INLINE EDIT] Invalid frame_size format: {new_frame_size}, reverted to {prev_frame_size}")

                # Flow tracking combo (column 15)
                flow_widget = self.stream_table.cellWidget(row, 15)
                if flow_widget and flow_widget.isEnabled():
                    flow_enabled = flow_widget.currentText().strip().lower() in ("yes", "true", "1")
                    ps["flow_tracking_enabled"] = flow_enabled
                    matched_stream["flow_tracking_enabled"] = flow_enabled
            else:
                logger.warning(f"[INLINE EDIT] Could not find stream '{stream_name}' in port '{port_key}' to sync inline edits")

        # Running streams with edits are restarted, and all of them when there
        # are no edits. It is enough that a stopped one has them here.
        edited = self._take_edits()
        not_sent = set()  # edited streams of the servers that are away
        for server in getattr(self, "server_interfaces", []):
            server_addr = server.get("address")
            tg_id = server.get("tg_id")
            if not server.get("online"):
                away = [s for label, streams in self.streams.items() for s in streams
                        if str(label).split(" - ", 1)[0].strip() == f"TG {tg_id}"
                        and s.get("stream_id") in edited]
                if away:
                    not_sent.update(s["stream_id"] for s in away)
                    names = [s.get("name") or s.get("protocol_selection", {}).get("name", "")
                             for s in away]
                    self._apply_errors.append(
                        f"TG {tg_id} is offline, the changes were not sent: "
                        f"{_some(names)}. Click Apply again when it is back.")
                continue

            for port_label, stream_list in self.streams.items():
                # Audit LOW #10: substring-match bug. The previous test
                # `port_label.startswith(f"TG {tg_id}")` matches the wrong
                # TG once IDs reach two digits — "TG 1 - …" startswith
                # "TG 1" is True, but so is "TG 10 - …".startswith("TG 1").
                # An apply targeting TG 1 would also send restart payloads
                # to TG 10's port_labels. Use exact-equality on the parsed
                # TG token instead.
                tg_part = str(port_label).split(" - ", 1)[0].strip()
                if tg_part != f"TG {tg_id}":
                    continue

                # Separate running and stopped streams
                running_streams = []
                stopped_streams = []
                
                for s in stream_list:
                    ps = s.setdefault("protocol_selection", {})
                    
                    # Ensure stream_id exists for all streams (but don't overwrite existing ones)
                    # This is a safety check - stream_id should already be set from sync above
                    if not s.get("stream_id"):
                        import uuid
                        s["stream_id"] = str(uuid.uuid4())
                        logger.debug(f"[APPLY] Generated stream_id for stream without one: {s['stream_id']}")
                    
                    # Ensure consistency for all streams
                    ft = ps.get("flow_tracking_enabled", s.get("flow_tracking_enabled", False))
                    ps["flow_tracking_enabled"] = ft
                    s["flow_tracking_enabled"] = ft
                    
                    # ✅ Normalize TX rate for all streams (if helper exists)
                    try:
                        s["tx_rate"] = self._prepare_tx_rate(s)
                        if isinstance(s["tx_rate"], dict):
                            rt = s["tx_rate"]
                            for k in ("type", "pps", "bitrate_mbps", "load_pct", "line_rate"):
                                if k in rt:
                                    s[f"rate_{k}"] = rt[k]
                    except Exception as e:
                        logger.warning(f"[RATE] Could not normalize rate for '{ps.get('name', s.get('name', ''))}': {e}")

                    # ✅ Normalize Duration for all streams (if helper exists)
                    try:
                        s["tx_duration"] = self._prepare_duration(s)
                        if isinstance(s["tx_duration"], dict):
                            d = s["tx_duration"]
                            s["duration_mode"] = d.get("mode")
                            s["duration_seconds"] = d.get("seconds")
                            s["continuous"] = d.get("continuous")
                    except Exception as e:
                        logger.warning(f"[DURATION] Could not normalize duration for '{ps.get('name', s.get('name', ''))}': {e}")

                    # Categorize streams
                    # Check both status and current enabled state (not just status)
                    # A stream might have status="running" but be disabled after edit
                    is_currently_enabled = s.get("enabled", ps.get("enabled", False))
                    is_running = s.get("status") == "running"
                    
                    if is_running and is_currently_enabled and edited and s["stream_id"] not in edited:
                        continue
                    if is_running and is_currently_enabled:
                        # Stream is running AND enabled - restart it with new config
                        # Ensure enabled flag is consistent
                        ps["enabled"] = True
                        s["enabled"] = True
                        running_streams.append(s)
                    elif is_running and not is_currently_enabled:
                        # Stream is running but was disabled - stop it instead of restarting
                        # Mark as stopped and flag it for stopping on server
                        s["status"] = "stopped"
                        s["_was_running"] = True  # Flag to indicate it needs to be stopped on server
                        ps["enabled"] = False
                        s["enabled"] = False
                        stopped_streams.append(s)
                        logger.info(f"[APPLY] Stream '{ps.get('name', s.get('name', ''))}' was running but is now disabled - will be stopped")
                    else:
                        # For stopped streams, preserve their enabled state from the model
                        stopped_streams.append(s)

                # Stop streams that were running but are now disabled
                streams_to_stop = [s for s in stopped_streams if s.get("status") == "stopped" and s.get("_was_running", False)]
                if streams_to_stop:
                    try:
                        # Extract interface name from port_label more robustly
                        interface_name = port_label
                        if " - " in port_label:
                            interface_name = port_label.split(" - ")[-1]
                        if "Port:" in interface_name:
                            interface_name = interface_name.replace("Port:", "").strip()
                        interface_name = interface_name.strip()
                        
                        # Audit LOW #16: include stream_name on the
                        # wire for consistency with Stop Selected.
                        stop_payload = {
                            "streams": [
                                {
                                    "interface": interface_name,
                                    "stream_id": s.get("stream_id"),
                                    "stream_name": (
                                        s.get("name")
                                        or s.get("protocol_selection", {}).get("name")
                                        or ""
                                    ),
                                }
                                for s in streams_to_stop if s.get("stream_id")
                            ]
                        }
                        resp = self._post_traffic_async(
                            server_addr, "stop", stop_payload, timeout=15
                        )
                        # Audit MED #9: use resp.ok (200-299) instead of
                        # `== 200`. A 202 Accepted or 204 No Content from
                        # the server would otherwise be flagged as a
                        # spurious failure here while every other call
                        # site uses .ok.
                        if resp.ok:
                            logger.info(f"Stopped {len(streams_to_stop)} stream(s) that were disabled on {port_label}")
                            # v0.5.408 (audit stream-M11): parity
                            # with stop_stream — cancel any
                            # pending auto-stop QTimers for the
                            # streams we just stopped.
                            for _s_apply in streams_to_stop:
                                try:
                                    _sid_apply = _s_apply.get("stream_id")
                                    if _sid_apply and hasattr(self, "_cancel_auto_stop_timer"):
                                        self._cancel_auto_stop_timer(_sid_apply)
                                except Exception:
                                    pass
                        else:
                            # v0.5.408 (audit stream-H2): don't
                            # keep the pre-flipped "stopped"
                            # status if the /stop request failed.
                            # Restore "running" and collect the
                            # error so the operator sees it.
                            _err = (
                                f"{server_addr} ({port_label}): stop failed "
                                f"HTTP {resp.status_code} {resp.text[:150]}"
                            )
                            logger.error(_err)
                            self._apply_errors.append(_err)
                            for _s_apply in streams_to_stop:
                                _s_apply["status"] = "running"
                    except Exception as e:
                        # v0.5.408 (audit stream-H2): same as above
                        # for connection exceptions.
                        _err = f"{server_addr} ({port_label}): stop exception {e}"
                        logger.error(_err)
                        self._apply_errors.append(_err)
                        for _s_apply in streams_to_stop:
                            _s_apply["status"] = "running"
                    # Remove the temporary flag
                    for s in streams_to_stop:
                        s.pop("_was_running", None)
                
                # A PCAP file that the server does not have yet, such as one
                # that was chosen in Edit, goes there first.
                for s in list(running_streams):
                    pcap = _pcap_of(s)
                    if not pcap.get("pcap_enabled") or self._pcap_there(s):
                        continue
                    path = self.upload_pcap_to_server(
                        pcap.get("pcap_file_path") or "", server_addr)
                    if path:
                        self._pcap_was_sent(s, path)
                    else:
                        running_streams.remove(s)
                        self._apply_errors.append(
                            f"{s.get('name')} on {port_label}: its PCAP file "
                            f"could not be sent, so it was not restarted")

                # Restart running streams on the server
                if running_streams:
                    try:
                        # Extract interface name from port_label for consistency
                        interface_name = port_label
                        if " - " in port_label:
                            interface_name = port_label.split(" - ")[-1]
                        if "Port:" in interface_name:
                            interface_name = interface_name.replace("Port:", "").strip()
                        interface_name = interface_name.strip()
                        
                        # Ensure interface field is set in all streams before sending
                        for s in running_streams:
                            if not s.get("interface"):
                                s["interface"] = interface_name
                        
                        receivers = {}
                        resp = together.restart(server_addr, {
                            "port": port_label,
                            "streams": [self._for_server(s, port_label, receivers)
                                        for s in running_streams]})
                        running_streams, refused = _split_refused(resp, running_streams)
                        ended = _ended_in(resp)
                        for why, some in refused.items():
                            kept = [s for s in some if s["stream_id"] not in ended]
                            not_sent.update(s["stream_id"] for s in kept)
                            if kept:
                                self._apply_errors.append(
                                    f"{_names_of(kept)} on {port_label}: not changed, "
                                    f"still running as before. {why}")
                            gone = [s for s in some if s["stream_id"] in ended]
                            for s in gone:
                                s["status"] = "stopped"
                                self._cancel_auto_stop_timer(s["stream_id"])
                            if gone:
                                self._apply_errors.append(
                                    f"{_names_of(gone)} on {port_label}: stopped, and "
                                    f"could not start again. {why}")
                        # Same audit-MED #9 fix as the stop path above.
                        if resp.ok or refused:
                            logger.info(f"Applied updates and restarted {len(running_streams)} running stream(s) on {port_label}")
                            restarted = _restarted_in(resp)
                            self._apply_notes.take(restarted, server_addr)
                            engines = {e.get("stream_id"): e.get("actual_engine") for e in restarted}
                            # Mark as running+enabled in memory and ensure interface is set
                            for s in running_streams:
                                s["status"] = "running"
                                s["enabled"] = True
                                s.setdefault("protocol_selection", {})["enabled"] = True
                                # Ensure interface field is preserved
                                if not s.get("interface"):
                                    s["interface"] = interface_name
                                # v0.5.408 (audit stream-H3): the
                                # server just restarted tx_worker
                                # fresh (its "duration_seconds"
                                # countdown reset to 0). Cancel
                                # any stale auto-stop QTimer and
                                # schedule a new one so the
                                # timer's deadline matches the
                                # actual fresh run — otherwise
                                # the timer fires early and kills
                                # the just-restarted stream.
                                try:
                                    _sid_r = s.get("stream_id")
                                    if _sid_r and hasattr(self, "_cancel_auto_stop_timer"):
                                        self._cancel_auto_stop_timer(_sid_r)
                                    if hasattr(self, "_schedule_stream_auto_stop"):
                                        _row_idx = None
                                        if hasattr(self, "_find_table_row"):
                                            try:
                                                _sname = (
                                                    s.get("name")
                                                    or s.get("protocol_selection", {}).get("name")
                                                    or ""
                                                )
                                                _row_idx = self._find_table_row(port_label, _sname)
                                            except Exception:
                                                _row_idx = None
                                        self._schedule_stream_auto_stop(
                                            server_addr,
                                            port_label=port_label,
                                            stream_obj=s,
                                            row_idx=_row_idx,
                                            engine=engines.get(_sid_r),
                                        )
                                except Exception as _te:
                                    logger.debug(
                                        f"[APPLY-H3] auto-stop reschedule "
                                        f"skipped for '{s.get('name')}': {_te}"
                                    )
                        else:
                            # v0.5.408 (audit stream-H2): mark
                            # locally as stopped (the restart
                            # attempt failed, the previous
                            # tx_worker may have died or be in
                            # limbo) and surface the failure to
                            # the operator.
                            _err = (
                                f"{server_addr} ({port_label}): restart failed "
                                f"HTTP {resp.status_code} {resp.text[:150]}"
                            )
                            logger.error(_err)
                            self._apply_errors.append(_err)
                            for s in running_streams:
                                s["status"] = "stopped"
                    except Exception as e:
                        # v0.5.408 (audit stream-H2 + M14): same
                        # as above for connection exceptions.
                        _err = f"{server_addr} ({port_label}): restart exception {e}"
                        logger.error(_err)
                        self._apply_errors.append(_err)
                        for s in running_streams:
                            s["status"] = "stopped"
                
                # For stopped streams, changes are already applied to self.streams above
                # They will be used when the stream is started later
                if stopped_streams:
                    logger.info(f"Applied changes to {len(stopped_streams)} stopped stream(s) on {port_label} (will take effect when started)")

        together.go()

        # Those that a server did not get stay "unapplied edits".
        self._give_back_edits(not_sent & edited)

        # 🔁 Refresh GUI - this will show all streams with their updated configurations
        self.update_stream_table()

        # v0.5.408 (audit stream-H2 + M14): surface any per-server
        # Apply failures collected above. Show ONE dialog listing
        # everything; the operator can then decide whether to
        # retry or investigate.
        _apply_errs = getattr(self, "_apply_errors", None)
        if _apply_errs:
            QMessageBox.warning(
                self,
                "Apply — some operations failed",
                "Apply completed with errors. The following server "
                "operations failed and may leave streams in an "
                "inconsistent state:\n\n"
                + "\n\n".join(f"  • {_e}" for _e in _apply_errs),
            )
            self._apply_errors = []
        self._apply_notes.show()

    def send_inline_update_to_server(self, port, stream):
        """Send updated stream configuration to the corresponding TG server.

        v0.5.392 (audit streams H2): moved off the UI thread. Pre-
        fix, `requests.post(url, json=payload, timeout=5)` ran
        SYNCHRONOUSLY here on EVERY inline edit (Name, Enabled,
        Frame Size, Flow Tracking). One slow server = up to 5s
        UI freeze per single edit — repeatedly clicking the
        Enabled checkbox on 5 streams could freeze the desktop
        client for 25 seconds. Now: fire-and-forget QThread
        worker so the event loop keeps ticking. Server errors
        still land in the log; the operator's edit already
        persisted in-memory before this call fires (the caller
        writes the local state first).
        """
        try:
            tg_id = port.split(" - ")[0]  # "TG 0"
            matching_servers = [s for s in self.server_interfaces if f"TG {s['tg_id']}" == tg_id]
            if not matching_servers:
                logger.warning(f"No matching server found for {tg_id}")
                return

            server = matching_servers[0]
            url = f"{server['address']}/api/streams/update"
            payload = {"port": port, "stream": for_server(stream, port)}

            # Fire-and-forget QThread. Best-effort — the caller
            # already wrote local state; server-side persistence
            # is now a background write instead of a blocking
            # sync-write-then-continue.
            from PyQt5.QtCore import QThread, pyqtSignal

            class _InlineUpdateWorker(QThread):
                done = pyqtSignal(int, str)  # (status_code, err_text)

                def __init__(_self, _url, _payload):
                    super().__init__()
                    _self._url = _url
                    _self._payload = _payload

                def run(_self):
                    try:
                        _r = requests.post(_self._url, json=_self._payload, timeout=5)
                        _self.done.emit(_r.status_code, "" if _r.ok else (_r.text or "")[:200])
                    except Exception as _exc:
                        _self.done.emit(0, str(_exc))

            _worker = _InlineUpdateWorker(url, payload)

            def _on_done(_code, _err):
                if _code == 200:
                    logger.info(f"Stream update sent to {url}")
                elif _code == 0:
                    logger.error(f"Error sending stream update to server: {_err}")
                else:
                    logger.error(f"Failed to update stream. Status: {_code}, Response: {_err}")

            _worker.done.connect(_on_done)
            # Permanent keepalive — same pattern used by
            # _post_traffic_async and _PcapUploadWorker. Without
            # this, the QThread wrapper can be GC'd before the
            # HTTP call returns → SIGABRT on PyQt5 + Python 3.14.
            try:
                if hasattr(self, "_keepalive_worker"):
                    self._keepalive_worker(_worker)
            except Exception:
                pass
            _worker.start()
        except Exception as e:
            logger.error(f"Error sending stream update to server: {e}")

    def upload_pcap_to_server(self, local_path, server_url, timeout=120):
        """Upload a PCAP file to the server and return the server-side path or None.

        Hits the UI freeze path when called from start_stream /
        start_all_streams for PCAP-replay streams. Pumps a local Qt
        event loop while a worker thread does the actual upload, so
        the user keeps seeing live stats / chart while a 100MB PCAP
        crawls up a slow link. Bumped the timeout from 15s → 120s by
        default (large captures legitimately need it; the audit
        flagged the 15s as way too tight).
        """
        if not os.path.isfile(local_path):
            logger.error(f"PCAP file not found: {local_path}")
            return None

        upload_url = f"{server_url}/api/pcap/upload"
        worker = _PcapUploadWorker(upload_url, local_path, timeout)
        run_and_wait(worker)
        response = worker.response
        err = worker.error
        # Permanent keepalive — see _post_traffic_async / _keepalive_worker.
        if hasattr(self, "_keepalive_worker"):
            self._keepalive_worker(worker)

        if err is not None:
            logger.error(f"[UPLOAD] Exception uploading PCAP: {err}")
            return None
        if response is None or not response.ok:
            sc = getattr(response, "status_code", "?")
            body = getattr(response, "text", "")[:200] if response else ""
            logger.error(f"[UPLOAD] Failed to upload PCAP: {sc} {body}")
            return None
        try:
            return response.json().get("filepath")
        except Exception as e:
            logger.error(f"[UPLOAD] Could not parse response JSON: {e}")
            return None

    # ───────── v0.5.168 orphan worker handling ─────────

    def _fetch_orphans(self, server_url: str, bdf: str = "") -> list:
        """Return the list of orphan tx/rx_worker dicts on `server_url`.

        Returns [] on any error (server unreachable, endpoint 404
        on a pre-v0.5.168 server). The Stop-All / Start pre-flight
        flows treat empty silently — operator only sees the confirm
        dialog if there's actually something to surface."""
        try:
            qs = f"?bdf={bdf}" if bdf else ""
            url = f"{server_url.rstrip('/')}/api/streams/orphans{qs}"
            resp = self._get_async(url, timeout=4)
            if not resp or not resp.ok:
                return []
            data = resp.json() or {}
            return data.get("orphans", []) or []
        except Exception as exc:
            logger.debug(f"[ORPHANS] {server_url}: probe failed: {exc}")
            return []

    def _reap_orphans(self, server_url: str, pids: list) -> dict:
        """SIGTERM→SIGKILL the given PIDs via the reap endpoint.
        Returns the server's response dict or {} on failure.

        Doesn't go through `_post_traffic_async` because that helper
        hard-codes `/api/traffic/<action>`; the reap endpoint lives
        under `/api/streams/orphans/reap`. Reuses _TrafficPostWorker
        directly so we still get the off-UI-thread + keepalive
        guarantees."""
        if not pids:
            return {}
        url = f"{server_url.rstrip('/')}/api/streams/orphans/reap"
        worker = _TrafficPostWorker(url, {"pids": list(pids)}, 8)
        run_and_wait(worker)
        if hasattr(self, "_keepalive_worker"):
            self._keepalive_worker(worker)
        resp = worker.response
        if worker.error or not resp or not resp.ok:
            logger.warning(
                f"[ORPHANS] reap on {server_url} failed: "
                f"err={worker.error} "
                f"http={getattr(resp, 'status_code', '?')}"
            )
            return {}
        try:
            return resp.json() or {}
        except Exception as exc:
            logger.warning(f"[ORPHANS] reap json parse: {exc}")
            return {}

    @staticmethod
    def _orphans_touch_iface(orphans: list, iface: str) -> list:
        """Filter `orphans` to those whose cmdline references `iface`
        (via DPDK's --file-prefix or the literal device arg). Used by
        the Start pre-flight to refuse against a NIC that's already
        being hammered by an untracked worker."""
        if not iface:
            return []
        tag = str(iface).strip()
        matched = []
        for o in orphans or []:
            cmd = o.get("cmdline") or ""
            fp = o.get("file_prefix") or ""
            if tag in cmd or tag in fp:
                matched.append(o)
        return matched

    @staticmethod
    def _format_orphan_line(o: dict) -> str:
        sid = o.get("stream_id") or "—"
        bdf = o.get("bdf") or "?"
        role = o.get("role") or "?"
        pid = o.get("pid")
        etime = o.get("etime_seconds")
        elapsed = f"{etime}s" if isinstance(etime, int) else "?"
        return (f"PID {pid} ({role}_worker)  ·  BDF {bdf}  ·  "
                f"stream {sid[:8]}…  ·  running {elapsed}")

    def _confirm_stop_with_orphans(
        self, tracked_count: int, orphans_by_server: dict
    ) -> bool:
        """Modal dialog that enumerates what Stop-All will kill on
        each server (tracked streams + orphans). Returns True iff
        the operator accepts. With zero tracked + zero orphans this
        is a no-op caller-side; we always have at least one.

        The dialog uses StandardButton.Yes as the primary so a
        muscle-memory Enter confirms — matches the existing
        QMessageBox patterns elsewhere in the client."""
        from PyQt5.QtWidgets import QMessageBox
        total_orphans = sum(len(v) for v in orphans_by_server.values())
        if total_orphans == 0:
            # Nothing to confirm beyond the existing semantics —
            # let the caller proceed without the extra modal.
            return True
        body = []
        if tracked_count > 0:
            body.append(
                f"Stop {tracked_count} running stream"
                f"{'s' if tracked_count != 1 else ''}."
            )
        body.append(
            f"Reap {total_orphans} orphan worker"
            f"{'s' if total_orphans != 1 else ''}:"
        )
        for srv, orphs in orphans_by_server.items():
            if not orphs:
                continue
            body.append(f"\n• {srv}")
            for o in orphs:
                body.append(f"    {self._format_orphan_line(o)}")
        body.append(
            "\n\nOrphans are untracked tx/rx_worker processes that "
            "outlived their stream. They eat CPU + PCIe on the "
            "same NIC and drop other tests' throughput.\n\n"
            "Continue?"
        )
        msg = QMessageBox(self)
        msg.setWindowTitle("Stop All Streams")
        msg.setIcon(QMessageBox.Warning)
        msg.setText("Stop tracked streams and reap orphans?")
        msg.setInformativeText("\n".join(body))
        msg.setStandardButtons(QMessageBox.Yes | QMessageBox.Cancel)
        msg.setDefaultButton(QMessageBox.Yes)
        return msg.exec_() == QMessageBox.Yes

    def _confirm_reap_before_start(
        self, server_url: str, iface: str, orphans: list
    ) -> bool:
        """Start-time pre-flight modal: an orphan worker is already
        bound to the iface we're about to start on. Offer to reap
        first. Returns True on accept (reap was performed), False
        on cancel.

        This is the killer feature — without it the new stream
        spawns alongside the orphan and they fight for the HCA,
        which is exactly the BW-drop case the operator hit."""
        from PyQt5.QtWidgets import QMessageBox
        lines = [self._format_orphan_line(o) for o in orphans]
        msg = QMessageBox(self)
        msg.setWindowTitle("Orphan worker on this interface")
        msg.setIcon(QMessageBox.Warning)
        msg.setText(
            f"{len(orphans)} orphan worker"
            f"{'s' if len(orphans) != 1 else ''} already running "
            f"on {iface}."
        )
        msg.setInformativeText(
            "\n".join(lines)
            + "\n\nStarting a new stream against this NIC while "
            "the orphan is alive will starve both. Reap orphans "
            "and start the new stream?"
        )
        reap_btn = msg.addButton(
            "🧹 Reap && Start", QMessageBox.AcceptRole)
        msg.addButton(QMessageBox.Cancel)
        msg.setDefaultButton(reap_btn)
        msg.exec_()
        if msg.clickedButton() is not reap_btn:
            return False
        pids = [o.get("pid") for o in orphans if isinstance(
            o.get("pid"), int)]
        result = self._reap_orphans(server_url, pids)
        failed = result.get("failed") or []
        if failed:
            QMessageBox.warning(
                self, "Reap incomplete",
                f"Could not signal PIDs {failed}. Start may still "
                "fight the orphan — check the server log.",
            )
        return True
