"""Answers of Netgen AI: from what this server knows (facts.py), what netgen
can do (guide.py) and a language model (model.py)."""
from __future__ import annotations

import ast
import builtins
import functools
import logging
import os
import re
import symtable
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional

from . import facts, guide, model

logger = logging.getLogger(__name__)
Row = Dict[str, Any]
Heard = Optional[Callable[[str], None]]

RULES = """You are Netgen AI, the assistant inside netgen. You help network engineers to test networks.
Rules:
- Answer the question itself first, in short plain sentences. Then steps, only if they help.
- FACTS is what netgen measures at this moment. Take names, states and numbers from it, not from a guess, and \
do not tell the user to look up what is already there. If something is not there, say that you can't see it.
- PROBLEMS THAT NETGEN SEES are measured causes. Give them and what helps.
- Never invent devices, numbers, menus, buttons, commands or API calls. Name menus and buttons exactly as NETGEN \
or the GUIDE do.
- You can't change anything yourself. Say what the user can do."""

CLOUD_BLIND = ("FACTS: not given. The user does not allow a cloud AI to see the devices and streams of this server. "
               "If a question needs them, say so: they can allow it in the settings of Netgen AI, or use the "
               "AI of the server.")


class Reply(NamedTuple):
    text: str
    model: str = ""
    source: str = "netgen"      # "local_llm", "cloud_api"; "netgen": no AI answered
    note: str = ""              # something the user has to know
    looked_at: List[str] = []   # what the answer is based on
    code: bool = False


def history(said: Any, most: int = 5000) -> List[Dict[str, str]]:
    """The last turns of a conversation as far as there is room"""
    turns, room = [], most
    for turn in reversed(said if isinstance(said, list) else []):
        role, text = (turn.get("role"), turn.get("content")) if isinstance(turn, dict) else (None, None)
        if role not in ("user", "assistant") or not isinstance(text, str) or not text.strip():
            continue
        text = text if len(text) <= 2500 else text[:2500] + " […]"
        if len(text) > room:
            break
        room -= len(text)
        turns.append({"role": role, "content": text})
    return turns[::-1]


# What netgen itself writes into an answer, see facts.measured().
_MEASURED = re.compile(r"^\s*(\*\*\S|- (Devices|Streams|With|Without|Nobody|Ports|Used|BGP|OSPF|IS-IS|DHCP|VXLAN)\b)|"
                       r"What helps:|The same problem on")
_ADDRESS = re.compile(r"\b\d{1,3}(\.\d{1,3}){3}\b|\b[0-9a-f]{1,4}(:[0-9a-f]{0,4}){2,}", re.I)


def without_names(turns: List[Dict[str, str]], state: Optional[facts.Facts]) -> List[Dict[str, str]]:
    """A conversation for a cloud AI that may not see the devices: the earlier
    answers are full of them. One that has something measured or a name goes
    as a whole, as its other sentences are about the same. Of one with only an
    address, which can be an example, that line goes. What the user typed
    stays."""
    names = {str(row.get(key) or "").lower() for rows, key in (
        (state.devices, "device_name"), (state.streams, "stream_name"), (state.ports, "name")) for row in rows} \
        if state else set()
    names = {n for n in names if len(n) > 1}

    def measured(line: str) -> bool:
        low = line.lower()
        return bool(_MEASURED.search(line)) or any(n in low for n in names)
    kept = []
    for turn in turns:
        if turn["role"] == "assistant":
            lines = turn["content"].split("\n")
            left = [] if any(map(measured, lines)) else [line for line in lines if not _ADDRESS.search(line)]
            text = "\n".join(left).strip()
            if len(left) < len(lines):
                text += "\n[What netgen measured is left out here.]"
            turn = {**turn, "content": text.strip()}
        kept.append(turn)
    return kept


def _who_answers(chosen: model.Settings, share: bool) -> str:
    if chosen.mode == "local" or not chosen.key:
        if chosen.mode == "cloud":
            return "**Now:** a cloud AI is chosen, but it has no API key, so nobody is asked."
        here = model.state(chosen)["local"]
        return " ".join(["**Now:** only the AI of this server is asked.",
                         *([f"Its model is {here['model']}.", here["runs_on"]["text"]] if here["model"] else [])]).strip()
    host = re.sub(r"^https?://|/.*$", "", chosen.base or model.OPENAI)
    return (f"**Now:** the cloud AI at {host} is asked"
            + (" first, and the AI of this server when it does not answer" if chosen.mode == "hybrid" else "")
            + f". It {'gets' if share else 'does not get'} the names, addresses and states of your devices and streams.")


def _see_where(chapters) -> List[str]:
    return [f"{c.guide}: {c.title}" for c in chapters]


def _seen(state: facts.Facts, rows: List[Row]) -> List[str]:
    if rows:
        return [f"the state of {', '.join(map(facts._name, rows))}"]
    parts = [f"{len(x)} {word}{'s' if len(x) != 1 else ''}"
             for x, word in ((state.devices, "device"), (state.streams, "stream"), (state.ports, "port")) if x]
    return [", ".join(parts) + " of this server"] if parts else []


_HOW_TO = re.compile(r"\bhow\b(?! (many|much|long))|\bwhere\b|\bcan (i|netgen|it)\b|\bsteps?\b|\bset ?up\b|\bconfigure\b|"
                     r"\bwhat (is|are|does)\b(?! (wrong|the (state|loss|rate|problem)))|\bexplain\b", re.I)
_STATE = re.compile(r"\b(which|why|what|status|state|loss|lost|lose|losing|down|up|run|running|problems?|wrong|my|now|"
                    r"how many|how much|is|are|do|does|any|summar\w+|overview)\b", re.I)
_REPAIR = re.compile(r"\b(fix|solve|repair|resolve|correct|bring|get)\b", re.I)
_NETGEN_WORK = re.compile(r"\b(netgen|streams?|traffic|tgen|loss|rfc ?2544|devices?|routers?|bgp|ospf|is-?is|vxlan|dhcp|"
                          r"evpn|rdma|dpdk|telemetry|capture|pcap|multicast|igmp|bfd|vrrp|lldp|api)\b", re.I)
_ABOUT_THE_API = re.compile(r"\b(api|curl|http|rest|json|python|scripts?|endpoints?|automate|automation|token)\b", re.I)
_METHODS = ("GET", "POST", "PUT", "DELETE")


def _calls(text: str) -> List[str]:
    """The calls of netgen that are named in a text"""
    return sorted(set(re.findall(r"(/api/[\w/.{}<>$-]*\w[}>]?)", text)))


_WANTS_CODE = re.compile(
    r"\b(write|create|generate|make|give|show|need|want|provide|build)\b.{0,60}\b(scripts?|code|programs?|functions?|"
    r"class|playbooks?)\b|\b(python|bash|shell|pytest)\s+(scripts?|code|programs?|tests?)\b", re.I | re.S)


def wants_code(question: str) -> bool:
    return bool(_WANTS_CODE.search(question)) and "```" not in question


def chat(chosen: model.Settings, question: str, before: Any, state: facts.Facts, about: Iterable[Row] = (),
         share: bool = False, knows_call: Callable[[str, str], bool] = lambda m, p: True, heard: Heard = None) -> Reply:
    """about: the devices that are selected. share: may a cloud AI see them?"""
    turns = history(before)
    if wants_code(question):
        return _code_in_chat(chosen, question, turns, state, share, knows_call, heard)
    rows = _named(state, question, about, turns)
    itself = "" if facts.spoken_of(state.devices, question) else guide.itself(question)
    if itself:
        said = f"{itself}\n\n{_who_answers(chosen, share)}"
        if heard:
            heard(said)
        return Reply(said)
    # A follow-up question ("and the other one?") is about the subject before it.
    subject = question if len(question.split()) > 6 or not turns else \
        next((t["content"] for t in reversed(turns) if t["role"] == "user"), "") + " " + question
    how_to = bool(_HOW_TO.search(question))
    # What netgen can say for sure, it says itself, and at once.
    measured = state.measured(subject, rows) if rows or _STATE.search(subject) and not how_to else ""
    # What is seen needs no guide, unless somebody asks how to do something.
    chapters = [] if measured and (not how_to or _REPAIR.search(question)) or len(subject.split()) < 3 else \
        guide.about(subject, 3000, without="" if _ABOUT_THE_API.search(subject) else "API Guide")
    knowledge = "".join(f"GUIDE, {c.guide}, {c.title}:\n{c.text}\n\n" for c in chapters)
    if measured and heard:
        heard(f"{measured}\n\n")

    # What never changes is first: the model has read it already, and is faster.
    def messages(sees: bool) -> List[Dict[str, str]]:
        if not sees:
            ask = f"{knowledge}{CLOUD_BLIND}\n\nQUESTION:\n{question}"
        elif measured:
            ask = (f"FACTS (now):\n{_short(state.text(rows, most=12), 5000)}\n\nTHE USER ALREADY SEES THIS ANSWER, WHICH "
                   f"IS MEASURED:\n{measured}\n\n{knowledge}QUESTION:\n{question}\n\nAdd at most 80 words: what this "
                   "means and what to do first. Do not repeat the list and do not add other causes.")
        else:
            ask = f"{knowledge}FACTS (now):\n{_short(state.text(rows, most=20), 6500)}\n\nQUESTION:\n{question}"
        return [{"role": "system", "content": f"{RULES}\n\nNETGEN:\n{guide.NETGEN}"},
                *(turns if sees else without_names(turns, state)),
                {"role": "user", "content": ask}]
    try:
        said = model.ask(chosen, messages(True), words=1100, warm=.15, heard=heard, cloud=messages(share))
    except model.NoAnswer as exc:
        return without_ai(state, rows, measured, chapters, exc)
    sees = said.source == "local_llm" or share
    invented = [p for p in _calls(said.text) if not any(knows_call(m, p) for m in _METHODS)]
    parts = [measured] if measured else []
    parts.append(said.text)
    if invented:
        parts.append(f"*(netgen has no call {' or '.join(invented)}: that part is wrong.)*")
    if said.cut:
        parts.append("*(The answer was cut off here. Ask to go on.)*")
    return Reply("\n\n".join(parts), said.model, said.source, said.note,
                 (_seen(state, rows) if sees or measured else []) + _see_where(chapters))


def _short(text: str, most: int) -> str:
    return text if len(text) <= most else text[:most].rsplit("\n", 1)[0] + "\n[…]"


def _named(state: facts.Facts, question: str, about: Iterable[Row], turns: List[Dict[str, str]]) -> List[Row]:
    """The devices that a question is about, with what FRR says of their BGP"""
    rows = facts.spoken_of(state.devices, question) or list(about)
    if not rows and turns:
        for turn in reversed(turns):
            rows = facts.spoken_of(state.devices, turn["content"])
            if rows:
                break
    return rows[:5]


def without_ai(state: facts.Facts, rows: List[Row], measured: str, chapters, why: Exception) -> Reply:
    """Nobody can answer. netgen still knows something."""
    measured = measured or "\n".join(facts.lines(state.problems(), 4))
    parts = [str(why)]
    if measured:
        parts.append(f"What netgen itself sees:\n\n{measured}")
    if chapters:
        parts.append("In the Help menu:\n" + "\n".join(f"- {c.guide}: {c.title}" for c in chapters))
    return Reply("\n\n".join(parts), note=str(why), looked_at=_seen(state, rows))


# ------------------------------------------------------------------- code

HELPER_CALLS = """Netgen(server, token="")      server like "http://tgen-1:5050"
.ports() -> {name: {"status": "up"|"down", "speed", "mac_address", "mtu"}}
.streams() -> list of rows: {"stream_id", "stream_name", "status": "Running"|"Stopped", "interface", "tx_count", \
"rx_count", "tx_rate" and "rx_rate" in packets per second}
.start(send, receive, pps=1000, seconds=10, size=512, vlan=None, source="198.18.0.1", destination="198.18.0.2", \
destination_mac=None, receive_on=None, name="…") -> stream. send and receive are names of ports. It ends by itself.
.wait(stream) -> {"sent", "received", "lost", "loss_percent", "receiver_too_slow", "trouble"}. "lost" is None if unknown.
.stop(stream)
.add_router(port, address, gateway, vlan=None, bgp=None, ospf_area=None, name="…") -> router. address like \
"192.0.2.10/24". bgp is (own AS, AS of the gateway): the gateway is its BGP neighbor
.wait_for(router, "bgp"|"ospf"|"isis", seconds=90) -> True when it has a neighbor, else False
.remove_router(router)
.call(method, path, body=None) -> the answer of any call of the API as Python objects
NetgenError: raised with the reason when something fails"""

# Small models follow an example better than a description.
EXAMPLES = """
Example 1, "send for 10 seconds, fail when packets are lost":
```python
import argparse
import sys

parser = argparse.ArgumentParser(description="Send packets and print the loss.")
parser.add_argument("server", help="for example http://tgen-1:5050")
parser.add_argument("--send", default="ens1f0")
parser.add_argument("--receive", default="ens1f1")
parser.add_argument("--pps", type=int, default=1000)
asked = parser.parse_args()

netgen = Netgen(asked.server)
stream = netgen.start(asked.send, asked.receive, pps=asked.pps, seconds=10, vlan=100)
result = netgen.wait(stream)
if result["lost"] is None:
    sys.exit("The loss is not known: %s" % result["trouble"])
print("sent %(sent)d, received %(received)d, loss %(loss_percent)s %%" % result)
sys.exit(1 if result["lost"] else 0)
```
Example 2, "a router with BGP, wait until it is up, then remove it":
```python
import sys

netgen = Netgen(sys.argv[1])
router = netgen.add_router("ens1f0", "192.0.2.10/24", "192.0.2.1", vlan=100, bgp=(65001, 65100))
try:
    print("BGP is up" if netgen.wait_for(router, "bgp") else "BGP is still down after 90 seconds")
finally:
    netgen.remove_router(router)
```
Example 3, "show the streams that run":
```python
import sys

netgen = Netgen(sys.argv[1])
for row in netgen.streams():
    if row["status"] == "Running":
        print("%s on %s: %.0f packets/s, sent %d, received %d" % (
            row["stream_name"], row["interface"], row["tx_rate"], row["tx_count"], row["rx_count"]))
```"""

KINDS = {
    "function": "Write one function with parameters, a docstring and a return value, and a short example that calls it.",
    "class": "Write one class with a docstring, and a short example that uses it.",
    "script": "Write a program that is started from the command line. Only the address of the server is an argument.",
    "configuration": "Write only the configuration.",
    "template": "Write a template with clear places to fill in.",
}
_IN_THE_CLASS = ("Start with Python", "Device lifecycle", "Stream control", "Control-plane", "Endpoint summary",
                 "Common stream", "Polling pattern", "Common gotchas")
_LINE = "# " + "-" * 24
_MINE = f"{_LINE} the part for this task {_LINE[2:]}"


@functools.lru_cache(maxsize=1)
def helper() -> str:
    """The class Netgen of the example script, which is tested. The model
    writes only what comes after it."""
    path = os.path.join(os.path.dirname(__file__), "..", "..", "resources", "examples", "netgen_example.py")
    with open(path, encoding="utf-8") as file:
        text = file.read()
    tree = ast.parse(text)
    lines = text.split("\n")
    imports = "\n".join(lines[n.lineno - 1] for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))
                        if "argparse" not in lines[n.lineno - 1] and "import sys" != lines[n.lineno - 1])
    classes = ["\n".join(lines[n.lineno - 1:n.end_lineno]) for n in tree.body if isinstance(n, ast.ClassDef)]
    return imports + "\n\n\n" + "\n\n\n".join(classes)


@functools.lru_cache(maxsize=1)
def _methods() -> Dict[str, List[str]]:
    """{method of the class Netgen: its arguments}"""
    return {n.name: [a.arg for a in n.args.args[1:]] for c in ast.walk(ast.parse(helper()))
            if isinstance(c, ast.ClassDef) and c.name == "Netgen" for n in c.body if isinstance(n, ast.FunctionDef)}


class Code(NamedTuple):
    code: str
    model: str
    source: str
    note: str
    wrong: List[str]            # what a check found that the model could not correct
    looked_at: List[str]


def code(chosen: model.Settings, task: str, language: str = "python", kind: str = "", more: str = "",
         state: Optional[facts.Facts] = None, share: bool = False, turns: Iterable[Dict[str, str]] = (),
         knows_call: Callable[[str, str], bool] = lambda m, p: True, heard: Heard = None, library: str = "") -> Code:
    """Raises model.NoAnswer when nobody can write it. With a library (netmiko,
    napalm) the code talks to a switch and not to netgen."""
    python = language.lower() in ("python", "pytest")
    chapters = guide.about(task, 3500, only="API Guide") if _NETGEN_WORK.search(task) and not library else []
    if python:      # the class does these, and two ways confuse a small model
        chapters = [c for c in chapters if not c.title.startswith(_IN_THE_CLASS)]
    system = (f"You write {language} for network engineers. Answer with one code block and nothing else: no "
              f"explanation before or after it. Complete and as short as possible, comments only where they help. Write "
              f"the values of the task (ports, addresses, VLANs, AS numbers) directly and unchanged into the code.\n"
              f"{KINDS.get(kind.lower(), '')}")
    if library:
        system += (f"\n\nUse the Python library {library}. The address, the user and the password of the device come "
                   "from the command line and from getpass, never from the code.")
    else:
        system += f"\n\nWhat netgen is:\n{guide.NETGEN}"
    if python and not library:
        system += ("\n\nIf the task needs a netgen server, use this tested class. It is already there: do not write or "
                   f"import it.\n{HELPER_CALLS}\n{EXAMPLES}\n\nOnly the standard library is there. If the task "
                   "has nothing to do with netgen, do not use the class.")
    if chapters:
        system += "\n\nFor .call() and other languages, use only calls of this guide:" + "".join(
            f"\n\n{c.title}:\n{c.text}" for c in chapters)

    def messages(sees: bool) -> List[Dict[str, str]]:
        ports = ", ".join(str(p.get("name")) for p in state.ports if p.get("operstate") == "up")[:400] if state else ""
        return [{"role": "system", "content": system + (f"\n\nPorts of the server that are up: {ports}"
                                                        if ports and sees else "")},
                *(turns if sees else without_names(list(turns), state)),
                {"role": "user", "content": task + (f"\n\n{more}" if more else "")}]
    here, there = messages(True), messages(share)
    said = model.ask(chosen, here, words=1800, warm=.1, cloud=there, heard=heard)
    text = only_code(said.text)
    wrong = check(text, python, knows_call)
    if wrong:
        # Once more, with what is wrong. The better one of the two is kept.
        again = [{"role": "assistant", "content": f"```\n{text}\n```"}, {"role": "user", "content":
                 "Correct this and answer with the whole code again:\n- " + "\n- ".join(wrong)}]
        try:
            second = model.ask(chosen, here + again, words=1800, warm=.1, cloud=there + again)
            better = only_code(second.text)
            still = check(better, python, knows_call)
            if len(still) < len(wrong):
                text, wrong, said = better, still, second
        except model.NoAnswer:
            pass
    if python and re.search(r"\bNetgen(Error)?\b", text):
        text = _with_helper(text)
    wrong = [w.partition(" Remove it, or")[0] for w in wrong]           # the rest was for the model
    return Code(text.strip() + "\n", said.model, said.source, said.note, wrong, _see_where(chapters))


def only_code(text: str) -> str:
    """The code of an answer, without the words around it"""
    blocks = re.findall(r"```[\w+-]*[ \t]*\n(.*?)(?:\n```|\Z)", text, re.S)
    return max(blocks, key=len).strip("\n") if blocks else text.strip()


def _with_helper(text: str) -> str:
    text = re.sub(r"^\s*(from\s+\w*netgen\w*\s+import .*|import\s+netgen\w*.*)\n?", "", text, flags=re.M)
    bang = "#!/usr/bin/env python3\n"
    text = text.removeprefix("#!/usr/bin/env python3").removeprefix("#!/usr/bin/python3").lstrip("\n")
    return f"{bang}{helper()}\n\n\n{_MINE}\n\n{text}"


def check(text: str, python: bool, knows_call: Callable[[str, str], bool]) -> List[str]:
    """What is surely wrong in code, in words for the one who corrects it"""
    wrong = []
    if python:
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            return [f"Line {exc.lineno} is not valid Python: {exc.msg}."]
        ours, methods = {"netgen"}, _methods()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and \
                    getattr(node.value.func, "id", "") == "Netgen":
                ours |= {t.id for t in node.targets if isinstance(t, ast.Name)}
        if "Netgen(" in text:
            bad = sorted({n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and
                          isinstance(n.value, ast.Name) and n.value.id in ours} - set(methods) - {"server", "token"})
            wrong += [f"Netgen has no .{name}()." for name in bad]
            for node in ast.walk(tree):
                name = node.func.attr if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) else ""
                if name in methods and getattr(node.func.value, "id", "") in ours:
                    odd = [k.arg for k in node.keywords if k.arg and k.arg not in methods[name]]
                    if odd or len(node.args) > len(methods[name]):
                        wrong.append(f".{name}() has no argument {', '.join(odd) or 'more'}. It has only: "
                                     f"{', '.join(methods[name])}.")
            if re.search(r"^class Netgen\b", text, re.M):
                wrong.append("Do not write the class Netgen, it is already there.")
            if re.search(r"^\s*(import|from)\s+scapy", text, re.M):
                wrong.append("Do not use scapy: netgen sends and counts the packets.")
            if re.search(r"\.(status_code|json\(\)|raise_for_status)", text) and "requests" not in text:
                wrong.append("The methods of Netgen return Python objects and raise NetgenError: no .status_code, "
                             ".json() or .text.")
            if re.search(r"add_router\(", text) and re.search(r"/api/device/(start|apply)\b", text):
                wrong.append("add_router() creates and starts the router. No other call is needed.")
            if re.search(r"\.call\([^()]*json\.dumps", text):
                wrong.append("The body of .call() is a Python object, without json.dumps.")
        if "requests." in text and "/api/" in text:
            wrong.append("Do not use requests for a netgen server. Use the class Netgen: netgen = Netgen(server), "
                         "then netgen.streams(), netgen.ports(), netgen.start(...) or netgen.call(method, path).")
        wrong += [f"The module {name} is not there. Use the standard library." for name in _imports(tree)]
        wrong += [f"{name} is used, but not defined or imported." for name in _unknown(text)]
    calls = set(_calls(text)) | set(re.findall(r"""\.call\(\s*["'][A-Z]+["'],\s*f?["'](/[^"']*)""", text) if python else ())
    instead = " Remove it, or use a method of the class Netgen: " + ", ".join(
        f".{m}()" for m in _methods() if m[0] != "_") + "." if python else ""
    wrong += [f"netgen has no call {p}.{instead}" for p in sorted(calls) if not any(knows_call(m, p) for m in _METHODS)]
    return wrong


def _unknown(text: str) -> List[str]:
    """Names that nothing in the code makes. The part before the code of the
    model has the class Netgen and its imports."""
    top = symtable.symtable(text, "code", "exec")
    have = {s.get_name() for s in top.get_symbols() if s.is_assigned() or s.is_imported() or s.is_namespace()}
    if "Netgen" in text and "class Netgen" not in text:
        ours = symtable.symtable(helper(), "helper", "exec").get_symbols()
        have |= {s.get_name() for s in ours if s.is_assigned() or s.is_imported() or s.is_namespace()}
    have |= set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__annotations__"}
    if any(isinstance(n, ast.ImportFrom) and n.names[0].name == "*" for n in ast.walk(ast.parse(text))):
        return []
    found: List[str] = []

    def made(table) -> None:
        for child in table.get_children():
            have.update(s.get_name() for s in child.get_symbols() if s.is_declared_global() and s.is_assigned())
            made(child)
    made(top)

    def look(table) -> None:
        for s in table.get_symbols():
            if s.is_referenced() and (table is top or s.is_global()) and s.get_name() not in have | set(found):
                if table is not top or not (s.is_assigned() or s.is_imported() or s.is_namespace()):
                    found.append(s.get_name())
        for child in table.get_children():
            look(child)
    look(top)
    return found


def _imports(tree: ast.AST) -> List[str]:
    import sys
    names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and not n.level}
    # Those that people who ask for them have.
    fine = set(sys.stdlib_module_names) | {"", "requests", "pytest", "yaml", "netmiko", "paramiko", "scapy", "jnpr",
                                           "ncclient", "napalm", "pandas", "numpy", "matplotlib", "netgen_example",
                                           "nornir", "jinja2", "textfsm", "pexpect", "rich", "click", "httpx"}
    return sorted(names - fine)


def _code_in_chat(chosen, question, turns, state, share, knows_call, heard) -> Reply:
    try:
        made = code(chosen, question, state=state, share=share, turns=turns, knows_call=knows_call,
                    language="bash" if re.search(r"\b(bash|shell|curl)\b", question, re.I) else "python")
    except model.NoAnswer as exc:
        return without_ai(state, [], "", guide.about(question, 3500, only="API Guide"), exc)
    language = "bash" if re.search(r"\b(bash|shell|curl)\b", question, re.I) else "python"
    parts = [f"```{language}\n{made.code}```"]
    if _MINE in made.code:
        parts.insert(0, "The first part is netgen's own helper class, it needs nothing else to be installed. "
                        "Your task starts at the line *the part for this task*.")
    if made.wrong:
        parts.append("**Check this before you use it:**\n" + "\n".join(f"- {w}" for w in made.wrong))
    text = "\n\n".join(parts)
    if heard:
        heard(text)
    return Reply(text, made.model, made.source, made.note, made.looked_at, code=True)


# ---------------------------------------------------------------- a diagnosis

def explain(chosen: model.Settings, row: Row, found: List[facts.Finding], symptoms: str, state: facts.Facts,
            share: bool) -> model.Answer:
    """The findings of netgen in the words of the model, with what to do.
    Raises model.NoAnswer."""
    text = state.text([row], most=6)
    causes = "\n".join(f"- {f.what} What helps: {' '.join(f.do)}" for f in found) or "- none"
    asked = (f"Device: {facts.line(row)}\n\nWhat netgen measured, the surest cause first:\n{causes}\n\n"
             f"What the user says: {symptoms.strip() or 'nothing'}")
    task = ("Explain in at most 120 words what is wrong with this device and what to do first. Start with the cause. "
            "Use only what is given here. If nothing is wrong, say so and say what the user could look at.")

    def messages(sees):
        return [{"role": "system", "content": RULES + (f"\n\nFACTS (now):\n{_short(text, 5000)}" if sees else "")},
                {"role": "user", "content": f"{asked}\n\n{task}" if sees else
                 f"A device of a network test tool has a problem. The user says: {symptoms or 'nothing'}. {CLOUD_BLIND}"}]
    return model.ask(chosen, messages(True), words=350, warm=.2, cloud=messages(share))
