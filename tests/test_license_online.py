"""Online sign-in against the Tyllink license server (like NexTerm)."""
import datetime as dt
import json
from unittest.mock import MagicMock, patch

import pytest

from utils import license as lic_mod
from utils import license_online as online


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


VALID = {"license_status": "VALID", "license_id": "LIC-NETGEN-1", "device_id": "dev-1",
         "license_type": "INDIVIDUAL", "start_date": "2026-11-30",
         "end_date": (dt.date.today() + dt.timedelta(days=200)).isoformat(),
         "access_token": "acc", "refresh_token": "ref"}


def test_sign_in_takes_a_seat_and_load_uses_it():
    with patch("requests.post", return_value=_resp(200, VALID)) as post:
        lic, err = online.sign_in("pat@example.com", "pw")
    assert err == "" and lic.is_valid and lic.license_id == "LIC-NETGEN-1"
    url, body = post.call_args.args[0], post.call_args.kwargs["json"]
    assert url == online.DEFAULT_SERVER + "/licenses/validate"
    assert body["product_code"] == "netgen" and body["device_fingerprint_hash"] == "ab" * 32
    loaded = lic_mod.load()
    assert loaded.is_valid and loaded.email == "pat@example.com"


@pytest.mark.parametrize("code,expect", [
    ("INVALID_CREDENTIALS", "Wrong email or password"),
    ("PRODUCT_NOT_ENTITLED", "no NetGen license"),
    ("DEVICE_LIMIT_REACHED", "in use on other computers"),
])
def test_sign_in_refused_explains_why(code, expect):
    with patch("requests.post", return_value=_resp(200, {"license_status": "INVALID", "reason_code": code})):
        lic, err = online.sign_in("pat@example.com", "pw")
    assert lic is None and expect in err
    assert not online.has_session()


def test_unreachable_server_says_so():
    import requests
    with patch("requests.post", side_effect=requests.ConnectionError()):
        lic, err = online.sign_in("pat@example.com", "pw", server="http://127.0.0.1:9")
    assert lic is None and "Can't reach the license server" in err


def test_bare_host_means_the_api_root():
    assert online._api_root("http://127.0.0.1:8000") == "http://127.0.0.1:8000/api/v1"
    assert online._api_root("https://x/api/v1/licenses") == "https://x/api/v1"


def _signed_in():
    with patch("requests.post", return_value=_resp(200, VALID)):
        online.sign_in("pat@example.com", "pw")


def test_heartbeat_ok_rotates_tokens():
    _signed_in()
    with patch("requests.post", return_value=_resp(200, {"status": "VALID", "access_token": "acc2", "refresh_token": "ref2"})):
        assert online.heartbeat() == ("ok", "")
    s = json.loads((lic_mod.LICENSE_DIR / "online-session.json").read_text())
    assert (s["access_token"], s["refresh_token"]) == ("acc2", "ref2")


def test_seat_moved_elsewhere_signs_this_computer_out():
    _signed_in()
    with patch("requests.post", return_value=_resp(200, {"status": "INVALID", "reason_code": "DEVICE_MISMATCH"})):
        state, reason = online.heartbeat()
    assert state == "revoked" and "moved to another computer" in reason
    assert not online.has_session()
    assert not lic_mod.load().is_valid


def test_offline_keeps_working_within_grace_then_stops():
    _signed_in()
    import requests
    with patch("requests.post", side_effect=requests.ConnectionError()):
        assert online.heartbeat()[0] == "offline"
    assert lic_mod.load().is_valid                      # just checked in: fine offline
    s = json.loads((lic_mod.LICENSE_DIR / "online-session.json").read_text())
    s["last_ok_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=online.OFFLINE_GRACE_HOURS + 1)).isoformat()
    (lic_mod.LICENSE_DIR / "online-session.json").write_text(json.dumps(s))
    out = lic_mod.load()
    assert not out.is_valid and "check in" in out.reason


def test_sign_out_frees_the_seat():
    _signed_in()
    with patch("requests.post", return_value=_resp(200, {"status": "DEACTIVATED"})) as post:
        assert online.sign_out() == ""
    assert post.call_args.args[0].endswith("/licenses/deactivate")
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer acc"
    assert not online.has_session()


def test_check_in_picks_up_a_renewal():
    _signed_in()
    renewed = (dt.date.today() + dt.timedelta(days=565)).isoformat()
    with patch("requests.post", return_value=_resp(200, {"status": "VALID", "access_token": "a2", "refresh_token": "r2",
                                                         "end_date": renewed})):
        assert online.heartbeat() == ("ok", "")
    assert lic_mod.load().end_date.isoformat() == renewed


def test_default_server_is_production_api():
    assert online.DEFAULT_SERVER.startswith("https://")
    assert online.DEFAULT_SERVER.endswith("/api/v1")
    assert "127.0.0.1" not in online.DEFAULT_SERVER and "localhost" not in online.DEFAULT_SERVER
