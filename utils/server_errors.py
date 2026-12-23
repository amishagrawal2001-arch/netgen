"""Short, plain reasons for a failed server request, for the client's dialogs."""
from __future__ import annotations

import requests

MAX_REASON = 200


def _short(text) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= MAX_REASON else text[:MAX_REASON - 1].rstrip() + "…"


def response_reason(response) -> str:
    """Why the server refused: its {"error": ...} text, else the HTTP status.
    Never raises (a proxy or crash page is not JSON)."""
    try:
        body = response.json()
        text = body.get("error") if isinstance(body, dict) else None
    except Exception:  # noqa: BLE001
        text = None
    return _short(text) if text else f"the server returned HTTP {response.status_code}"


def request_error_reason(exc: BaseException) -> str:
    """Why the request got no usable answer."""
    if isinstance(exc, requests.exceptions.Timeout):
        return "the server did not answer in time"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "could not reach the server"
    return _short(exc) or exc.__class__.__name__
