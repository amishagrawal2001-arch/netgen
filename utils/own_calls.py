"""How the server logs in to its own API.

The status monitors, the device import and the RFC 2544 test call the
server like any client does, so they need a login once one is set. They
use a token that is made at every start, lives in memory only, and works
only from the server itself.
"""
import hmac
import secrets

_TOKEN = secrets.token_hex(32)
_OWN_ADDRESSES = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}

# Enough for all of these calls; none of them needs more.
ROLE = "operator"


def login():
    """Headers for a call to this server's own API."""
    return {"Authorization": f"Bearer {_TOKEN}"}


def _call(method, url, **options):
    import requests
    with requests.Session() as session:
        # Without the settings of the system: behind a company proxy they
        # sent these calls, and the token, to that proxy.
        session.trust_env = False
        return session.request(method, url, headers=login(), **options)


def get(url, **options):
    """requests.get for this server's own API, with the login."""
    return _call("GET", url, **options)


def post(url, **options):
    """requests.post for this server's own API, with the login."""
    return _call("POST", url, **options)


def is_own(token, caller):
    """Is this the server's own token, sent from the server itself?"""
    return caller in _OWN_ADDRESSES and hmac.compare_digest(
        token.encode("utf-8", "replace"), _TOKEN.encode())


def hide(text):
    """`text` without the token."""
    return text.replace(_TOKEN, "[REDACTED]")
