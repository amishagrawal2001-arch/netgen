"""The key of a locked package, from a pretend license server over real http."""
from __future__ import annotations

from dataclasses import replace

import pytest

from tests.pretend_license_server import EMAIL, PASSWORD, SECRET, LicenseServer
from tests.test_license_online import home  # noqa: F401 - a place of its own for the license files
from utils import license_online as online
from utils import package_lock

KEY = package_lock.release_key(SECRET, "1.2.3")
SALT = bytes(range(32, 64))
PACKAGE = package_lock.Header(
    name="netgen-server-1.2.3-linux-x86_64.tar.gz", version="1.2.3", size=1, sha256="0" * 64, salt=SALT,
    key_check=package_lock._key_check(KEY, SALT), raw=b"")


@pytest.fixture
def server():
    it = LicenseServer()
    yield it
    it.close()


@pytest.fixture
def signed_in(server):
    lic, why = online.sign_in(EMAIL, PASSWORD, server=server.url)
    assert lic is not None, why
    server.asked.clear()
    return server


def test_the_key_comes_with_the_license(signed_in, home):  # noqa: F811
    assert online.package_key(PACKAGE) == (KEY, "")
    (path, body, token), = signed_in.asked
    assert path == "package-key" and token == "acc-1"
    assert {k: body[k] for k in ("version", "salt", "key_check", "license_id", "device_id", "product_code",
                                 "device_fingerprint_hash")} == {
        "version": "1.2.3", "salt": SALT.hex(), "key_check": PACKAGE.key_check, "license_id": "LIC-1", "device_id": "dev-1", "product_code": "netgen",
        "device_fingerprint_hash": "ab" * 32}
    # It is kept nowhere.
    for f in home.rglob("*"):
        if f.is_file():
            text = f.read_text()
            assert package_lock.key_text(KEY) not in text and KEY.hex() not in text, f
    assert "event=package-key version=1.2.3 license=LIC-1" in (home / "audit.log").read_text()


def test_an_old_session_is_renewed_once(signed_in):
    signed_in.tokens = 5
    session = online._read_session()
    online._write_session({**session, "access_token": "acc-4", "refresh_token": "ref-5"})
    assert online.package_key(PACKAGE) == (KEY, "")
    assert signed_in.paths() == ["package-key", "validate", "package-key"]
    assert online._read_session()["access_token"] == "acc-6"


def test_a_check_in_at_the_same_moment_is_used(signed_in, monkeypatch):
    """Two renewals with one refresh token would end the session."""
    real, first = online._post, []

    def post(path, *a, **k):
        if path.endswith("package-key") and not first:
            first.append(1)
            assert online.heartbeat() == ("ok", "")
        return real(path, *a, **k)
    monkeypatch.setattr(online, "_post", post)
    assert online.package_key(PACKAGE) == (KEY, "")
    assert signed_in.paths() == ["heartbeat", "package-key", "package-key"]


def test_a_session_that_ended_says_so_and_does_not_go_round_in_circles(signed_in):
    online._write_session({**online._read_session(), "access_token": "old", "refresh_token": "old"})
    assert online.package_key(PACKAGE) == (None, "Your session ended. Sign in again.")
    assert signed_in.paths() == ["package-key", "validate"]
    assert not online.has_session()
    # Renewed, and still refused
    online.sign_in(EMAIL, PASSWORD, server=signed_in.url)
    signed_in.asked.clear()
    signed_in.answer = (401, {})
    key, why = online.package_key(PACKAGE)
    assert key is None and why and signed_in.paths() == ["package-key", "validate", "package-key"]


@pytest.mark.parametrize("state, words", [
    ({"refuse": "LICENSE_EXPIRED"}, online.explain("LICENSE_EXPIRED")),
    ({"refuse": "SEAT_REVOKED"}, online.explain("SEAT_REVOKED")),
    ({"secret": b"another secret of the build......"}, "The license server has no key for this package. Ask for help."),
    ({"answer": (404, {})}, "The license server can't give keys for packages yet. Ask for help."),
    ({"answer": (502, {})}, "The license server is busy (HTTP 502). Try again later."),
    ({"answer": (429, {})}, "The license server is busy (HTTP 429). Try again later."),
    ({"answer": (403, {})}, "The license server refused this (HTTP 403)."),
    ({"answer": (200, {"status": "VALID"})}, "The license server's answer can't be used. Try again later."),
    ({"answer": (200, {"status": "VALID", "key": "AAAA"})},
     "The license server's answer can't be used. Try again later."),
    ({"answer": (200, {"status": "VALID", "key": ["x"]})},
     "The license server's answer can't be used. Try again later."),
])
def test_every_refusal_has_a_plain_reason(signed_in, state, words):
    signed_in.__dict__.update(state)
    assert online.package_key(PACKAGE) == (None, words)


def test_a_license_server_that_is_not_there(signed_in):
    signed_in.close()
    key, why = online.package_key(PACKAGE)
    assert key is None and why.startswith("Can't reach the license server at http://127.0.0.1:")
    assert online.has_session()


def test_nobody_signed_in(server):
    assert not online.has_session()
    assert online.package_key(PACKAGE) == (None, online.SIGN_IN_FIRST) and server.asked == []


def test_the_keys_of_later_releases_can_not_be_collected(signed_in):
    """A license that ends would open them for ever."""
    for guess in (replace(PACKAGE, version="1.2.4"), replace(PACKAGE, salt=bytes(32)),
                  replace(PACKAGE, key_check="0" * 32)):
        assert online.package_key(guess) == (None, online.explain("PACKAGE_NOT_FOUND"))
    assert signed_in.keys == 0


def test_the_same_key_as_on_the_license_server():
    """Its project has a test with these values too. If they have to change,
    released packages no longer open."""
    key = package_lock.release_key(SECRET, "0.5.448")
    assert package_lock.key_text(SECRET) == "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"
    assert package_lock.key_text(key) == "YP9m3OM7jh5ON3A_xqk1c4PtZSpYrqqaG2YoZcYJcLE"
    assert package_lock._key_check(key, SALT) == "70f4e737b3c48f28ab209a08f387b61d"
