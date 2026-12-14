"""v0.5.426 post-ship — OO1..OO5 license-review fixes.

Review of the online-license slice (Tyllink sign-in) turned up five
important correctness bugs. These tests pin the fixes so a future
refactor can't silently regress them.

- OO1 widgets/license_dialog.py:177  — Sign out button enabled for online sessions
- OO2 widgets/license_activation_dialog.py:_on_sign_in — server URL only
                                        saved AFTER successful sign-in
- OO3 utils/license_online.py:heartbeat — reachable non-VALID with unknown
                                        reason_code clears the session
                                        instead of 48 h of "offline"
- OO4 widgets/license_activation_dialog.py:_on_sign_in — surface lic.reason
                                        when err == "" (past-dated end_date)
- OO5 widgets/license_activation_dialog.py:run_activation_gate — signed_out
                                        reason shown via QMessageBox when
                                        is_activated() still covers (trial /
                                        local JWT would otherwise mask it)
"""
import ast
import datetime as dt
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from utils import license as lic_mod
from utils import license_online as online


# ── Fixture + helpers (same shape as test_license_online.py) ──────

@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(lic_mod, "LICENSE_DIR", tmp_path)
    monkeypatch.setattr(lic_mod, "LICENSE_FILE", tmp_path / "license.jwt")
    monkeypatch.setattr(lic_mod, "TRIAL_FILE", tmp_path / "trial.json")
    monkeypatch.setattr(lic_mod, "LICENSE_AUDIT_LOG", tmp_path / "audit.log", raising=False)
    monkeypatch.delenv("NETGEN_LICENSE_TOKEN", raising=False)
    monkeypatch.delenv("NETGEN_LICENSE_FILE", raising=False)
    monkeypatch.delenv(online.SERVER_ENV, raising=False)
    monkeypatch.setattr(lic_mod, "_SYSTEM_LICENSE_FILE", tmp_path / "none.jwt", raising=False)
    monkeypatch.setattr(online, "machine_fingerprint", lambda: "ab" * 32)
    return tmp_path


def _resp(status, body):
    r = MagicMock(status_code=status)
    r.json.return_value = body
    return r


VALID = {"license_status": "VALID", "license_id": "LIC-1", "device_id": "dev-1",
         "license_type": "INDIVIDUAL", "start_date": "2026-11-30",
         "end_date": (dt.date.today() + dt.timedelta(days=200)).isoformat(),
         "access_token": "acc", "refresh_token": "ref"}


def _signed_in():
    with patch("requests.post", return_value=_resp(200, VALID)):
        online.sign_in("pat@example.com", "pw")


REPO = Path(__file__).resolve().parents[1]


def _source(rel):
    return (REPO / rel).read_text(encoding="utf-8")


# ── OO1 — Sign-out button not clobbered for online session ────────

def test_oo1_dialog_refresh_enables_signout_for_online_session_no_jwt():
    """License dialog's _refresh must leave the Sign-out button enabled
    for an online-only session (jwt_token is None). The pre-existing
    stale `setEnabled(bool(lic.jwt_token))` that clobbered the new
    `setEnabled(self._online or ...)` has to be gone."""
    src = _source("widgets/license_dialog.py")
    tree = ast.parse(src)
    refresh = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_refresh":
            refresh = node
            break
    assert refresh is not None, "_refresh not found"
    # Count setEnabled calls on _deactivate_btn. Exactly one.
    calls = []
    for child in ast.walk(refresh):
        if not isinstance(child, ast.Call):
            continue
        fn = child.func
        if not (isinstance(fn, ast.Attribute) and fn.attr == "setEnabled"):
            continue
        inner = fn.value
        if (isinstance(inner, ast.Attribute)
                and isinstance(inner.value, ast.Name)
                and inner.value.id == "self"
                and inner.attr == "_deactivate_btn"):
            calls.append(child)
    assert len(calls) == 1, (
        f"_refresh has {len(calls)} setEnabled calls on _deactivate_btn, "
        "expected 1 — the stale second call that disabled Sign-out for "
        "online-only sessions must be removed")


# ── OO2 — save_server_url deferred until after successful sign-in ─

def test_oo2_save_server_url_called_after_sign_in_returns_valid():
    """In _on_sign_in, save_server_url must appear AFTER sign_in in
    source order, not before. A typo on a failed sign-in must not
    be persisted."""
    src = _source("widgets/license_activation_dialog.py")
    tree = ast.parse(src)
    on_signin = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_on_sign_in":
            on_signin = node
            break
    assert on_signin is not None
    save_pos = None
    signin_pos = None
    for child in ast.walk(on_signin):
        if not isinstance(child, ast.Call):
            continue
        fn = child.func
        name = (fn.attr if isinstance(fn, ast.Attribute)
                else fn.id if isinstance(fn, ast.Name) else "")
        if name == "save_server_url" and save_pos is None:
            save_pos = child.lineno
        if name == "sign_in" and signin_pos is None:
            signin_pos = child.lineno
    assert signin_pos is not None, "sign_in call not found in _on_sign_in"
    assert save_pos is not None, "save_server_url call not found in _on_sign_in"
    assert save_pos > signin_pos, (
        f"save_server_url (line {save_pos}) must come AFTER sign_in "
        f"(line {signin_pos}) — a typo'd URL must not be persisted "
        "when sign-in fails")


# ── OO3 — reachable non-VALID with unknown code → revoke ──────────

def test_oo3_unknown_reason_code_clears_session_instead_of_48h_offline():
    """Server returns HTTP 200 with status=INVALID and a reason_code the
    client doesn't know (new backend version). Must clear the session —
    NOT treat as 'offline' and keep load() valid for 48 h."""
    _signed_in()
    assert online.has_session()
    with patch("requests.post",
               return_value=_resp(200, {"status": "INVALID",
                                        "reason_code": "TRIAL_EXHAUSTED"})):
        state, _reason = online.heartbeat()
    assert state == "revoked"
    assert not online.has_session()
    # The user is no longer licensed after this.
    assert not lic_mod.load().is_valid


def test_oo3_unknown_reason_code_includes_status_in_message():
    """When the server gives no reason_code at all, the message should
    include the HTTP status so support can debug."""
    _signed_in()
    with patch("requests.post",
               return_value=_resp(418, {"status": "INVALID"})):
        state, reason = online.heartbeat()
    assert state == "revoked"
    assert "418" in reason


def test_oo3_server_5xx_still_falls_back_to_offline_not_revoked():
    """Transient server-side failure (500/502/503) must NOT clear the
    session — that would sign users out during a tyllink-be deploy."""
    _signed_in()
    with patch("requests.post",
               return_value=_resp(503, {"status": "ERROR"})):
        state, _reason = online.heartbeat()
    assert state == "offline"
    assert online.has_session()


def test_oo3_server_429_falls_back_to_offline():
    """Rate-limit from the server is transient — don't clear the seat."""
    _signed_in()
    with patch("requests.post",
               return_value=_resp(429, {"detail": "slow down"})):
        state, _reason = online.heartbeat()
    assert state == "offline"
    assert online.has_session()


def test_oo3_known_revocation_codes_still_revoke():
    """Regression check: the OO3 fallback must not break the existing
    REVOCATION_CODES path (DEVICE_MISMATCH, etc.)."""
    _signed_in()
    with patch("requests.post",
               return_value=_resp(200, {"status": "INVALID",
                                        "reason_code": "DEVICE_MISMATCH"})):
        state, reason = online.heartbeat()
    assert state == "revoked"
    assert "moved to another computer" in reason
    assert not online.has_session()


# ── OO4 — fall back to lic.reason when err is empty ───────────────

def test_oo4_dialog_falls_back_to_lic_reason_when_err_is_empty():
    """_on_sign_in: when sign_in returns (lic, '') but lic.is_valid is
    False (session stored with an already-past end_date), the UI must
    show lic.reason, not the generic 'Sign-in failed.'."""
    src = _source("widgets/license_activation_dialog.py")
    # Look for the fallback phrase: (err or (lic.reason if lic is not None else "")
    assert "lic.reason" in src, (
        "Expected _on_sign_in to fall back to lic.reason when err == ''")
    # The old code was literally `err or "Sign-in failed."` — guard
    # against regression by checking the fallback chain.
    tree = ast.parse(src)
    on_signin = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_on_sign_in":
            on_signin = node
            break
    assert on_signin is not None
    # Walk every attribute access `lic.reason` inside _on_sign_in.
    found = False
    for child in ast.walk(on_signin):
        if (isinstance(child, ast.Attribute)
                and child.attr == "reason"
                and isinstance(child.value, ast.Name)
                and child.value.id == "lic"):
            found = True
            break
    assert found, "_on_sign_in must reference lic.reason in the failure branch"


# ── OO5 — run_activation_gate surfaces signed_out_reason via QMessageBox ──

def test_oo5_run_activation_gate_notifies_when_activated_masks_signed_out():
    """When heartbeat returns 'revoked' but _lic.is_activated() is True
    (local trial/JWT covers), the function must still tell the user
    — before this fix the seat was cleared silently."""
    src = _source("widgets/license_activation_dialog.py")
    tree = ast.parse(src)
    gate = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "run_activation_gate":
            gate = node
            break
    assert gate is not None
    # QMessageBox.information must appear inside the function body.
    saw_msgbox = False
    for child in ast.walk(gate):
        if not isinstance(child, ast.Call):
            continue
        fn = child.func
        if (isinstance(fn, ast.Attribute) and fn.attr == "information"
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "QMessageBox"):
            saw_msgbox = True
            break
    assert saw_msgbox, (
        "run_activation_gate must show a QMessageBox when "
        "signed_out_reason is set and is_activated() is True")
    # Guard against someone deleting the if-signed_out_reason branch.
    assert "signed_out_reason" in ast.get_source_segment(src, gate)


# ── Smoke: all original tests still green shape ───────────────────

def test_all_fixes_coexist_with_happy_path():
    """Sign in, heartbeat ok, sign out — the full flow still works with
    all five fixes applied."""
    _signed_in()
    assert online.has_session()
    with patch("requests.post",
               return_value=_resp(200, {"status": "VALID",
                                        "access_token": "acc2",
                                        "refresh_token": "ref2"})):
        assert online.heartbeat() == ("ok", "")
    with patch("requests.post",
               return_value=_resp(200, {"status": "DEACTIVATED"})):
        online.sign_out()
    assert not online.has_session()
