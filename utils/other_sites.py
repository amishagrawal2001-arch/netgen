"""Does a request come from a page of another website?

Any page that somebody opens can make the browser send requests to this
server, and on a server without a login each of them would be obeyed.
Browsers say where such a request comes from. The desktop client, curl and
scripts say nothing, and are not concerned.
"""
import ipaddress
import re
import socket
from urllib.parse import urlsplit

_USUAL_PORT = {"http": 80, "https": 443}

# Nobody can buy a name with these endings on the internet.
_INSIDE_ONLY = {"corp", "home", "internal", "intranet", "lab", "lan", "local",
                "localdomain", "localhost", "private", "test"}
HOSTS_FILE = "/etc/hosts"
RESOLV_CONF = "/etc/resolv.conf"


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


def _lines(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return [line.partition("#")[0].split() for line in f]
    except OSError:
        return []


def _own_names():
    """The full names of this server. From files, because asking a name
    server can take half a minute."""
    names = {name.lower() for line in _lines(HOSTS_FILE) for name in line[1:]}
    host = socket.gethostname().lower()
    names.add(host)
    for line in _lines(RESOLV_CONF):
        if line and line[0] in ("search", "domain"):
            names.update(f"{host.partition('.')[0]}.{domain.lower().strip('.')}"
                         for domain in line[1:])
    return names


def _is_own_name(name, allowed):
    try:
        ipaddress.ip_address(name.partition("%")[0])
        return True
    except ValueError:
        pass
    name = name.lower().rstrip(".")
    return ("." not in name or name.rpartition(".")[2] in _INSIDE_ONLY
            or name.endswith(".home.arpa") or name in allowed
            or name in _own_names())


def from_browser(headers):
    """Does a browser send this, and not the client, curl or a script? A
    page can change some of these headers, but not hide all of them."""
    return bool("Origin" in headers or "Accept-Language" in headers
                or "Sec-Fetch-Site" in headers
                or (headers.get("User-Agent") or "").startswith("Mozilla"))


def strange_name(headers, allowed=""):
    """The name that a browser used for this server, when this server does
    not know it; else None. `allowed`: more names, as "a.example b.example".

    A website can give its own name the address of this server. Its page
    then counts as a page of this server, and the browser lets it read and
    send everything. Its name gives it away. An address, a name without a
    dot or a name inside the company network can't be made that way, nor
    can a page over https, which needs a certificate for the name.
    """
    if headers.get("Sec-Fetch-Site") or (
            headers.get("Origin") or "").startswith("https://"):
        return None     # browsers say the first only over https
    if not from_browser(headers):
        return None
    more = {name.lower() for name in re.split(r"[\s,]+", allowed) if name}
    for address in (headers.get("Host") or "",
                    *(headers.get("X-Forwarded-Host") or "").split(",")):
        if not address.strip():
            continue
        place = _place(address, "http")
        if place is None or not _is_own_name(place[0], more):
            return place[0] if place else address
    return None
