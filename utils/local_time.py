"""The server writes UTC; the user reads the time of their computer. And FRR
writes a duration in several ways."""
import re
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


def clock_time(duration: Any) -> str:
    """"00:22:07" from "22m07s", "00:00:38" from "38.241s" or from 38241
    (milliseconds): FRR has these for OSPFv2, and the first for OSPFv3. A text
    that is none of them, such as "1d02h03m" or "N/A", stays."""
    text = str(duration if duration is not None else "").strip()
    if text.isdigit() and int(text) >= 1000:
        seconds = int(text) // 1000
    else:
        found = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)(?:\.\d+)?s)?", text)
        if not text or not found:
            return text
        hours, minutes, rest = (int(part or 0) for part in found.groups())
        seconds = hours * 3600 + minutes * 60 + rest
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"
