"""/api/ai/ollama*: Ollama on this server and its language models, for the
server console. The work is in utils/ollama_models.py. A new model is a job like
the other installs: /api/admin/install_tool/model."""
from __future__ import annotations

import logging
from functools import wraps
from typing import Callable, Optional

from flask import Blueprint, jsonify, request

from utils import ollama_models as models

logger = logging.getLogger(__name__)
ollama_bp = Blueprint("ollama", __name__)

_require_role: Optional[Callable] = None
_audit: Callable[..., None] = lambda *a, **k: None


def configure(*, check_role, audit=lambda *a, **k: None) -> None:
    global _require_role, _audit
    _require_role, _audit = check_role, audit


def require_role(role: str):
    """That of the server, which gives it to configure() after the import."""
    def wrap(fn):
        @wraps(fn)
        def checked(*args, **kwargs):
            return _require_role(role)(_answer(fn))(*args, **kwargs)
        checked.required_role = role
        return checked
    return wrap


def _answer(fn):
    @wraps(fn)
    def told(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except models.Wrong as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            logger.exception("[OLLAMA] %s failed", request.path)
            return jsonify({"error": f"That did not work: {exc}"}), 500
    return told


@ollama_bp.route("/api/ai/ollama", methods=["GET"])
@require_role("viewer")
def ollama_state():
    """Whether Ollama is well, its language models, which one answers in Netgen
    AI ("active"), which are loaded, and whether they work on the GPU or the CPU"""
    return jsonify(models.state())


@ollama_bp.route("/api/ai/ollama/look_up", methods=["GET"])
@require_role("operator")
def ollama_look_up():
    """What the model ?model= needs before it is installed: its size, and
    whether the disk and the memory of this server are enough"""
    return jsonify(models.look_up(request.args.get("model")))


# {what: (what does it, what it says)}
_DO = {"use": (models.use, "answers in Netgen AI now."), "load": (models.load, "is being loaded."),
       "unload": (models.unload, "is not in the memory any more."), "delete": (models.delete, "is removed.")}


@ollama_bp.route("/api/ai/ollama/<what>", methods=["POST"])
@require_role("admin")
def ollama_do(what):
    """With {"model": name}. use: it answers in Netgen AI from now on. load: into
    the memory, in the background. unload: out of it. delete: from the disk."""
    if what not in _DO:
        return jsonify({"error": f"There is no {what!r} here, only {', '.join(_DO)} and restart."}), 404
    work, says = _DO[what]
    said = request.get_json(silent=True)
    try:
        name = work((said if isinstance(said, dict) else {}).get("model"))
    except models.Wrong:
        _audit(f"ollama_{what}", rc="fail")
        raise
    _audit(f"ollama_{what}", models.short(name))
    return jsonify({"model": name, "text": f"{models.short(name)} {says}"})


@ollama_bp.route("/api/ai/ollama/restart", methods=["POST"])
@require_role("admin")
def ollama_restart():
    """Start Ollama, or start it again. An answer or a download that runs ends."""
    try:
        models.restart()
    except models.Wrong:
        _audit("ollama_restart", rc="fail")
        raise
    _audit("ollama_restart")
    return jsonify({"text": "Ollama runs."})
