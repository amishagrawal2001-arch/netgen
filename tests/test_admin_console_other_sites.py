"""A website that an operator has open can't control the server."""
import io
import socket

import pytest

from tests.admin_console_host import server  # noqa: F401
from utils.other_sites import other_site

EVIL = "https://evil.example"


def reboot(server, headers, host="10.0.0.5:5050"):
    return server.client.post(
        "/api/system/reboot", headers={"Host": host, **headers})


def reboots(server):
    return server.host.ran("reboot")


@pytest.mark.parametrize("headers", [
    {"Origin": EVIL},
    {"Origin": "http://10.0.0.6:5050"},
    # Another program on the same server, maybe of another user.
    {"Origin": "http://10.0.0.5:8888"},
    {"Origin": "http://10.0.0.5"},
    # Sandboxed frames and local files hide where they are from.
    {"Origin": "null"},
    {"Origin": "file://"},
    {"Origin": "http://"},
    {"Origin": "http://[bad"},
    # A form that comes without Origin.
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
    {"Sec-Fetch-Site": "cross-site", "Origin": "http://10.0.0.5:5050"},
    # What a proxy adds does not help the other site.
    {"Origin": EVIL, "X-Forwarded-Host": "netgen.lab"},
])
def test_other_sites_are_refused(server, headers):
    r = reboot(server, headers)
    answer = r.get_json()
    assert (r.status_code, answer["code"]) == (403, "OTHER_SITE")
    assert "another website" in answer["error"]
    assert reboots(server) == []


@pytest.mark.parametrize("host,headers", [
    # The client, curl and scripts.
    ("10.0.0.5:5050", {}),
    # The admin page, by address, name, IPv6 and port forward.
    ("10.0.0.5:5050", {"Origin": "http://10.0.0.5:5050"}),
    ("Netgen.Lab:5050", {"Origin": "http://netgen.lab:5050"}),
    ("[fd00::5]:5050", {"Origin": "http://[fd00::5]:5050"}),
    ("localhost:15050", {"Origin": "http://localhost:15050",
                         "Sec-Fetch-Site": "same-origin"}),
    # Behind a proxy that keeps the name, with and without its port.
    ("netgen.lab", {"Origin": "https://netgen.lab"}),
    ("netgen.lab:443", {"Origin": "https://netgen.lab"}),
    ("netgen.lab", {"Origin": "http://netgen.lab:80"}),
    # Behind a proxy that puts its own address in Host.
    ("127.0.0.1:5050", {"Origin": "https://netgen.lab",
                        "Sec-Fetch-Site": "same-origin"}),
    ("127.0.0.1:5050", {"Origin": "http://netgen.lab:8080",
                        "X-Forwarded-Host": "netgen.lab:8080"}),
    ("127.0.0.1:5050", {"Origin": "https://netgen.lab",
                        "X-Forwarded-Host": "netgen.lab, inner.lab"}),
])
def test_the_own_page_and_programs_go_on(server, host, headers):
    assert reboot(server, {**headers}, host).status_code == 200
    assert len(reboots(server)) == 1


def test_a_form_of_another_site_uploads_no_package(server):
    r = server.client.post(
        "/api/admin/upgrade_wheel",
        data={"wheel": (io.BytesIO(b"x"), "ostg_trafficgen-9-py3-none-any.whl")},
        headers={"Origin": EVIL})
    assert r.status_code == 403
    assert not (server.state / "upgrade").exists()


def test_no_website_may_read_the_answers(server):
    """The browser asks first (OPTIONS) and gets no permission, neither to
    read nor to send headers such as X-Forwarded-Host."""
    client = server.client
    asked = client.options("/api/system/reboot", headers={
        "Origin": EVIL, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-forwarded-host"})
    read = client.get("/api/health", headers={"Origin": EVIL})
    assert read.status_code == 200
    for r in (asked, read):
        assert not [h for h in r.headers if h[0].startswith("Access-Control")]


def test_reading_is_not_refused(server):
    assert server.client.get("/api/admin/actions", headers={
        "Sec-Fetch-Site": "cross-site"}).status_code == 200


@pytest.fixture
def session(server, monkeypatch, tmp_path):
    """Two saved streams, and one in memory."""
    from utils import path_utils
    monkeypatch.setattr(path_utils, "get_ostg_data_directory",
                        lambda: str(tmp_path))
    file = tmp_path / "stream_session.json"
    file.write_text('{"ens2f0": ["old", "older"]}')
    monkeypatch.setattr(server.srv, "STREAMS", {"ens2f0": ["now"]},
                        raising=False)
    return file


# What a browser sends for <img src="http://10.0.0.5:5050/..."> on any
# website: without https it does not say from where.
PICTURE = {"Host": "10.0.0.5:5050", "Accept": "image/*",
           "User-Agent": "Mozilla/5.0", "Referer": EVIL}


@pytest.mark.parametrize("path", ["save", "load"])
def test_a_picture_on_a_website_changes_no_streams(server, session, path):
    before = session.read_text()
    r = server.client.get(f"/api/streams/{path}", headers=PICTURE)
    assert r.status_code == 405
    assert session.read_text() == before
    assert server.srv.STREAMS == {"ens2f0": ["now"]}


def test_streams_are_saved_and_loaded_by_programs(server, session):
    client = server.client
    assert client.post("/api/streams/load").get_json()["streams"] == {
        "ens2f0": ["old", "older"]}
    server.srv.STREAMS = {"ens2f0": ["new"]}
    assert client.post("/api/streams/save").status_code == 200
    assert session.read_text() == '{"ens2f0": ["new"]}'
    assert client.post("/api/streams/load", headers={
        "Origin": EVIL}).status_code == 403


# ---- a website that gave its own name the address of this server ----

@pytest.fixture
def names(monkeypatch, tmp_path):
    from utils import other_sites
    (tmp_path / "hosts").write_text(
        "127.0.0.1 localhost\n10.0.0.5 traffic.corp.example tg  # old name\n")
    (tmp_path / "resolv.conf").write_text(
        "nameserver 10.0.0.2\nsearch lab.example.com Eng.Example.com\n")
    for name, file in (("HOSTS_FILE", "hosts"), ("RESOLV_CONF", "resolv.conf")):
        monkeypatch.setattr(other_sites, name, str(tmp_path / file),
                            raising=False)
    monkeypatch.setattr(socket, "gethostname", lambda: "Srv06.old.example")
    monkeypatch.delenv("NETGEN_ALLOWED_HOSTS", raising=False)


BROWSER = {"User-Agent": "Mozilla/5.0", "Accept-Language": "en"}


@pytest.mark.parametrize("host,more", [
    ("evil.example:5050", {}),
    ("10.0.0.5.nip.io:5050", {}),
    ("srv06.evil.example", {}),
    ("evil.example:5050", {"User-Agent": "curl/8"}),    # a page can say so
    # A proxy without https that takes any name.
    ("127.0.0.1:5050", {"X-Forwarded-Host": "evil.example"}),
])
def test_a_page_under_a_strange_name_reads_and_changes_nothing(
        server, names, host, more, caplog, monkeypatch):
    caplog.set_level("WARNING")
    monkeypatch.setattr(server.srv, "_STRANGE_NAMES", set(), raising=False)
    headers = {**BROWSER, **more}
    for _ in range(2):
        read = server.client.get("/api/admin/actions",
                                 headers={"Host": host, **headers})
        assert (read.status_code, read.get_json()["code"]) == (
            403, "UNKNOWN_NAME")
    assert "NETGEN_ALLOWED_HOSTS" in read.get_json()["error"]
    name = more.get("X-Forwarded-Host") or host
    done = reboot(server, {**headers, "Origin": f"http://{name}"}, host)
    assert (done.status_code, reboots(server)) == (403, [])
    # The log names it once, however often the page asks.
    assert len([m for m in caplog.messages if "not known as a name" in m]) == 1


@pytest.mark.parametrize("host,more", [
    ("10.0.0.5:5050", {}), ("[fd00::5]:5050", {}), ("localhost:15050", {}),
    ("srv06:5050", {}), ("tg", {}), ("TRAFFIC.corp.example:5050", {}),
    ("srv06.old.example", {}), ("srv06.lab.example.com:5050", {}),
    ("srv06.eng.example.com", {}), ("netgen.lab:5050", {}),
    ("box.home.arpa", {}),
    # Over https the certificate has proven the name.
    ("127.0.0.1:5050", {"X-Forwarded-Host": "netgen.example.com",
                        "Sec-Fetch-Site": "same-origin"}),
    ("netgen.example.com", {"Origin": "https://netgen.example.com"}),
])
def test_the_page_works_under_the_names_of_the_server(
        server, names, host, more):
    headers = {"Host": host, **BROWSER, **more}
    assert server.client.get("/api/admin/actions",
                             headers=headers).status_code == 200
    headers.setdefault("Origin", f"http://{host}")
    assert reboot(server, headers, host).status_code == 200


def test_programs_may_use_any_name(server, names):
    """The desktop client, curl and scripts are no danger."""
    for agent in ("python-requests/2.32", "curl/8.5"):
        assert server.client.get("/api/admin/actions", headers={
            "Host": "tg.example.com", "User-Agent": agent}).status_code == 200


def test_more_names_can_be_allowed(server, names, monkeypatch):
    monkeypatch.setenv("NETGEN_ALLOWED_HOSTS", "a.example, TG.example.com")
    r = server.client.get("/api/admin/actions", headers={
        **BROWSER, "Host": "tg.example.com:5050"})
    assert r.status_code == 200


def test_with_a_login_any_name_will_do(server, names, monkeypatch):
    """The page of another website has no token."""
    monkeypatch.setattr(server.srv, "_AUTH_TOKEN_MAP", {"abc": "admin"})
    headers = {**BROWSER, "Host": "tg.example.com"}
    get = server.client.get
    assert get("/api/admin/actions", headers=headers).status_code == 401
    assert get("/api/admin/actions", headers={
        **headers, "Authorization": "Bearer abc"}).status_code == 200
    assert get("/admin", headers=headers).status_code == 200


def test_no_website_can_put_the_page_in_a_frame(server):
    r = server.client.get("/admin")
    assert r.headers["X-Frame-Options"] == "DENY"


def test_the_refusal_is_in_the_log(server, caplog):
    caplog.set_level("WARNING")
    reboot(server, {"Origin": EVIL})
    line = next(m for m in caplog.messages if "[OTHER SITE]" in m)
    assert EVIL in line and "/api/system/reboot" in line and "127.0.0.1" in line


def test_a_request_without_a_host_name():
    assert other_site({"Origin": "http://a"}) == "http://a"
    assert other_site({}) is None
