"""Test plans, and pytest for them.

The AI writes the words: what is tested, the steps, what is expected. What a
test measures is decided here, from the requirement and from what this server
has, and it becomes code that is always the same. So a test does what it says,
whatever model wrote the plan, and also when no AI answers. What netgen can't
measure is a check by hand, and pytest says so."""
from __future__ import annotations

import difflib
import json
import re
from typing import Any, Dict, Iterable, List, NamedTuple, Optional

from utils.ai import assistant, facts, model

MOST = 25                   # test cases of one plan
SECONDS = {"neighbor": 90, "traffic": 10}

SYSTEM = """You write test plans for network engineers who test with netgen: it emulates routers with BGP, OSPF and \
IS-IS, sends traffic and counts what arrives.
You get requirements. Write one test case for each of them, in the same order.
requirement: the requirement, copied word for word.
name: what is tested, at most 8 words.
purpose: one sentence, why this matters.
steps: 2 to 5 short steps that a person or a script does, with the names and numbers of the requirement. Never invent \
names, addresses or numbers.
expected: one sentence that says exactly what has to be seen, so that two people judge it the same way.
priority: high when the network does not work without it, else medium or low.
overview: 1 to 3 sentences about the whole plan."""


class Check(NamedTuple):
    """How a requirement is tested"""
    kind: str               # "neighbor", "gateway", "traffic", "stream", "port", "command", "by hand"
    values: Dict[str, Any]
    says: str               # for people


class Plan(NamedTuple):
    data: Dict[str, Any]
    model: str = ""
    source: str = "netgen"
    note: str = ""


# ------------------------------------------------------------ what is asked for

def requirements(spec: Any) -> List[str]:
    """Of what the client sends: a text, or an object with lists"""
    if isinstance(spec, str):
        spec = {"requirements": spec}
    if not isinstance(spec, dict):
        return []
    found: List[str] = []
    for field in ("requirements", "acceptance_criteria", "use_cases"):
        rows = spec.get(field) or []
        for row in rows.split("\n") if isinstance(rows, str) else rows if isinstance(rows, list) else []:
            text = row if isinstance(row, str) else " ".join(
                str(v) for v in row.values() if isinstance(v, (str, int, float))) if isinstance(row, dict) else ""
            text = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", text).strip()
            if text and text.lower() not in (f.lower() for f in found):
                found.append(text)
    if not found:       # only a title or a description
        text = " ".join(str(spec.get(k) or "").strip() for k in ("title", "description")).strip()
        found = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n", str(spec.get("description") or "")) if s.strip()] or \
            ([text] if text else [])
    return found


def _number(text: str) -> float:
    return float(text.replace(",", ""))


def numbers(text: str) -> Dict[str, Any]:
    """Rates, sizes, times and limits that a requirement names"""
    found: Dict[str, Any] = {}
    rate = re.search(r"(\d[\d,]*(?:\.\d+)?)\s*([kmg]?)\s*(?:pps\b|packets?\s*(?:/|per)\s*s)", text, re.I)
    if rate:
        found["pps"] = int(_number(rate[1]) * {"": 1, "k": 1e3, "m": 1e6, "g": 1e9}[rate[2].lower()])
    size = re.search(r"(\d{2,5})[\s-]*(?:bytes?|b)\b(?!\s*/)", text, re.I)
    if size and 64 <= int(size[1]) <= 9216:
        found["size"] = int(size[1])
    bits = re.search(r"(\d[\d,]*(?:\.\d+)?)\s*([kmg])(?:bps\b|bits?\s*(?:/|per)\s*s)", text, re.I)
    if bits and "pps" not in found:     # on the line: with preamble and gap
        found["pps"] = max(1, int(_number(bits[1]) * {"k": 1e3, "m": 1e6, "g": 1e9}[bits[2].lower()]
                                  / 8 / (found.get("size", 512) + 20)))
    time = re.search(r"(\d+(?:\.\d+)?)\s*(s|secs?|seconds?|m|mins?|minutes?)\b", text, re.I)
    if time:
        found["seconds"] = max(1, round(float(time[1]) * (60 if time[2][0].lower() == "m" else 1)))
    vlan = re.search(r"\bvlan\s*(?:id\s*)?(\d{1,4})\b", text, re.I)
    if vlan and 1 <= int(vlan[1]) <= 4094:
        found["vlan"] = int(vlan[1])
    limit = re.search(r"(\d+(?:\.\d+)?)\s*(?:%|percent)", text)
    if limit and re.search(r"loss|lost|drop|lose", text, re.I):
        found["loss"] = float(limit[1])
    return found


_PROTOCOLS = (("bgp", r"\bbgp\b"), ("ospf", r"\bospf"), ("isis", r"\bis-?is\b"))
_TRAFFIC = re.compile(r"\b(traffic|packets?|loss|lost|lose|throughput|line[ -]?rate|[kmg]?pps|[kmg]bps|forward\w*|streams?|frames?|"
                      r"\d+\s*bytes)\b", re.I)
_REACH = re.compile(r"\b(gateway|reach\w*|ping\w*|arp|neighbou?r discovery|connectivity|answers?)\b", re.I)
_LINK = re.compile(r"\b(link|port|interface)s?\b.*\b(up|down)\b|\b(up|down)\b.*\b(link|port|interface)s?\b|"
                   r"\bha(?:s|ve) (?:a )?link\b", re.I)
# These need something done to the network between two looks at it.
_ACTION = re.compile(r"\b(flap\w*|fail ?over|fails?|failure|restart\w*|reboot\w*|converge\w*|recover\w*|withdraw\w*|"
                     r"re-?establish\w*|graceful|shut\w*|unplug\w*|upgrade\w*)\b", re.I)
_COMMAND = re.compile(r"[`\"'](show [^`\"'\n;&|<>$]{2,120}(?:\|\s*(?:match|except|find|count|last|no-more|include|"
                      r"exclude|begin|section|display|grep)\b[^`\"'\n;&|<>$]{0,60})*)[`\"']", re.I)
_SHOWN = re.compile(r"(?:shows?|contains?|has|with|see|output)\s+(?:the (?:text|word)\s+)?"
                    r"[`\"']([^`\"'\n]{1,80})[`\"']", re.I)


def _said(names: Iterable[str], text: str) -> List[str]:
    """Those names that the text has, in its order"""
    at = {}
    for name in names:
        place = re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w-]|\.\w)", text, re.I) if name else None
        if place:
            at[name] = place.start()
    return sorted(at, key=at.get)


def check(text: str, state: facts.Facts) -> Check:
    """How this server can test the requirement"""
    command = _COMMAND.search(text)
    if command:
        rest = text[:command.start()] + text[command.end():]
        shown = _SHOWN.search(rest)
        return Check("command", {"command": command[1].strip(), "shows": shown[1] if shown else ""},
                     f"runs `{command[1].strip()}` on each switch that is chosen"
                     + (f" and looks for \"{shown[1]}\"" if shown else ""))
    action = _ACTION.search(text)
    if action:
        return Check("by hand", {}, f"by hand: \"{action[0]}\" needs a change in the network that netgen does not make")
    said = numbers(text)
    ours = [d for d in state.devices if facts._ours(d)]
    named = _said((facts._name(d) for d in ours), text)
    for protocol, words in _PROTOCOLS:
        if re.search(words, text, re.I):
            has = [facts._name(d) for d in ours if protocol in [p[0].lower().replace("-", "") for p in facts.protocols(d)]]
            devices = [n for n in named if n in has] or ([] if named else has)
            if not devices:
                return Check("by hand", {}, f"by hand: " + (f"{', '.join(named)} has" if named else
                             "no device of this server has") + f" {protocol.upper()} yet")
            seconds = said.get("seconds", SECONDS["neighbor"])
            return Check("neighbor", {"protocol": protocol, "devices": devices, "seconds": seconds},
                         f"waits up to {seconds} s until {protocol.upper()} of {', '.join(devices)} has a neighbor")
    streams = _said((str(s.get("stream_name") or "") for s in state.streams), text)
    loss = said.get("loss", 0)
    most = f"at most {loss:g} %" if loss else "none"
    if streams:
        return Check("stream", {"streams": streams, "loss": loss},
                     f"reads the counters of {', '.join(streams)}; loss allowed: {most}")
    ports = _said((str(p.get("name") or "") for p in state.ports), text)
    if _LINK.search(text) and not re.search(r"\b(loss|lost|pps|throughput|line[ -]?rate)\b", text, re.I):
        if ports:
            return Check("port", {"ports": ports}, f"looks whether {', '.join(ports)} is up")
        return Check("by hand", {}, "by hand: no port of this server is named")
    if _REACH.search(text) and not re.search(r"\b(loss|pps|throughput|line[ -]?rate)\b", text, re.I):
        devices = named or [facts._name(d) for d in ours if d.get("ipv4_gateway") or d.get("ipv6_gateway")]
        if devices:
            return Check("gateway", {"devices": devices}, f"looks whether the gateway of {', '.join(devices)} answers")
    if _TRAFFIC.search(text):
        values = {"send": ports[0] if ports else "", "receive": ports[1] if len(ports) > 1 else "",
                  "pps": said.get("pps", 1000), "size": said.get("size", 512), "vlan": said.get("vlan"),
                  "seconds": said.get("seconds", SECONDS["traffic"]), "loss": loss}
        where = f"from {ports[0]} to {ports[1]}" if len(ports) > 1 else \
            "between the two ports that you set at the top of the script"
        return Check("traffic", values, f"sends {values['pps']} packets/s of {values['size']} bytes {where} for "
                                        f"{values['seconds']} s; loss allowed: {most}")
    return Check("by hand", {}, "by hand: netgen has nothing to measure this with")


# ---------------------------------------------------------------- the plan

def _shape(cases: int) -> Dict[str, Any]:
    text = {"type": "string"}
    case = {"type": "object", "additionalProperties": False,
            "required": ["requirement", "name", "purpose", "steps", "expected", "priority"],
            "properties": {"requirement": text, "name": text, "purpose": text, "steps": {"type": "array", "items": text},
                           "expected": text, "priority": {"type": "string", "enum": ["high", "medium", "low"]}}}
    return {"type": "object", "additionalProperties": False, "required": ["overview", "test_cases"],
            "properties": {"overview": text, "test_cases": {
                "type": "array", "items": case, "minItems": cases, "maxItems": cases}}}


def _in_order(rows: Any, asked: List[str]) -> List[Dict[str, Any]]:
    """What the AI wrote for each requirement, {} for those that it left out. A
    small model mixes up the order, and then a test had the words of another."""
    rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def like(row: Dict[str, Any], text: str) -> float:
        said = re.sub(r"^\s*\d+[.)]\s*", "", str(row.get("requirement") or ""))
        return difflib.SequenceMatcher(None, said.lower(), text.lower()).ratio()
    found = []
    for text in asked:
        best = max(rows, key=lambda r: like(r, text), default={})
        found.append(best if best and like(best, text) > .7 else {})
    return found


def _words(value: Any, longest: int = 600) -> str:
    return re.sub(r"\s+", " ", value).strip()[:longest] if isinstance(value, str) else ""


def _step(value: Any) -> str:
    """A step without a number of its own"""
    text = re.sub(r"^(?:step\s*)?\d+\s*[.):]\s*", "", _words(value), flags=re.I)
    return text[:1].upper() + text[1:]


_EXPECTED = {
    "neighbor": "{protocol} is established with the gateway within {seconds} seconds.",
    "gateway": "The gateway answers.", "port": "The link is up.",
    "stream": "At most {loss:g} % of the packets are lost.", "traffic": "At most {loss:g} % of the packets are lost.",
    "command": "The command works on each switch.", "by hand": "The requirement is met."}
_STEPS = {
    "neighbor": ["Start {names}.", "Wait until {protocol} has a neighbor."],
    "gateway": ["Start {names}.", "Look whether the gateway answers."],
    "port": ["Look at the link of {names}."],
    "stream": ["Send {names}.", "Compare what was sent with what arrived."],
    "traffic": ["Send {pps} packets per second of {size} bytes for {seconds} seconds.",
                "Compare what was sent with what arrived."],
    "command": ["Run `{command}` on each switch.", "Compare what it shows with what is expected."],
    "by hand": ["Set up what the requirement needs.", "Look whether it is met, and write down what you see."]}


def _own_words(text: str, how: Check) -> Dict[str, Any]:
    """A test case without an AI"""
    values = {"loss": 0, **how.values}
    values["names"] = ", ".join(values.get("devices") or values.get("streams") or values.get("ports") or ())
    values["protocol"] = str(values.get("protocol", "")).upper()
    return {"name": text if len(text) < 70 else text[:67].rsplit(" ", 1)[0] + "…", "purpose": "",
            "steps": [s.format(**values) for s in _STEPS[how.kind]],
            "expected": _EXPECTED[how.kind].format(**values),
            "priority": "high" if how.kind in ("neighbor", "port", "gateway") else "medium"}


def make(chosen: model.Settings, spec: Any, state: facts.Facts, share: bool = False) -> Plan:
    """share: may a cloud AI see what is measured here? The names of the
    requirements it always gets, the user wrote them."""
    asked = requirements(spec)[:MOST]
    spec = spec if isinstance(spec, dict) else {}
    checks = [check(text, state) for text in asked]
    title = _words(spec.get("title"), 150) or (asked[0][:70] if asked else "")
    said, words = None, {}
    note = ""
    listed = "\n".join(f"{n}. {text}" for n, text in enumerate(asked, 1))
    how = "\n".join(f"{n}. {c.says}" for n, c in enumerate(checks, 1))
    about = f"TITLE: {title}\n" + (f"ABOUT: {_words(spec.get('description'), 1500)}\n" if spec.get("description") else "")

    def messages(sees: bool) -> List[Dict[str, str]]:
        return [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": f"{about}REQUIREMENTS:\n{listed}"
                 + (f"\n\nHOW netgen TESTS EACH OF THEM (the steps have to fit):\n{how}" if sees else "")}]
    try:
        said = model.ask(chosen, messages(True), shape=_shape(len(asked)), words=300 + 260 * len(asked), warm=.2,
                         cloud=messages(share))
        words = model.json_of(said)
        if not isinstance(words.get("test_cases"), list):
            raise model.NoAnswer("The AI did not write a plan that can be read.")
        note = said.note
    except model.NoAnswer as exc:
        said, words, note = None, {}, f"{exc} So the plan has only netgen's own words."
    cases = []
    for n, (text, way, row) in enumerate(zip(asked, checks, _in_order(words.get("test_cases"), asked)), 1):
        own = _own_words(text, way)
        steps = [w for w in map(_step, row.get("steps") or ()) if w][:8]
        cases.append({
            "id": f"TC-{n:02d}", "requirement": text, "name": _words(row.get("name"), 150) or own["name"],
            "description": _words(row.get("purpose")) or own["purpose"], "steps": steps or own["steps"],
            "expected_result": _words(row.get("expected")) or own["expected"],
            "priority": row.get("priority") if row.get("priority") in ("high", "medium", "low") else own["priority"],
            "category": "manual" if way.kind == "by hand" else "automatic",
            "automation": way.says, "check": {"kind": way.kind, **way.values}})
    by_hand = sum(c["category"] == "manual" for c in cases)
    overview = _words(words.get("overview"), 1200) or _words(spec.get("description"), 1200)
    return Plan({"title": title, "overview": overview, "test_cases": cases,
                 "summary": f"{len(cases)} test case{'s' if len(cases) != 1 else ''}: netgen tests "
                            f"{len(cases) - by_hand}, {by_hand} need{'s' if by_hand == 1 else ''} a person.",
                 "generation_method": {"local_llm": "llm_ollama", "cloud_api": "llm_api"}.get(
                     said.source if said else "", "template")},
                said.model if said else "", said.source if said else "netgen", note)


# ----------------------------------------------------------------- as a text

def document(plan: Dict[str, Any]) -> str:
    """The plan as Markdown"""
    lines = [f"# {plan.get('title') or 'Test plan'}", ""]
    if plan.get("overview"):
        lines += [str(plan["overview"]), ""]
    if plan.get("summary"):
        lines += [str(plan["summary"]), ""]
    for n, case in enumerate(cases_of(plan), 1):
        lines += [f"## {case.get('id') or n}: {case['name']}", ""]
        for head, value in (("Requirement", case.get("requirement")), ("Purpose", case.get("description")),
                            ("Priority", case.get("priority")), ("How it is tested", case.get("automation"))):
            if value and value != case["name"]:
                lines += [f"**{head}:** {value}", ""]
        if case.get("steps"):
            lines += [f"{i}. {step}" for i, step in enumerate(case["steps"], 1)] + [""]
        if case.get("expected_result"):
            lines += [f"**Expected:** {case['expected_result']}", ""]
    return "\n".join(lines).rstrip() + "\n"


def cases_of(plan: Any) -> List[Dict[str, Any]]:
    """The test cases of a plan, also of one that an older netgen or a person
    wrote"""
    rows = plan.get("test_cases") if isinstance(plan, dict) else None
    found = []
    for n, row in enumerate(rows if isinstance(rows, list) else [], 1):
        if isinstance(row, str):
            row = {"name": row}
        if isinstance(row, dict):
            steps = row.get("steps")
            steps = steps.split("\n") if isinstance(steps, str) else steps if isinstance(steps, list) else []
            found.append({**row, "name": str(row.get("name") or row.get("title") or row.get("requirement")
                                             or f"Test case {n}"),
                          "steps": [s if isinstance(s, str) else json.dumps(s) for s in steps]})
    return found


# ------------------------------------------------------------------ as pytest

_HEAD = '''"""{title}

{summary}
Made by Netgen AI{version}. Run it in the client (Netgen AI, tab Run Tests), or:

    pip install pytest
    NETGEN_SERVER={server} python3 -m pytest -v THIS_FILE

A server with a login: set NETGEN_AUTH_TOKEN as well.
"""
'''
_FIXTURES = '''

SERVER = os.environ.get("NETGEN_SERVER") or {server!r}
{ports}

@pytest.fixture(scope="module")
def netgen():
    return Netgen(SERVER)


def device(netgen, name):
    """The device of this name, as the server has it now"""
    rows = netgen.call("GET", "/api/device/database/devices")["devices"]
    row = next((r for r in rows if r["device_name"] == name), None)
    assert row, "%s has no device %s" % (SERVER, name)
    return row
'''
_PORTS = '''
# The ports for the traffic. They have to be connected.
SEND = os.environ.get("SEND") or {send!r}
RECEIVE = os.environ.get("RECEIVE") or {receive!r}
'''
_LOSS = '''

def loss(row):
    """Percent of the packets of a stream that did not arrive"""
    why = row.get("loss_not_measured") or row.get("loss_not_known")
    assert not why, why
    assert row["tx_count"], row.get("last_error") or "nothing was sent"
    return 100 * max(row["tx_count"] - row["rx_count"], 0) / row["tx_count"]
'''


def _name_of(n: int, text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    if len(slug) > 50:
        slug = slug[:50].rpartition("_")[0] or slug[:50]
    return f"test_{n:02d}_{slug or 'case'}"


def _quoted(text: Any) -> str:
    """For a docstring: it can't end it, and it is no escape"""
    return str(text).replace("\\", "\\\\").replace('"""', "'''")


def _body(way: Check) -> List[str]:
    v = way.values
    if way.kind == "neighbor":
        name = str(v["protocol"]).upper()
        return [f"    row = device(netgen, name)",
                f"    assert netgen.wait_for(row[\"device_id\"], {v['protocol']!r}, seconds={int(v['seconds'])}), \\",
                f"        \"{name} of %s has no neighbor after {int(v['seconds'])} s\" % name"]
    if way.kind == "gateway":
        return ["    row = device(netgen, name)",
                "    answers = [row.get(\"arp_%s_resolved\" % family) for family in (\"ipv4\", \"ipv6\")",
                "               if row.get(family + \"_gateway\")]",
                "    assert answers, \"%s has no gateway\" % name",
                "    assert all(answers), \"the gateway of %s does not answer\" % name"]
    if way.kind == "port":
        return ["    netgen.port(name)      # an error when it is missing or down"]
    if way.kind == "stream":
        return ["    row = next((r for r in netgen.streams() if r[\"stream_name\"] == name), None)",
                "    assert row, \"%s does not run. Start it first.\" % name",
                f"    assert loss(row) <= {float(v['loss'])!r}"]
    if way.kind == "traffic":
        return ["    if not SEND or not RECEIVE:",
                "        pytest.skip(\"set SEND and RECEIVE at the top of the script, or in the environment\")",
                f"    stream = netgen.start(SEND, RECEIVE, pps={int(v['pps'])}, seconds={int(v['seconds'])}, "
                f"size={int(v['size'])}, vlan={v.get('vlan')!r})",
                "    result = netgen.wait(stream)",
                "    assert result[\"lost\"] is not None, result[\"trouble\"]",
                f"    assert result[\"loss_percent\"] <= {float(v['loss'])!r}, \"sent %(sent)d, received "
                "%(received)d\" % result"]
    if way.kind == "command":
        return ["    # execute_device_command() is there when netgen runs this script.",
                f"    said = execute_device_command(switch, {v['command']!r})",
                "    assert said.get(\"success\"), said.get(\"error\") or said",
                *([f"    assert {v['shows']!r} in said[\"output\"], said[\"output\"]"] if v.get("shows") else
                  ["    assert said[\"output\"].strip(), \"no output\""])]
    raise ValueError(way.kind)


def _way(case: Dict[str, Any], state: facts.Facts) -> Check:
    """Decided again from the requirement: a plan that comes from a file can
    have anything in it, and none of it may become code."""
    return check(str(case.get("requirement") or f"{case['name']}. {case.get('description') or ''} "
                     f"{case.get('expected_result') or ''}"), state)


def pytest_of(plan: Dict[str, Any], state: facts.Facts, server: str) -> str:
    cases = cases_of(plan)[:200]
    ways = [_way(case, state) for case in cases]
    tests = []
    for n, (case, way) in enumerate(zip(cases, ways), 1):
        steps = "".join(f"\n    {i}. {_quoted(step)}" for i, step in enumerate(case["steps"], 1))
        words = [_quoted(case.get("requirement") or case["name"])]
        if steps:
            words.append(f"\n\n    Steps:{steps}")
        if case.get("expected_result"):
            words.append(f"\n\n    Expected: {_quoted(case['expected_result'])}")
        text = f'    """{"".join(words)}\n    """'
        name = _name_of(n, case["name"])
        if way.kind == "by hand":
            tests.append(f"@pytest.mark.skip(reason={way.says!r})\ndef {name}():\n{text}\n")
            continue
        names = next((way.values[k] for k in ("devices", "streams", "ports") if way.values.get(k)), None)
        given = "switch" if way.kind == "command" else "netgen, name" if names else "netgen"
        each = f"@pytest.mark.parametrize(\"name\", {names!r})\n" if names else ""
        tests.append(f"{each}def {name}({given}):\n{text}\n" + "\n".join(_body(way)) + "\n")
    sends = next((w.values for w in ways if w.kind == "traffic" and w.values["receive"]),
                 next((w.values for w in ways if w.kind == "traffic"), None))
    imports, _, rest = assistant.helper().partition("\n\n")
    imports = "\n".join(sorted({*imports.strip().split("\n"), "import os"})) + "\n\nimport pytest"
    return (_HEAD.format(title=_quoted(plan.get("title") or "Test plan"), summary=_quoted(
                plan.get("summary") or f"{len(cases)} test cases."),
                version=f" of netgen {state.version}" if re.match(r"\d", str(state.version or "")) else "", server=server)
            + imports + "\n\n" + rest.rstrip() + "\n"
            + _FIXTURES.format(server=server, ports=_PORTS.format(send=sends["send"], receive=sends["receive"])
                               if sends else "")
            + (_LOSS if any(w.kind == "stream" for w in ways) else "")
            + "".join(f"\n\n{test}" for test in tests))


def plan_of(value: Any) -> Optional[Dict[str, Any]]:
    """The plan in a request: older clients wrap it once more"""
    while isinstance(value, dict) and isinstance(value.get("test_plan"), dict):
        value = value["test_plan"]
    return value if isinstance(value, dict) and cases_of(value) else None
