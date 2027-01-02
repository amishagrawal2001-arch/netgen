"""The login token for each netgen server, and the license of the user, added
at one place.

install() is called once, by the client. After it every request of the
`requests` package gets the token, also those of a requests.Session, but only
when it goes to a server that the user added: same scheme, host and port.
Nothing else gets one: not GitHub, not an AI service, not another program on
the same computer. The same for the license, which goes along with what can
start something. Both are dropped when a server redirects to another host.
"""
from __future__ import annotations

import logging
import os
import re

import requests
from urllib3.util import parse_url

from utils.server_license import HEADER

_PORTS = {"http": 80, "https": 443}
_servers = {}       # (scheme, host, port) -> its own token, or ""
_removed = {}       # tokens of removed servers: never sent, for a way back
_license = [lambda: ""]     # says the signed license, see utils.server_license

# In a header, `requests` refuses these with an error text that contains the
# whole token, and that text would end in a log.
_NOT_IN_A_TOKEN = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
logger = logging.getLogger(__name__)


def _origin(address):
    text = str(address or "").strip()
    try:
        # What requests itself uses, so both agree on the host.
        url = parse_url(text if "://" in text else f"http://{text}")
    except Exception:  # noqa: BLE001
        return None
    if url.scheme not in _PORTS or not url.host:
        return None
    return url.scheme, url.host.lower(), url.port or _PORTS[url.scheme]


def same_server(one, other) -> bool:
    return _origin(one) == _origin(other)


def fault_in(token) -> str:
    """Why this cannot be a token, or "". The answer does not repeat it."""
    if _NOT_IN_A_TOKEN.search(str(token or "").strip()):
        return ("The token contains a line break or another control character. "
                "Copy it again as one line.")
    return ""


def _clean(token) -> str:
    return "" if fault_in(token) else str(token or "").strip()


def add(address, token=None) -> None:
    """This is a netgen server of the user. Without `token` the one it has,
    or had before it was removed, stays; a server without its own gets
    NETGEN_AUTH_TOKEN."""
    origin = _origin(address)
    if origin:
        before = _removed.pop(origin, "")
        _servers[origin] = _clean(token) or _servers.get(origin) or before


def remove(address, others=()) -> None:
    """Send nothing to this server any more, unless one of the `others`, the
    addresses that stay in the list, is the same server."""
    origin = _origin(address)
    if origin in {_origin(o) for o in others}:
        return
    token = _servers.pop(origin, "")
    if token:
        _removed[origin] = token


def _default() -> str:
    return _clean(os.environ.get("NETGEN_AUTH_TOKEN"))


def suggested_for(address) -> str:
    """The token to offer in a window where the user can change it."""
    return _servers.get(_origin(address)) or _default()


def token_for(address) -> str:
    """The token for a request to this address, or ""."""
    own = _servers.get(_origin(address))
    return "" if own is None else own or _default()


def _with_token(headers, url):
    if any(str(k).lower() == "authorization" and fault_in(v)
           for k, v in (headers or {}).items()):
        headers = {k: v for k, v in headers.items() if str(k).lower() != "authorization"}
    token = token_for(url)
    if not token:
        return headers
    given = {str(k).lower(): v for k, v in (headers or {}).items()}.get("authorization")
    # Some tabs add NETGEN_AUTH_TOKEN themselves. The server's own one wins.
    if given and given != f"Bearer {_default()}":
        return headers
    rest = {k: v for k, v in (headers or {}).items() if str(k).lower() != "authorization"}
    return {**rest, "Authorization": f"Bearer {token}"}


def _with_license(headers, method, url):
    if str(method).upper() not in ("POST", "PUT") or _origin(url) not in _servers:
        return headers
    try:
        signed = _license[0]()
    except Exception as exc:  # noqa: BLE001 - the server says what it lacks
        logger.warning(f"The license can't be read: {exc}")
        signed = ""
    return {**(headers or {}), HEADER: signed} if signed else headers


def install(license=None) -> None:
    """Every request of this program carries the token of its server.
    license: a function that says the signed license, or "" """
    if license is not None:
        _license[0] = license
    prepare, login_there = requests.Session.prepare_request, requests.Session.rebuild_auth
    if getattr(prepare, "adds_server_login", False):
        return
    fault = fault_in(os.environ.get("NETGEN_AUTH_TOKEN"))
    if fault:
        logger.warning(f"NETGEN_AUTH_TOKEN is not used. {fault}")

    # Runs once for each request and not again for a redirect.
    def prepare_request(self, request):
        request.headers = _with_license(
            _with_token(request.headers, request.url), request.method, request.url)
        return prepare(self, request)

    def rebuild_auth(self, redirected, response):
        if self.should_strip_auth(response.request.url, redirected.url):
            redirected.headers.pop(HEADER, None)
        return login_there(self, redirected, response)

    prepare_request.adds_server_login = True
    requests.Session.prepare_request = prepare_request
    requests.Session.rebuild_auth = rebuild_auth
