"""The Telemetry Check of the client: what it asks the servers, the speed test
that needs two of them, and the result as text and as a file."""
from __future__ import annotations

import html
import time
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple
from urllib.parse import quote

from utils import telemetry_client as tc

OLDER = "The netgen on the telemetry server is too old for this check. Upgrade it: Install → " \
        "Install / Upgrade Server…"
MARKS = {"ok": "✓", "bad": "■", "warn": "▲", "": "–"}
SAME_TEST = 5.0


def check_path(switch_id: str, what: str = "check") -> str:
    return f"/api/telemetry/switches/{quote(switch_id, safe='')}/{what}"


def reason(answer: tc.Answer) -> str:
    """Why there is no answer, as a sentence, or "" """
    return OLDER if answer.older else tc.sentence(answer.error) if answer.error else ""


def neighbors_like(switch: Dict[str, Any], answers: Dict[str, Tuple[float, Dict[str, Any]]]
                   ) -> List[Tuple[str, str, Dict[str, Any]]]:
    """[(server, port, what LLDP says)] of the servers' ports at this switch"""
    return [(server, port, one) for server, (_at, said) in answers.items()
            for port, some in (said.get("neighbors") or {}).items() for one in some or ()
            if tc._is_it(switch, tc._bare(one.get("sys_name")), one)]


def about_of(switch: Dict[str, Any], answers) -> str:
    """What it says of itself: its software is in it."""
    return next((str(one["sys_descr"]) for _s, _p, one in neighbors_like(switch, answers)
                 if one.get("sys_descr")), "")


def newest_at(switch: Dict[str, Any], tests: List[tc.Test], answers) -> int:
    """The newest test from or to a port at this switch, else the newest"""
    ports = {(server, port) for server, port, _one in neighbors_like(switch, answers)}
    return next((n for n, test in enumerate(tests) if (test.server, test.port) in ports or any(
        (tc._receiver(s, test, answers), s.get("to_port") or "") in ports for s in test.streams)), 0)


# ─── how fast the switch reports ─────────────────────────────────────────────

class Session(NamedTuple):
    """A BGP session between a device of a netgen server and the switch"""
    server: str
    device: str
    device_id: str
    neighbor: str           # the address that the device peers with
    own: str                # the address of the device that the switch peers with
    only: bool              # the device has no other one that the switch could mean


def sessions_with(switch_has: List[Dict[str, Any]], found: Dict[str, List[Dict[str, Any]]]
                  ) -> List[Session]:
    """`switch_has`: the BGP neighbours that the switch reports, `found`:
    {server: its sessions}. Only those that are up on both sides."""
    from utils.telemetry_speed import same_address
    out = []
    for there in switch_has:
        fits = [(server, one) for server, some in found.items() for one in some
                if there.get("up") and one.get("up")
                and any(same_address(own, there["neighbor"]) for own in one.get("own") or ())]
        out += [Session(server, str(one.get("device") or "?"), one["device_id"], one["neighbor"],
                        there["neighbor"], len(fits) == 1) for server, one in fits]
    return sorted(out, key=lambda s: (not s.only, s.device.lower(), s.neighbor))


class Stopped(Exception):
    """The window was closed."""


class NotDone(Exception):
    """str(): why the speed could not be measured"""


def _ask(*args, **more) -> Dict[str, Any]:
    said = tc.ask(*args, **more)
    if said.error:
        raise NotDone(reason(said))
    return said.data


def clock_of(server: str, tries: int = 6) -> Tuple[float, float]:
    """(its clock minus that of this program, how long an answer takes). The
    fastest answer counts."""
    best = None
    for _ in range(tries):
        before = time.monotonic()
        now = float(_ask(server, "/api/telemetry/clock")["now"])
        took = time.monotonic() - before
        if best is None or took < best[1]:
            best = now - before - took / 2, took
    return best


def speed_test(collector: str, switch_id: str, one: Session, limit: float, load: str, about: str,
               say: Callable[[str], None], stopped: Callable[[], bool] = lambda: False,
               wait: float = 0.25) -> Dict[str, Any]:
    """Take the session down, and see when the switch reports it. In a thread.
    Returns the result of the collector; raises NotDone or Stopped. The session
    comes back by itself, whatever happens here."""
    from utils.server_login import same_server

    def look(until: Callable[[Dict[str, Any]], bool], seconds: float) -> Dict[str, Any]:
        end = time.monotonic() + seconds
        while True:
            if stopped():
                raise Stopped
            said = _ask(collector, f"/api/telemetry/watches/{watch}")
            if until(said) or time.monotonic() > end:
                return said
            if said["state"] in ("starts", "failed") and said.get("text"):
                say(said["text"])
            time.sleep(wait)
    say("Connects to the switch…")
    watch = _ask(collector, check_path(switch_id, "watches"), {"neighbor": one.own})["watch"]
    try:
        said = look(lambda s: s["state"] in ("ready", "failed", "ended"), 45)
        if said["state"] != "ready":
            raise NotDone(said.get("text") or "The switch did not answer in time.")
        if not said["events"][-1]["up"]:
            raise NotDone(f"The switch says that BGP to {one.own} is down. Wait until it is up.")
        offset, exact = 0.0, 0.0
        if not same_server(collector, one.server):
            say("Compares the clocks of the two servers…")
            (there, far), (here, near) = clock_of(one.server), clock_of(collector)
            offset, exact = here - there, abs(far - near) / 2 + 0.05 * (far + near)
        # It has to stay down until a switch that is asked now and then has seen it.
        down_for = min(60.0, max(3.0, limit + 2, 3.0 * (said.get("every") or 0)))
        if stopped():
            raise Stopped
        say(f"BGP between {one.device} and {one.neighbor} is down for {down_for:.0f} s…")
        down = _ask(one.server, "/api/telemetry/sessions/break", {
            "device_id": one.device_id, "neighbor": one.neighbor, "seconds": down_for},
            seconds=down_for + 30)
        start, end = down["from"] + offset, down["to"] + offset

        def reported(said):
            return any(not e["up"] and e["at"] >= start - exact - 0.1 for e in said["events"][1:]) \
                or said["now"] > end + max(15.0, 3 * limit) or said["state"] != "ready"
        say("Waits until the switch reports it…")
        said = look(reported, 90)
        return _ask(collector, f"/api/telemetry/watches/{watch}/result", {
            "from": start, "to": end, "exact": round(exact, 3), "limit": limit,
            "device": one.device, "load": load, "about": about})
    finally:
        tc.ask(collector, f"/api/telemetry/watches/{watch}", method="DELETE")


def is_back(one: Session, seconds: float = 90, stopped: Callable[[], bool] = lambda: False,
            wait: float = 2.0) -> bool:
    """Whether BGP is up again, in this time. FRR itself is asked: the list of
    sessions is only as new as the last round of its server."""
    from utils.telemetry_speed import same_address
    end = time.monotonic() + seconds
    while not stopped():
        said = tc.ask(one.server, f"/api/bgp/status/{quote(one.device_id, safe='')}")
        if not said.error and any(
                same_address(n.get("neighbor_ip"), one.neighbor) and n.get("state") == "Established"
                for n in said.data.get("neighbors") or ()):
            return True
        if time.monotonic() > end:
            break
        time.sleep(wait)
    return False


# ─── the result ──────────────────────────────────────────────────────────────

def date_text(at: float) -> str:
    return time.strftime("%d %b %Y, %H:%M", time.localtime(at)).lstrip("0")


def kept_title(one: Dict[str, Any]) -> str:
    """Of a result of before, in the list"""
    software = f", software {one['software']}" if one.get("software") else ""
    return f"{date_text(one['ended'])}{software}: {one.get('test') or 'a test'}"


def result_text(row: Optional[Dict[str, str]]) -> str:
    if not row:
        return ""
    text = row["result"]
    if row["key"] == "fast" and row["level"] in ("ok", "bad") and row["reported"].startswith("Reported "):
        text = row["reported"].split(" (")[0].replace("Reported ", "").capitalize()
    return f"{MARKS.get(row['level'], '–')} {text}"


HEAD = ("Check", "What netgen did or expects", "What the switch reported", "Result")


def table_of(said: Dict[str, Any], before: Optional[Dict[str, Any]]) -> Tuple[List[str], List[tuple]]:
    """(the heads, [(row, its cells)]). `before`: the result to compare with"""
    old = {r["key"]: r for r in (before or {}).get("rows") or ()}
    head = [*HEAD] + (["Last time"] if before else [])
    lines = [(r, [r["name"], r["expected"], r["reported"] or "–", result_text(r)]
              + ([result_text(old.get(r["key"])) or "–"] if before else []))
             for r in said.get("rows") or ()]
    return head, lines


def notes_of(said: Dict[str, Any]) -> List[str]:
    return [f"{r['name']}: {r['note']}" for r in said.get("rows") or ()
            if r.get("note") and r["level"] != "ok"] + [str(n) for n in said.get("notes") or ()]


def check_text(title: str, when: str, said: Dict[str, Any], before: Optional[Dict[str, Any]]) -> str:
    """For the clipboard"""
    head, lines = table_of(said, before)
    out = [title, when, *([f"Software of the switch: {said['software']}"] if said.get("software") else []),
           "", said.get("text") or "", ""]
    for _row, cells in lines:
        out.append(f"{cells[0]}: {cells[1]}; reported: {cells[2]}; {cells[3]}" + (
            f"; last time {cells[4]}" if before else ""))
    if before:
        out += ["", f"Last time: {kept_title(before)}"]
    notes = notes_of(said)
    return "\n".join(out + ([""] if notes else []) + notes).strip() + "\n"


def check_file(title: str, when: str, said: Dict[str, Any], before: Optional[Dict[str, Any]],
               made: str) -> str:
    """The result as one HTML file"""
    def e(text):
        return html.escape(str(text))
    head, lines = table_of(said, before)
    level = said.get("level") if said.get("level") in ("ok", "warn", "bad") else ""
    software = f" · Software of the switch: {e(said['software'])}" if said.get("software") else ""
    out = [tc._FILE.format(title=e(title)), f"<h1>{e(title)}</h1><p class=when>{e(when)}{software}</p>",
           f"<div class='verdict {level}'>{e(said.get('text') or '')}</div><h2>The checks</h2>",
           "<table><tr>", *(f"<th>{e(h)}</th>" for h in head), "</tr>",
           *("<tr>" + "".join(f"<td>{e(c)}</td>" for c in cells) + "</tr>" for _r, cells in lines),
           "</table>"]
    if before:
        out.append(f"<p class=when>Last time: {e(kept_title(before))}</p>")
    notes = notes_of(said)
    if notes:
        out.append("<h2>More</h2>" + "".join(f"<p>{e(n)}</p>" for n in notes))
    return "".join(out) + f"<p class=when>{e(made)}</p></body></html>\n"


def file_name(switch: str) -> str:
    import re
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", switch).strip("-.") or "switch"
    return f"netgen-check-{name[:60]}-{time.strftime('%Y%m%d-%H%M')}.html"
