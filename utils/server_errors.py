"""Short, plain reasons for a failed server request, for the client's dialogs."""
from __future__ import annotations

import requests

# Long enough for a refusal that names two dangers, short enough for a dialog.
MAX_REASON = 600


def _short(text) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= MAX_REASON else text[:MAX_REASON - 1].rstrip() + "…"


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
    return _short(text) if text else f"the server returned HTTP {status}"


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
