"""Netgen online license — sign in with your Tyllink account, like NexTerm.

The Tyllink license server (tyllink-be) is the same one NexTerm uses:

    POST {server}/licenses/validate     sign in (email + password) or refresh
                                         (refresh_token instead of password)
    POST {server}/licenses/heartbeat    check in; returns a fresh token pair
    POST {server}/licenses/deactivate   sign out (frees the seat)
    POST {server}/licenses/package-key  the key of a release whose packages are
                                         locked, see package_key()

Signing in and checking in can answer with `features`, a list such as
["dpdk", "ai"]: what the license includes of utils.license.SOLD_SEPARATELY.
Without it the license includes everything. They can also answer with
`license_proof`: the license as the netgen servers can check it, signed like
an offline activation code and with the same claims but typ = "proof"
(utils.license), valid for some days. The client sends it along, see
utils.server_login.

`server` is the API root, e.g. http://127.0.0.1:8000/api/v1. Signing in takes
a seat on the user's NetGen license for this computer (its device
fingerprint); signing in on another computer moves the seat there and this one
is signed out at its next check-in. Several licenses = that many computers.

The session (tokens + license summary) lives in ~/.netgen/online-session.json
(mode 0600). Between check-ins the app keeps working offline for
OFFLINE_GRACE_HOURS after the last successful contact. Offline activation
codes (utils.license, "License key") remain the fallback for computers that
never reach the server.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import platform
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from utils import license as _license
from utils.license import PRODUCT_CODE, License, _audit, machine_fingerprint

logger = logging.getLogger(__name__)

def _dir() -> Path:
    # Resolved at call time so tests that point utils.license.LICENSE_DIR
    # elsewhere get their own session too.
    return Path(_license.LICENSE_DIR)


def _session_file() -> Path:
    return _dir() / "online-session.json"


def _server_file() -> Path:
    return _dir() / "license-server.txt"

SERVER_ENV = "NETGEN_LICENSE_SERVER"
# Production Tyllink API root (same as NexTerm release builds). For a local
# tyllink-be, set NETGEN_LICENSE_SERVER=http://127.0.0.1:8000/api/v1 (or use
# the Server field in the activation window).
DEFAULT_SERVER = "https://b8yf8qingg.execute-api.us-west-1.amazonaws.com/dev/api/v1"

OFFLINE_GRACE_HOURS = 48
HEARTBEAT_INTERVAL_SEC = 4 * 60 * 60
_TIMEOUT_SIGNIN = 30
_TIMEOUT_CHECK = 10

# Answers that mean "this computer no longer has the license": sign out.
REVOCATION_CODES = {
    "LICENSE_EXPIRED", "SEAT_REVOKED", "DEVICE_LIMIT_REACHED",
    "DEVICE_MISMATCH", "PRODUCT_NOT_ENTITLED", "INVALID_CREDENTIALS",
    "SESSION_EXPIRED",
}

_REASONS = {
    "INVALID_CREDENTIALS": "Wrong email or password.",
    "PRODUCT_NOT_ENTITLED": "This account has no NetGen license. Buy one or ask your organisation admin for a seat.",
    "LICENSE_EXPIRED": "Your NetGen license has expired. Renew it on the website.",
    "SEAT_REVOKED": "Your seat on this license was removed.",
    "DEVICE_LIMIT_REACHED": "Every seat on this license is in use on other computers.",
    "DEVICE_MISMATCH": "Your seat moved to another computer, so this one was signed out.",
    "SESSION_EXPIRED": "Your session ended. Sign in again.",
    "PACKAGE_NOT_FOUND": "The license server has no key for this version yet. Try again later.",
}

SIGN_IN_FIRST = ("This package is locked. Sign in with your Tyllink account first: "
                 "Help → License Status….")


def explain(code: Optional[str]) -> str:
    return _REASONS.get(code or "", f"The license server refused this ({code or 'unknown reason'}).")


# ── server address ───────────────────────────────────────────────

def server_url() -> str:
    """The API root to talk to: env var, else the saved one, else default."""
    env = (os.environ.get(SERVER_ENV) or "").strip()
    if env:
        return env.rstrip("/")
    try:
        saved = _server_file().read_text(encoding="utf-8").strip()
        if saved:
            return saved.rstrip("/")
    except OSError:
        pass
    return DEFAULT_SERVER


def save_server_url(url: str) -> None:
    url = (url or "").strip().rstrip("/")
    _dir().mkdir(parents=True, exist_ok=True)
    if url:
        _server_file().write_text(url + "\n", encoding="utf-8")
    elif _server_file().exists():
        _server_file().unlink()


def _api_root(url: str) -> str:
    """Accept a bare host (http://host:8000) as well as the API root."""
    url = url.rstrip("/")
    if url.endswith("/licenses"):
        url = url[: -len("/licenses")]
    if "/api/" not in url + "/":
        url += "/api/v1"
    return url


# ── session file ─────────────────────────────────────────────────

def _read_session() -> Optional[Dict[str, Any]]:
    try:
        return json.loads(_session_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_session(data: Dict[str, Any]) -> None:
    _dir().mkdir(parents=True, exist_ok=True)
    tmp = _session_file().with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(_session_file())


def clear_session() -> None:
    try:
        _session_file().unlink()
    except FileNotFoundError:
        pass


def has_session() -> bool:
    return _session_file().exists()


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _date(v: Any) -> Optional[_dt.date]:
    try:
        return _dt.date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


# ── HTTP ─────────────────────────────────────────────────────────

def _post(path: str, body: Dict[str, Any], *, timeout: int,
          token: Optional[str] = None, server: Optional[str] = None) -> Tuple[Optional[int], Dict[str, Any], str]:
    """(http status or None if unreachable, json body, error text)."""
    import requests  # local: keep `import utils.license_online` cheap
    url = f"{_api_root(server or server_url())}{path}"
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        resp = requests.post(url, json=body, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        return None, {}, f"Can't reach the license server at {_api_root(server or server_url())} ({exc.__class__.__name__})."
    try:
        data = resp.json()
    except ValueError:
        data = {}
    return resp.status_code, data if isinstance(data, dict) else {}, ""


def _app_version() -> Optional[str]:
    """The NetGen version actually running: the source tree's pyproject.toml
    when run from a checkout (an older wheel may also be installed in the
    venv), else the installed package's metadata."""
    import re
    try:
        text = (_license._repo_root() / "pyproject.toml").read_text(encoding="utf-8")
        m = re.search(r'^version\s*=\s*"([^"]+)"', text, re.M)
        if m:
            return m.group(1)
    except OSError:
        pass
    try:
        from importlib.metadata import version as _v
        return _v("ostg-trafficgen")
    except Exception:  # noqa: BLE001
        return None


def _client_info() -> Dict[str, Any]:
    app_version = _app_version()
    return {
        "product_code": PRODUCT_CODE,
        "device_fingerprint_hash": machine_fingerprint(),
        "platform": {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux"),
        "os_version": platform.platform(),
        "app_version": app_version,
    }


def _store(email: str, server: str, data: Dict[str, Any]) -> Dict[str, Any]:
    session = {
        "server": server,
        "email": email,
        "license_id": data.get("license_id"),
        "device_id": data.get("device_id"),
        "license_type": data.get("license_type"),
        "start_date": data.get("start_date"),
        "end_date": data.get("end_date"),
        "features": data.get("features"),
        "license_proof": data.get("license_proof"),
        "access_token": data.get("access_token"),
        "refresh_token": data.get("refresh_token"),
        "last_ok_at": _now().isoformat(),
    }
    _write_session(session)
    return session


# ── sign in / refresh / check in / sign out ─────────────────────

def sign_in(email: str, password: str, server: Optional[str] = None) -> Tuple[Optional[License], str]:
    """Sign in and take a seat for this computer. (License, "") on success,
    (None, reason) otherwise."""
    email = (email or "").strip()
    if not email or not password:
        return None, "Enter your email and password."
    server = (server or server_url()).rstrip("/")
    status, data, err = _post("/licenses/validate",
                              {"email": email, "password": password, **_client_info()},
                              timeout=_TIMEOUT_SIGNIN, server=server)
    if status is None:
        return None, err
    if data.get("license_status") != "VALID" or not data.get("access_token"):
        reason = explain(data.get("reason_code")) if data.get("reason_code") else (
            data.get("message") or data.get("detail") or f"Sign-in failed (HTTP {status}).")
        return None, reason if isinstance(reason, str) else str(reason)
    _store(email, server, data)
    _audit("online-signin", f"email={email} license={data.get('license_id')}")
    return load_session_license(), ""


def refresh() -> Tuple[str, str]:
    """Trade the refresh token for a new pair. ("ok"|"revoked"|"offline", reason)."""
    s = _read_session()
    if not s:
        return "revoked", "Not signed in."
    status, data, err = _post("/licenses/validate", {
        "email": s.get("email"), "refresh_token": s.get("refresh_token"),
        "license_id": s.get("license_id"), "device_id": s.get("device_id"), **_client_info(),
    }, timeout=_TIMEOUT_CHECK, server=s.get("server"))
    if status is None:
        return "offline", err
    if data.get("license_status") == "VALID" and data.get("access_token"):
        _store(s.get("email", ""), s.get("server") or server_url(), {**s, **data})
        return "ok", ""
    code = data.get("reason_code") or "SESSION_EXPIRED"
    clear_session()
    _audit("online-signed-out", f"reason={code}")
    return "revoked", explain(code)


def heartbeat() -> Tuple[str, str]:
    """Check in with the server. ("ok"|"revoked"|"offline", reason). On
    "revoked" the session is cleared (this computer no longer has a seat)."""
    s = _read_session()
    if not s:
        return "revoked", "Not signed in."
    status, data, err = _post("/licenses/heartbeat", {
        "device_id": s.get("device_id"), "license_id": s.get("license_id"),
        "access_token": s.get("access_token"), "refresh_token": s.get("refresh_token"),
    }, timeout=_TIMEOUT_CHECK, server=s.get("server"))
    if status is None:
        return "offline", err
    if data.get("status") == "VALID" and data.get("access_token"):
        s.update(access_token=data["access_token"], refresh_token=data.get("refresh_token") or s.get("refresh_token"),
                 last_ok_at=_now().isoformat())
        # Renewed (or extended) since sign-in: take the new dates.
        if data.get("end_date"):
            s["end_date"] = data["end_date"]
        if data.get("start_date"):
            s["start_date"] = data["start_date"]
        if "features" in data:          # DPDK or Netgen AI bought since then, or ended
            s["features"] = data["features"]
        if data.get("license_proof"):
            s["license_proof"] = data["license_proof"]
        _write_session(s)
        return "ok", ""
    code = data.get("reason_code")
    if code in REVOCATION_CODES:
        if code == "SESSION_EXPIRED":
            return refresh()          # both tokens stale: try the refresh path once
        clear_session()
        _audit("online-signed-out", f"reason={code}")
        return "revoked", explain(code)
    # Server reached but refused the seat with a shape we don't recognise
    # (new backend version, INVALID with no code, 4xx). Treating this as
    # "offline" would silently extend access for OFFLINE_GRACE_HOURS, so
    # clear the session. 5xx / 429 is a transient server-side issue — keep
    # the session and let the offline grace window apply.
    if status >= 500 or status == 429:
        return "offline", f"License server busy (HTTP {status})."
    clear_session()
    _audit("online-signed-out", f"reason=UNRECOGNISED status={status} code={code or '-'}")
    msg = explain(code) if code else f"The license server refused this (HTTP {status})."
    return "revoked", msg


def package_key(version: str) -> Tuple[Optional[bytes], str]:
    """The key that opens the locked packages of a release (see
    utils/package_lock.py). (key, "") or (None, reason). Blocks.

    Asked like this, with the access token as Bearer:
        POST /licenses/package-key {"version": "0.5.448", "license_id": ...,
                                    "device_id": ..., and what sign_in() tells
                                    of this computer}
    Answers:
        {"status": "VALID", "key": "<32 bytes, base64>"}
        {"status": "INVALID", "reason_code": "LICENSE_EXPIRED"}, or another
        code that sign-in and heartbeat use, or PACKAGE_NOT_FOUND

    Without a sign-in, the key can be part of the offline activation code, as
    "package_keys": {"0.5.448": "<key>"}."""
    from utils.package_lock import secret_from_text

    def as_key(text: Any) -> Optional[bytes]:
        try:
            key = secret_from_text(text)
        except (AttributeError, TypeError, ValueError):
            return None
        return key if len(key) == 32 else None

    if not _read_session():
        key = as_key(_offline_package_keys().get(version))
        return (key, "") if key else (None, SIGN_IN_FIRST)
    for again in (True, False):
        s = _read_session() or {}
        status, data, err = _post("/licenses/package-key", {
            "version": version, "license_id": s.get("license_id"), "device_id": s.get("device_id"),
            **_client_info(),
        }, timeout=_TIMEOUT_CHECK, token=s.get("access_token"), server=s.get("server"))
        if status is None:
            return None, err
        if status == 200 and data.get("status") == "VALID":
            key = as_key(data.get("key"))
            if key:
                _audit("package-key", f"version={version} license={s.get('license_id')}")
                return key, ""
            return None, "The license server's answer can't be used. Try again later."
        code = data.get("reason_code")
        if again and (code == "SESSION_EXPIRED" or (status == 401 and not code)):
            if (_read_session() or {}).get("access_token") != s.get("access_token"):
                continue        # the client has checked in meanwhile
            state, why = refresh()
            if state != "ok":
                return None, why
            continue
        if code:
            return None, explain(code)
        if status in (404, 405):
            return None, "The license server can't give keys for packages yet. Ask for help."
        if status >= 500 or status == 429:
            return None, f"The license server is busy (HTTP {status}). Try again later."
        break
    return None, f"The license server refused this (HTTP {status})."


def _offline_package_keys() -> Dict[str, Any]:
    """The keys in the offline activation code, if that is valid here."""
    import base64
    lic = _license.load()
    if not lic.is_valid or not lic.jwt_token:
        return {}
    try:        # load() has checked its signature
        part = lic.jwt_token.split(".")[1]
        keys = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))).get("package_keys")
    except (ValueError, IndexError, AttributeError):
        return {}
    return keys if isinstance(keys, dict) else {}


def can_ask_for_keys(version: str) -> bool:
    """Whether package_key() has anything to go on. Asks nobody."""
    return bool(_read_session()) or version in _offline_package_keys()


def sign_out() -> str:
    """Free this computer's seat and forget the session. Returns a note
    (empty when the server confirmed)."""
    s = _read_session()
    note = ""
    if s and s.get("access_token"):
        status, _data, err = _post("/licenses/deactivate",
                                   {"device_fingerprint_hash": machine_fingerprint()},
                                   timeout=_TIMEOUT_CHECK, token=s["access_token"], server=s.get("server"))
        if status is None:
            note = ("Signed out on this computer, but the license server couldn't be reached, "
                    "so its seat is freed at the next sign-in elsewhere.")
    clear_session()
    _audit("online-signout", f"email={(s or {}).get('email', '')}")
    return note


# ── as a License ─────────────────────────────────────────────────

def proof() -> str:
    """The signed license of the session, "" when the license server sends none"""
    return str((_read_session() or {}).get("license_proof") or "").strip()


def load_session_license() -> Optional[License]:
    """The signed-in license as a `License`, or None when not signed in.
    Valid while its end date hasn't passed and the server was reached within
    OFFLINE_GRACE_HOURS."""
    s = _read_session()
    if not s:
        return None
    end = _date(s.get("end_date"))
    lt = (s.get("license_type") or "").upper()
    try:
        last_ok = _dt.datetime.fromisoformat(s.get("last_ok_at"))
    except (TypeError, ValueError):
        last_ok = None
    if end is not None and end < _dt.date.today():
        valid, reason = False, f"entitlement expired on {end.isoformat()}"
    elif last_ok is None or _now() - last_ok > _dt.timedelta(hours=OFFLINE_GRACE_HOURS):
        valid, reason = False, (
            f"couldn't reach the license server for over {OFFLINE_GRACE_HOURS} hours — "
            "connect to the network so NetGen can check in")
    else:
        valid, reason = True, "ok"
    return License(
        email=s.get("email", ""), license_id=s.get("license_id") or "",
        product_code=PRODUCT_CODE,
        license_type="TEAM" if lt == "ORGANISATION" else (lt or "INDIVIDUAL"),
        billing_type="TRIAL" if lt == "TRIAL" else "PAID",
        start_date=_date(s.get("start_date")), end_date=end,
        is_valid=valid, reason=reason,
        notes=[f"Signed in as {s.get('email', '')}."] if valid else [],
        features=_license.named_features(s.get("features")),
    )
