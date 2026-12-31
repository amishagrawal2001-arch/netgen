"""What the calls /api/ai/* of Netgen AI do. The routes, with the login that
each of them needs, are in run_tgen_server.py; the work is in utils/ai."""
from __future__ import annotations

import ipaddress
import itertools
import json
import logging
import queue
import re
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from typing import Any, Callable, Dict, Iterable, List, Optional

from flask import Response, current_app, jsonify, request
from werkzeug.exceptions import HTTPException
from werkzeug.routing import RequestRedirect

from utils.ai import assistant, checks, code_work, facts, measured, model, pytest_device_runner, test_plans

logger = logging.getLogger(__name__)

LONGEST_MESSAGE = 10_000        # characters that the model still reads

_key: Callable[[], Optional[str]] = lambda: ""
_base: Callable[[], Optional[str]] = lambda: ""
_devices: Callable[[], Iterable[dict]] = list
_streams: Callable[[], Iterable[dict]] = list
_ports: Callable[[], Iterable[dict]] = list
_version = ""
_cases: Any = None              # the ConfigKnowledgeBase, None without one


def configure(*, key, base, devices, streams, ports, version, cases=None) -> None:
    global _key, _base, _devices, _streams, _ports, _version, _cases
    _key, _base, _devices, _streams, _ports = key, base, devices, streams, ports
    _version, _cases = version, cases


class Wrong(Exception):
    """The request can't be used. The text says why."""


def answered(fn):
    """Every failure is an answer with a reason, never a page with an error."""
    @wraps(fn)
    def told(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Wrong as exc:
            return jsonify({"error": str(exc)}), 400
        except model.NoAnswer as exc:
            return jsonify({"error": str(exc), "code": "NO_AI" if exc.nobody else "NO_ANSWER"}), 503
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("[AI] %s failed", request.path)
            return jsonify({"error": f"That did not work: {exc}"}), 500
    return told


def body(needed: bool = True) -> Dict[str, Any]:
    said = request.get_json(silent=True)
    if said is None and not needed:
        return {}
    if not isinstance(said, dict):
        raise Wrong("The request has no JSON object.")
    return said


def text_of(said: Dict[str, Any], *names: str, longest: int = 0) -> str:
    """The first of these fields that holds something. Of a text that is too
    long, the middle is left out."""
    text = next((said[n].strip() for n in names if isinstance(said.get(n), str) and said[n].strip()), "")
    if longest and len(text) > longest:
        half = longest // 2
        text = f"{text[:half]}\n[… {len(text) - 2 * half} characters are left out here …]\n{text[-half:]}"
    return text


def chosen(said: Dict[str, Any]) -> model.Settings:
    return model.settings(said, _key() or "", _base() or "")


def state() -> facts.Facts:
    """Now. What can't be read is missing, the rest is still useful."""
    def read(what, name) -> List[dict]:
        try:
            return [dict(row) for row in what() or ()]
        except Exception as exc:  # noqa: BLE001
            logger.warning("[AI] the %s can't be read: %s", name, exc)
            return []
    return facts.Facts(_version, read(_devices, "devices"), read(_streams, "streams"), read(_ports, "ports"))


def knows_call(method: str, path: str) -> bool:
    """Has netgen this call?"""
    return _knows(current_app.url_map.bind("localhost"), method, path)


def _knows(rules, method: str, path: str) -> bool:
    # Places like {id}, <name> or $ID are filled first.
    path = re.sub(r"\{[^}]*\}|<[^>]*>|\$\{?\w+\}?", "x", path.split("?")[0]).rstrip(".,/")
    try:
        rules.match(path, method)
        return True
    except RequestRedirect:
        return True
    except HTTPException:
        return False


# ------------------------------------------------------------------- calls

@answered
def status():
    """Who would answer, for the settings that the client asks with"""
    mine = chosen(dict(request.args))
    now = model.state(mine)
    here, cloud = now["local"], now["cloud"]
    if mine.mode == "cloud" and not cloud["key"]:
        text = "A cloud AI is chosen, but there is no API key yet."
    elif not now["answers"] and not here["running"]:
        text = "This server has no AI yet, so nobody answers here."
    elif not now["answers"]:
        text = "The AI of this server has no language model yet."
    elif cloud["key"] and mine.mode != "local":
        host = re.sub(r"^https?://|/.*$", "", cloud["address"])
        text = f"The cloud AI ({host}) answers, model {cloud['model'] or 'of its choice'}."
    else:
        text = f"The AI of this server answers, model {here['model']}. {here['runs_on']['text']}".strip()
    return jsonify({**now, "text": text, "version": _version}), 200


@answered
def chat():
    said = body()
    question = text_of(said, "message", longest=LONGEST_MESSAGE)
    if not question:
        raise Wrong("Message is required")
    context = said.get("context") if isinstance(said.get("context"), dict) else {}
    now = state()
    wanted = said.get("devices") or [context.get("device_id")]
    about = [row for w in (wanted if isinstance(wanted, list) else [wanted])[:5]
             if (row := facts.find(now.devices, w))]
    mine, rules = chosen(said), current_app.url_map.bind("localhost")
    started = time.monotonic()

    def ask(heard=None) -> Dict[str, Any]:
        reply = assistant.chat(
            mine, question, said.get("history"), now, about, share=said.get("cloud_sees_devices") is True,
            knows_call=lambda m, p: _knows(rules, m, p), heard=heard)
        logger.info("[AI] chat: %s (%s) answered in %.0f s", reply.model or "nobody", reply.source,
                    time.monotonic() - started)
        return {"response": reply.text, "model": reply.model or "none", "source": reply.source,
                "note": reply.note, "looked_at": reply.looked_at, "code": reply.code,
                "answered": reply.source != "netgen",
                "runs_on": model.runs_on(mine.ollama_url, reply.model) if reply.source == "local_llm" else None}
    if said.get("stream") is True:
        return Response(_as_it_comes(ask), mimetype="application/x-ndjson",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return jsonify(ask()), 200


class _Gone(Exception):
    """Who asked has closed the connection."""


def _as_it_comes(ask):
    """Lines of JSON: {"text": a piece} …, then the whole answer with
    "done": true. An empty line now and then shows that it still works."""
    pieces: "queue.Queue" = queue.Queue()
    gone = threading.Event()

    def heard(text):
        if gone.is_set():
            raise _Gone         # ends the question to the model too
        pieces.put({"text": text})

    def work():
        try:
            pieces.put({**ask(heard), "done": True})
        except _Gone:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.exception("[AI] chat failed")
            pieces.put({"error": f"That did not work: {exc}", "done": True})
    threading.Thread(target=work, daemon=True, name="ai-chat").start()
    try:
        while True:
            try:
                piece = pieces.get(timeout=5)
            except queue.Empty:
                yield "\n"
                continue
            yield json.dumps(piece) + "\n"
            if piece.get("done"):
                return
    finally:
        gone.set()


@answered
def troubleshoot(of_a_real_device: Callable[[str, dict, Any], dict]):
    """of_a_real_device: the diagnosis of a switch that netgen does not run."""
    said = body()
    if isinstance(said.get("issue"), dict):     # the form of /api/ai/troubleshoot/unified
        said = {**said["issue"], **said}
    wanted = text_of(said, "device_id", "device")
    if not wanted:
        raise Wrong("device_id is required")
    now = state()
    row = facts.find(now.devices, wanted)
    if row is None:
        names = ", ".join(facts._name(d) for d in now.devices[:10])
        return jsonify({"error": f"This server has no device {wanted}." + (
            f" It has: {names}." if names else " It has no devices yet.")}), 404
    symptoms = said.get("symptoms") if isinstance(said.get("symptoms"), dict) else {}
    if not facts._ours(row):
        return jsonify(of_a_real_device(row["device_id"], symptoms, said.get("current_config"))), 200
    words = text_of(symptoms, "description", longest=2000) or ", ".join(
        k.replace("_", " ") for k, v in symptoms.items() if v)
    peers = facts.bgp_peers(row["device_id"], facts._name(row)) if facts._dict(row.get("bgp_config")) else {}
    found = facts.of_device(row, now.devices, now.ports, peers)
    streams = [s for s in now.streams if s.get("status") == "Running" and s.get("interface") == row.get("interface")]
    found += [f for s in streams for f in facts.of_stream(s, now.ports)]
    result = {
        "device_id": row["device_id"], "device_name": facts._name(row), "state": facts.line(row),
        "diagnosis": "Problem found" if found else "No problem found",
        "root_cause": found[0].what if found else
        f"netgen sees nothing wrong with {facts._name(row)}. {facts.line(row)}.",
        "solutions": found[0].do if found else [],
        "confidence": found[0].sure if found else 0.0,
        "more": [{"what": f.what, "do": f.do, "confidence": f.sure} for f in found[1:6]],
        "source": "netgen", "explanation": "", "note": "", "solved_before": _solved_before(row)}
    if said.get("explain", True):
        try:
            answer = assistant.explain(chosen(said), row, found, words, now, said.get("cloud_sees_devices") is True)
            result.update(explanation=answer.text, model=answer.model, note=answer.note)
        except model.NoAnswer as exc:
            result["note"] = str(exc)
    return jsonify(result), 200


def _solved_before(row) -> List[Dict[str, str]]:
    """What helped this device before, as people have written it down"""
    if _cases is None:
        return []
    try:
        return _cases.solved_for(row["device_id"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("[AI] the solved cases can't be read: %s", exc)
        return []


@answered
def solved(keep: Callable[[str, dict, str, str], None]):
    """A case that somebody has solved, for the next time. keep: gets the
    device, the symptoms, the cause and the solution"""
    said = body()
    device, solution = text_of(said, "device_id"), text_of(said, "solution", longest=4000)
    if not device or not solution:
        raise Wrong("device_id and solution are required")
    symptoms = said.get("symptoms") if isinstance(said.get("symptoms"), dict) else {}
    keep(device, symptoms, text_of(said, "root_cause", longest=2000) or solution, solution)
    return jsonify({"status": "success", "message": "Saved. It is shown when this device has a problem again."}), 200


@answered
def generate_code():
    said = body()
    task = text_of(said, "prompt", longest=LONGEST_MESSAGE)
    if not task:
        raise Wrong("prompt is required")
    more = []
    if said.get("context"):
        more.append("Context: " + (said["context"] if isinstance(said["context"], str)
                                   else json.dumps(said["context"], indent=1, default=str))[:3000])
    wishes = said.get("requirements")
    if wishes:
        more.append("Requirements:\n" + "\n".join(f"- {w}" for w in (wishes if isinstance(wishes, list) else [wishes])))
    made = assistant.code(
        chosen(said), task, str(said.get("language") or "python"), str(said.get("code_type") or ""), "\n\n".join(more),
        state(), share=said.get("cloud_sees_devices") is True, knows_call=knows_call)
    return jsonify({"code": made.code, "model": made.model, "source": made.source, "note": made.note,
                    "problems": made.wrong, "looked_at": made.looked_at}), 200


# ------------------------------------------------------------ plans and tests

def _here() -> str:
    """This server as a program on it reaches it"""
    host = request.environ.get("SERVER_NAME") or ""
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    port = request.environ.get("SERVER_PORT") or "5050"
    return f"{request.scheme}://{f'[{host}]' if ':' in host else host}:{port}"


def _plan(said: Dict[str, Any], spec: Any) -> Dict[str, Any]:
    if not test_plans.requirements(spec):
        raise Wrong("functional_spec is required: say what has to work, one requirement per line.")
    made = test_plans.make(chosen(said), spec, state(), share=said.get("cloud_sees_devices") is True)
    return {"test_plan": made.data, "model": made.model or "none", "source": made.source, "note": made.note}


@answered
def plan():
    said = body()
    return jsonify(_plan(said, said.get("functional_spec"))), 200


@answered
def plan_from_words():
    """The request is one text, as an assistant gets it"""
    said = body()
    words = text_of(said, "message", longest=LONGEST_MESSAGE)
    if not words:
        raise Wrong("message is required")
    made = _plan(said, {"title": words.split("\n")[0][:80], "description": words})
    return jsonify({**made, "response": test_plans.document(made["test_plan"]), "steps": [], "iterations": 1,
                    "state": "completed"}), 200


@answered
def plan_as_document():
    said = body()
    made = test_plans.plan_of(said.get("test_plan"))
    if made is None:
        made = _plan(said, said.get("functional_spec"))["test_plan"]
    return jsonify({"document": test_plans.document(made), "format": "markdown", "test_plan": made}), 200


def _script(said: Dict[str, Any], made: Dict[str, Any]) -> Dict[str, Any]:
    text = test_plans.pytest_of(made, state(), request.host_url.rstrip("/"))
    return {"pytest_script": text, "format": "python", "framework": "pytest",
            "by_hand": sum("@pytest.mark.skip(" in line for line in text.split("\n"))}


@answered
def plan_as_pytest():
    said = body()
    made = test_plans.plan_of(said.get("test_plan"))
    if made is None:
        raise Wrong("test_plan is required, with at least one test case")
    return jsonify(_script(said, made)), 200


@answered
def pytest_from_words():
    """Straight from the requirements: no AI is needed for it"""
    said = body()
    spec = said.get("functional_spec") or said.get("test_requirements")
    if not test_plans.requirements(spec):
        raise Wrong("functional_spec is required: say what has to work, one requirement per line.")
    made = test_plans.make(model.Settings(mode="local", ollama_url="http://127.0.0.1:9"), spec, state()).data
    return jsonify({**_script(said, made), "test_plan": made}), 200


def for_scripts() -> Dict[str, str]:
    """The environment of a script that this server runs"""
    login = request.headers.get("Authorization", "")
    return pytest_device_runner.environment(_here(), login[7:].strip() if login.startswith("Bearer ") else "")


@answered
def run_tests(of_type: bool = False):
    """A pytest script on this server, for its devices or for switches"""
    said = body()
    script = said.get("pytest_script")
    if not isinstance(script, str) or not script.strip():
        raise Wrong("pytest_script is required")
    config = said.get("test_config") if isinstance(said.get("test_config"), dict) else {}
    rows = state().devices
    wanted = said.get("device_ids") or []
    if of_type:
        kind = str(said.get("device_type") or "").strip().lower()
        if not kind:
            raise Wrong("device_type is required")
        wanted = [r["device_id"] for r in rows if str(r.get("device_type") or "").lower() == kind]
        if not wanted:
            kinds = sorted({str(r.get("device_type") or "frr_container") for r in rows})
            raise Wrong(f"This server has no device of the type {kind}." + (
                f" It has: {', '.join(kinds)}." if kinds else " It has no devices yet."))
    if not isinstance(wanted, list):
        raise Wrong("device_ids has to be a list")
    login = request.headers.get("Authorization", "")
    done = pytest_device_runner.run_for(
        script, pytest_device_runner.targets(wanted, rows, config.get("device_credentials")), _here(),
        login[7:].strip() if login.startswith("Bearer ") else "", config)
    return jsonify(done), 200


# ------------------------------------------------------------- work on code

@answered
def code_job(job: str, field: str = "code", how: str = "", fallback: str = ""):
    """field: the name that the answer has in the reply. how: the field of the
    request that says in which way, fallback: when it says nothing."""
    said = body()
    code = text_of(said, "code", longest=3 * LONGEST_MESSAGE)
    if not code:
        raise Wrong("code is required")
    text = f"```\n{code}\n```"
    if job == "refactor":
        text += "\n\nWhat to improve: " + (text_of(said, "refactoring_request", longest=2000) or "make it easier to read")
    if job == "fix" and text_of(said, "error_message"):
        text += "\n\nThe error:\n" + text_of(said, "error_message", longest=4000)
    options = said.get("options") if isinstance(said.get("options"), dict) else {}
    way = str(said.get(how) or options.get(how) or fallback) if how else ""
    done = code_work.do(chosen(said), job, text, way)
    answer = {field: done.text, "model": done.model, "source": done.source, "note": done.note}
    if field == "tests":        # a list since the first version
        answer.update(tests=[done.text], count=len(re.findall(r"^\s*(?:async )?def test_", done.text, re.M)))
    if field == "suite":
        answer["type"] = "unit"
    return jsonify(answer), 200


@answered
def integration_tests():
    said = body()
    parts = said.get("components")
    if not isinstance(parts, list) or not parts:
        raise Wrong("components is required")
    done = code_work.do(chosen(said), "test", "Test how these parts work together:\n" + json.dumps(
        parts, indent=1, default=str)[:LONGEST_MESSAGE], str(said.get("framework") or "pytest"))
    return jsonify({"tests": [done.text], "count": len(re.findall(r"^\s*def test_", done.text, re.M)),
                    "model": done.model, "note": done.note}), 200


@answered
def tested_names():
    said = body()
    code, tests = text_of(said, "code"), said.get("tests")
    if not code:
        raise Wrong("code is required")
    try:
        return jsonify(code_work.named_in_tests(code, tests if isinstance(tests, list) else [tests or ""])), 200
    except ValueError as exc:
        raise Wrong(str(exc)) from None


def _lines(wishes: Any) -> str:
    """An object as lines: a small model answers JSON with JSON"""
    if not isinstance(wishes, dict):
        return json.dumps(wishes, default=str)
    return "\n".join("- %s: %s" % (str(name).replace("_", " "), value if isinstance(value, (str, int, float)) else
                                   json.dumps(value, default=str))
                     for name, value in wishes.items() if value not in (None, "", [], {}))


@answered
def network_script():
    """A script from a description, as an object with wishes"""
    said = body()
    wishes = said.get("requirements") if isinstance(said.get("requirements"), dict) else {}
    task = text_of(wishes, "description", longest=LONGEST_MESSAGE)
    if not task:
        raise Wrong("requirements.description is required")
    library = str(wishes.get("library") or "")
    rest = _lines({k: v for k, v in wishes.items() if k not in ("description", "library")})[:3000]
    made = assistant.code(chosen(said), task, "python", "" if library else "script", rest, state(),
                          share=said.get("cloud_sees_devices") is True, knows_call=knows_call, library=library)
    return jsonify({"script": made.code, "library": library, "model": made.model, "note": made.note,
                    "problems": made.wrong}), 200


@answered
def switch_config():
    said = body()
    vendor, wishes = text_of(said, "vendor") or "juniper", said.get("requirements")
    if not wishes:
        raise Wrong("requirements is required: say what the configuration has to do.")
    done = code_work.do(chosen(said), "config", "The configuration has to do this:\n" + (
        wishes if isinstance(wishes, str) else _lines(wishes))[:LONGEST_MESSAGE], vendor)
    return jsonify({"config": done.text, "vendor": vendor, "model": done.model,
                    "note": done.note or "Written by an AI: check it before you use it."}), 200


@answered
def analyze_code(only: str = ""):
    """What rules find in Python code. No AI is asked."""
    from utils.ai.code_analyzer import CodeAnalyzer
    said = body()
    code, language = text_of(said, "code"), str(said.get("language") or "python").lower()
    if not code:
        raise Wrong("code is required")
    if language != "python":
        raise Wrong(f"Only Python can be analyzed, not {language}.")
    found = CodeAnalyzer().analyze(code)
    if found.get("error"):
        raise Wrong(str(found["error"]))
    if only == "vulnerabilities":
        return jsonify({"vulnerabilities": found.get("security_issues") or []}), 200
    if only == "suggestions":
        return jsonify({"suggestions": [i["suggestion"] for i in found.get("performance_issues") or ()
                                        if i.get("suggestion")]}), 200
    return jsonify(found), 200


# ------------------------------------------------------------ other problems

@answered
def troubleshoot_other(domain: str = ""):
    """An error that is not about a device: in code, on a server, between two
    programs"""
    said = body()
    domain = domain or str(said.get("domain") or "network").lower()
    if domain not in ("code", "system", "integration"):
        raise Wrong(f"Unsupported domain: {domain}. For a device: POST /api/ai/troubleshoot.")
    issue = said.get("issue")
    text = issue if isinstance(issue, str) else "\n\n".join(
        f"{name.replace('_', ' ')}:\n{value if isinstance(value, str) else json.dumps(value, default=str)}"
        for name, value in issue.items() if value) if isinstance(issue, dict) else ""
    if not text.strip():
        raise Wrong("issue is required: say what happens, best with the error message.")
    kind = {"code": "code", "system": "a Linux server", "integration": "the connection of two programs"}[domain]
    found = code_work.cause(chosen(said), f"The problem is about {kind}.\n\n{text[:LONGEST_MESSAGE]}")
    return jsonify({**found, "domain": domain}), 200


@answered
def config_fix(of_the_device: Callable[[str], Any]):
    """What to change in the configuration of a device"""
    said = body()
    device, issue = text_of(said, "device_id"), text_of(said, "issue", longest=4000)
    if not device or not issue:
        raise Wrong("device_id and issue are required")
    config, own = said.get("current_config"), True
    if not config:
        config, own = of_the_device(device), False
    if not config:
        return jsonify({"error": f"netgen has no configuration of {device}. Send it as current_config."}), 404
    mine = chosen(said)
    if not own and said.get("cloud_sees_devices") is not True and mine.mode != "local":
        mine = mine._replace(mode="local")      # it was not sent by the user, so it stays here
    text = {"type": "string"}
    some = {"type": "array", "items": text}
    done = model.ask(mine, [
        {"role": "system", "content": "You correct configurations of network devices. Use the syntax of the configuration "
         "that you see, and only names and addresses that are in it. changes: what to change, in words. commands: "
         "the commands for it, in order. explanation: one or two sentences, why this helps."},
        {"role": "user", "content": f"The problem: {issue}\n\nThe configuration:\n" + (
            config if isinstance(config, str) else json.dumps(config, indent=1, default=str))[:3 * LONGEST_MESSAGE]}],
        shape={"type": "object", "additionalProperties": False, "required": ["changes", "commands", "explanation"],
               "properties": {"changes": some, "commands": some, "explanation": text}}, words=1200, warm=.1)
    return jsonify({**model.json_of(done), "model": done.model, "note": done.note or
                    "Written by an AI: check the commands before you use them."}), 200


# ------------------------------------------------------- numbers and devices

def _device(now: facts.Facts, wanted: Any) -> Optional[dict]:
    """None when nobody asked for one"""
    if not wanted:
        return None
    row = facts.find(now.devices, wanted)
    if row is None:
        raise Wrong(f"This server has no device {wanted}.")
    return row


@answered
def performance():
    said, now = body(needed=False), state()
    return jsonify(measured.performance(now, _device(now, said.get("device_id")))), 200


@answered
def traffic():
    said, now = body(needed=False), state()
    wishes = said.get("filters") if isinstance(said.get("filters"), dict) else {}
    _device(now, wishes.get("device_id"))
    return jsonify(measured.traffic(now, wishes)), 200


@answered
def protocol(name: str):
    found = measured.protocol(state(), name)
    if found is None:
        raise Wrong(f"netgen has no protocol {name}. It has: bgp, ospf, isis, dhcp, vxlan.")
    return jsonify(found), 200


@answered
def insights():
    """The problems that netgen sees now"""
    return jsonify({"insights": measured.performance(state())["insights"]}), 200


@answered
def suggestions():
    about = body().get("context")
    return jsonify({"suggestions": measured.suggestions(state(), about if isinstance(about, dict) else {})}), 200


@answered
def help_here():
    """What Netgen AI can do for what the user has in front"""
    about = body().get("context")
    found = measured.suggestions(state(), about if isinstance(about, dict) else {})
    return jsonify({"suggestions": [f["description"] for f in found[:5]],
                    "tips": ["Ask in the client: Netgen AI at the top right, tab Chat.",
                             "The tab Troubleshooting tells what is wrong with a device, without an AI as well."],
                    "documentation": []}), 200


@answered
def health(device_id: str):
    now = state()
    row = facts.find(now.devices, device_id)
    if row is None:
        return jsonify({"status": "unknown", "error": f"This server has no device {device_id}."}), 404
    if not facts._ours(row):
        from utils.external_device_manager import ExternalDeviceManager
        there = ExternalDeviceManager()
        seen, cards = there.get_device_status(row["device_id"]), there.get_interface_status(row["device_id"])
        down = [c for c in cards if c.get("status") == "down"]
        return jsonify({"status": seen.get("status", "unknown"), "reachable": bool(seen.get("reachable")),
                        "interfaces": cards, "healthy": bool(seen.get("reachable")) and not down}), 200
    found = facts.of_device(row, now.devices, now.ports)
    return jsonify({"status": str(row.get("status") or "Unknown").lower(), "healthy": not found,
                    "state": facts.line(row), "problems": [f.what for f in found]}), 200


@answered
def remedy():
    """What helps a device. It changes nothing: a person decides that."""
    said, now = body(), state()
    if not said.get("device_id"):
        raise Wrong("device_id is required")
    row = _device(now, said["device_id"])
    found = facts.of_device(row, now.devices, now.ports) if facts._ours(row) else []
    return jsonify({"success": False, "applied": False, "solutions": [s for f in found for s in f.do],
                    "diagnosis": [f.what for f in found],
                    "message": "netgen changes nothing by itself. " + (
                        "Do the steps in solutions." if found else "It sees no problem with this device.")}), 200


@answered
def provision():
    raise Wrong("Nothing was made: this call has no part in netgen any more. A device of netgen is made with POST "
                "/api/device/apply and started with POST /api/device/start; a real switch is added with POST "
                "/api/device/add-external.")


@answered
def change_config():
    said, now = body(), state()
    if not said.get("device_id"):
        raise Wrong("device_id is required")
    row = _device(now, said["device_id"])
    return jsonify({"success": False, "error": "This call can't change a configuration, and nothing was changed. " + (
        "Change a device of netgen with POST /api/device/apply." if facts._ours(row) else
        "Change a switch on the switch itself.")}), 501


@answered
def discover():
    """The addresses of a network that answer a ping, all of them asked at once"""
    said = body(needed=False)
    wanted = text_of(said, "subnet")
    if not wanted:
        raise Wrong("subnet is required, for example 192.0.2.0/24")
    try:
        network = ipaddress.ip_network(wanted, strict=False)
    except ValueError:
        raise Wrong(f"{wanted} is not a network. It looks like this: 192.0.2.0/24") from None
    if network.num_addresses > 256:
        raise Wrong(f"Subnet too large. At most 256 addresses at once: /24 for IPv4, /120 for IPv6. {wanted} is larger.")

    def look(host) -> Optional[dict]:
        try:
            done = subprocess.run(["ping", "-c", "1", "-W", "1", str(host)], capture_output=True, timeout=4)
        except subprocess.TimeoutExpired:
            return None
        if done.returncode:
            return None
        found = {"ip": str(host), "reachable": True, "vendor": "Unknown", "type": "Unknown", "suggested_method": "ssh"}
        try:
            with socket.create_connection((str(host), 22), timeout=1):
                found["ports"] = ["22"]
        except OSError:
            pass
        return found
    with ThreadPoolExecutor(64) as many:
        found = [f for f in many.map(look, itertools.islice(network.hosts(), 256)) if f]
    return jsonify({"status": "success", "subnet": wanted, "devices": found, "count": len(found)}), 200


def nothing_learned():
    return jsonify({"error": "netgen does not keep what its users do, so there is nothing to learn from."}), 501


# ------------------------------------------------------ quick checks of a device

_kept = checks.Kept()


def _all_cases() -> Dict[str, checks.Case]:
    found = {i: checks.Case(i, *about) for i, about in checks.BUILT_IN.items()}
    for case in _kept.cases():
        found.setdefault(case.test_id, case)
    return found


@answered
def suggest_checks():
    said, now = body(), state()
    if not said.get("device_id"):
        raise Wrong("device_id is required")
    known = _all_cases()
    return jsonify({"suggestions": [known[i]._asdict() for i in checks.suggested(_device(now, said["device_id"]))]}), 200


@answered
def run_checks():
    said, now = body(), state()
    wanted = said.get("test_ids")
    if not said.get("device_id") or not isinstance(wanted, list) or not wanted:
        raise Wrong("device_id and test_ids are required")
    known = _all_cases()
    unknown = [str(w) for w in wanted if w not in known]
    if unknown:
        raise Wrong(f"This server has no check {', '.join(unknown)}. It has: {', '.join(known)}.")
    report = checks.run([known[w] for w in wanted], _device(now, said["device_id"]), now, text_of(said, "suite_name"))
    _kept.keep_report(report)
    return jsonify(report), 200


@answered
def report_of(report_id: str):
    report = _kept.report(report_id)
    if report is None:
        return jsonify({"error": "Report not found"}), 404
    if request.args.get("format") == "html":
        return checks.as_html(report), 200, {"Content-Type": "text/html; charset=utf-8"}
    return jsonify(report), 200


@answered
def reports_of(device_id: str):
    return jsonify({"reports": _kept.reports(device_id, max(1, min(200, request.args.get("limit", 10, type=int))))}), 200


def _case(said: Dict[str, Any], test_id: str) -> checks.Case:
    name = text_of(said, "name")
    if not re.fullmatch(r"[\w.-]{1,64}", test_id) or not name:
        raise Wrong("test_id (letters, digits, . _ -) and name are required")
    return checks.Case(test_id, name, text_of(said, "description", longest=2000), text_of(said, "category") or "custom",
                       text_of(said, "severity") or "medium", text_of(said, "expected_result", longest=2000),
                       said["parameters"] if isinstance(said.get("parameters"), dict) else {})


@answered
def new_check():
    """An own check: description says in a sentence what has to be true"""
    said = body()
    case = _case(said, text_of(said, "test_id"))
    if case.test_id in checks.BUILT_IN or not _kept.keep_case(case, new=True):
        return jsonify({"error": f"There is a check {case.test_id} already."}), 409
    return jsonify({"status": "success", "test_id": case.test_id,
                    "automation": test_plans.check(case.description or case.name, state()).says}), 200


@answered
def list_checks():
    return jsonify({"test_cases": [c._asdict() for c in _all_cases().values()]}), 200


@answered
def one_check(test_id: str):
    case = _all_cases().get(test_id)
    if case is None:
        return jsonify({"error": f"This server has no check {test_id}."}), 404
    if request.method == "GET":
        return jsonify(case._asdict()), 200
    if test_id in checks.BUILT_IN:
        raise Wrong(f"{test_id} belongs to netgen and can't be changed.")
    if request.method == "DELETE":
        _kept.drop_case(test_id)
    else:
        _kept.keep_case(_case({**case._asdict(), **body()}, test_id), new=False)
    return jsonify({"status": "success"}), 200
