"""What the RDMA windows share: colours for light and dark, answers of the
server as text, and a window that starts tests on servers and leaves nothing
behind there when it is closed."""
from __future__ import annotations

import datetime
import re
import time
from html import escape
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse

from PyQt5 import sip
from PyQt5.QtCore import QEvent, Qt, QTimer
from PyQt5.QtGui import QPalette
from PyQt5.QtWidgets import (
    QApplication, QDialog, QFileDialog, QGridLayout, QLabel, QSizePolicy, QSpinBox, QWidget,
)

from utils.rdma_report import build_html_report, headline
from utils.rdma_results import (
    best_gid, gid_of, gid_rows, gid_text, network, outcome, settings_used, summarize,
    worker_row,
)

DEFAULT_GID_INDEX = 3           # for a server that has no list of GIDs

CardPort = Tuple[str, str, int]     # (server, RDMA device, port)

# ─────────────────────────────────── colours

_COLOURS = {            # on a light window, on a dark one
    "good": ("#166534", "#86efac"),
    "warn": ("#92400e", "#fcd34d"),
    "bad": ("#b91c1c", "#fca5a5"),
    "info": ("#075985", "#7dd3fc"),
    "hint": ("#475569", "#cbd5e1"),
}
_BARS = {               # background, border, text; readable in both
    "good": ("#ecfdf5", "#10b981", "#064e3b"),
    "warn": ("#fffbeb", "#f59e0b", "#78350f"),
    "bad": ("#fef2f2", "#ef4444", "#7f1d1d"),
}

# Group boxes of the RDMA windows. Titles keep the colour of the system.
GROUP_STYLE = (
    "QGroupBox {"
    "  font-weight: 600;"
    "  border: 1px solid palette(mid); border-radius: 4px;"
    "  margin-top: 7px; padding: 4px 6px 6px 6px;"
    "}"
    "QGroupBox::title {"
    "  subcontrol-origin: margin; subcontrol-position: top left;"
    "  left: 8px; padding: 0 4px;"
    "}"
)


def colour(widget: QWidget, kind: str) -> str:
    return _COLOURS[kind][widget.palette().color(QPalette.Window).lightness() < 128]


def tint(label: QLabel, kind: str, html: str) -> None:
    """Text in the colour of ``kind``. It follows a change to dark or light."""
    label._tint = (kind, html)
    label.setText(f"<span style='color:{colour(label, kind)};'>{html}</span>")


def plain(text: str) -> str:
    """Text of a server as HTML. A very long word gets places to wrap at."""
    return escape(re.sub(r"(\S{40})(?=\S)", "\\1\u200b", str(text)))


def wrap(label: QLabel) -> QLabel:
    """Long texts wrap in the width that the window has, and don't widen it."""
    label.setWordWrap(True)
    label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    return label


def hint(html: str) -> QLabel:
    label = QLabel()
    label.setStyleSheet("font-size: 11px;")
    tint(label, "hint", html)
    return label


class Tinted(QDialog):
    """A window whose coloured texts stay readable in light and dark."""

    _dressing = False

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.PaletteChange and not self._dressing:
            # Below a style sheet, Qt leaves the texts in their old colour.
            self._dressing = True
            self.setStyleSheet(self.styleSheet())
            self._dressing = False
            for label in self.findChildren(QLabel):
                if getattr(label, "_tint", None):
                    tint(label, *label._tint)


def bar_style(kind: str) -> str:
    back, border, text = _BARS[kind]
    return (f"QLabel {{ background: {back}; border: 1px solid {border}; color: {text};"
            "  border-radius: 4px; padding: 4px 8px; }")


def show_result(label: QLabel, run: Dict[str, Any], more: Sequence[str] = ()) -> None:
    """The bar with the result of a run. What failed gets no tick."""
    state = run.get("state") or "done"
    kind = {"done": "good", "failed": "bad"}.get(state, "warn")
    label.setStyleSheet(bar_style(kind))
    mark = {"good": "✓", "bad": "✗"}.get(kind, "!")
    test = escape(str(run.get("test") or "?"))
    big = headline(run)
    parts = [f"<b>{mark} {test}</b>"]
    if big:
        parts.append(
            f"<span style='font-size:18px; font-weight:700;'>{big['number']}</span>"
            f" {big['unit']} &nbsp;|&nbsp; "
            f"<span style='font-size:14px; font-weight:600;'>{big['second']}</span>"
            f" {big['second_unit']}")
        parts.append(" · ".join(escape(x) for x in (*big["tail"], *more)))
    if run.get("error"):
        parts.append(f"<b>{plain(run['error'])}</b>")
    label.setText(" &nbsp; ".join(parts))


# ─────────────────────────────────── requests

_POSTS: Dict[Any, str] = {}     # {worker: address}: sent, no answer yet


def request(method: str, url: str, body: Optional[dict],
            then: Callable[[Optional[dict], str], None], timeout: float = 15) -> None:
    """A request whose answer is looked at even when the window is gone."""
    # Late: the menu actions import the windows.
    from traffic_client.dpdk_menu_actions import _DpdkApiWorker
    from utils.qthread_keepalive import keep
    worker = _DpdkApiWorker(method, url, json=body, timeout=timeout)
    keep(worker)
    if method == "POST":
        _POSTS[worker] = url

    def answered(data, err):
        _POSTS.pop(worker, None)
        then(data, err)
    worker.done.connect(answered)
    worker.start()


def end_windows(then: Callable[[], None], tries: int = 50) -> None:
    """The client ends: what its RDMA windows have started ends too, as Qt
    does not close them. ``then()`` is called when the servers have the
    requests, or after 5 s."""
    for window in QApplication.topLevelWidgets():
        if isinstance(window, Tinted) and hasattr(window, "_end"):
            window._end()
    if _POSTS and tries:
        QTimer.singleShot(100, lambda: end_windows(then, tries - 1))
    else:
        then()


def answer_error(data: Optional[dict], err: str) -> str:
    """Why an answer can't be used, as text for the user. Empty when it can."""
    from traffic_client.dpdk_menu_actions import short_error
    if err or data is None:
        return short_error(err) or "The server did not answer"
    status = data.get("_status_code")
    if not isinstance(status, int) or status < 400:
        return ""
    said = data.get("error") or data.get("message")
    if said:
        return " ".join(str(said).split())[:400]
    if status == 401:
        return "This server wants a sign-in. Sign in again and try once more"
    if status == 403:
        return "Your role on this server does not allow this"
    return f"The server answered with an error ({status})"


def format_cpus(cpus: Sequence[Any]) -> str:
    """[0, 1, 2, 5] as "[0-2,5]"."""
    runs: List[List[int]] = []
    for cpu in sorted(int(c) for c in cpus or []):
        if runs and cpu <= runs[-1][1] + 1:
            runs[-1][1] = cpu
        else:
            runs.append([cpu, cpu])
    return "[" + ",".join(f"{a}" if a == b else f"{a}-{b}" for a, b in runs) + "]"


def stop_job(url: str, job_id: str) -> None:
    request("POST", f"{url}/api/rdma/perftest/stop",
            {"job_id": job_id, "forget_pair": True}, lambda *_: None)


_REMOVE = "{}/api/rdma/test_ifaces/cleanup"


def remove_addresses(url: str, state_id: Optional[str], then=lambda *_: None) -> None:
    """Without ``state_id`` those that no record knows. Only for a server that
    has listed such addresses: an older one would remove all."""
    request("POST", _REMOVE.format(url),
            {"state_id": state_id} if state_id else {"orphans": True}, then)


def removes_addresses(url: str) -> bool:
    """Is this server still busy with taking test addresses away?"""
    return _REMOVE.format(url) in _POSTS.values()


def _said(entries: Sequence[Dict[str, Any]]) -> str:
    return "; ".join(f"{e.get('iface')}: {e.get('message')}" for e in entries)


def removal_error(data: Optional[dict], err: str) -> str:
    """Why test addresses are still there. A server that could not remove one
    answers without an HTTP error, and remembers it for the next try."""
    error = answer_error(data, err)
    if not error and (data.get("errors") or data.get("ok") is False):
        error = _said(data.get("errors") or []) or "the server could not remove them"
    return error


def set_errors(data: Optional[dict]) -> Tuple[str, str]:
    """(why addresses are not set, what else went wrong). An error of an
    address that is set is about rp_filter: the test may work all the same."""
    data = data or {}
    there = {(x.get("iface"), x.get("cidr")) for x in data.get("applied") or []}
    errors = data.get("errors") or []
    return (_said([e for e in errors if (e.get("iface"), e.get("cidr")) not in there]),
            _said([e for e in errors if (e.get("iface"), e.get("cidr")) in there]))


# Subnets for test addresses. Not 10.42 and 10.43, which Kubernetes uses.
_SUBNETS = ("10.142.0", "10.143.0", "10.77.0", "10.78.0", "172.29.42", "172.29.43",
            "192.168.142", "192.168.143", "198.18.42", "198.18.43")


def probe_url(card: CardPort) -> str:
    return f"{card[0]}/api/rdma/probe?device={card[1]}&port={card[2]}"


Card = Tuple[str, str]          # (server, network card)


def card_problem(probe: Dict[str, Any]) -> str:
    """Why a card can't have an address: the server does not know it, or it
    has no network interface. "" for the others."""
    if probe.get("kernel_iface", "?") or probe.get("ip_addresses"):
        return ""
    name = probe.get("hca") or "?"
    if probe.get("state") or probe.get("gids"):
        return f"{name} has no network interface"
    return f"there is no RDMA card {name} on this server"


def address_between(card: CardPort, other: CardPort, probes: Dict[CardPort, Dict[str, Any]],
                    addresses: Dict[Card, str]) -> str:
    """The address over which ``card`` tests with ``other`` when test addresses
    are set: ``addresses`` {card: "10.142.0.1/24"}. Two cards of one server need
    a network each, cards of two servers need one together. "" when they do not
    have that: then the test runs over the other addresses of the cards."""
    mine, theirs = (addresses.get((c[0], (probes.get(c) or {}).get("kernel_iface")), "")
                    for c in (card, other))
    if card[0] == other[0]:
        fits = mine and theirs and (mine == theirs or network(mine) != network(theirs))
        return mine.split("/")[0] if fits else ""
    if not mine and not theirs:
        return ""
    here, there = ([own] if own else (probes.get(c) or {}).get("ip_addresses") or []
                   for own, c in ((mine, card), (theirs, other)))
    networks = set(map(network, there)) - {""}
    return next((str(a).split("/")[0] for a in here if network(a) in networks), "")


def is_overlap(issue: Dict[str, Any]) -> bool:
    """An address in a network that the server already routes to. The test, or
    that network, would then not work. An older server only warns of it."""
    return "overlaps route" in str(issue.get("message") or "")


def _is_taken(issue: Dict[str, Any]) -> bool:
    """Another network will do. The address can be on the card already, when
    the user kept it or a client ended without removing it."""
    return is_overlap(issue) or "already on " in str(issue.get("message") or "")


def pick_test_addresses(cards: Sequence[Card],
                        then: Callable[[str, Dict[Card, str]], None]) -> None:
    """An address for each network card, in networks that no server uses yet.
    Cards of one server get a network each. The first cards of two servers get
    two addresses of one network, the second ones too, and so on.
    ``then(error, {card: "10.142.0.1/24"})``."""
    of_server: Dict[str, List[str]] = {}
    for url, iface in dict.fromkeys(cards):
        of_server.setdefault(url, []).append(iface)
    need = max(map(len, of_server.values()), default=0)
    free = list(_SUBNETS)

    def ask(said: str = "") -> None:
        if len(free) < need:
            then(f"No free network found for the test addresses. {said}".strip(), {})
            return
        picked = {(url, iface): f"{free[k]}.{host}/24"
                  for host, (url, ifaces) in enumerate(of_server.items(), 1)
                  for k, iface in enumerate(ifaces)}
        waiting, errors, bad = set(of_server), [], []

        def answered(url, data, err):
            waiting.discard(url)
            error = answer_error(data, err)
            if error:
                errors.append(f"{url}: {error}")
            else:
                bad.extend(i for i in data.get("issues") or []
                           if i.get("severity") == "error" or _is_taken(i))
            if waiting:
                return
            refused = [i for i in bad if not _is_taken(i)]
            taken = [net for net in free[:need]
                     if any(str(i.get("cidr")).startswith(f"{net}.") for i in bad)]
            text = "; ".join(f"{i.get('iface')} {i.get('cidr')}: {i.get('message')}"
                             for i in refused or bad)
            if errors:
                then("; ".join(errors), {})
            elif taken and not refused:
                for net in taken:
                    free.remove(net)
                ask(text)
            elif bad:
                then(text, {})
            else:
                then("", picked)
        for url in list(waiting):
            request("POST", f"{url}/api/rdma/test_ifaces/validate",
                    {"ifaces": [{"name": iface, "cidr": picked[(url, iface)]}
                                for iface in of_server[url]]},
                    lambda data, err, url=url: answered(url, data, err))
    if of_server:
        ask()
    else:
        then("", {})


class Half:
    """One perftest process, on one server."""

    def __init__(self, url: str, body: Dict[str, Any]):
        self.url, self.body = url, body
        self.job_id = ""
        self.job: Dict[str, Any] = {}       # what the server last said about it
        self.ended = False
        self.no_answer = 0                  # questions without a usable answer


class Worker:
    """A perftest server and the client that connects to it."""

    def __init__(self, pair: int, index: int, server: Half, client: Half):
        self.pair, self.index = pair, index
        self.halves = {"server": server, "client": client}
        self.problem, self.side = "", ""    # the half that did not start, and why
        self.ended_by_us: Set[str] = set()
        self.waited = 0                     # rounds with only one half left

    @property
    def ended(self) -> bool:
        return bool(self.problem) or all(h.ended for h in self.halves.values())

    def row(self) -> Dict[str, Any]:
        return worker_row(self.halves["server"].job, self.halves["client"].job,
                          problem=self.problem, side=self.side,
                          ended_by_us=self.ended_by_us)


class RdmaRunWindow(Tinted):
    """A window that starts perftest on servers: iterations, workers, the queue
    of "Run all tests", the result and the report. However it is closed, its
    tests end and the addresses it has set are removed.

    The windows build the workers of an iteration (``_make_workers``), show
    what they do (``_show_worker``), and give one row per part of the result
    (``_part_rows``): Blast one per worker, the Topology Test one per pair."""

    PARTS = "workers"
    POLL_MS = 2000
    PAUSE_MS = 1000             # between two iterations
    PAUSE_TEST_MS = 1500        # between two tests of "Run all tests"
    REPORT = ("Blast", "blast", "Blast a RDMA Flow")

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._closed = False
        # Goes up with every start and stop. An answer with an old number is late.
        self._run_no = 0
        self._running = False
        self._started: List[Tuple[str, str]] = []       # (server, job id)
        self._asked: Set[str] = set()                   # jobs with an open question
        self._timers: Dict[str, QTimer] = {}
        self._poll_timer: Optional[QTimer] = None
        self._workers: List[Worker] = []
        self._iteration_over = True
        self._iteration_idx = 0
        self._iterations_total = 1
        self._iterations: List[List[Dict[str, Any]]] = []   # rows of each one
        self._iteration_params: Dict[str, Any] = {}
        self._run_t0 = 0.0
        self._run_started_at = ""
        self._remaining_tests: List[str] = []
        self._run_all_baseline_spins: Optional[Dict[str, int]] = None
        self._run_all_test: Optional[str] = None        # what was chosen before
        self._run_log: List[Dict[str, Any]] = []
        # What /api/rdma/probe last said about a card.
        self._probes: Dict[CardPort, Dict[str, Any]] = {}
        # /api/rdma/host_info of a server, from the Max BW button.
        self._host_info_cache: Dict[str, Dict[str, Any]] = {}
        # Which card tests with which, for the checks at Start.
        self._run_pairs: List[Tuple[CardPort, CardPort]] = []
        # Addresses of this window on each server: {url: {state_id}}
        self._preflight_state_ids: Dict[str, Set[str]] = {}
        self._test_addresses: Dict[Card, str] = {}      # {card: "10.142.0.1/24"}
        self._kept_addresses: Dict[Card, str] = {}      # those that stay after Stop
        self._address_warnings: Dict[str, str] = {}     # {url: what else went wrong}

    # ───────── for the windows

    def _make_workers(self) -> List[Worker]:
        raise NotImplementedError

    def _show_worker(self, worker: Worker, side: str = "") -> None:
        raise NotImplementedError

    def _part_rows(self) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def _start_test(self) -> None:
        """One test with the settings of the fields: calls _begin_test()."""
        raise NotImplementedError

    def _take_gids(self) -> None:
        """Fix the GID index of each side for this run."""
        raise NotImplementedError

    def _use_test_addresses(self) -> None:
        """The cards have test addresses now: do not keep an old GID index."""
        raise NotImplementedError

    def _entry_details(self) -> Dict[str, Any]:
        """Kind, endpoints and endpoint_details of an entry of the report."""
        raise NotImplementedError

    def _entry_rows(self) -> List[Dict[str, Any]]:
        return [row for rows in self._iterations for row in rows]

    def _result_notes(self, entry: Dict[str, Any]) -> List[str]:
        """What was not as the user asked for it."""
        params = entry.get("params") or {}
        notes = [f"MTU {params['mtu']}"] if "asked for" in str(params.get("mtu")) else []
        if entry.get("lat_sweep"):
            notes.append("Export report… has every size")
        return notes + ([params["note"]] if params.get("note") else [])

    def _peer_addr(self, server: Half, data: Dict[str, Any]) -> str:
        """Where the client side finds the server side. The name of the server
        is only good for this computer: the other server can have another
        address for it, or none, and then could not connect."""
        host = urlparse(server.url).hostname or ""
        if re.fullmatch(r"[\d.]+|.*:.*", host):
            return host
        return data.get("reached_at") or host

    # ───────── end

    def _end(self) -> None:
        if self._closed:
            return
        self._closed = True
        for timer in self._timers.values():
            timer.stop()
        self._stop_poll()
        self._stop_started()
        self._cleanup_preflight_state_ids()

    def done(self, result: int) -> None:
        self._end()
        super().done(result)

    def closeEvent(self, event) -> None:
        self._end()
        super().closeEvent(event)

    def _late(self, run: int) -> bool:
        return self._closed or run != self._run_no or sip.isdeleted(self)

    def _later(self, name: str, ms: int, what: Callable[[], None]) -> None:
        """Do something once, unless the run is stopped before."""
        run = self._run_no
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: None if self._late(run) else what())
        self._cancel(name)
        self._timers[name] = timer
        timer.start(ms)

    def _cancel(self, name: str) -> None:
        if name in self._timers:
            self._timers.pop(name).stop()

    # ───────── status line

    def _set_status(self, kind: str, text: str) -> None:
        short = text if len(text) <= 220 else text[:219] + "…"
        tint(self._status_label, kind, plain(short))
        self._status_label.setToolTip(text if short != text else "")

    def _set_status_ok(self, text: str) -> None:
        self._set_status("good", text)

    def _set_status_warn(self, text: str) -> None:
        self._set_status("warn", text)

    def _set_status_error(self, text: str) -> None:
        self._set_status("bad", text)

    def _set_status_neutral(self, text: str) -> None:
        self._set_status("hint", text)

    # ───────── a run

    def _begin(self) -> int:
        """Start was clicked: from now on Stop ends what this click starts."""
        self._run_no += 1
        self._running = True
        self._iterations = []
        self._iteration_idx = 0
        self._start_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._results_card.setVisible(False)
        return self._run_no

    def _begin_test(self, params: Dict[str, Any]) -> None:
        """The first iteration of a test. The settings are taken now: the user
        can change the fields while it runs."""
        self._iteration_params = params
        self._iterations_total = max(1, int(params.get("iterations") or 1))
        self._iteration_idx = 0
        self._iterations = []
        self._run_started_at = datetime.datetime.now().isoformat(timespec="seconds")
        self._results_card.setVisible(False)
        self._run_one_iteration()

    def _run_one_iteration(self) -> None:
        self._stop_poll()
        self._iteration_over = False
        self._workers = self._make_workers()
        for worker in list(self._workers):
            self._start_worker(worker)

    def _start_worker(self, worker: Worker) -> None:
        server, client = worker.halves["server"], worker.halves["client"]

        def server_up(data, error):
            if error:
                self._not_started(worker, "server", error)
                return
            server.job_id, server.job = data["job_id"], {"cmd": data.get("cmd")}
            peer = self._peer_addr(server, data)
            if not peer:
                self._not_started(worker, "server", "The address of the server is not known")
                return
            client.body.update(peer_addr=peer, listen_port=(
                data.get("listen_port") or server.body.get("listen_port")))
            self._start_half(client.url, client.body, client_up)

        def client_up(data, error):
            if error:
                self._not_started(worker, "client", error)
                return
            client.job_id, client.job = data["job_id"], {"cmd": data.get("cmd")}
            self._show_worker(worker)
            self._start_poll()
            self._ask_worker(worker)
        if ":" in (urlparse(server.url).hostname or ""):
            server.body["ipv6"] = True
        self._start_half(server.url, server.body, server_up)

    def _not_started(self, worker: Worker, side: str, error: str) -> None:
        worker.problem, worker.side = error, side
        self._stop_half(worker, "server")
        self._show_worker(worker, side)
        self._maybe_end_iteration()

    def _start_half(self, url: str, body: Dict[str, Any],
                    then: Callable[[Optional[dict], str], None]) -> None:
        """Start one half of a test. When the run was stopped or the window
        closed before the answer came, that half is stopped again."""
        run = self._run_no

        def answered(data, err):
            error = answer_error(data, err)
            if not error and (data.get("status") != "started" or not data.get("job_id")):
                error = str(data.get("error") or "The server did not start it")
            if self._late(run):
                if not error:
                    stop_job(url, data["job_id"])
                return
            if not error:
                self._started.append((url, data["job_id"]))
            then(data, error)
        request("POST", f"{url}/api/rdma/perftest/start", body, answered)

    def _stop_half(self, worker: Worker, side: str) -> None:
        half = worker.halves[side]
        if half.job_id and not half.ended:
            worker.ended_by_us.add(side)
            stop_job(half.url, half.job_id)
            if (half.url, half.job_id) in self._started:
                self._started.remove((half.url, half.job_id))

    def _stop_started(self) -> None:
        """Stop what this run has started. Late answers stop their own job."""
        self._run_no += 1
        self._asked.clear()
        started, self._started = self._started, []
        for url, job_id in started:
            stop_job(url, job_id)

    # ───────── polling

    def _start_poll(self) -> None:
        if self._poll_timer is None:
            self._run_t0 = time.monotonic()
            self._poll_timer = QTimer(self)
            self._poll_timer.timeout.connect(self._poll_jobs)
            self._poll_timer.start(self.POLL_MS)
            self._show_progress()

    def _stop_poll(self) -> None:
        if self._poll_timer is not None:
            self._poll_timer.stop()
            self._poll_timer = None

    def _poll_jobs(self) -> None:
        for worker in self._workers:
            if not worker.ended:
                self._end_lonely_half(worker)
                self._ask_worker(worker)
        self._show_progress()
        self._maybe_end_iteration()

    def _ask_worker(self, worker: Worker) -> None:
        for side, half in worker.halves.items():
            if half.job_id and not half.ended:
                self._ask_job(half.url, half.job_id, lambda data, err, side=side:
                              self._on_job(worker, side, data, err))

    def _ask_job(self, url: str, job_id: str,
                 then: Callable[[Optional[dict], str], None]) -> None:
        """Ask for a job, unless the last question has no answer yet."""
        if job_id in self._asked:
            return
        self._asked.add(job_id)
        run = self._run_no

        def answered(data, err):
            if not self._late(run):
                self._asked.discard(job_id)
                then(data, err)
        request("GET", f"{url}/api/rdma/perftest/job/{job_id}", None, answered, timeout=3)

    def _on_job(self, worker: Worker, side: str, data: Optional[dict], err: str) -> None:
        half = worker.halves[side]
        if self._iteration_over or half.ended or worker not in self._workers:
            return
        job = (data or {}).get("job")
        if not job and (data or {}).get("_status_code") == 404:
            # The server was started again, or has forgotten the job.
            job = {"finished_at": 0, "returncode": None,
                   "error": "The server does not know this test any more"}
        if not isinstance(job, dict) or not job:
            half.no_answer += 1
            if half.no_answer == 3:
                self._set_status_warn(
                    f"{half.url} does not say how the test goes: "
                    f"{answer_error(data, err) or 'no data'}. Still trying.")
            return
        half.no_answer = 0
        half.job = {"cmd": half.job.get("cmd"), **job}
        half.ended = job.get("finished_at") is not None
        self._show_worker(worker, side)
        self._maybe_end_iteration()

    def _end_lonely_half(self, worker: Worker) -> None:
        """When one half has ended and the other goes on, there is nobody to
        test with. It gets some time to end by itself."""
        ended = [half for half in worker.halves.values() if half.ended]
        if len(ended) != 1:
            return
        worker.waited += 1
        rounds = 5 if ended[0].job.get("returncode") == 0 else 2
        other = "client" if worker.halves["server"].ended else "server"
        if worker.waited == rounds:
            self._stop_half(worker, other)
        elif worker.waited > rounds + 5:
            worker.halves[other].ended = True

    # ───────── the end of an iteration and of a run

    def _maybe_end_iteration(self) -> None:
        """An iteration ends once, when all its workers have ended or failed."""
        if self._iteration_over or not all(w.ended for w in self._workers):
            return
        self._iteration_over = True
        self._stop_poll()
        self._started.clear()
        self._asked.clear()
        self._iterations.append(self._part_rows())
        self._iteration_idx += 1
        nothing_ran = all(w.problem for w in self._workers)
        if self._iteration_idx < self._iterations_total and not nothing_ran:
            self._set_status_neutral(
                f"Iteration {self._iteration_idx} of {self._iterations_total} done. "
                "The next one starts soon.")
            self._later("iteration", self.PAUSE_MS, self._run_one_iteration)
            return
        self._finish_run()

    def _finish_run(self, stopped: bool = False) -> None:
        entry = self._append_run_log_entry(stopped)
        self._reset_progress_widget()
        self._render_results_card()
        if self._remaining_tests and not stopped:
            total = self._test_combo.count()
            following = self._remaining_tests[0]
            self._set_status_neutral(
                f"Test {total - len(self._remaining_tests)} of {total} done. Next: {following}"
                + (", with small messages and one worker." if following.endswith("_lat") else "."))
            self._workers, self._iterations = [], []
            self._start_next_test_in_queue()
            return
        self._run_over()
        done = entry["state"] == "done"
        warnings = " ".join(self._address_warnings.values())
        if stopped:
            self._set_status_warn("Stopped.")
        elif warnings:
            self._set_status("warn" if done else "bad",
                             f"{'Finished' if done else entry['error'].rstrip('.')}. {warnings}")
        elif done:
            self._set_status_ok("Finished.")
        else:
            self._set_status_error(entry["error"])

    def _run_over(self) -> None:
        """Nothing runs any more: the window is ready for the next start."""
        self._run_no += 1
        self._running = False
        self._workers = []
        self._started.clear()
        self._end_run_all()
        self._reset_progress_widget()
        self._start_btn.setEnabled(True)
        self._stop_btn.setEnabled(False)

    def _on_stop_clicked(self) -> None:
        ran = bool(self._started or self._iterations)
        for name in list(self._timers):
            self._cancel(name)
        self._stop_poll()
        self._stop_started()
        self._cleanup_preflight_state_ids()
        self._remaining_tests = []
        if ran and self._running:
            self._finish_run(stopped=True)
        else:
            self._run_over()
            self._set_status_warn("Stopped.")
        self._iteration_over = True

    def _give_up(self, kind: str, text: str) -> None:
        """The run ends before a test was started."""
        self._run_over()
        self._set_status(kind, text)

    # ───────── how long a test goes

    _sizes_for_lat = False      # is the message size that of a latency test?
    _other_msg_size = 2         # that of the other kind of test

    def _add_length_fields(self, grid: QGridLayout, row: int) -> None:
        self._length_label = QLabel()
        self._messages_spin = QSpinBox()
        self._messages_spin.setRange(100, 100_000_000)
        self._messages_spin.setValue(10_000)
        self._messages_spin.setFixedWidth(self._duration_spin.maximumWidth())
        self._messages_spin.setToolTip(
            "Number of messages of a latency test (-n). It has no duration:\n"
            "with one, perftest does not tell the p99.")
        grid.addWidget(self._length_label, row, 0, Qt.AlignRight)
        grid.addWidget(self._duration_spin, row, 1)
        grid.addWidget(self._messages_spin, row, 1)

    def _show_length_fields(self) -> None:
        """A latency test has a number of messages, and small ones. The
        message size of each kind of test is kept for the next change."""
        is_lat = (self._test_combo.currentData() or "").endswith("_lat")
        self._length_label.setText("Messages:" if is_lat else "Duration:")
        self._messages_spin.setVisible(is_lat)
        self._duration_spin.setVisible(not is_lat)
        if is_lat != self._sizes_for_lat and not self._run_all_baseline_spins:
            size = self._msg_size_spin.value()
            self._msg_size_spin.setValue(self._other_msg_size)
            self._sizes_for_lat, self._other_msg_size = is_lat, size

    def _length_opts(self) -> Dict[str, int]:
        if (self._test_combo.currentData() or "").endswith("_lat"):
            return {"iterations": int(self._messages_spin.value())}
        return {"duration": int(self._duration_spin.value())}

    @staticmethod
    def _length_asked(opts: Dict[str, Any]) -> Dict[str, int]:
        """The same for the report."""
        if opts.get("sweep_sizes"):
            return {}
        return {"ops": opts["iterations"]} if "iterations" in opts \
            else {"duration_s": opts["duration"]}

    # ───────── "Run all tests"

    _TUNED = {"msg_size": 2, "parallel_workers": 1, "tx_depth": 2}

    def _tuned_spins(self) -> Dict[str, Any]:
        return {"msg_size": self._msg_size_spin,
                "parallel_workers": self._parallel_workers_spin,
                "tx_depth": self._tx_depth_spin}

    def _maybe_populate_run_all_queue(self) -> None:
        """With "Run all tests", run the first test now and queue the others."""
        if not self._run_all_check.isEnabled():
            return
        self._remaining_tests = []
        if not self._run_all_check.isChecked():
            return
        first, *self._remaining_tests = [
            self._test_combo.itemData(i) for i in range(self._test_combo.count())]
        self._run_all_test = self._test_combo.currentData()
        self._test_combo.setEnabled(False)
        self._run_all_check.setEnabled(False)
        self._select_test(first)
        self._run_all_baseline_spins = {
            name: spin.value() for name, spin in self._tuned_spins().items()}

    def _select_test(self, test_id: str) -> None:
        self._test_combo.blockSignals(True)
        self._test_combo.setCurrentIndex(self._test_combo.findData(test_id))
        self._test_combo.blockSignals(False)
        self._refresh_sweep_visibility()
        self._apply_test_type_defaults(test_id)

    def _apply_test_type_defaults(self, test_id: str) -> None:
        """In the queue, a latency test runs with a small message and one
        flow. With the settings of a bandwidth test it would measure how long
        the packets wait for each other."""
        if self._run_all_baseline_spins:
            self._set_spins(self._TUNED if test_id.endswith("_lat")
                            else self._run_all_baseline_spins)

    def _set_spins(self, values: Dict[str, int]) -> None:
        for name, spin in self._tuned_spins().items():
            spin.setValue(values[name])

    def _start_next_test_in_queue(self) -> None:
        test_id = self._remaining_tests.pop(0)

        def go():
            self._select_test(test_id)
            self._start_test()
        self._later("test", self.PAUSE_TEST_MS, go)

    def _end_run_all(self) -> None:
        """The queue is over: the fields get the values of the user back, once."""
        self._remaining_tests = []
        values, self._run_all_baseline_spins = self._run_all_baseline_spins, None
        if values:
            self._set_spins(values)
            self._select_test(self._run_all_test)
        if not self._run_all_check.isEnabled():
            self._test_combo.setEnabled(True)
            self._run_all_check.setEnabled(True)

    # ───────── parallel workers

    def _ask_cpus_of(self, urls: Sequence[str]) -> None:
        """Max BW binds the workers on the other servers of the test as well.
        A server that does not answer gets the CPUs 0, 1, 2 …"""
        def answered(url, data, err):
            if not answer_error(data, err):
                self._host_info_cache[url] = data
        for url in urls:
            request("GET", f"{url}/api/rdma/host_info", None,
                    lambda data, err, url=url: answered(url, data, err))

    def _worker_cpus(self, count: int, url: str, device: str
                     ) -> Tuple[List[int], Optional[int], str]:
        """A CPU for each worker, the NUMA node, and both as text. Near the
        card when Max BW has asked this server for its CPUs, else 0, 1, 2 …"""
        info = self._host_info_cache.get(url)
        cpus, numa_pin, reason = list(range(count)), None, "🚀 Max BW was not used for this server"
        if info:
            try:
                from utils.rdma_host_info import pick_workers_for_hca
                pick = pick_workers_for_hca(hca=device, requested=count, info=info)
                cpus = pick.get("cpus") or cpus
                numa_pin = pick.get("numa_pin")
                reason = f"{device} is not in the NUMA map of the server"
            except Exception as exc:
                reason = f"no CPUs picked: {exc}"
            # taskset fails for a CPU that is not there.
            top = info.get("cpu_count")
            if isinstance(top, int) and top > 0:
                cpus = [min(int(c), top - 1) for c in cpus]
        cpus = [cpus[i % len(cpus)] for i in range(count)]
        # The first worker is not bound to a CPU.
        said = (f"{count} workers · the first on any CPU, the others on "
                f"cpus={format_cpus(sorted(set(cpus[1:])))} · "
                f"numa={'unpinned' if numa_pin is None else numa_pin}")
        if numa_pin is None:
            said += (f" ({reason}, so they are not bound to the NUMA node of the "
                     "card. That can lower the bandwidth.)")
        return cpus, numa_pin, said

    # ───────── progress

    def _what_runs(self) -> str:
        return ""

    def _seconds_per_run(self) -> Optional[int]:
        """How long the test takes, if perftest was told."""
        return self._params_used().get("duration_s")

    def _params_used(self) -> Dict[str, Any]:
        jobs = [h.job for w in self._workers for h in reversed(list(w.halves.values()))]
        params = settings_used(self._iteration_params, *(
            next((job[name] for job in jobs if job.get(name)), None)
            for name in ("cmd", "final_mtu_bytes")))
        warnings = dict.fromkeys(job["warning"] for job in jobs if job.get("warning"))
        if warnings:
            params["note"] = "; ".join(warnings)
        return params

    def _show_progress(self) -> None:
        elapsed = int(time.monotonic() - self._run_t0)
        seconds = self._seconds_per_run()
        parts = ["Running" if self._iterations_total == 1 else
                 f"Iteration {self._iteration_idx + 1}/{self._iterations_total}",
                 self._what_runs(),
                 f"{elapsed}s" + (f" / {seconds}s" if seconds else "")]
        self._progress_label.setText(" • ".join(filter(None, parts)))
        self._progress_bar.setVisible(bool(seconds))
        if seconds:
            self._progress_bar.setValue(int(min(100, elapsed * 100 / seconds)))
        self._progress_widget.setVisible(True)

    def _reset_progress_widget(self) -> None:
        self._progress_widget.setVisible(False)
        self._progress_bar.setValue(0)
        self._progress_label.setText("")

    # ───────── result and report

    def _append_run_log_entry(self, stopped: bool = False) -> Dict[str, Any]:
        """The run that just ended, for the bar in the window and the report."""
        after = (len(self._iterations), self._iterations_total) if stopped else None
        params = {k: v for k, v in self._params_used().items() if k != "test_id"}
        rows = [r for group in self._iterations for r in group]
        parts = max((len(group) for group in self._iterations), default=0)
        entry = {
            "started_at": self._run_started_at,
            "test": self._iteration_params.get("test_id"),
            "params": params,
            "rows": self._entry_rows(),
            "summary": summarize(self._iterations, self.PARTS),
            **outcome(self._iterations, self.PARTS, after),
            **self._entry_details(),
            # The curve of one worker or pair; several can't share a chart.
            "lat_sweep": next((r["lat_sweep"] for r in reversed(rows)
                               if r.get("lat_sweep")), None) if parts == 1 else None,
        }
        self._run_log.append(entry)
        return entry

    def _render_results_card(self) -> None:
        entry = self._run_log[-1]
        show_result(self._results_card, entry, self._result_notes(entry))
        self._page.show_row(self._results_card)

    def _on_export_report_clicked(self) -> None:
        """Save all runs of this window as one HTML file."""
        what, name, title = self.REPORT
        now = datetime.datetime.now()
        path, _ = QFileDialog.getSaveFileName(
            self, f"Save {what} RDMA report",
            f"netgen-{name}-report-{now:%Y%m%d_%H%M%S}.html",
            "HTML files (*.html);;All files (*)")
        if not path:
            return
        html = build_html_report(
            title=f"{title} — Session Report", runs=list(self._run_log),
            generated_at=now.isoformat(timespec="seconds"))
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(html)
        except OSError as exc:
            self._set_status_error(f"Failed to write report: {exc}")
            return
        self._set_status_ok(f"Wrote {len(self._run_log)} run(s) to {path}")

    # ───────── cards and their GIDs

    def _probe_cards(self, cards: Sequence[CardPort],
                     then: Callable[[], None]) -> None:
        """Ask the servers about each (server, card, port). The answers, or
        {"error"}, are in ``_probes`` when ``then()`` is called."""
        run = self._run_no
        waiting = set(cards)
        for card in waiting:
            self._probes.pop(card, None)

        def finish():
            self._cancel("probe")
            for card in waiting:
                self._probes[card] = {"error": "The server did not answer in time"}
            waiting.clear()
            then()

        def answered(card, data, err):
            if self._late(run) or card not in waiting:
                return
            waiting.discard(card)
            error = answer_error(data, err)
            self._probes[card] = {"error": error} if error else data
            if not waiting:
                finish()
        # One server that hangs must not hold up the start.
        self._later("probe", 8000, finish)
        for card in list(waiting):
            request("GET", probe_url(card), None,
                    lambda data, err, card=card: answered(card, data, err), timeout=4)

    def _test_address(self, card: CardPort) -> str:
        return self._test_addresses.get(
            (card[0], (self._probes.get(card) or {}).get("kernel_iface")), "").split("/")[0]

    def _address_between(self, card: CardPort, other: CardPort) -> str:
        return address_between(card, other, self._probes, self._test_addresses)

    def _gid_index_for(self, card: CardPort, other: CardPort) -> int:
        """The GID index of a card when the user has not chosen one: that of
        its test address if the other end can be reached over it."""
        probe = self._probes.get(card) or {}
        rows, address = gid_rows(probe.get("gids")), self._address_between(card, other)
        if not address:
            rows = [r for r in rows if r[2] != self._test_address(card)] or rows
        index = best_gid(rows, probe.get("ip_addresses") or [], address)
        return DEFAULT_GID_INDEX if index is None else index

    def _gid_name(self, card: CardPort, index: int) -> str:
        rows = gid_rows((self._probes.get(card) or {}).get("gids"))
        return next((gid_text(r) for r in rows if r[0] == index), str(index))

    # ───────── the check at Start

    def _check_cards(self, pairs: Sequence[Tuple[CardPort, CardPort]]) -> None:
        """Ask for the state, addresses and GIDs of all cards of a run."""
        self._run_pairs = list(pairs)
        if any(removes_addresses(card[0]) for pair in pairs for card in pair):
            # Until they are gone, they look like addresses to test over.
            self._set_status_neutral("Waiting until the last test addresses are removed…")
            self._later("removal", 100, lambda: self._check_cards(pairs))
            return
        self._set_status_neutral("Checking the cards of both ends…")
        self._probe_cards([card for pair in pairs for card in pair], self._on_cards_checked)

    def _on_cards_checked(self) -> None:
        """Two cards of one host in one subnet, no address, a port that is
        down: say so before a test that can only fail. Not when the cards can
        test over their test addresses already. Between two hosts, only a port
        that is down is surely wrong."""
        from widgets.rdma_blast_flow_dialog import (
            _detect_start_blockers, _StartBlockerConfirmDialog,
        )
        blocked = []
        for server, client in self._run_pairs:
            reason, detail = _detect_start_blockers(self._probes[server], self._probes[client])
            if reason != "down_port" and (
                    server[0] != client[0] or self._address_between(server, client)):
                continue
            if reason:
                blocked.append((reason, detail, server, client))
        if not blocked:
            self._find_test_gids()
            return
        fixable = _StartBlockerConfirmDialog._AUTOFIXABLE
        # First what netgen can't repair.
        reason, detail, server, client = min(blocked, key=lambda b: b[0] in fixable)
        run = self._run_no
        dlg = _StartBlockerConfirmDialog(
            reason=reason, detail=detail,
            srv_iface=self._probes[server].get("kernel_iface") or "<server-iface>",
            cli_iface=self._probes[client].get("kernel_iface") or "<client-iface>",
            parent=self,
        )
        dlg.exec_()
        choice = dlg.choice()
        if self._late(run):
            return
        if choice == "continue":
            self._find_test_gids()
        elif choice == "apply":
            self._apply_test_ips_then_start(
                [card for b in blocked if b[0] in fixable for card in b[2:]])
        elif choice == "open_preflight":
            self._give_up("hint", "Click Start again after the Pre-flight check.")
            self._on_preflight_clicked()
        else:
            self._give_up("hint", "Start cancelled.")

    def _apply_test_ips_then_start(self, cards: Sequence[CardPort]) -> None:
        """Give each card an address in a network that the servers do not use,
        and test over these addresses."""
        def answered(error):
            if error:
                self._no_test_addresses(error)
                return
            self._use_test_addresses()
            self._find_test_gids()
        problem = next(filter(None, (card_problem(self._probes[c]) for c in cards)), "")
        if problem:
            self._give_up("bad", f"The test was not started: {problem}, so it can't "
                                 "have a test address.")
            return
        self._set_status_neutral("Setting temporary test addresses…")
        self._set_test_addresses(
            [(card[0], self._probes[card].get("kernel_iface") or "") for card in cards],
            answered)

    def _no_test_addresses(self, error: str) -> None:
        self._cleanup_preflight_state_ids()
        self._give_up("bad", f"The test was not started: {error}. Use the "
                             "Pre-flight check to set other addresses.")

    def _find_test_gids(self, tries: int = 6) -> None:
        """Start, when the test addresses have their GIDs: a new address gets
        its GID a moment after it is set. Never test over the old one instead."""
        wanted = {(card, address): None for pair in self._run_pairs
                  for card, other in (pair, pair[::-1])
                  for address in [self._address_between(card, other)]
                  if address and address == self._test_address(card)}
        cards = [card for card, _address in wanted]
        missing = [f"{card[1]} has no RoCE v2 GID for its test address {address}"
                   for card, address in wanted
                   if gid_of(gid_rows(self._probes[card].get("gids")), address) is None]
        if not missing:
            self._take_gids()
            self._start_test()
        elif tries:
            # A card that does not answer now keeps its last answer: without
            # one it would look like a card without a test address.
            before = dict(self._probes)

            def probed():
                for card in cards:
                    if self._probes[card].get("error"):
                        self._probes[card] = before[card]
                self._find_test_gids(tries - 1)
            self._set_status_neutral("Looking for the GIDs of the test addresses…")
            self._later("gids", 100 if tries == 6 else 500,
                        lambda: self._probe_cards(cards, probed))
        else:
            self._no_test_addresses("; ".join(missing))

    # ───────── test addresses

    def _run_preflight(self, endpoints: Sequence[Tuple[str, str, str, int]],
                       gid_indexes: Sequence[Optional[int]],
                       pairs: Sequence[Tuple[CardPort, CardPort]]) -> None:
        """Open the Pre-flight check and take over the addresses that it set."""
        from widgets.rdma_preflight_dialog import RdmaPreflightDialog
        dlg = RdmaPreflightDialog(list(endpoints), gid_indexes=gid_indexes, pairs=pairs,
                                  addresses=self._test_addresses, parent=self)
        dlg.exec_()
        applied, addresses = dlg.applied_state_ids(), dlg.applied_addresses()
        self._probes.update(dlg.answers())
        self._test_addresses.update(addresses)
        if dlg.keep_applied():
            self._kept_addresses.update(addresses)
        else:
            for url, state_ids in applied.items():
                self._preflight_state_ids.setdefault(url, set()).update(state_ids)
        if addresses:
            self._set_status_ok("The test addresses are set. " + (
                "📌 Keep is on: they stay until you remove them." if dlg.keep_applied() else
                "They are removed with Stop, or when this window is closed."))
        if self._closed:
            self._cleanup_preflight_state_ids()
        elif applied:
            self._use_test_addresses()

    def _cleanup_preflight_state_ids(self) -> None:
        """Remove the test addresses that this window has set."""
        applied, self._preflight_state_ids = self._preflight_state_ids, {}
        self._test_addresses = dict(self._kept_addresses)
        self._address_warnings.clear()

        def answered(url, state_id, data, err):
            error = removal_error(data, err)
            if error and not self._closed and not sip.isdeleted(self):
                # Try again when the window is closed.
                self._preflight_state_ids.setdefault(url, set()).add(state_id)
                self._set_status_error(
                    f"{url} could not remove the test addresses: {error}.")
        for url, state_ids in applied.items():
            for state_id in state_ids:
                remove_addresses(url, state_id, lambda data, err, url=url, state_id=state_id:
                                 answered(url, state_id, data, err))

    def _set_test_addresses(self, cards: Sequence[Card],
                            then: Callable[[str], None]) -> None:
        """Give each network card a test address. ``then(error)`` goes on."""
        run = self._run_no

        def picked(error, addresses):
            if self._late(run):
                return
            if error:
                then(error)
                return
            waiting = {url for url, _ in addresses}
            errors: List[str] = []

            def answered(url, data, err):
                state_id = (data or {}).get("state_id")
                if self._late(run):
                    if state_id:
                        remove_addresses(url, state_id)
                    return
                if state_id:
                    self._preflight_state_ids.setdefault(url, set()).add(state_id)
                error = answer_error(data, err)
                failed, warning = set_errors(data)
                if error or failed or not data.get("ok"):
                    errors.append(f"{url}: " + (error or failed or
                                                "the server refused the addresses"))
                elif warning:
                    self._address_warnings[url] = (
                        f"{url} could not switch rp_filter off, which can drop packets "
                        f"of the test. If a test fails, switch it off there: {warning}.")
                waiting.discard(url)
                if waiting:
                    return
                if not errors:
                    self._test_addresses.update(addresses)
                then("; ".join(errors))
            for url in list(waiting):
                request("POST", f"{url}/api/rdma/test_ifaces/configure",
                        {"ifaces": [{"name": iface, "cidr": cidr}
                                    for (u, iface), cidr in addresses.items() if u == url],
                         "disable_rp_filter": True},
                        lambda data, err, url=url: answered(url, data, err))
        pick_test_addresses(cards, picked)
