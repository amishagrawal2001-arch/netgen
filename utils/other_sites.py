"""Does a request come from a page of another website?

Any page that somebody opens can make the browser send requests to this
server, and on a server without a login each of them would be obeyed.
Browsers say where such a request comes from. The desktop client, curl and
scripts say nothing, and are not concerned.
"""
from urllib.parse import urlsplit

_USUAL_PORT = {"http": 80, "https": 443}


def _place(address, scheme):
    """(name, port) of "name", "name:5050" or "[::1]:5050", or None."""
    try:
        parts = urlsplit(f"{scheme}://{address.strip()}")
        name, port = parts.hostname, parts.port
    except ValueError:
        return None
    return (name, port or _USUAL_PORT[scheme]) if name else None


def other_site(headers):
    """The website that sent the request, or None when it is a page of this
    server or no website at all."""
    page = headers.get("Origin")
    verdict = headers.get("Sec-Fetch-Site")
    if verdict:
        # The browser has compared the two itself, with the address that it
        # really used: right also behind a proxy that changes the host name.
        # It says so only over https and for localhost.
        return None if verdict in ("same-origin", "none") else (
            page or "another website")
    if page is None:
        return None
    scheme, _, address = page.partition("://")
    if scheme not in _USUAL_PORT:
        return page     # "null": a page that hides where it is from
    # A proxy puts the name that the browser used in X-Forwarded-Host. A
    # page of another website can't send that header: the browser first
    # asks this server whether it may, and gets no permission.
    names = [headers.get("Host") or "",
             *(headers.get("X-Forwarded-Host") or "").split(",")]
    here = _place(address, scheme)
    if here and here in [_place(name, scheme) for name in names if name]:
        return None
    return page
