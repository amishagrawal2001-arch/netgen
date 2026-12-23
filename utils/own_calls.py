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


def is_own(token, caller):
    """Is this the server's own token, sent from the server itself?"""
    return caller in _OWN_ADDRESSES and hmac.compare_digest(
        token.encode("utf-8", "replace"), _TOKEN.encode())


def hide(text):
    """`text` without the token."""
    return text.replace(_TOKEN, "[REDACTED]")
