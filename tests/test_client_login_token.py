"""The client sends a server's login token with every request to that server,
and to nobody else. Two small servers on this computer stand for two hosts."""
import http.server
import threading

import pytest
import requests

from traffic_client.server_retry_workers import ConnectionManager
from utils import server_login
from utils.server_manager import ServerManager


class _Host:
    """Notes the login of each request. /away redirects to `target`."""

    def __init__(self, name="127.0.0.1"):
        host = self
        self.seen, self.target = [], ""

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                host.seen.append(self.headers.get("Authorization"))
                away = self.path == "/away"
                self.send_response(302 if away else 200)
                if away:
                    self.send_header("Location", host.target)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            do_POST = do_GET

            def log_message(self, *_):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://{name}:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def hosts(monkeypatch):
    monkeypatch.setattr(requests.Session, "prepare_request",
                        requests.Session.prepare_request)
    monkeypatch.setattr(server_login, "_servers", {})
    monkeypatch.setenv("NETGEN_AUTH_TOKEN", "everyone")
    monkeypatch.setenv("NETRC", "/dev/null")
    monkeypatch.setenv("NO_PROXY", "*")
    server_login.install()
    server_login.install()      # a second time changes nothing
    pair = [_Host(), _Host("localhost")]
    yield pair
    for host in pair:
        host.close()


def _session_get(url):
    with requests.Session() as session:
        return session.get(url, timeout=5)


WAYS = {
    "requests.get": lambda url: requests.get(url, timeout=5),
    "requests.post": lambda url: requests.post(url, json={}, timeout=5),
    "a session": _session_get,
    "pooled get": lambda url: ConnectionManager().get(url),
    "pooled post": lambda url: ConnectionManager().post(url, json={}),
    "poller": lambda url: ConnectionManager().quick_get(url),
}


@pytest.mark.parametrize("way", WAYS)
def test_every_way_to_ask_a_server_carries_its_token(hosts, way):
    """Pooled sessions sent none, so a server with a login answered 401 to
    the statistics."""
    server_login.add(hosts[0].url, token="own")
    WAYS[way](hosts[0].url + "/api/interfaces")
    assert hosts[0].seen == ["Bearer own"]


@pytest.mark.parametrize("way", WAYS)
def test_nobody_else_gets_a_token(hosts, way):
    """Also not another program on the same computer, such as an AI service:
    all of localhost was trusted before."""
    server_login.add(hosts[0].url, token="own")
    WAYS[way](hosts[1].url + "/v1/models")
    WAYS[way](hosts[1].url.replace("localhost", "127.0.0.1") + "/v1/models")
    assert hosts[1].seen == [None, None]


@pytest.mark.parametrize("way", WAYS)
def test_a_redirect_does_not_take_the_token_along(hosts, way):
    hosts[0].target = hosts[1].url + "/collect"
    server_login.add(hosts[0].url, token="own")
    WAYS[way](hosts[0].url + "/away")
    assert hosts[0].seen == ["Bearer own"] and hosts[1].seen == [None]


def test_a_redirect_to_a_server_does_not_get_its_token(hosts):
    hosts[1].target = hosts[0].url + "/api/system/reboot"
    server_login.add(hosts[0].url, token="own")
    requests.get(hosts[1].url + "/away", timeout=5)
    assert hosts[0].seen == [None]


def test_each_server_gets_its_own_token(hosts):
    server_login.add(hosts[0].url, token="own")
    server_login.add(hosts[1].url)
    for host in hosts:
        requests.get(host.url, timeout=5)
    assert [h.seen for h in hosts] == [["Bearer own"], ["Bearer everyone"]]


def test_a_tab_that_adds_the_common_token_does_not_hide_the_own_one(hosts):
    """Some tabs add NETGEN_AUTH_TOKEN themselves."""
    server_login.add(hosts[0].url, token="own")
    requests.get(hosts[0].url, timeout=5, headers={"authorization": "Bearer everyone"})
    requests.get(hosts[0].url, timeout=5, headers={"Authorization": "Bearer typed"})
    assert hosts[0].seen == ["Bearer own", "Bearer typed"]


def test_the_headers_of_the_caller_stay_as_they_are(hosts):
    server_login.add(hosts[0].url, token="own")
    mine = {"Accept": "text/event-stream"}
    requests.get(hosts[0].url, headers=mine, timeout=5)
    assert mine == {"Accept": "text/event-stream"}


def test_no_token_at_all_sends_no_header(hosts, monkeypatch):
    monkeypatch.delenv("NETGEN_AUTH_TOKEN")
    server_login.add(hosts[0].url)
    requests.get(hosts[0].url, timeout=5)
    assert hosts[0].seen == [None]


# ---- which servers are known ----

A, B = "http://10.0.0.5:5050", "https://srv.example:5050"


@pytest.mark.parametrize("url, known", [
    (A + "/api/x", True), ("http://10.0.0.5:11434/", False),
    ("https://10.0.0.5:5050/", False), ("http://10.0.0.6:5050/", False),
    ("http://10.0.0.5:5050@evil.example/", False),
    ("http://evil.example\\@10.0.0.5:5050/", False),
    ("https://SRV.example:5050/", True), ("ftp://10.0.0.5:5050/", False),
    ("", False), (None, False),
])
def test_scheme_host_and_port_decide(hosts, url, known):
    for server in (A, B):
        server_login.add(server)
    assert server_login.token_for(url) == ("everyone" if known else "")


def test_servers_of_a_saved_session_are_known_too(hosts):
    """Only servers from the Add dialog and an old text file were."""
    manager = ServerManager()
    manager.register_server("a", A + "/", 0)
    server_login.add(A, token="own")
    manager.initialize_from_server_interfaces([{"address": A, "tg_id": 0},
                                               {"address": B, "tg_id": 1}])
    assert server_login.token_for(A) == "own"       # its own one stays
    assert server_login.token_for(B) == "everyone"


def test_a_removed_server_gets_nothing_any_more(hosts):
    manager = ServerManager()
    manager.register_server("a", A, 0)
    manager.register_server("b", B, 1)
    manager.unregister_server("a")
    assert (server_login.token_for(A), server_login.token_for(B)) == ("", "everyone")
    manager.initialize_from_server_interfaces([])
    assert server_login.token_for(B) == ""
