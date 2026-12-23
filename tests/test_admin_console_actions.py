"""What was done to the server, by whom, and what the log keeps of it."""
import hashlib
import io
import json
import logging
import os
import zipfile

import pytest

from tests.admin_console_host import PAGE, server  # noqa: F401

CALLER = {"REMOTE_ADDR": "10.9.9.9"}


def post(server, path, body=None, **kw):
    kw.setdefault("environ_base", CALLER)
    return server.client.post(path, json=body or {}, **kw)


def last(server, limit=1):
    r = server.client.get(f"/api/admin/actions?limit={limit}")
    return r.get_json()["actions"]


@pytest.fixture
def cards(server, monkeypatch):
    """A test card that takes every order."""
    host = server.host
    for words in (("ip", "link", "set"), ("ip", "addr", "add"),
                  ("ip", "addr", "del"), ("ip", "addr", "show"),
                  ("ip", "link", "show"), ("ip", "-d"), ("apt-get",)):
        host.answer(*words)
    real = os.path.isdir
    monkeypatch.setattr(os.path, "isdir", lambda p: (
        True if str(p).startswith("/sys/class/net/") else real(p)))
    monkeypatch.setattr(server.srv, "_dep_installed",
                        lambda dep: bool(host.ran("apt-get")))
    return server


ADDRESS = {"iface": "ens2f0", "address": "10.0.0.6", "prefix_len": 24}

ACTIONS = [
    ("/api/system/restart_service", {}, "restart", ""),
    ("/api/system/reboot", {}, "reboot", ""),
    ("/api/admin/iface/ens2f0/up", {}, "iface_up", "ens2f0"),
    ("/api/admin/iface/ens2f0/down", {}, "iface_down", "ens2f0"),
    ("/api/admin/iface/ens2f0/reset", {}, "iface_reset", "ens2f0"),
    ("/api/interfaces/ens2f0/admin", {"state": "down"}, "iface_down",
     "ens2f0"),
    ("/api/interface/reset", {"interface": "ens2f0"}, "interface_reset",
     "ens2f0"),
    ("/api/admin/interface_ip", {**ADDRESS, "action": "add"}, "address_add",
     "ens2f0"),
    ("/api/admin/interface_ip", {**ADDRESS, "action": "remove"},
     "address_remove", "ens2f0"),
    ("/api/device/cleanup", {"interface": "ens2f0"}, "address_remove",
     "ens2f0"),
    ("/api/dpdk/bind", {"interface": "ens2f0"}, "bind", "ens2f0"),
    ("/api/dpdk/unbind", {"pci": "0000:2b:00.0"}, "unbind", "0000:2b:00.0"),
    ("/api/admin/deps/install", {"name": "lldpd"}, "install_package",
     "lldpd"),
]


@pytest.mark.parametrize("path, body, action, target", ACTIONS)
def test_every_action_is_in_the_list(cards, path, body, action, target):
    r = post(cards, path, body)
    assert r.status_code == 200, r.get_json()
    row, = last(cards, 20)
    assert (row["action"], row["target"], row["caller"], row["forced"],
            row["rc"]) == (action, target, "10.9.9.9", False, "ok")


@pytest.mark.parametrize("path, body, action, target", [
    row for row in ACTIONS
    # these have nothing that force could go past
    if row[2] not in ("iface_up", "address_add", "install_package")
])
def test_a_forced_action_says_so(cards, path, body, action, target):
    assert post(cards, path, {**body, "force": True}).status_code == 200
    row, = last(cards, 20)
    assert (row["action"], row["forced"]) == (action, True)


@pytest.mark.parametrize("kind", ["dpdk", "rdma"])
@pytest.mark.parametrize("force", [False, True])
def test_an_install_says_whether_it_was_forced(server, kind, force):
    with server.srv.app.test_request_context(environ_base=CALLER):
        server.srv._install_started(kind, None, "/x/log", None, None, force)
    row = last(server)[0]
    assert (row["action"], row["caller"], row["forced"]) == (
        f"install_{kind}", "10.9.9.9", force)


def test_the_address_is_in_the_list(cards):
    post(cards, "/api/admin/interface_ip", {**ADDRESS, "action": "add"})
    assert last(cards)[0]["address"] == "10.0.0.6/24"


@pytest.mark.parametrize("path, body, action", [
    ("/api/admin/interface_ip", {**ADDRESS, "action": "add"}, "address_add"),
    ("/api/admin/interface_ip", {**ADDRESS, "action": "remove"},
     "address_remove"),
    ("/api/interfaces/ens2f0/admin", {"state": "up"}, "iface_up"),
])
def test_what_linux_refused_is_in_the_list(cards, path, body, action):
    for words in (("link", "set"), ("addr", "add"), ("addr", "del")):
        cards.host.answer("ip", *words, code=2)
    assert post(cards, path, body).status_code == 500
    row, = last(cards, 20)
    assert (row["action"], row["rc"]) == (action, "fail")


@pytest.mark.parametrize("path, action", [
    ("/api/system/restart_service", "restart"),
    ("/api/system/reboot", "reboot"),
    ("/api/admin/upgrade_wheel", "upgrade"),
])
def test_what_could_not_be_started_is_in_the_list(cards, monkeypatch, path,
                                                  action):
    import subprocess

    def popen(*_a, **_k):
        raise OSError("no more processes")
    monkeypatch.setattr(subprocess, "Popen", popen)
    r = (upload(cards) if action == "upgrade" else post(cards, path))
    assert r.status_code == 500
    row, = last(cards, 20)
    assert (row["action"], row["rc"]) == (action, "fail")


def package(version="1.2.3"):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("ostg_trafficgen-1.dist-info/METADATA",
                   f"Name: ostg-trafficgen\nVersion: {version}\n")
    return data.getvalue()


def upload(server, content=None, **form):
    return server.client.post(
        "/api/admin/upgrade_wheel", environ_base=CALLER, data={
            "wheel": (io.BytesIO(content or package()),
                      "ostg_trafficgen-9.9-py3-none-any.whl"), **form})


def test_an_upload_is_kept_with_its_version_and_checksum(server):
    content = package()
    assert upload(server, content, force="true").status_code == 200
    row = last(server)[0]
    assert row["action"] == "upgrade"
    assert row["target"] == "ostg_trafficgen-9.9-py3-none-any.whl"
    # what is in the package, not what the file was called
    assert row["version"] == "1.2.3"
    assert row["sha256"] == hashlib.sha256(content).hexdigest()
    assert (row["caller"], row["forced"]) == ("10.9.9.9", True)


def test_no_secret_gets_into_the_list(server, monkeypatch):
    monkeypatch.setattr(server.srv, "_AUTH_TOKEN_MAP",
                        {"s3cret-token": "admin"})
    login = {"Authorization": "Bearer s3cret-token"}
    post(server, "/api/system/reboot", {"password": "s3cret"}, headers=login)
    with server.srv.app.test_request_context(headers=login):
        server.srv._admin_audit("iface_up", "ens2f0", rc="fail",
                                err="s3cret in an error text")
    text = (server.state / "actions.jsonl").read_text()
    assert len(text.splitlines()) == 2
    assert "s3cret" not in text
    assert set(json.loads(text.splitlines()[1])) == {
        "time", "action", "target", "caller", "forced", "rc"}


# ---- the lines for requests in the log ----

@pytest.fixture
def lines(server, monkeypatch, caplog):
    """(level, text) of what the server logs about its requests."""
    caplog.set_level(logging.DEBUG)

    def read():
        found = [(r.levelname, r.getMessage()) for r in caplog.records
                 if r.getMessage().startswith(("[REQUEST]", "[RESPONSE]"))]
        caplog.clear()
        return found
    return read


def test_reading_the_state_leaves_no_line_of_its_own(server, lines):
    assert server.client.get("/api/admin/actions").status_code == 200
    assert {level for level, _ in lines()} == {"DEBUG"}


def test_a_change_leaves_both_lines(server, lines):
    assert post(server, "/api/system/reboot").status_code == 200
    assert lines() == [
        ("INFO", "[REQUEST] POST /api/system/reboot from 10.9.9.9"),
        ("INFO", "[RESPONSE] 200 for POST /api/system/reboot")]


def test_reading_the_log_of_an_upgrade_is_only_a_read(server, lines):
    """It restarted the server once. A client asks for it all the time."""
    server.client.get("/api/admin/upgrade_wheel/log", environ_base=CALLER)
    assert {level for level, _ in lines()} == {"DEBUG"}


def test_a_read_that_fails_leaves_a_line(server, lines):
    assert server.client.get("/api/no/such/thing").status_code == 404
    assert ("INFO", "[RESPONSE] 404 for GET /api/no/such/thing") in lines()


def test_a_refused_change_leaves_a_line(server, lines, monkeypatch):
    monkeypatch.setattr(server.srv, "_AUTH_TOKEN_MAP", {"t0k": "admin"})
    assert post(server, "/api/system/reboot", headers=PAGE).status_code == 401
    assert ("INFO", "[RESPONSE] 401 for POST /api/system/reboot") in lines()
