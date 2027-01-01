"""How fast does a switch report a change?

netgen takes a BGP neighbour of its own down, which the switch sees at once, and
notes when. Meanwhile the collector listens to the switch. Three parts:

  Watch            on the collector: waits for what the switch says
  break_session    on the server with the device: down, and up again
  judged           puts both times together

Nothing is changed on the switch, and only a session of netgen goes down.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import math
import re
import secrets
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional

from utils import telemetry_gnmi as gnmi
from utils.telemetry_check import row, software_of
from utils.telemetry_gnmi import Wrong

logger = logging.getLogger(__name__)

LASTS = 180             # seconds: a watch ends by itself
FIRST = 12.0            # seconds until the switch has to say how it is now
AT_ONCE = 20            # values a second that every switch can send
LIMIT, LEAST, MOST = 1.0, 0.1, 60.0         # seconds
DOWN, LONGEST = 3.0, 60.0
# A second wrong login can lock the user out.
_AGAIN_IS_NO_USE = ("login_refused", "not_allowed", "certificate", "no_tls", "needs_tls", "too_many")


def same_address(one: Any, other: Any) -> bool:
    try:
        return ipaddress.ip_address(str(one).split("%")[0]) == \
            ipaddress.ip_address(str(other).split("%")[0])
    except ValueError:
        return False


# ─── on the collector ────────────────────────────────────────────────────────

class Watch:
    """Listens to what a switch says of one BGP neighbour. First it asks for
    changes, which come at once. A switch that can't do that is asked for the
    state again and again."""

    def __init__(self, telemetry, switch: Dict[str, Any], neighbor: str, sessions: int = 1):
        self.telemetry, self.switch, self.neighbor = telemetry, switch, neighbor
        self.id = secrets.token_hex(8)
        self.every = 0                          # 0: it reports changes
        self.often = max(1, math.ceil(sessions / AT_ONCE))
        self.state, self.text = "starts", "Connects to the switch…"
        self.events: List[Dict[str, Any]] = []      # {"at", "up"}, the first is how it was
        self.ended_at: Optional[float] = None
        self._end: Callable[[], None] = lambda: None
        self._stopped = threading.Event()
        self._lock = threading.Lock()

    def said(self) -> Dict[str, Any]:
        with self._lock:
            return {"watch": self.id, "state": self.state, "text": self.text, "every": self.every,
                    "events": list(self.events), "now": time.time()}

    def start(self) -> None:
        threading.Thread(target=self._run, name="telemetry-watch", daemon=True).start()

    def stop(self) -> None:
        self._stopped.set()
        self._end()

    def _say(self, state: str, text: str) -> None:
        with self._lock:
            self.state, self.text = state, text

    def _run(self) -> None:
        try:
            trouble = gnmi.reach(self.switch["address"], self.switch["port"])
            if trouble:
                self._say("failed", trouble["text"])
                return
            self._say("starts", "Waits until other tests have ended…")
            with self.telemetry._ONE_TEST:
                for every in (0, self.often):
                    if self._stopped.is_set():
                        break
                    self.every = every
                    self._say("starts", "Asks the switch to report changes…" if not every else
                              f"It doesn't report changes. Asks it every {every} s…")
                    trouble = self._listen()
                    if self.state == "ready" or self._stopped.is_set():
                        break
                    self._say("failed", trouble["text"])
                    if trouble["code"] in _AGAIN_IS_NO_USE:
                        break
        except Exception as exc:  # noqa: BLE001
            logger.warning("[TELEMETRY] watch: %s", exc)
            self._say("failed", f"The switch could not be watched: {exc}")
        finally:
            self.ended_at = time.monotonic()
            if self.state != "failed":
                self._say("ended", "")

    def _listen(self) -> Dict[str, str]:
        """Until stop(), or until the switch says nothing. Returns why."""
        errors: List[str] = []

        def each(line: str) -> Optional[float]:
            at = time.time()
            if re.search(r"\bE! \[inputs\.gnmi", line):
                errors.append(line)
                return None if self.events else 0
            for name, labels, value in gnmi.values_of(line):
                if name == "switch_session_up" and labels.get("protocol") == "BGP" and \
                        same_address(labels.get("neighbor"), self.neighbor):
                    with self._lock:
                        if not self.events or self.events[-1]["up"] != (value == 1):
                            self.events.append({"at": at, "up": value == 1})
                    self._say("ready", "")
            return None

        def began(end):
            def give_up():
                if not self.events:
                    end()
            self._end = end
            timer = threading.Timer(FIRST, give_up)
            timer.daemon = True
            timer.start()
            if self._stopped.is_set():
                end()
        switch = {**self.switch, "id": "watch"}
        self.telemetry._telegraf_try(
            self.telemetry._TEST_AGENT + gnmi.input_for(
                switch, [("session", gnmi.BGP_STATE)], self.every, on_change=not self.every)
            + gnmi.normalizer(), LASTS, each, began)
        if errors:
            return gnmi.explain(errors[-1], switch["address"], switch["port"])
        return {"code": "", "text": f"{self.switch['name']} says nothing of the BGP neighbour "
                                    f"{self.neighbor}."}


_WATCHES: Dict[str, Watch] = {}


def watch(telemetry, switch: Dict[str, Any], neighbor: Any) -> Dict[str, Any]:
    """Begin to listen. The answer comes at once: look with watched()."""
    try:
        ipaddress.ip_address(str(neighbor).split("%")[0])
    except ValueError:
        raise Wrong("Give the address of the BGP neighbour.") from None
    for old in [w for w in _WATCHES.values() if w.ended_at is not None
                and time.monotonic() - w.ended_at > 600]:
        _WATCHES.pop(old.id, None)
    if any(w.ended_at is None and w.switch["id"] == switch["id"] for w in _WATCHES.values()):
        raise Wrong(f"The speed of {switch['name']} is being tested already.")
    try:
        sessions = len(telemetry.query(
            f"switch_session_up{{switch={json.dumps(switch['name'], ensure_ascii=False)}}}"))
    except telemetry.NotThere:
        sessions = 1
    one = Watch(telemetry, switch, str(neighbor), sessions)
    _WATCHES[one.id] = one
    one.start()
    return one.said()


def watched(called: str) -> Watch:
    """KeyError when there is none."""
    return _WATCHES[called]


def judged(one: Watch, said: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
    """{"row", "seconds", …} of what the switch reported. `said`: {"from",
    "to": between which moments the session went down, by the clock of this
    server, "exact": how many seconds that clock can be wrong, "limit",
    "device", "load": what ran meanwhile, "about"}"""
    try:
        start, end = float(said["from"]), float(said["to"])
        exact, limit = float(said.get("exact") or 0), float(said.get("limit") or LIMIT)
    except (KeyError, TypeError, ValueError):
        raise Wrong("The request does not say when the session went down.") from None
    if not LEAST <= limit <= MOST or not 0 <= end - start < 60 or not 0 <= exact < 60:
        raise Wrong(f"The limit has to be {LEAST:g} to {MOST:g} seconds.")
    now = time.time() if now is None else now
    about = one.said()
    down = next((e["at"] for e in about["events"][1:]
                 if not e["up"] and e["at"] >= start - exact - 0.1), None)
    device, load = str(said.get("device") or "")[:80], str(said.get("load") or "")[:200]
    expected = f"BGP neighbour taken down, limit {limit:g} s"
    note = " ".join(filter(None, [
        f"With the device {device}." if device else "", f"Meanwhile {load}." if load else "",
        f"The switch doesn't report changes, so it was asked every {one.every} s." if one.every else ""]))
    if down is None:
        waited = max(0.0, now - end)
        seconds, result = None, row("fast", "Fast enough", expected, f"Nothing in {waited:.0f} s",
                                    "Not reported", "bad", note)
    else:
        seconds = max(0.0, down - (start + end) / 2)
        about_as = (end - start) / 2 + exact
        words = f"Reported after {seconds:.2f} s" if seconds < 0.995 else f"Reported after {seconds:.1f} s"
        words += f" (± {about_as:.2f} s)" if about_as >= 0.05 else ""
        good = seconds <= limit
        result = row("fast", "Fast enough", expected, words, "In time" if good else "Too late",
                     "ok" if good else "bad", note)
    return {"at": now, "seconds": seconds, "limit": limit, "every": one.every, "device": device,
            "software": software_of(said.get("about")), "row": result}


# ─── on the server with the device ───────────────────────────────────────────

def _loaded(said: Any) -> Any:
    try:
        return json.loads(said) if isinstance(said, str) else said
    except ValueError:
        return None


def sessions_of(devices: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The BGP sessions of the devices that run: [{"device", "device_id",
    "own": the addresses that the other side can know it by, "neighbor", "up"}]"""
    out = []
    for device in devices:
        if str(device.get("status")).lower() != "running":
            continue
        config, states = _loaded(device.get("bgp_config")), _loaded(device.get("bgp_neighbors"))
        config = config if isinstance(config, dict) else {}
        own = [str(a).split("/")[0].strip() for a in (
            device.get("ipv4_address"), device.get("ipv6_address"), device.get("loopback_ipv4"),
            device.get("loopback_ipv6"), config.get("bgp_update_source_ipv4"),
            config.get("bgp_update_source_ipv6")) if a]
        for one in states if isinstance(states, list) else ():
            neighbor = str((one or {}).get("neighbor_ip") or "")
            if neighbor:
                out.append({"device": device.get("device_name") or device.get("device_id"),
                            "device_id": device.get("device_id"), "neighbor": neighbor,
                            "own": [a for a in dict.fromkeys(own) if (":" in a) == (":" in neighbor)],
                            "up": one.get("state") == "Established"})
    return out


# It goes on by itself when netgen ends in the middle, so the session comes back.
# Nothing is written to the settings that the container starts with. A neighbour
# that the user has removed meanwhile stays away.
_SCRIPT = """set_it() { vtysh -c 'configure terminal' -c "$1" -c "$2" 2>&1; }
echo netgen-go
set_it "$1" "neighbor $2 shutdown"
echo netgen-down
sleep "$3"
config="$(vtysh -c 'show running-config' 2>/dev/null)"
case "$config" in
  *"neighbor $2 "*) removed= ;;
  *"Current configuration"*) removed=yes ;;
  *) removed= ;;
esac
[ -n "$removed" ] || set_it "$1" "no neighbor $2 shutdown"
echo netgen-up
"""


_BREAKS: Dict[str, threading.Event] = {}        # devices whose session is down for a test


def wait_until_over(device_id: str) -> None:
    """Before the user stops BGP of a device: a test would start it again."""
    test = _BREAKS.get(device_id)
    if test:
        test.wait(LONGEST + 10)


def break_session(device_id: str, container, vrf: str, neighbor: Any, seconds: Any = DOWN
                  ) -> Dict[str, Any]:
    """Take the neighbour down, and up again after so many seconds. {"from",
    "to": between which moments it went down, "back": when it was allowed
    again, "now"}, by the clock of this server."""
    from utils.bgp import bgp_instance_in_frr
    try:
        seconds = float(seconds)
        neighbor = str(ipaddress.ip_address(str(neighbor)))
    except (TypeError, ValueError):
        raise Wrong("Give the address of the BGP neighbour, and for how many seconds.") from None
    if not 1 <= seconds <= LONGEST:
        raise Wrong(f"The session can be down for 1 to {LONGEST:g} seconds.")
    instance = bgp_instance_in_frr(container, vrf) or {"neighbors": {}}
    name = next((n for n in instance["neighbors"] if same_address(n, neighbor)), "")
    if not name:
        raise Wrong(f"{neighbor} is not a BGP neighbour of this device any more.")
    if instance["neighbors"][name]:
        raise Wrong(f"BGP to {neighbor} is stopped on this device. Start it first.")
    over = threading.Event()
    if _BREAKS.setdefault(device_id, over) is not over:
        raise Wrong("A session of this device is down for a test already.")
    try:
        return _down_and_up(container, instance["clause"], name, seconds)
    finally:
        _BREAKS.pop(device_id, None)
        over.set()


def _down_and_up(container, clause: str, neighbor: str, seconds: float) -> Dict[str, Any]:
    from utils.bgp import _vtysh_first_error
    times: Dict[str, float] = {}
    said, text = container.exec_run(["bash", "-c", _SCRIPT, "netgen", clause, neighbor,
                                     f"{seconds:g}"], stream=True).output, ""
    for piece in said:
        at = time.time()
        text += piece.decode("utf-8", "replace") if isinstance(piece, bytes) else str(piece)
        for word in ("go", "down", "up"):
            if f"netgen-{word}\n" in text:
                times.setdefault(word, at)
    wrong = _vtysh_first_error(text)
    if wrong or "down" not in times:
        raise RuntimeError(f"FRR did not take the BGP neighbour down: {wrong or 'no answer'}")
    return {"from": times["go"], "to": times["down"], "back": times.get("up"), "now": time.time()}
