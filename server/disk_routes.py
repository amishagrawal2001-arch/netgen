"""/api/admin/disks/*: what fills a disk of this server, and a main disk that
gets bigger, for the server console. The work is in utils/server_disks.py. The
list of all disks is in /api/admin/health."""
from __future__ import annotations

import logging
from functools import wraps
from typing import Any, Callable, Dict, Optional

from flask import Blueprint, jsonify, request

from utils import server_disks as disks

logger = logging.getLogger(__name__)
disk_bp = Blueprint("disks", __name__)

_require_role: Optional[Callable] = None
_audit: Callable[..., None] = lambda *a, **k: None
_busy: Callable[[], Optional[Dict[str, Any]]] = lambda: None


def configure(*, check_role, audit=lambda *a, **k: None,
              busy: Callable[[], Optional[Dict[str, Any]]] = lambda: None) -> None:
    """busy: the refusal while an install or upgrade runs, or None"""
    global _require_role, _audit, _busy
    _require_role, _audit, _busy = check_role, audit, busy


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
        except disks.Wrong as exc:
            return jsonify({"error": str(exc)}), 400
        except FileNotFoundError as exc:
            logger.warning("[DISKS] %s: %s", request.path, exc)
            return jsonify({"error": f"This server does not have the program for it: {exc.filename}"}), 500
        except Exception as exc:  # noqa: BLE001
            logger.exception("[DISKS] %s failed", request.path)
            return jsonify({"error": f"That did not work: {exc}"}), 500
    return told


def _body() -> Dict[str, Any]:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


@disk_bp.route("/api/admin/disks/largest", methods=["GET"])
@require_role("operator")
def disks_largest():
    """The largest folders and files of the disk that was looked at last:
    {"path", "running", "folders": [{"path", "size_mb", "folder", "note"}]}"""
    return jsonify(disks.largest_state())


@disk_bp.route("/api/admin/disks/largest", methods=["POST"])
@require_role("operator")
def disks_look():
    """{"path": "/"}: looks for the largest folders of the disk that is mounted
    there; {"stop": true} ends that. Only looks, answers at once."""
    data = _body()
    if data.get("stop") is True:
        return jsonify(disks.largest_stop())
    return jsonify(disks.largest_start(str(data.get("path") or "")))


@disk_bp.route("/api/admin/disks/growth", methods=["GET"])
@require_role("operator")
def disks_growth():
    """Whether the main disk can get bigger, with unused space of its own or
    with an empty drive, and why not. Changes nothing."""
    found = {key: value for key, value in disks.growth().items() if not key.startswith("_")}
    return jsonify({**found, "now": disks.grow_state()})


@disk_bp.route("/api/admin/disks/grow", methods=["GET"])
@require_role("operator")
def disks_grow_state():
    """How far the last change of the main disk is"""
    return jsonify(disks.grow_state())


@disk_bp.route("/api/admin/disks/grow", methods=["POST"])
@require_role("admin")
def disks_grow():
    """{}: the main disk takes the space that is unused, or "size_mb" of it.
    {"drive": its "id" in /growth, "confirm": its name}: it takes that empty
    drive. Both are for good. Answers at once."""
    data = _body()
    drive, size = str(data.get("drive") or ""), data.get("size_mb")
    if size is not None and (isinstance(size, bool) or not isinstance(size, int)):
        raise disks.Wrong("size_mb has to be a whole number.")
    refusal = _busy()
    if refusal:
        _audit("grow_main_disk", drive, rc="refused", code=refusal["code"])
        return jsonify({"ok": False, **refusal}), 409
    try:
        state = disks.grow_start(drive, str(data.get("confirm") or ""), size)
    except disks.Wrong:
        _audit("grow_main_disk", drive, rc="refused")
        raise
    _audit("grow_main_disk", drive or "unused space", rc="started", **({} if size is None else {"size_mb": size}))
    return jsonify(state)
