"""When Docker on the server does not answer: wait for it a little, and say
so in plain words.

Seen live: containerd was away for some seconds, Docker answered 503 to the
start of a device's container, and the device ran without its protocols.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)

# 15 s in all: the client gives an Apply 30 s, and the container needs some
# of them to start.
_PAUSES = (1, 2, 3, 4, 5)

_AWAY = ("connection refused", "connection reset", "remote end closed connection", "503 server error")


def docker_is_away(exc: BaseException) -> bool:
    """Is Docker, or the containerd below it, only restarting? It answers
    503 then, or takes no connection. Anything else is a real error."""
    return (getattr(exc, "status_code", None) == 503
            or any(words in str(exc).lower() for words in _AWAY))


def try_docker(action: Callable[[], Any]) -> Any:
    """``action()``. Again for about 15 s while Docker is away; any other
    error, and the last one, is raised."""
    began = time.monotonic()
    for pause in (*_PAUSES, None):
        try:
            return action()
        except Exception as exc:
            # The clock too: a call may take seconds until it fails.
            if pause is None or not docker_is_away(exc) or time.monotonic() - began >= sum(_PAUSES):
                raise
            logger.warning(f"[DOCKER] No answer, next try in {pause} s: {exc}")
            time.sleep(pause)


def docker_reason(exc: Any) -> str:
    """Why Docker did not do it, for the user. The log has the full text."""
    text = str(getattr(exc, "explanation", None) or exc)
    lower = f"{exc} {text}".lower()
    if (isinstance(exc, BaseException) or "docker" in lower) and docker_is_away(exc):
        return "Docker on the server does not answer"
    if "filenotfounderror" in lower:
        return "Docker is not running on the server"
    if "permissionerror" in lower:
        return "the server is not allowed to use Docker"
    if "no such image" in lower:
        return "the FRR image is missing on the server"
    if re.search(r"container( \S+)? is not running", lower):
        return "the device is stopped"
    if "no such container" in lower:
        return "the device has no container on the server"
    text = " ".join(text.split())
    return text if len(text) <= 200 else text[:199].rstrip() + "…"
