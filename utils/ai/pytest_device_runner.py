"""Runs a pytest script on this server, for its own devices and for switches
that it reaches with SSH."""
from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ElementTree
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

HOME = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LONGEST = 1800          # seconds that a run may take
MOST_TEXT = 60_000      # characters of the output

# Beside the script, so its lines keep their numbers. The names are those that
# scripts of older versions use.
CONFTEST = '''"""What netgen gives to a test script"""
import builtins
import json
import os
import re

import pytest

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "targets.json")) as _file:
    TARGETS = json.load(_file)
_manager = None


def _switches():
    global _manager
    if _manager is None:
        from utils.external_device_manager import ExternalDeviceManager
        _manager = ExternalDeviceManager()
        for one in TARGETS:
            if not one["ours"]:
                _manager.add_device(one["device_id"], one["device_type"], one["connection_info"])
    return _manager


def _made(one):
    return one["row"] if one["ours"] else {k: one[k] for k in (
        "device_id", "device_name", "device_type", "connection_info")} | {"manager": _switches()}


def _each(some):
    return some or [pytest.param(None, marks=pytest.mark.skip(reason="no switch is chosen"))]


@pytest.fixture(params=TARGETS or [None], ids=lambda one: one["device_name"] if one else "none")
def device(request):
    """Each device that was chosen"""
    if request.param is None:
        pytest.skip("no device is chosen")
    return _made(request.param)


@pytest.fixture(params=_each([one for one in TARGETS if not one["ours"]]),
                ids=lambda one: one["device_name"] if one else "none")
def switch(request):
    """Each switch that was chosen"""
    return _made(request.param)


for _one in TARGETS:
    _name = re.sub(r"\\W+", "_", _one["device_name"].lower()) + "_device"
    if _name.isidentifier():
        globals()[_name] = pytest.fixture(scope="module", name=_name)(lambda _one=_one: _made(_one))


def execute_device_command(which, command):
    return _switches().execute_command(which["device_id"], command)


def get_device_status(which):
    return _switches().get_device_status(which["device_id"])


def get_device_config(which):
    return _switches().get_configuration(which["device_id"])


def apply_device_config(which, commands):
    return _switches().apply_configuration(which["device_id"], commands)


for _call in (execute_device_command, get_device_status, get_device_config, apply_device_config):
    setattr(builtins, _call.__name__, _call)
'''


def _dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def targets(wanted: Iterable[Any], rows: List[Dict[str, Any]], logins: Any = None) -> List[Dict[str, Any]]:
    """What a script is run for: devices of this server by id or name, or
    switches by their address"""
    from utils.ai import facts
    logins = logins if isinstance(logins, dict) else {}
    found = []
    for name in dict.fromkeys(str(w).strip() for w in wanted or () if str(w).strip()):
        row = facts.find(rows, name)
        login = {k: v for k, v in _dict(logins.get(name)).items() if k in ("username", "password", "port") and v}
        if row and facts._ours(row):
            found.append({"ours": True, "device_id": row["device_id"], "device_name": facts._name(row), "row": row})
            continue
        row = row or {}
        reach = {"connection_method": "ssh", "host": row.get("management_ip") or name, "device_type": "external",
                 **_dict(row.get("connection_info")), **login}
        found.append({"ours": False, "device_id": str(row.get("device_id") or name),
                      "device_name": str(row.get("device_name") or name),
                      "device_type": str(row.get("device_type") or "external"), "connection_info": reach})
    return found


def _tests(report: str) -> List[Dict[str, Any]]:
    """The tests of a JUnit report"""
    try:
        root = ElementTree.parse(report).getroot()
    except (OSError, ElementTree.ParseError):
        return []
    found = []
    for case in root.iter("testcase"):
        outcome, why = "passed", ""
        for kind, name in (("skipped", "skipped"), ("failure", "failed"), ("error", "error")):
            for said in case.findall(kind):
                outcome, why = name, said.get("message") or said.text or ""
        if why == "collection failure":     # the script itself can't be read: _reason() says more
            continue
        found.append({"name": case.get("name") or "", "outcome": outcome, "message": _short(why)[:2000],
                      "seconds": float(case.get("time") or 0)})
    return found


def _short(why: str) -> str:
    """The words of a failure: what pytest adds to them is in the output"""
    why = why.strip()
    said = re.match(r"(?:AssertionError|(?:\w+\.)?NetgenError): (.+?)(?=\nassert |\Z)", why, re.S)
    return said[1].strip() if said else why


def summary(tests: List[Dict[str, Any]]) -> Dict[str, Any]:
    count = {name: sum(t["outcome"] == name for t in tests) for name in ("passed", "failed", "error", "skipped")}
    ran = len(tests) - count["skipped"]
    return {"total_tests": len(tests), **count, "pass_rate": round(100 * count["passed"] / ran, 1) if ran else 0}


def run_pytest(folder: str, script: str, seconds: float = 300, more: Iterable[str] = (),
               env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """{tests, summary, output, returncode, error}; error says why there is no
    result."""
    if getattr(sys, "frozen", False):
        return _nothing("This netgen server has no Python of its own that could run a script.")
    report = os.path.join(folder, "report.xml")
    # `pytest` alone is often not in the PATH of a service, and could belong to another Python.
    cmd = [sys.executable, "-m", "pytest", script, "-v", "--tb=short", "--color=no", "-p", "no:cacheprovider",
           f"--junitxml={report}", *more]
    try:
        process = subprocess.Popen(cmd, cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)
    except OSError as exc:
        return _nothing(f"pytest could not be started: {exc.strerror or exc}")
    over = ""
    try:
        output, _ = process.communicate(timeout=seconds)
    except subprocess.TimeoutExpired:
        over = f"The tests were stopped after {seconds:g} seconds."
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            process.kill()
        output, _ = process.communicate()
    tests = _tests(report)
    if len(output) > MOST_TEXT:
        output = "[…]\n" + output[-MOST_TEXT:]
    result = {"tests": tests, "summary": summary(tests), "output": output.strip(),
              "returncode": process.returncode, "error": over}
    if not tests and not over:
        result["error"] = (
            "pytest is not installed on this server. Upgrade netgen on it." if "No module named pytest" in output
            else "The script has no test. A test is a function whose name starts with test_." if process.returncode == 5
            else _reason(output) or "pytest gave no result.")
    return result


def _reason(output: str) -> str:
    """The last line of an error, for a script that can't be read"""
    lines = [line[2:].strip() for line in output.split("\n") if line.startswith("E  ")]
    return f"The script can't be run: {lines[-1]}" if lines else ""


def _nothing(why: str) -> Dict[str, Any]:
    return {"tests": [], "summary": summary([]), "output": "", "returncode": -1, "error": why}


def environment(server: str, token: str = "") -> Dict[str, str]:
    """What a script sees: the address of this netgen, and no key of the AI"""
    env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "NETGEN_AUTH_TOKENS_JSON",
                                                            "NETGEN_AUTH_TOKEN", "PYTEST_ADDOPTS")}
    env["NETGEN_SERVER"] = server
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [HOME, env.get("PYTHONPATH", "")]))
    if token:
        env["NETGEN_AUTH_TOKEN"] = token
    return env


def run_for(script: str, chosen: List[Dict[str, Any]], server: str, token: str = "",
            config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """server: the address of this netgen, for the calls that the script makes."""
    config = config if isinstance(config, dict) else {}
    try:
        seconds = min(LONGEST, max(1.0, float(config.get("timeout") or 300)))
    except (TypeError, ValueError):
        seconds = 300.0
    env = environment(server, token)
    for name, value in _dict(config.get("env")).items():        # such as SEND and RECEIVE
        if re.fullmatch(r"[A-Z][A-Z0-9_]{0,40}", str(name)) and name not in ("PATH", "PYTHONPATH", "LD_PRELOAD"):
            env[name] = str(value)
    with tempfile.TemporaryDirectory(prefix="netgen-pytest-") as folder:     # only for this user
        for name, text in (("test_script.py", script), ("conftest.py", CONFTEST), ("pytest.ini", "[pytest]\n"),
                           ("targets.json", json.dumps(chosen, default=str))):
            with open(os.path.join(folder, name), "w", encoding="utf-8") as file:
                file.write(text)
        said = run_pytest(folder, "test_script.py", seconds, env=env)
    logger.info("[AI PYTEST] %s", said["summary"])
    count = said["summary"]
    bad = count["failed"] + count["error"]
    each = {"status": "failed" if bad or said["error"] else "success", "passed": count["passed"], "failed": bad,
            "total": count["total_tests"], "summary": count, "output": said["output"] or said["error"]}
    return {"success": bool(said["tests"]), **({"error": said["error"]} if said["error"] else {}),
            "tests": said["tests"], "summary": count, "output": said["output"],
            "devices_tested": [t["device_id"] for t in chosen],
            "results": {t["device_id"]: each for t in chosen} or {"server": each}}
