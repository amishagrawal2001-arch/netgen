"""The server writes UTC; the user reads the time of their computer."""
from datetime import datetime, timezone
from typing import Any


def local_time(stored: Any) -> str:
    """"2026-05-01 14:03:59" from an ISO time; another text as it is."""
    try:
        at = datetime.fromisoformat(str(stored).replace("Z", "+00:00"))
    except ValueError:
        return str(stored or "")
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
