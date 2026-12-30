"""/api/telemetry/*: the collector of this server, its switches, and the report
of a test. The work is in utils/telemetry*.py. Installing it is a job like the
others: /api/admin/install_tool/telemetry."""
from __future__ import annotations

import gzip
import json
import logging
from functools import wraps
from typing import Callable, Optional

from flask import Blueprint, jsonify, request

from utils import telemetry
from utils.telemetry_gnmi import DEFAULT_KINDS, EVERY, KINDS, Wrong, guess_port

logger = logging.getLogger(__name__)
telemetry_bp = Blueprint("telemetry", __name__)

_require_role: Optional[Callable] = None
_neighbors: Callable[[], dict] = dict
_streams: Callable[[], list] = list
_audit: Callable[..., None] = lambda *a, **k: None
_reached_at: Callable[[], Optional[str]] = lambda: None


def configure(*, check_role, lldp_neighbors=dict, streams=list,
              audit=lambda *a, **k: None, reached_at=lambda: None) -> None:
    global _require_role, _neighbors, _streams, _audit, _reached_at
    _require_role, _neighbors, _streams, _audit = check_role, lldp_neighbors, streams, audit
    _reached_at = reached_at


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
        except Wrong as exc:
            return jsonify({"error": str(exc)}), 400
        except KeyError:
            what = "telemetry server" if "/destinations" in request.path else "switch"
            return jsonify({"error": f"This {what} is not in the list any more."}), 404
        except telemetry.NotThere as exc:
            return jsonify({"error": str(exc), "code": "NOT_THERE"}), 503
        except Exception as exc:  # noqa: BLE001
            logger.exception("[TELEMETRY] %s failed", request.path)
            return jsonify({"error": f"That did not work: {exc}"}), 500
    return told


def _body() -> dict:
    said = request.get_json(silent=True)
    if not isinstance(said, dict):
        raise Wrong("The request has no settings.")
    return said


def _installed() -> None:
    if not telemetry.installed():
        raise Wrong("Telemetry is not installed on this server yet.")


@telemetry_bp.route("/api/telemetry/status", methods=["GET"])
@require_role("viewer")
def status():
    return jsonify({**telemetry.status(), "server": telemetry.own_name()})


@telemetry_bp.route("/api/telemetry/choices", methods=["GET"])
@require_role("viewer")
def choices():
    """What a switch can be asked for."""
    return jsonify({"kinds": [{"key": k, "name": n, "usual": k in DEFAULT_KINDS}
                              for k, n, _values in KINDS], "every": list(EVERY)})


@telemetry_bp.route("/api/telemetry/neighbors", methods=["GET"])
@require_role("viewer")
def neighbors():
    """What is beside the ports of this server, with the usual gNMI port."""
    return jsonify({"server": telemetry.own_name(), "ports": {
        port: [{**one, "gnmi_port": guess_port(one.get("sys_descr") or "")} for one in some]
        for port, some in (_neighbors() or {}).items()}})


@telemetry_bp.route("/api/telemetry/login", methods=["GET"])
@require_role("operator")
def login():
    """For Grafana and other clients of the database."""
    _installed()
    now = telemetry.settings()
    return jsonify({"user": telemetry.QUERY_USER, "password": now["password"],
                    "port": now["port"]})


@telemetry_bp.route("/api/telemetry/login/new", methods=["POST"])
@require_role("admin")
def login_new():
    _installed()
    telemetry.new_password()
    _audit("telemetry_new_password", rc="ok")
    return login()


@telemetry_bp.route("/api/telemetry/storage", methods=["POST"])
@require_role("admin")
def storage():
    _installed()
    said = _body()
    new = telemetry.set_storage(said.get("days"), said.get("gb"))
    _audit("telemetry_storage", f"{new['keep_days']} days, {new['keep_gb']} GB", rc="ok")
    return jsonify({"keep_days": new["keep_days"], "keep_gb": new["keep_gb"]})


def _told(what: str, work: Callable[[], None]):
    try:
        work()
    except telemetry.NotThere:
        _audit(f"telemetry_{what}", rc="fail")
        raise
    _audit(f"telemetry_{what}", rc="ok")
    return jsonify({"ok": True, "port": telemetry.settings()["port"]})


@telemetry_bp.route("/api/telemetry/run", methods=["POST"])
@require_role("operator")       # like starting a switch
def run():
    """{"do": "start" | "stop"}: the database and the collector. Nothing
    starts by itself after an install. The answer has the port for queries:
    it is another one when a program has taken the old one meanwhile."""
    _installed()
    do = _body().get("do")
    if do not in ("start", "stop"):
        raise Wrong(f"There is no {do!r}.")
    return _told(do, telemetry.start if do == "start" else telemetry.stop)


@telemetry_bp.route("/api/telemetry/delete_data", methods=["POST"])
@require_role("admin")
def delete_data():
    _installed()
    return _told("delete_data", telemetry.delete_data)


# ─── programs that the client brings ─────────────────────────────────────────

@telemetry_bp.route("/api/telemetry/files", methods=["GET"])
@require_role("viewer")
def files():
    return jsonify({"files": telemetry.files()})


@telemetry_bp.route("/api/telemetry/files/<name>", methods=["PUT"])
@require_role("admin")
def take_file(name):
    return jsonify(telemetry.take_file(name, request.stream, request.content_length or 0))


# ─── switches ────────────────────────────────────────────────────────────────

@telemetry_bp.route("/api/telemetry/switches/test", methods=["POST"])
@require_role("operator")
def test_switch():
    said = _body()
    return jsonify(telemetry.test_switch(said, str(said.get("id") or "")))


@telemetry_bp.route("/api/telemetry/switches/test/<called>", methods=["GET"])
@require_role("operator")
def test_progress(called):
    """How far the test is that was begun with {"progress": called}"""
    return jsonify(telemetry.test_progress(called))


@telemetry_bp.route("/api/telemetry/switches", methods=["POST"])
@require_role("operator")
def add_switch():
    _installed()
    switch = telemetry.save_switch(_body())
    _audit("telemetry_add_switch", switch["name"], rc="ok")
    return jsonify(switch)


@telemetry_bp.route("/api/telemetry/switches/<switch_id>", methods=["PUT"])
@require_role("operator")
def edit_switch(switch_id):
    """Only what is in the request changes: {"started": true}
    starts it."""
    _installed()
    switch = telemetry.save_switch(_body(), switch_id)
    _audit("telemetry_edit_switch", switch["name"], rc="ok")
    return jsonify(switch)


@telemetry_bp.route("/api/telemetry/switches/<switch_id>", methods=["DELETE"])
@require_role("operator")
def remove_switch(switch_id):
    _installed()
    telemetry.remove_switch(switch_id)
    _audit("telemetry_remove_switch", switch_id, rc="ok")
    return jsonify({"ok": True})


@telemetry_bp.route("/api/telemetry/switches/<switch_id>/values", methods=["GET"])
@require_role("viewer")
def values(switch_id):
    _installed()
    return _packed(telemetry.values(switch_id))


def _packed(data):
    """Hundreds of kB of numbers get a twentieth of that: over a VPN the client
    would wait seconds for them."""
    answer = jsonify(data)
    answer.vary.add("Accept-Encoding")
    if "gzip" in request.headers.get("Accept-Encoding", ""):
        answer.set_data(gzip.compress(answer.get_data(), 5))
        answer.headers["Content-Encoding"] = "gzip"
    return answer


@telemetry_bp.route("/api/telemetry/switches/<switch_id>/history", methods=["GET"])
@require_role("viewer")
def history(switch_id):
    """?minutes=60&names=switch_port_up,switch_port_in_bytes_total&where={"port":"et-0/0/1"}"""
    _installed()
    asked = request.args
    try:
        where = json.loads(asked.get("where") or "{}")
    except ValueError:
        raise Wrong("where has to be JSON, for example {\"port\": \"et-0/0/1\"}.") from None
    return _packed(telemetry.history(
        switch_id, asked.get("minutes") or 60, filter(None, (asked.get("names") or "").split(",")),
        where, asked.get("points") or 240))


@telemetry_bp.route("/api/telemetry/found", methods=["PUT"])
@require_role("operator")
def found():
    """Devices that netgen found by itself: taken out of the list, or corrected"""
    _installed()
    given = _body().get("found")
    if not isinstance(given, list) or not all(isinstance(one, dict) for one in given):
        raise Wrong("The request has no list of devices.")
    return jsonify({"found": telemetry.set_found(given)})


# ─── other netgen servers ────────────────────────────────────────────────────

@telemetry_bp.route("/api/telemetry/metrics_token", methods=["GET"])
@require_role("operator")
def metrics_token():
    """Reads /metrics of this server and nothing else. The client gives it to
    the server that collects, with the address that it has reached here."""
    return jsonify({"token": telemetry.metrics_token(), "server": telemetry.own_name(),
                    "at": _reached_at()})


@telemetry_bp.route("/api/telemetry/servers", methods=["PUT"])
@require_role("operator")
def servers():
    _installed()
    given = _body().get("servers")
    if not isinstance(given, list):
        raise Wrong("The request has no list of servers.")
    found = telemetry.set_servers([s for s in given if isinstance(s, dict)])
    _audit("telemetry_servers", ", ".join(s["name"] for s in found), rc="ok")
    return jsonify({"servers": found})


# ─── telemetry servers of the user, elsewhere ────────────────────────────────

@telemetry_bp.route("/api/telemetry/destinations/test", methods=["POST"])
@require_role("operator")
def test_destination():
    _installed()
    said = _body()
    return jsonify(telemetry.test_destination(said, str(said.get("id") or "")))


@telemetry_bp.route("/api/telemetry/destinations", methods=["POST"])
@require_role("operator")
def add_destination():
    _installed()
    one = telemetry.save_destination(_body())
    _audit("telemetry_add_destination", f"{one['name']}, {one['address']}", rc="ok")
    return jsonify(one)


@telemetry_bp.route("/api/telemetry/destinations/<one_id>", methods=["PUT"])
@require_role("operator")
def edit_destination(one_id):
    """Only what is in the request changes: {"started": true}
    starts it."""
    _installed()
    one = telemetry.save_destination(_body(), one_id)
    _audit("telemetry_edit_destination", f"{one['name']}, {one['address']}", rc="ok")
    return jsonify(one)


@telemetry_bp.route("/api/telemetry/destinations/<one_id>", methods=["DELETE"])
@require_role("operator")
def remove_destination(one_id):
    _installed()
    telemetry.remove_destination(one_id)
    _audit("telemetry_remove_destination", one_id, rc="ok")
    return jsonify({"ok": True})


# ─── the report of a test ────────────────────────────────────────────────────

@telemetry_bp.route("/api/telemetry/tests", methods=["GET"])
@require_role("viewer")
def tests():
    """What this server knows of its streams of the last 24 hours, and what is
    beside its ports. The client asks the collector for the report with it."""
    from utils import telemetry_report
    return jsonify({"server": telemetry.own_name(), "neighbors": _neighbors() or {},
                    "tests": telemetry_report.facts_of(_streams())})


@telemetry_bp.route("/api/telemetry/report", methods=["POST"])
@require_role("viewer")
def report():
    from utils import telemetry_report
    return jsonify(telemetry_report.report(_body(), telemetry))
