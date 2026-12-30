"""Telemetry servers of the user elsewhere, which the collector sends to. The
receiver is made here and reads what really arrives."""
import json
import re
import ssl
import struct
import subprocess
import sys
import threading
import time
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.test_telemetry import SWITCH, Prometheus, server  # noqa: E402,F401
from utils import telemetry, telemetry_forward as forward  # noqa: E402
from utils.telemetry_gnmi import Wrong  # noqa: E402

SECRET = "central-Secret-3"


# ─── what arrives ────────────────────────────────────────────────────────────

def unpacked(data):
    """A snappy block of literals"""
    def varint(at):
        value = shift = 0
        while True:
            value |= (data[at] & 127) << shift
            shift, at = shift + 7, at + 1
            if not data[at - 1] & 128:
                return value, at
    size, at = varint(0)
    out = b""
    while at < len(data):
        assert data[at] == 60 << 2, "a literal with one byte for its length"
        many = data[at + 1] + 1
        out += data[at + 2:at + 2 + many]
        at += 2 + many
    assert len(out) == size
    return out


def fields(data):
    at = 0

    def varint():
        nonlocal at
        value = shift = 0
        while True:
            byte = data[at]
            at += 1
            value |= (byte & 127) << shift
            shift += 7
            if not byte & 128:
                return value
    while at < len(data):
        key = varint()
        if key & 7 == 0:
            yield key >> 3, varint()
        elif key & 7 == 1:
            at += 8
            yield key >> 3, struct.unpack("<d", data[at - 8:at])[0]
        else:
            size = varint()
            at += size
            yield key >> 3, data[at - size:at]


def read_request(data):
    """[(labels, value, time)]"""
    found = []
    for _n, series in fields(unpacked(data)):
        labels, samples = [], []
        for number, part in fields(series):
            (labels if number == 1 else samples).append(dict(fields(part)))
        names = [x[1].decode() for x in labels]
        assert names == sorted(names), "Prometheus wants them sorted"
        found += [({x[1].decode(): x[2].decode() for x in labels}, s[1], s[2] / 1000)
                  for s in samples]
    return found


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        about = self.server.about
        about.got.append((self.path, dict(self.headers),
                          self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response_only(about.status)
        self.send_header("Date", formatdate(time.time() + about.ahead, usegmt=True))
        for name, value in about.headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(about.says.encode())

    def log_message(self, *_):
        pass


@pytest.fixture
def receiver():
    web = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)

    class About:
        status, says, headers, ahead, got = 204, "", {}, 0, []
        address = f"http://127.0.0.1:{web.server_address[1]}"
    about = web.about = About()
    about.got, about.headers = [], {}
    threading.Thread(target=web.serve_forever, args=(0.02,), daemon=True).start()
    yield about
    web.shutdown()
    web.server_close()


def to(address, **more):
    return {"id": "d1", **forward.checked({
        "name": "central", "address": address, "started": True, **more})}


def test_one_value_arrives(receiver):
    said = forward.test(to(receiver.address, login="password", user="me", secret=SECRET), "tgen-ü" + "x" * 300)
    assert said["ok"] and said["text"] == "127.0.0.1 took a test value."
    (path, headers, body), = receiver.got
    assert path == "/api/v1/write"
    assert headers["Content-Encoding"] == "snappy"
    assert headers["Content-Type"] == "application/x-protobuf"
    assert headers["Authorization"].startswith("Basic ")
    (labels, value, at), = read_request(body)
    assert labels == {"__name__": "netgen_connection_test", "collector": "tgen-ü" + "x" * 300}
    assert value == 1.0 and abs(at - time.time()) < 5


def test_a_token(receiver):
    assert forward.test(to(receiver.address + "/api/v1/push/", login="token", secret="abc"), "t")["ok"]
    path, headers, _body = receiver.got[0]
    assert (path, headers["Authorization"]) == ("/api/v1/push", "Bearer abc")


@pytest.mark.parametrize("status, says, code, word", [
    (401, "Unauthorized", "login_refused", "refused the login"),
    (404, "remote write receiver needs to be enabled with --web.enable-remote-write-receiver",
     "not_receiving", "--web.enable-remote-write-receiver"),
    (404, "404 page not found", "wrong_path", "/api/v1/push of Mimir"),
    (405, "", "wrong_path", "takes no data"),
    (400, "Client sent an HTTP request to an HTTPS server.", "needs_tls", "https://"),
    (400, "out of bounds", "clock", "time of this server"),
    (400, "<b>no such tenant</b>", "other", ": no such tenant"),
    (503, "", "busy", "HTTP 503"),
    (429, "slow down", "busy", "slow down"),
    (302, "", "other", "https://elsewhere.example/x"),
    (200, "", "", "took a test value"),
    (206, "", "other", "unexpected")])
def test_every_refusal_has_its_reason(receiver, status, says, code, word):
    receiver.status, receiver.says = status, says
    receiver.headers = {"Location": "https://elsewhere.example/x"} if status == 302 else {}
    said = forward.test(to(receiver.address, login="token", secret="abc"), "t")
    assert (said["code"], said["ok"]) == (code, not code) and word in said["text"]
    assert len(receiver.got) == 1 and "abc" not in said["text"]


def test_a_login_that_is_missing(receiver):
    receiver.status = 401
    assert forward.test(to(receiver.address), "t")["text"] == "127.0.0.1 wants a login."


def test_two_clocks(receiver):
    receiver.ahead = 600
    said = forward.test(to(receiver.address), "t")
    assert said["ok"] and said["warn"] and "10 min ahead" in said["text"]
    receiver.status, receiver.says, receiver.ahead = 400, "out of bounds", -7300
    assert "2 hours behind" in forward.test(to(receiver.address), "t")["text"]


def test_nobody_there(receiver, monkeypatch):
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert forward.test(to(f"127.0.0.1:{port}"), "t")["code"] == "refused"
    assert forward.test(to(receiver.address.replace("http", "https")), "t")["code"] == "no_tls"

    def unknown(*_a, **_k):
        raise socket.gaierror(8, "not known")
    monkeypatch.setattr(socket, "getaddrinfo", unknown)
    said = forward.test(to("metrics.example:9090"), "t")
    assert said == {"ok": False, "code": "unknown_name",
                    "text": "The name metrics.example is not known to this server."}


def test_a_certificate_that_nobody_signed(receiver, tmp_path):
    key, cert = tmp_path / "k.pem", tmp_path / "c.pem"
    made = subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out",
         str(cert), "-days", "2", "-subj", "/CN=localhost"], capture_output=True)
    if made.returncode:
        pytest.skip("no openssl here")
    web = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    web.about = receiver
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    web.socket = context.wrap_socket(web.socket, server_side=True)
    threading.Thread(target=web.serve_forever, args=(0.02,), daemon=True).start()
    address = f"https://127.0.0.1:{web.server_address[1]}"
    try:
        said = forward.test(to(address), "t")
        assert said["code"] == "certificate" and "can't be checked" in said["text"]
        assert not receiver.got, "nothing is sent before the certificate is checked"
        assert forward.test(to(address, any_certificate=True), "t")["ok"]
    finally:
        web.shutdown()
        web.server_close()


# ─── the settings ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("given, made", [
    ("metrics.example:9090", "http://metrics.example:9090/api/v1/write"),
    (" https://metrics.example/ ", "https://metrics.example/api/v1/write"),
    ("HTTPS://metrics.example/api/prom/push", "https://metrics.example/api/prom/push"),
    ("http://[2001:db8::1]:8428", "http://[2001:db8::1]:8428/api/v1/write")])
def test_the_address(given, made):
    assert forward.write_url(given) == made


@pytest.mark.parametrize("change, word", [
    ({"address": ""}, "address of the telemetry server"), ({"address": "ftp://x"}, "not an address"),
    ({"address": "http://me:pw@x"}, "own fields"), ({"address": "http://x/y?key=1"}, "a ?"),
    ({"address": "http://x:99999"}, "not an address"), ({"name": " "}, "a name"),
    ({"login": "password", "secret": "x"}, "the user name"),
    ({"login": "password", "user": "me"}, "Give the password"),
    ({"login": "token"}, "Give the token"), ({"login": "token", "secret": "ü"}, "can't have"),
    ({"login": "magic"}, "no login")])
def test_settings_that_cannot_be(change, word):
    with pytest.raises(Wrong, match=re.escape(word)):
        forward.checked({"name": "central", "address": "metrics.example:9090", **change})


def test_a_stored_password_goes_nowhere_else():
    before = to("https://metrics.example", login="password", user="me", secret=SECRET)
    assert forward.checked({"name": "other"}, before)["secret"] == SECRET
    for change in ({"address": "https://elsewhere.example"}, {"address": "http://metrics.example"},
                   {"any_certificate": True}):
        with pytest.raises(Wrong, match="again"):
            forward.checked(change, before)
    with pytest.raises(Wrong, match="Give the token"):
        forward.checked({"login": "token"}, before)
    assert forward.checked({"login": "none"}, before)["secret"] == ""


# ─── in the collector ────────────────────────────────────────────────────────

def yml(server):  # noqa: F811
    return json.loads((server.root / "etc/netgen-telemetry/prometheus.yml").read_text())


def test_the_collector_sends_there(server):  # noqa: F811
    telemetry.write_all()
    assert "remote_write" not in yml(server)
    one = telemetry.save_destination({"name": "central", "address": "metrics.example:9090",
                                      "login": "password", "user": "me", "secret": SECRET,
                                      "started": True})
    assert "secret" not in one and one["has_secret"] and SECRET not in json.dumps(one)
    sent, = yml(server)["remote_write"]
    assert sent["name"] == one["id"] and sent["url"] == "http://metrics.example:9090/api/v1/write"
    assert sent["basic_auth"] == {"username": "me", "password": SECRET}
    assert yml(server)["global"]["external_labels"] == {"collector": telemetry.own_name()}
    assert ("reload-or-restart", telemetry.DATABASE) in [tuple(a) for a in server.asked]
    assert SECRET not in json.dumps(telemetry.status())

    telemetry.save_destination({"started": False}, one["id"])
    assert "remote_write" not in yml(server)
    telemetry.save_destination({"started": True, "login": "token", "secret": "abc",
                                "address": "https://metrics.example", "any_certificate": True},
                               one["id"])
    sent, = yml(server)["remote_write"]
    assert sent["authorization"] == {"credentials": "abc"} and "basic_auth" not in sent
    assert sent["tls_config"] == {"insecure_skip_verify": True}

    with pytest.raises(Wrong, match="the name central"):
        telemetry.save_destination({"name": "Central", "address": "x.example"})
    with pytest.raises(Wrong, match="this address"):
        telemetry.save_destination({"name": "two", "address": "https://metrics.example/"})
    telemetry.remove_destination(one["id"])
    assert "remote_write" not in yml(server) and telemetry.settings()["destinations"] == []
    with pytest.raises(KeyError):
        telemetry.remove_destination(one["id"])


def page(one_id, sent_ago, failed=0):
    sent = time.time() - sent_ago if sent_ago is not None else 0
    labels = f'{{remote_name="{one_id}",url="http://x/api/v1/write"}}'
    return (f"# HELP x y\n{forward._FAILED}{labels} {failed}\n{forward._SENT_AT}{labels} {sent:.9e}\n"
            'prometheus_remote_storage_samples_total{remote_name="other"} 5\n')


@pytest.fixture
def how(monkeypatch, receiver):
    """how(seconds since the last value, refused): the state then"""
    for name in ("_SEEN", "_TESTS", "_SINCE"):
        monkeypatch.setattr(forward, name, {})
    one = to(receiver.address)

    def look(sent_ago, failed=0, running=100.0, log="", again=True):
        if again:
            forward._TESTS.clear()
        numbers = forward.numbers_of(page("d1", sent_ago, failed)).get("d1")
        return forward.state_of(one, numbers, running, "", "t", lambda: log)
    look.one = one
    return look


def test_it_sends(how, receiver):
    said = how(3)
    assert (said["state"], said["label"], said["text"]) == ("sending", "Sending", "")
    assert 2 <= said["ago"] <= 5 and not receiver.got, "no test value while all is well"
    how.one["started"] = False
    assert how(3)["label"] == "Stopped"
    how.one["started"] = True
    assert how(3, running=None)["label"] == "Waiting"


def test_the_first_values(how, receiver):
    assert how(None, running=5.0)["state"] == "connecting"
    assert how(None)["state"] == "connecting" and len(receiver.got) == 1
    forward.changed("d1")
    assert how(None)["state"] == "connecting" and len(receiver.got) == 1


def test_a_server_that_is_away_gets_the_rest_later(how, receiver):
    receiver.status = 503
    said = how(300)
    assert said["state"] == "busy" and "sent when it is back" in said["text"]
    receiver.status = 204
    said = how(300)
    assert said["label"] == "Behind" and "5 min behind" in said["text"]


def test_values_that_are_refused_are_not_called_sent(how, receiver):
    """Prometheus counts them as sent."""
    assert how(2, 100)["state"] == "sending", "they can be from last week"
    receiver.status = 401
    said = how(2, 200)
    assert said["label"] == "Login refused" and "not sent again" in said["text"]
    receiver.status = 204
    said = how(2, 300, log="HTTP status 400: too many labels")
    assert said["label"] == "Values refused" and "too many labels" in said["text"]
    assert how(2, 0)["state"] == "sending", "Prometheus was started again"


def test_the_test_is_not_done_at_every_look(how, receiver):
    receiver.status = 503
    for _ in range(5):
        assert how(300, again=False)["state"] == "busy"
    assert len(receiver.got) == 1


def test_the_state_in_the_status(server, receiver, monkeypatch):  # noqa: F811
    receiver.status = 401
    monkeypatch.setattr(telemetry, "_page", lambda path, *_a: page(one["id"], 200).encode()
                        if path == "/metrics" else b'{"data": {"resultType": "vector", "result": []}}')
    one = telemetry.save_destination({"name": "central", "address": receiver.address,
                                      "started": True})
    assert telemetry.status()["destinations"][0]["label"] == "Connecting"
    forward._SINCE.clear()
    said = telemetry.status()
    assert said["destinations"][0]["label"] == "Login refused"
    assert said["text"].endswith("central does not get the data.")
    server.runs.pop(telemetry.DATABASE)
    assert telemetry.status()["destinations"][0]["state"] == "waiting"


def test_what_the_log_says_of_a_refusal(monkeypatch):
    log = ('level=ERROR msg="non-recoverable error" component=remote remote_name=d1 url=x '
           'err="server returned HTTP status 400 Bad Request: label \\"a\\" is bad\\n"\n'
           'level=ERROR msg="non-recoverable error" remote_name=d2 url=x err="other"\n')

    class Done:
        stdout = log
    monkeypatch.setattr(telemetry.subprocess, "run", lambda *_a, **_k: Done)
    assert telemetry._last_refusal("d1") == \
        'server returned HTTP status 400 Bad Request: label "a" is bad'
    assert telemetry._last_refusal("d3") == ""


def test_many_silent_ones_do_not_hold_the_answer_up(server, monkeypatch):  # noqa: F811
    for n in range(12):
        telemetry.save_switch({**SWITCH, "name": f"s{n}", "address": f"192.0.2.{n + 1}"})

    def slow(*_a):
        time.sleep(0.3)
        return {"code": "silent", "text": "no answer"}
    monkeypatch.setattr(telemetry.gnmi, "reach", slow)
    began = time.monotonic()
    said = telemetry.status()
    assert [s["state"] for s in said["switches"]] == ["silent"] * 12
    assert time.monotonic() - began < 2
