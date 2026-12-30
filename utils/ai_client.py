"""What the windows of Netgen AI send to a netgen server, and the settings of
this client that go with every question. No Qt here."""
from __future__ import annotations

import json
import os
from typing import Any, Callable, Dict, List
from urllib.parse import urlencode

import requests

from utils import telemetry_client as tc

SETTINGS = "~/.ostg_ai_settings.json"
MODES = ("local", "cloud", "hybrid")
DEFAULTS = {"preferred_ai_mode": "local", "openai_api_key": "", "openai_api_base": "", "cloud_model": "",
            "ollama_model": "", "cloud_sees_devices": False}
TURNS = 12              # questions and answers before this one that are sent along


def settings() -> Dict[str, Any]:
    """Of this client. What can't be read has its default."""
    try:
        with open(os.path.expanduser(SETTINGS), encoding="utf-8") as file:
            kept = json.load(file)
    except (OSError, ValueError):
        kept = {}
    kept = {**DEFAULTS, **(kept if isinstance(kept, dict) else {})}
    if kept["preferred_ai_mode"] not in MODES:
        kept["preferred_ai_mode"] = "local"
    return kept


def save(chosen: Dict[str, Any]) -> str:
    """Why they were not saved, "" when they were"""
    path = os.path.expanduser(SETTINGS)
    try:
        # They can hold a key: only for this user.
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as file:
            json.dump(chosen, file, indent=2)
        os.chmod(path, 0o600)
    except OSError as exc:
        return f"{path} can't be written: {exc.strerror or exc}."
    return ""


def wishes() -> Dict[str, Any]:
    """Who may answer: goes with each question. The key of a cloud AI is not
    in it, the server has it already."""
    kept = settings()
    return {"ai_mode_preference": kept["preferred_ai_mode"], "cloud_model": str(kept["cloud_model"] or ""),
            "ollama_model": str(kept["ollama_model"] or ""),
            "cloud_sees_devices": kept["cloud_sees_devices"] is True}


def status(server: str) -> tc.Answer:
    """Who would answer on this server now. Not in the window's thread."""
    kept = {k: v for k, v in wishes().items() if isinstance(v, str) and v}
    return tc.ask(server, f"/api/ai/status?{urlencode(kept)}", seconds=20)


def devices(server: str) -> List[Dict[str, str]]:
    """[{"id", "name"}] of the server, [] when it doesn't say"""
    rows = (tc.ask(server, "/api/device/database/devices", seconds=15).data or {}).get("devices")
    found = [{"id": str(r["device_id"]), "name": str(r.get("device_name") or r["device_id"])}
             for r in rows or () if isinstance(r, dict) and r.get("device_id")]
    return sorted(found, key=lambda d: d["name"].lower())


class Failed(Exception):
    """Why there is no answer, for the user. Or the answer of a server that
    refused, for who can say more about it."""

    def __init__(self, reason: str = "", response: Any = None):
        super().__init__(reason)
        self.response = response


def chat(server: str, question: str, before: List[Dict[str, str]], device: str = "",
         heard: Callable[[str], None] = lambda _text: None, over: Callable[[], bool] = lambda: False) -> Dict[str, Any]:
    """The whole answer: response, model, source, note, looked_at, code,
    answered. heard(text) gets each piece as it comes. over(): nobody waits any
    more; the server then stops as well. Raises Failed, and what requests
    raises."""
    body = {"message": question, "stream": True, "context": {"device_id": device} if device else {},
            "history": [{"role": t["role"], "content": t["content"][:4000]} for t in before[-TURNS:]], **wishes()}
    # The model of a server without a graphics card thinks before the first
    # word. An empty line comes every few seconds, so a silence means trouble.
    with requests.post(f"{server}/api/ai/chat", json=body, stream=True, timeout=(8, 200)) as said:
        if said.status_code != 200:
            said.content        # its reason, before the connection is closed
            raise Failed(response=said)
        if "ndjson" not in said.headers.get("Content-Type", ""):
            return _whole(said.json())       # an older server answers in one piece
        for line in said.iter_lines():
            if over():
                return {}
            if not line:
                continue
            piece = json.loads(line)
            if piece.get("error"):
                raise Failed(tc.sentence(str(piece["error"])))
            if piece.get("done"):
                return _whole(piece)
            heard(str(piece.get("text") or ""))
    raise Failed("The connection was cut before the answer was complete. Ask again.")


def _whole(said: Any) -> Dict[str, Any]:
    text = said.get("response") if isinstance(said, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise Failed("The AI gave an empty answer. Ask again, or ask in other words.")
    older = {"rule-based": False, "none": False}.get(str(said.get("model")), True)
    return {**said, "response": text, "answered": said.get("answered", older)}
