"""Work on code that somebody has already: explain it, correct it, test it."""
from __future__ import annotations

import ast
import re
from typing import Any, Dict, List

from utils.ai import assistant, model

_ONLY_CODE = " Answer with one code block and nothing else."
JOBS = {
    "refactor": "You improve code without changing what it does. Keep the names that others use." + _ONLY_CODE,
    "fix": "You correct code. Change only what is wrong, and mark each change with a short comment." + _ONLY_CODE,
    "optimize": "You make code faster without changing what it does. Leave it as it is when it is good." + _ONLY_CODE,
    "test": "You write tests with {how} for the code of the user. Test what it does for usual, for empty and for wrong "
            "input. Every test has an assert that can fail. The code is in the file that the tests import from "
            "the module `code_under_test`." + _ONLY_CODE,
    "explain": "You explain code to a network engineer: first in one sentence what it does, then how, step by step, then "
               "what can go wrong. Only what is in the code.",
    "documentation": "You write documentation in {how} for the code of the user: what it is for, how to call it, "
                     "arguments, results, errors, one example. Only what is in the code.",
    "config": "You write configurations for {how} network devices, in the syntax that is typed into the command line of "
              "that system, never as JSON or YAML. Use the values that the user gives, unchanged. Only when a value is "
              "missing, write a name in angle brackets in its place." + _ONLY_CODE}
TEXTS = ("explain", "documentation")


def do(chosen: model.Settings, job: str, text: str, how: str = "") -> model.Answer:
    """Raises model.NoAnswer. The answer is only the code, or the text for a
    job of TEXTS."""
    said = model.ask(chosen, [{"role": "system", "content": JOBS[job].replace("{how}", how or "plain text")},
                              {"role": "user", "content": text}], words=2000, warm=.1)
    return said if job in TEXTS else said._replace(text=assistant.only_code(said.text).strip() + "\n")


def cause(chosen: model.Settings, about: str) -> Dict[str, Any]:
    """{root_cause, solutions} of an error that is not about a device"""
    text = {"type": "string"}
    said = model.ask(chosen, [
        {"role": "system", "content": "You find the cause of errors in code and on Linux servers. Say only what follows "
         "from the text of the user. root_cause: one or two sentences. solutions: 1 to 4 steps, the best first."},
        {"role": "user", "content": about}], shape={
            "type": "object", "additionalProperties": False, "required": ["root_cause", "solutions"],
            "properties": {"root_cause": text, "solutions": {"type": "array", "items": text}}}, words=700, warm=.1)
    found = model.json_of(said)
    return {"root_cause": str(found.get("root_cause") or "").strip(),
            "solutions": [str(s).strip() for s in found.get("solutions") or () if str(s).strip()][:6],
            "model": said.model, "note": said.note, "source": said.source}


def names(code: str) -> Dict[str, List[str]]:
    """The functions and classes at the top of Python code; ValueError when it
    can't be read"""
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        raise ValueError(f"The code can't be read: {exc.msg} (line {exc.lineno}).") from None
    return {"functions": [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))],
            "classes": [n.name for n in tree.body if isinstance(n, ast.ClassDef)]}


def named_in_tests(code: str, tests: List[str]) -> Dict[str, Any]:
    """Which functions and classes the tests use. It runs nothing, so it is
    not the coverage of the lines."""
    has, used = names(code), "\n".join(t for t in tests if isinstance(t, str))
    found = {kind: [n for n in some if re.search(rf"\b{re.escape(n)}\b", used)] for kind, some in has.items()}

    def share(kind: str) -> float:
        return round(100 * len(found[kind]) / len(has[kind]), 2) if has[kind] else 0
    return {"function_coverage": share("functions"), "class_coverage": share("classes"),
            "total_functions": len(has["functions"]), "tested_functions": len(found["functions"]),
            "total_classes": len(has["classes"]), "tested_classes": len(found["classes"]),
            "missing_functions": [n for n in has["functions"] if n not in found["functions"]],
            "missing_classes": [n for n in has["classes"] if n not in found["classes"]],
            "how": "Counts the names that the tests use. It does not run them."}
