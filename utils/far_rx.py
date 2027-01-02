"""The loss of a stream between two servers.

A server counts only on its own ports, so the loss of a stream from one server
to another was not known. Now the server that sends asks the one that receives
to count, and has the numbers in its own statistics. Stop, Restart and the
table work as for a stream within one server.

The client gives the sender a ticket of the receiver. With it the sender can
have streams counted there and nothing else: it never gets the token of the
client for the other server, and nobody has to log in between the servers.
"""
import logging
import re
import secrets
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urlparse

import requests

from utils.at_once import OtherClock

logger = logging.getLogger(__name__)

PATH = "/api/receive/by-ticket/"
TICKET = "X-Netgen-Ticket"
TICKET_SECS = 12 * 3600     # since it was last used
MOST_TICKETS = 1000
ASK_SECS = 1.0              # longer with more than 50 streams, see follow()
SILENT_SECS = 30.0          # then the sender is gone, and nobody would stop it
DRAIN_SECS = 6.0            # for the packets that are still on their way
SENT_SECS = 6.0             # for the sender to end after Stop


class NotCounted(Exception):
    """With a text for the user."""


class NotReached(NotCounted):
    pass


class UnknownTicket(NotCounted):
    """The answer of another server, or of one that was restarted"""


_ELSEWHERE = re.compile(r"(\S+) on (TG \d+)")


def elsewhere(rx_interface: Any) -> bool:
    """Is this RX port, as the statistics have it, one of another server?"""
    return bool(_ELSEWHERE.fullmatch(str(rx_interface or "")))


def without_tickets(request: Any) -> str:
    """A request for the log"""
    return re.sub(r"(['\"]ticket['\"]: ['\"])[^'\"]*", r"\1...", str(request))


# ───────── the server that receives

class Receivers:
    """The streams of other servers that are counted here.

    ``count(stream_id, interface, stream, sent_by, tracker, stop)``: begins to
    count and returns the outcome of the DPDK receiver. ``finish(row)``: ends
    that one. ``read(row)``: what the user gets to see of a stream."""

    def __init__(self, tracker, count: Callable, finish: Callable, read: Callable):
        self.tracker, self._count, self._finish, self._read = tracker, count, finish, read
        self._tickets: Dict[str, float] = {}
        self._licenses: Dict[str, str] = {}     # {ticket: of the client that asked for it}
        self._rows: Dict[str, Dict[str, Any]] = {}      # {stream id: }
        self._lock = threading.Lock()

    def ticket(self, license: str = "") -> str:
        now = time.monotonic()
        with self._lock:
            for old in sorted(self._tickets, key=self._tickets.get)[:-MOST_TICKETS + 1]:
                del self._tickets[old]
            for old in [t for t, used in self._tickets.items() if now - used > TICKET_SECS]:
                del self._tickets[old]
            new = secrets.token_urlsafe(24)
            self._tickets[new] = now
            self._licenses = {t: of for t, of in self._licenses.items() if t in self._tickets}
            self._licenses[new] = license
        return new

    def license_of(self, ticket: str) -> str:
        """The sending server has none of its own to show"""
        with self._lock:
            return self._licenses.get(ticket, "")

    def knows(self, ticket: Any) -> bool:
        with self._lock:
            used = self._tickets.get(ticket) if isinstance(ticket, str) else None
            if used is None or time.monotonic() - used > TICKET_SECS:
                return False
            self._tickets[ticket] = time.monotonic()
        return True

    def start(self, ticket: str, stream: Dict[str, Any], interface: str, sent_by: str) -> Dict[str, Any]:
        stream_id = stream["stream_id"]
        with self._lock:
            before = self._rows.get(stream_id)
        if before:      # its end did not get here, or two clients have the same stream
            self._end(before)
        stop = threading.Event()
        row = {"stream_id": stream_id, "interface": interface, "ticket": ticket, "stop": stop,
               "asked": time.monotonic(), "ended": threading.Event()}
        self.tracker.add_stream({
            "interface": interface, "rx_interface": interface, "stream_id": stream_id,
            "stream_name": stream.get("name") or stream_id, "stop_event": stop,
            "flow_tracking_enabled": True})
        with self._lock:
            self._rows[stream_id] = row
        try:
            row["outcome"] = self._count(stream_id, interface, stream, sent_by, self.tracker, stop)
        except Exception:
            self._end(row)
            raise
        threading.Thread(target=self._watch, args=(row,), daemon=True,
                         name=f"far-rx-{stream_id[:8]}").start()
        logger.info(f"[FAR RX] counts '{stream.get('name')}' of another server on {interface}")
        return row["outcome"]

    def _of(self, ticket: str, stream_id: Any) -> Optional[Dict[str, Any]]:
        """Only what the same ticket has started."""
        with self._lock:
            row = self._rows.get(stream_id) if isinstance(stream_id, str) else None
        return row if row and row["ticket"] == ticket else None

    def counts(self, ticket: str, stream_id: str, dropped: Any = None) -> Optional[Dict[str, Any]]:
        """``dropped``: (packets, queues) as tx_worker has said it, see
        NumbersSeen.worker_dropped()."""
        row = self._of(ticket, stream_id)
        if row is None:
            return None
        row["asked"] = time.monotonic()
        if dropped:
            self.tracker.worker_dropped(row["interface"], stream_id, *dropped)
        return self._read(row, self.tracker)

    def stop(self, ticket: str, stream_id: str) -> Optional[Dict[str, Any]]:
        """Its last counts, after the packets that are still on their way."""
        row = self._of(ticket, stream_id)
        return None if row is None else self._end(row)

    def _end(self, row: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            ends_already, row["ends"] = row.get("ends"), True
        if ends_already:
            row["ended"].wait(DRAIN_SECS + 6)
            return row.get("said") or {}
        tracked = self.tracker.find_stream_by_id(row["interface"], row["stream_id"]) or {}
        try:
            row["stop"].set()
            drained = tracked.get("rx_drained_event")
            if drained is not None and tracked.get("rx_debug"):     # Scapy counts, too
                drained.wait(DRAIN_SECS)
            row["last"] = self._finish(row)
            row["said"] = self._read(row, self.tracker)
            return row["said"]
        finally:
            self.tracker.remove_stream_by_id(row["interface"], row["stream_id"])
            with self._lock:
                if self._rows.get(row["stream_id"]) is row:
                    del self._rows[row["stream_id"]]
            row["ended"].set()

    def ids(self) -> set:
        with self._lock:
            return set(self._rows)

    def _watch(self, row: Dict[str, Any]) -> None:
        while not row["stop"].wait(1.0):
            if time.monotonic() - row["asked"] > SILENT_SECS:
                logger.warning(f"[FAR RX] the server that sends {row['stream_id']} does not ask any "
                               f"more, so {row['interface']} no longer counts it")
                self._end(row)
                return


# ───────── the server that sends

class FarReceiver:
    """The receiver of a stream on another server. The tracker asks it what it
    asks a NumbersSeen of its own ports."""
    is_far = True
    _following = 0

    def __init__(self, stream_id: str, there: Dict[str, Any]):
        if there.get("not_counted"):        # the client could not get a ticket
            raise NotCounted(str(there["not_counted"])[:500])
        try:
            url, at = (urlparse(str(one)) for one in (
                there.get("url") or "", f"//{there.get('at') or ''}"))
        except ValueError as exc:
            raise NotCounted(f"The receiving server was not named correctly: {exc}") from None
        self.interface, self.ticket = there.get("interface"), there.get("ticket")
        self.name = str(there.get("name") or url.hostname or "the other server")
        if url.scheme not in ("http", "https") or not url.hostname or not all(
                isinstance(x, str) and x for x in (self.interface, self.ticket)):
            raise NotCounted("The receiving server was not named correctly")
        self.url, self.stream_id = f"{url.scheme}://{url.netloc}", stream_id
        self._urls = [self.url]
        # The address first: the name can mean another server here. Not with
        # a certificate, which is for the name.
        if url.scheme == "http" and at.hostname and not at.hostname.startswith("127.") \
                and at.hostname != "::1":
            self._urls.insert(0, f"http://{at.netloc}")
        self.last: Dict[str, Any] = {}
        self.engine, self.trouble, self._dropped = "scapy", None, None
        self.clock, self.came_when = OtherClock(), []
        self.sent_all = threading.Event()       # the sender has ended
        self._http = requests.Session()
        self._http.trust_env = False        # no proxy between two servers of a lab

    @property
    def label(self) -> str:
        """As the user sees the port. No port of this server is called so."""
        return f"{self.interface} on {self.name}"

    def _ask(self, what: str, timeout: Any, **more) -> Dict[str, Any]:
        said = {"stream_id": self.stream_id, **more}
        how = {"params": said} if what == "counts" else {"json": said}
        try:
            answer = self._http.request(
                "GET" if what == "counts" else "POST", self.url + PATH + what, timeout=timeout,
                allow_redirects=False, headers={TICKET: self.ticket}, **how)
        except requests.RequestException as exc:
            logger.warning(f"[FAR RX] {self.url}{PATH}{what}: {exc}")
            # An SSLError is a ConnectionError, and some of these are a Timeout.
            why = ("has a certificate that the sending server does not trust"
                   if isinstance(exc, requests.exceptions.SSLError) else
                   "does not answer the sending server in time" if isinstance(exc, requests.Timeout)
                   else "can't be reached from the sending server")
            raise NotReached(f"{self.name} ({self.url}) {why}") from None
        try:
            said = answer.json()
        except ValueError:
            said = {}
        if answer.status_code != 200:
            said = said if isinstance(said, dict) else {}
            raise (UnknownTicket if said.get("code") == "UNKNOWN_TICKET" else NotCounted)(
                str(said.get("error") or f"{self.name} answered {answer.status_code}"))
        return said

    def start(self, stream: Dict[str, Any], sent_by: str) -> Dict[str, Any]:
        """Returns when it counts there. Raises NotCounted."""
        for self.url in self._urls:
            try:
                said = self._ask("start", (3, 15), interface=self.interface, stream=stream,
                                 sent_by=sent_by)
                self.engine = said.get("actual") or "scapy"
                return said
            except NotReached as exc:
                why = str(exc)
            except UnknownTicket:
                why = (f"{self.name} ({self.url}) is another server when the sending one calls it "
                       "so. The file /etc/hosts there may have a wrong address")
        raise NotCounted(why)

    def _take(self, said: Dict[str, Any], tracker, interface: str) -> None:
        # Never back: a slow answer can come after a later one.
        self.came_when = self.clock.ours(said.get("came_when") or ()) if self.clock.since else []
        if int(said.get("rx_count") or 0) >= int(self.last.get("rx_count") or 0):
            self.last = said
            tracker.set_stream_field(interface, self.stream_id, "rx_count", int(said.get("rx_count") or 0))
        self.engine = said.get("rx_engine") or self.engine

    def follow(self, tracker, interface: str, stop_event) -> None:
        """Ask for the counts until the stream ends, and once more then."""
        def ask_until_the_end():
            while not stop_event.wait(max(ASK_SECS, FarReceiver._following / 50)):
                dropped, self._dropped = self._dropped, None
                try:
                    asked = time.time()
                    said = self._ask("counts", 4, **dict(zip(("dropped", "queues"), dropped or ())))
                    if said.get("now"):         # not of an older server
                        self.clock.read(asked, float(said["now"]), time.time())
                    self._take(said, tracker, interface)
                    self.trouble = None
                except NotCounted as exc:
                    self.trouble = str(exc)
            self.sent_all.wait(SENT_SECS)
            try:
                self._take(self._ask("stop", DRAIN_SECS + 3), tracker, interface)
                self.trouble = None
            except NotCounted as exc:
                self.trouble = str(exc)

        def run():
            FarReceiver._following += 1
            try:
                ask_until_the_end()
            finally:
                FarReceiver._following -= 1
                tracker.signal_rx_drained(self.stream_id)
        threading.Thread(target=run, daemon=True, name=f"far-{self.stream_id[:8]}").start()

    def give_up(self) -> None:
        """The stream did not start."""
        def run():
            try:
                self._ask("stop", DRAIN_SECS + 3)
            except NotCounted:
                pass
        threading.Thread(target=run, daemon=True).start()

    # As NumbersSeen

    def worker_dropped(self, packets: int, queues: int = 0) -> None:
        self._dropped = (packets, queues)

    def behind(self) -> float:
        """A sender waits for a receiver that has the same processor. This
        one has not, and says how many packets it left out."""
        return 0

    def not_seen(self) -> Optional[int]:
        """None: nobody knows how many packets came."""
        return None if self.trouble or not self.last else self.last.get("rx_left_out")

    def too_slow(self) -> bool:
        return self.not_seen() != 0

    def read(self, _too_slow: Any = None) -> Optional[Tuple[int, int]]:
        sent, missing = self.last.get("seq_expected"), self.last.get("seq_missing")
        return None if self.trouble or sent is None or missing is None else (sent, missing)
