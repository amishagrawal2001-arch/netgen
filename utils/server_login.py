"""The login token for each netgen server, added at one place.

install() is called once, by the client. After it every request of the
`requests` package gets the token, also those of a requests.Session, but only
when it goes to a server that the user added: same scheme, host and port.
Nothing else gets one: not GitHub, not an AI service, not another program on
the same computer. `requests` drops the header when a server redirects to
another host.
"""
from __future__ import annotations

import os

import requests
from urllib3.util import parse_url

_PORTS = {"http": 80, "https": 443}
_servers = {}       # (scheme, host, port) -> its own token, or ""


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


def add(address, token=None) -> None:
    """This is a netgen server of the user. Without `token` the one it has
    stays; a server without its own gets NETGEN_AUTH_TOKEN."""
    origin = _origin(address)
    if origin:
        _servers[origin] = str(token or "").strip() or _servers.get(origin, "")


def remove(address) -> None:
    _servers.pop(_origin(address), None)


def _default() -> str:
    return os.environ.get("NETGEN_AUTH_TOKEN", "").strip()


def token_for(address) -> str:
    """The token for a request to this address, or ""."""
    own = _servers.get(_origin(address))
    return "" if own is None else own or _default()


def _with_token(headers, url):
    token = token_for(url)
    if not token:
        return headers
    given = {str(k).lower(): v for k, v in (headers or {}).items()}.get("authorization")
    # Some tabs add NETGEN_AUTH_TOKEN themselves. The server's own one wins.
    if given and given != f"Bearer {_default()}":
        return headers
    rest = {k: v for k, v in (headers or {}).items() if str(k).lower() != "authorization"}
    return {**rest, "Authorization": f"Bearer {token}"}


def install() -> None:
    """Every request of this program carries the token of its server."""
    prepare = requests.Session.prepare_request
    if getattr(prepare, "adds_server_login", False):
        return

    # Runs once for each request and not again for a redirect.
    def prepare_request(self, request):
        request.headers = _with_token(request.headers, request.url)
        return prepare(self, request)

    prepare_request.adds_server_login = True
    requests.Session.prepare_request = prepare_request
