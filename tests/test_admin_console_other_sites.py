"""A website that an operator has open can't control the server."""
import io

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


def test_reading_is_not_refused_but_a_read_that_writes_is(server):
    get = server.client.get
    other = {"Sec-Fetch-Site": "cross-site"}
    assert get("/api/admin/actions", headers=other).status_code == 200
    assert get("/api/streams/load", headers=other).status_code == 403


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
