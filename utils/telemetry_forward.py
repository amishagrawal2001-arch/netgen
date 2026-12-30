"""Telemetry servers of the user that are somewhere else: the collector sends
them everything that it stores.

Prometheus does the sending (remote write). It is understood by Prometheus
itself, Grafana Mimir and Cloud, VictoriaMetrics, Thanos and others. What a
server did not take while it was away is sent later, up to about two hours.

Here are the settings of such a server, the test of it, and how it does. The
collector as a whole is in utils/telemetry.py.
"""
from __future__ import annotations

import base64
import http.client
import re
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Tuple

from utils.telemetry_gnmi import Wrong, _text

LOGINS = ("none", "password", "token")
WRITE_PATH = "/api/v1/write"        # of Prometheus and VictoriaMetrics
TEST_VALUE = "netgen_connection_test"
RECENT = 30                         # seconds
CLOCKS = 60                         # seconds that two clocks may differ without a word


# ─── the settings ────────────────────────────────────────────────────────────

def write_url(given: Any) -> str:
    """The whole address from what the user typed: "metrics.example:9090" is
    enough for a Prometheus."""
    text = _text(given, "The address", 500).strip()
    if not text:
        raise Wrong("Give the address of the telemetry server.")
    if "://" not in text:
        text = "http://" + text
    try:
        parts = urllib.parse.urlsplit(text)
        good = parts.scheme.lower() in ("http", "https") and parts.hostname and \
            (parts.port is None or parts.port > 0) and \
            re.fullmatch(r"[A-Za-z0-9.:_%-]+", parts.hostname)
    except ValueError:
        good = False
    if not good:
        raise Wrong(f"{text[:100]} is not an address. One looks like this: "
                    "http://metrics.example:9090")
    if "@" in parts.netloc:
        raise Wrong("Give the user name and the password in their own fields, not in the address.")
    if parts.query or parts.fragment or re.search(r"\s", parts.path):
        raise Wrong("The address can't have a ?, a # or a space in it.")
    return f"{parts.scheme.lower()}://{parts.netloc}" + (parts.path.rstrip("/") or WRITE_PATH)


def checked(given: Dict[str, Any], before: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """A telemetry server as the settings keep it. `before`: what is known of
    it: a password that is left out stays the same."""
    before = before or {}
    name = _text(given.get("name", before.get("name")), "The name", 64).strip()
    if not name:
        raise Wrong("Give the telemetry server a name.")
    address = write_url(given.get("address", before.get("address")))
    any_certificate = address.startswith("https:") and \
        bool(given.get("any_certificate", before.get("any_certificate", False)))
    login = given.get("login", before.get("login", "none"))
    if login not in LOGINS:
        raise Wrong(f"There is no login {login!r}.")
    secret = given.get("secret")
    if secret is None:
        secret = before.get("secret", "") if login == before.get("login") else ""
        # Else somebody could have it sent to a computer of their own.
        if secret and (address != before.get("address")
                       or any_certificate and not before.get("any_certificate")):
            raise Wrong("Type the password or token again: a stored one is not sent to another "
                        "address, nor without a check of the certificate.")
    secret = _text(secret, "The password" if login == "password" else "The token", 4000).strip()
    user = _text(given.get("user", before.get("user")), "The user name", 200).strip()
    if login == "password" and not user:
        raise Wrong("Give the user name.")
    if login == "token" and not secret.isascii():
        raise Wrong("The token has a character that a token can't have.")
    if login != "none" and not secret:
        raise Wrong("Give the password." if login == "password" else "Give the token.")
    return {"name": name, "address": address, "login": login,
            "user": user if login == "password" else "",
            "secret": secret if login != "none" else "", "any_certificate": any_certificate,
            "started": bool(given.get("started", before.get("started", False)))}


def shown(one: Dict[str, Any]) -> Dict[str, Any]:
    """For an answer: without the password"""
    return {**{k: v for k, v in one.items() if k != "secret"}, "has_secret": bool(one.get("secret"))}


def settings_for(all_of_them: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The part remote_write of the settings of Prometheus"""
    found = []
    for one in all_of_them:
        if not one.get("started"):
            continue
        # The id is what its numbers and its log call it by.
        entry: Dict[str, Any] = {"name": one["id"], "url": one["address"],
                                 "queue_config": {"max_shards": 10}}
        if one["login"] == "password":
            entry["basic_auth"] = {"username": one["user"], "password": one["secret"]}
        elif one["login"] == "token":
            entry["authorization"] = {"credentials": one["secret"]}
        if one["any_certificate"]:
            entry["tls_config"] = {"insecure_skip_verify": True}
        found.append(entry)
    return found


# ─── one value as Prometheus sends it ────────────────────────────────────────

def _varint(number: int) -> bytes:
    out = bytearray()
    while number > 127:
        out.append(number & 127 | 128)
        number >>= 7
    out.append(number)
    return bytes(out)


def _field(number: int, data: bytes) -> bytes:
    return _varint(number << 3 | 2) + _varint(len(data)) + data


def one_value(name: str, labels: Dict[str, str], value: float, at: float) -> bytes:
    """A request with one value: protobuf (WriteRequest), packed with snappy.
    Both are simple enough here to need no library: snappy also takes data
    that is not made smaller."""
    pairs = sorted({"__name__": name, **labels}.items())
    series = b"".join(_field(1, _field(1, k.encode()) + _field(2, v.encode())) for k, v in pairs)
    series += _field(2, b"\x09" + struct.pack("<d", value) + b"\x10" + _varint(int(at * 1000)))
    message = _field(1, series)
    out = _varint(len(message))
    for at_byte in range(0, len(message), 256):
        part = message[at_byte:at_byte + 256]
        out += bytes([60 << 2, len(part) - 1]) + part
    return out


# ─── to ask a server ─────────────────────────────────────────────────────────

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The login must not follow to another server."""

    def redirect_request(self, *_args):
        return None


def test(one: Dict[str, Any], sender: str, seconds: float = 8.0) -> Dict[str, Any]:
    """Send one value. {"ok", "code", "text"}"""
    parts = urllib.parse.urlsplit(one["address"])
    host, port = parts.hostname or "", parts.port or (443 if parts.scheme == "https" else 80)
    request = urllib.request.Request(
        one["address"], one_value(TEST_VALUE, {"collector": sender}, 1.0, time.time()), {
            "Content-Encoding": "snappy", "Content-Type": "application/x-protobuf",
            "User-Agent": "netgen", "X-Prometheus-Remote-Write-Version": "0.1.0"})
    if one["login"] == "password":
        request.add_unredirected_header("Authorization", "Basic " + base64.b64encode(
            f"{one['user']}:{one['secret']}".encode()).decode())
    elif one["login"] == "token":
        request.add_unredirected_header("Authorization", "Bearer " + one["secret"])
    context = ssl.create_default_context()
    if one["any_certificate"]:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect(),
                                         urllib.request.HTTPSHandler(context=context))
    try:
        with opener.open(request, timeout=seconds) as answer:
            return _taken(answer.status, answer.headers, host)
    except urllib.error.HTTPError as exc:
        with exc:
            try:
                said = exc.read(2000).decode("utf-8", "replace")
            except (OSError, http.client.HTTPException):
                said = ""
        return _refused(exc.code, said, exc.headers, one, host)
    except (OSError, http.client.HTTPException, UnicodeError) as exc:
        return _no_answer(getattr(exc, "reason", exc), host, port, seconds)


def _bad(code: str, text: str) -> Dict[str, Any]:
    return {"ok": False, "code": code, "text": text}


def _clock(headers) -> float:
    """How many seconds the clock of that server is ahead"""
    try:
        return parsedate_to_datetime(headers["Date"]).timestamp() - time.time()
    except (TypeError, ValueError, KeyError, OverflowError):
        return 0.0


def _span(seconds: float) -> str:
    seconds = abs(seconds)
    return f"{seconds:.0f} s" if seconds < 120 else f"{seconds / 60:.0f} min" \
        if seconds < 7200 else f"{seconds / 3600:.0f} hours"


def _clock_text(headers) -> str:
    ahead = _clock(headers)
    return "" if abs(ahead) < CLOCKS else (
        f"Its clock is {_span(ahead)} {'ahead of' if ahead > 0 else 'behind'} the one of this "
        "server, and the values have the time of this server.")


def _taken(status: int, headers, host: str) -> Dict[str, Any]:
    if status not in (200, 202, 204):
        return _bad("other", f"{host} answered in an unexpected way (HTTP {status}).")
    clock = _clock_text(headers)
    return {"ok": True, "code": "", "warn": bool(clock),
            "text": f"{host} took a test value." + (f" {clock}" if clock else "")}


def _refused(status: int, said: str, headers, one: Dict[str, Any], host: str) -> Dict[str, Any]:
    said = " ".join(re.sub(r"<[^>]*>", " ", said).split())[:200]
    low = said.lower()
    if status in (401, 403):
        return _bad("login_refused", f"{host} refused the login." if one["login"] != "none" else
                    f"{host} wants a login.")
    if "https server" in low:
        return _bad("needs_tls", f"{host} takes encrypted connections only: the address has to "
                    "begin with https://.")
    if "remote write receiver" in low:
        return _bad("not_receiving", f"The Prometheus on {host} takes no data from others yet. "
                    "Start it with --web.enable-remote-write-receiver.")
    if any(w in low for w in ("out of bounds", "too far in", "too old", "out of order",
                              "out-of-order")):
        clock = _clock_text(headers)
        return _bad("clock", f"{host} refuses values with the time of this server. "
                    + (clock or f"It says: {said}"))
    if 300 <= status < 400:
        return _bad("other", f"{host} sends you on to {str(headers.get('Location'))[:200]}. Give "
                    "that address.")
    if status in (404, 405):
        path = urllib.parse.urlsplit(one["address"]).path
        return _bad("wrong_path", f"{host} answers, but {path} takes no data. The path depends on "
                    "the program: /api/v1/write is that of Prometheus and VictoriaMetrics, "
                    "/api/v1/push of Mimir, /api/v1/receive of Thanos.")
    if status == 429 or status >= 500:
        return _bad("busy", f"{host} can't take data now (HTTP {status})"
                    + (f": {said}" if said else "."))
    return _bad("other", f"{host} refused the test value (HTTP {status})"
                + (f": {said}" if said else "."))


def _no_answer(exc: Any, host: str, port: int, seconds: float) -> Dict[str, Any]:
    if isinstance(exc, ssl.SSLCertVerificationError):
        return _bad("certificate", f"The certificate of {host} can't be checked: "
                    f"{exc.verify_message or exc}. Let this server know the authority that signed "
                    "it, or accept any certificate.")
    if isinstance(exc, ssl.SSLError):
        text = str(exc).lower()
        if "wrong version" in text or "record layer" in text or "http request" in text:
            return _bad("no_tls", f"{host} takes no encrypted connection on port {port}: the "
                        "address has to begin with http://.")
        return _bad("no_tls", f"No encrypted connection to {host}: {exc.reason or exc}.")
    if isinstance(exc, socket.gaierror):
        return _bad("unknown_name", f"The name {host} is not known to this server.")
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return _bad("silent", f"{host} does not answer on port {port} within {seconds:.0f} s. Is "
                    "a firewall between it and this server?")
    if isinstance(exc, ConnectionRefusedError):
        return _bad("refused", f"Nothing takes connections on port {port} of {host}.")
    if isinstance(exc, http.client.HTTPException):
        return _bad("other", f"What answers on port {port} of {host} is no web server.")
    text = str(getattr(exc, "strerror", "") or exc)
    return _bad("no_route", f"{host} can't be reached: {text}.")


# ─── how it does ─────────────────────────────────────────────────────────────

LABELS = {
    "sending": "Sending", "off": "Stopped", "connecting": "Connecting", "waiting": "Waiting",
    "behind": "Behind", "values_refused": "Values refused", "login_refused": "Login refused",
    "needs_tls": "Needs encryption", "no_tls": "No encryption", "certificate": "Certificate",
    "not_receiving": "Takes no data", "wrong_path": "Wrong path", "clock": "Wrong clock",
    "busy": "Busy", "unknown_name": "Unknown name", "silent": "Not reachable",
    "refused": "Not reachable", "no_route": "Not reachable"}
LATER = "What it did not take is sent when it is back, up to about two hours."
_FAILED = "prometheus_remote_storage_samples_failed_total"
_SENT_AT = "prometheus_remote_storage_queue_highest_sent_timestamp_seconds"

_LOCK = threading.Lock()
_SEEN: Dict[str, List[Tuple[float, float]]] = {}        # {id: [(when, values refused)]}
_TESTS: Dict[str, Tuple[float, str, Dict[str, Any]]] = {}   # {id: (when, address, answer)}
_SINCE: Dict[str, float] = {}                           # {id: when it was saved}


def changed(one_id: str) -> None:
    """Saved or removed: what was known of it is old."""
    with _LOCK:
        _SEEN.pop(one_id, None)
        _TESTS.pop(one_id, None)
        _SINCE[one_id] = time.monotonic()


def numbers_of(page: str) -> Dict[str, Dict[str, float]]:
    """{id: {name: value}} from what Prometheus says of its own sending"""
    found: Dict[str, Dict[str, float]] = {}
    for name, labels, value in re.findall(
            rf"^({_FAILED}|{_SENT_AT})\{{([^\n]*)\}} (\S+)", page, re.M):
        one = re.search(r'remote_name="([^"]*)"', labels)
        if one:
            found.setdefault(one[1], {})[name] = float(value)
    return found


def _refuses(one_id: str, failed: float) -> bool:
    """Whether values were refused in the last seconds"""
    now = time.monotonic()
    with _LOCK:
        seen = _SEEN.setdefault(one_id, [])
        if seen and failed < seen[-1][1]:       # Prometheus was started again
            seen.clear()
        seen.append((now, failed))
        while now - seen[0][0] > RECENT:
            seen.pop(0)
        # The first look can't tell old ones from new ones: the test will.
        return failed > seen[0][1] or len(seen) == 1 and failed > 0


def _test_now_and_then(one: Dict[str, Any], sender: str) -> Dict[str, Any]:
    with _LOCK:
        at, address, found = _TESTS.get(one["id"], (0.0, "", {}))
    if not found or address != one["address"] or time.monotonic() - at > 15:
        found = test(one, sender, 3.0)
        with _LOCK:
            _TESTS[one["id"]] = (time.monotonic(), one["address"], found)
    return found


def state_of(one: Dict[str, Any], numbers: Optional[Dict[str, float]], running: Optional[float],
             why_not: str, sender: str, last_error) -> Dict[str, Any]:
    """{"state", "label", "text", "ago"}. `running`: for how many seconds the
    database runs; `last_error()`: what its log says of this server."""
    if not one.get("started"):
        return _state("off", "Nothing is sent to it.")
    if running is None:
        return _state("waiting", why_not or "The database does not run.")
    numbers = numbers or {}
    since = min(running, time.monotonic() - _SINCE.get(one["id"], float("-inf")))
    sent = numbers.get(_SENT_AT) or 0.0
    ago = max(0.0, time.time() - sent) if sent else None
    refuses = _refuses(one["id"], numbers.get(_FAILED, 0.0))
    if not refuses and ago is not None and ago <= RECENT:
        return _state("sending", "", ago)
    if not refuses and since < 15:
        return _state("connecting", "The first values go out in some seconds.")
    found = _test_now_and_then(one, sender)
    if refuses:
        # They count as sent, but that server does not have them.
        if not found["ok"]:
            return _state(found["code"], f"{found['text']} What it refuses is not sent again.")
        said = last_error()
        if not said and ago is not None and ago <= RECENT:
            return _state("sending", "", ago)       # they are from before the first look
        return _state("values_refused", "It takes the test value, but refuses others"
                      + (f": {said}" if said else "."), ago)
    if not found["ok"]:
        return _state(found["code"], f"{found['text']} {LATER}", ago)
    if ago is None:
        return _state("connecting", "The server takes values. The first ones go out soon.")
    return _state("behind", f"It is {_span(ago)} behind, and gets what is missing now.", ago)


def _state(state: str, text: str, ago: Optional[float] = None) -> Dict[str, Any]:
    return {"state": state, "label": LABELS.get(state, "Error"), "text": text, "ago": ago}
