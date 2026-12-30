"""Short, plain reasons for a failed server request, for the client's dialogs."""
from __future__ import annotations

import re

import requests

MAX_REASON = 200    # an error can be the whole output of a program
MAX_REFUSAL = 600   # a refusal is written for people and can name two dangers


def _short(text, limit=MAX_REASON) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def response_reason(response) -> str:
    """Why the server refused: its {"error": ...} text, else the HTTP status.
    Never raises (a proxy or crash page is not JSON)."""
    try:
        body = response.json()
    except Exception:  # noqa: BLE001
        body = None
    return body_reason(body, response.status_code)


def body_reason(body, status) -> str:
    """The same for an answer that is already read."""
    text = (body.get("error") or body.get("message")) if isinstance(body, dict) else None
    if not text:
        return f"the server returned HTTP {status}"
    if str(text).startswith("insufficient role"):       # a server before 0.5.435
        role = re.search("requires '(\\w+)'", text)
        text = "Your login may not do this." + (f" It needs the role '{role[1]}'." if role else "")
    return _short(text, MAX_REFUSAL if body.get("code") else MAX_REASON)


def login_problem(status, reason="") -> str:
    """What to do about a 401 or a 403. `reason`: what the server says."""
    if status == 401:
        return "The server asks for a login. Enter its token in Server > Add TGEN Chassis."
    return reason or body_reason({"error": "insufficient role"}, status)


def protocol_errors(response) -> dict:
    """{protocol: reason} for what a Device Start that worked could not
    restore. Servers before v0.5.428 do not say. Never raises."""
    try:
        errors = response.json()["details"]["protocol_errors"]
        return {str(protocol): _short(reason) for protocol, reason in errors.items()}
    except Exception:  # noqa: BLE001
        return {}


def answer_warnings(response) -> list:
    """What the server warns of in an Apply that worked. Never raises."""
    try:
        return [str(warning["message"]) for warning in response.json().get("warnings") or ()]
    except Exception:  # noqa: BLE001
        return []


def keep_apply_warnings(device: dict, response) -> None:
    """For the results dialog of a device apply, which has several requests."""
    for message in answer_warnings(response):
        device.setdefault("_apply_warnings", []).append({"message": message})


def applied_line(name: str, what: str, problems) -> str:
    """The results line of a device that got its config."""
    if problems:
        return f"⚠️ {name}: {what}, but " + "; ".join(problems)
    return f"✅ {name}: {what}"


def request_error_reason(exc: BaseException) -> str:
    """Why the request got no usable answer."""
    if isinstance(exc, requests.exceptions.Timeout):
        return "the server did not answer in time"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "could not reach the server"
    return _short(exc) or exc.__class__.__name__
