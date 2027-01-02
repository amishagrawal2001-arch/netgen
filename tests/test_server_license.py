"""The netgen server checks the license too: everybody who reaches it can use
its API without the client. What counts is the signed license that the client
sends along, else the key or the free trial of the server."""
import ast
import datetime as dt
import json
import re
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("flask")
from tests.test_loss_between_servers import call, srv, start, stop, there, wire  # noqa: E402, F401 - fixtures
from tests.test_v05183_license import _mint_token, rsa_keypair  # noqa: E402, F401 - a fixture
from utils import license as licenses, license_online as online  # noqa: E402
from utils import server_license as check, server_login  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
LONG_AGO = (dt.date.today() - dt.timedelta(days=90)).isoformat()


@pytest.fixture(autouse=True)
def nothing_here(tmp_path, monkeypatch):
    """A server without a license and without a trial that could begin"""
    home = tmp_path / "home"
    for name, file in (("LICENSE_DIR", ""), ("LICENSE_FILE", "license.jwt"), ("TRIAL_FILE", "trial.json"),
                       ("TRIAL_USED_MARKER", "used"), ("LICENSE_AUDIT_LOG", "log"),
                       ("_SYSTEM_LICENSE_FILE", "system.jwt")):
        monkeypatch.setattr(licenses, name, home / file)
    for name in ("NETGEN_LICENSE_TOKEN", "NETGEN_LICENSE_FILE"):
        monkeypatch.delenv(name, raising=False)
    home.mkdir()
    (home / "used").touch()
    monkeypatch.setenv(check.SETTING, "on")
    return home


@pytest.fixture
def signed(rsa_keypair):
    def sign(**said):
        return {check.HEADER: _mint_token(rsa_keypair["priv_pem"], **{"end_date": "2099-01-01", **said})}
    return sign


def post(path, headers=None, body=None):
    return call("post", path, json=body or {}, headers=headers or {})


def start_streams(headers=None, **engines):
    """A stream for each name, with these settings. {name: why it was refused}"""
    from tests.test_loss_between_servers import STREAM
    status, said = post("/api/traffic/start", headers, {"streams": {"TG 0 - Port: eth0": [
        {**STREAM, "stream_id": name, "name": name, **more} for name, more in engines.items()]}})
    refused = {row["stream_id"]: row["error"] for row in said.get("refused_streams", ())}
    assert status == (409 if refused else 200), said
    return refused


def test_the_check_is_off_until_licenses_can_be_shown(monkeypatch, wire):
    """Nobody who signs in could show one yet, so nothing may be refused"""
    monkeypatch.delenv(check.SETTING)
    assert check.CHECKED is False and not check.checked()
    assert check.why_not(["dpdk", "ai"]) == ""
    assert "license" not in str(post("/api/rdma/perftest/start")[1]).lower()
    assert not start_streams(one={"engine": "dpdk"})
    assert call("get", "/api/license")[1]["checked"] is False


def test_the_setting_cannot_turn_it_off(monkeypatch):
    monkeypatch.setattr(check, "CHECKED", True)
    for said in ("0", "off", "false", ""):
        monkeypatch.setenv(check.SETTING, said)
        assert check.checked()


@pytest.mark.parametrize("path, name", [
    ("/api/rdma/perftest/start", "RDMA"), ("/api/admin/dpdk/rx/start", "DPDK"),
    ("/api/rfc2544/start", "RFC 2544 and DPDK")])
def test_a_call_that_starts_one_of_them(path, name, signed):
    status, said = post(path)
    assert status == 403 and said["code"] == "LICENSE" and said["ok"] is False
    assert said["error"].startswith(f"{name} need")
    assert "Help > License Status…" in said["error"] and "netgen-cli license activate --token KEY" in said["error"]
    status, said = post(path, signed())
    assert said.get("code") != "LICENSE" and status == 400, "the call itself lacks its settings"


def test_rfc2544_with_scapy_needs_no_dpdk(signed):
    only_ai = signed(features=["ai"])
    assert post("/api/rfc2544/start", only_ai)[1]["error"] == "Your license does not include DPDK."
    assert post("/api/rfc2544/start", only_ai, {"dpdk_enable": False})[0] == 400


def test_every_call_to_the_ai_is_checked():
    """They are only there when the server has started, so they are read from
    its code. The check is a part of require_role()."""
    free, files = set(), (REPO / "run_tgen_server.py", *(REPO / "server").glob("*.py"))
    for node in (one for file in files for one in ast.walk(ast.parse(file.read_text(encoding="utf-8")))):
        for route in getattr(node, "decorator_list", ()):
            code = ast.unparse(route)
            path = re.match(r"\w+\.route\('(/api/ai/[^']*)'", code)
            if not path:
                continue
            assert any(ast.unparse(one).startswith("require_role(") for one in node.decorator_list), path[1]
            for method in {"POST", "PUT"} & set(re.findall(r"'([A-Z]+)'", code)):
                if check.needed_by_call(path[1], method, {}) != ["ai"]:
                    free.add(path[1])
            assert check.needed_by_call(path[1], "GET", {}) == [] == check.needed_by_call(path[1], "DELETE", {})
    assert free == {"/api/ai/settings", "/api/ai/ollama/upload", "/api/ai/ollama/upload/<key>",
                    "/api/ai/ollama/<what>", "/api/ai/ollama/restart"}, "the settings and the models"


def test_only_the_streams_that_need_one_are_refused(wire, signed):
    streams = dict(plain={}, sent={"engine": "dpdk"}, rdma={"engine": "rdma"},
                   counted={"rx_engine": "dpdk", "flow_tracking_enabled": True, "rx_port": "Port: eth1"},
                   not_counted={"rx_engine": "dpdk"})
    refused = start_streams(**streams)
    assert set(refused) == {"sent", "rdma", "counted"}
    assert refused["rdma"].startswith("RDMA needs a license, and this server has none. Sign in")
    for name in ("plain", "not_counted"):
        stop(name)
    assert set(start_streams(signed(features=["ai"]), **{n: streams[n] for n in ("plain", "sent", "counted")})) == {
        "sent", "counted"}
    stop("plain")
    assert not start_streams(signed(features=["dpdk"]), sent=streams["sent"])


def test_an_rfc2544_test_starts_its_own_streams(wire):
    """It calls this server, which has no license, and was checked before"""
    from utils import own_calls
    assert not start_streams(own_calls.login(), one={"engine": "dpdk"})
    stop("one")
    for token in ("x", str(check.OWN_CALL)):
        assert start_streams({"Authorization": f"Bearer {token}"}, one={"engine": "dpdk"})
        assert start_streams({check.HEADER: token}, one={"engine": "dpdk"}), "nobody else can say so"


def test_what_runs_goes_on_and_can_be_stopped(wire, signed):
    """A license that ends ends no test"""
    assert not start_streams(signed(), one={"engine": "dpdk"})
    from tests.test_loss_between_servers import STREAM
    status, said = post("/api/traffic/restart", None, {
        "port": "Port: eth0", "streams": [{**STREAM, "stream_id": "one", "engine": "dpdk"}]})
    assert status == 409 and "DPDK needs a license" in said["error"]
    assert ("eth0", "one") in srv.stream_tracker.active_keys()
    assert "one" in json.dumps(stop("one")) and ("eth0", "one") not in srv.stream_tracker.active_keys()
    for path in ("/api/rdma/perftest/stop", "/api/admin/dpdk/rx/stop", "/api/rfc2544/stop"):
        assert post(path)[1].get("code") != "LICENSE"


@pytest.mark.parametrize("spoil, why", [
    (lambda t: t[:-8] + "XXXXXXXX", "invalid signature"), (lambda t: "what ever", "not a JWT"),
    (lambda t: t.rsplit(".", 1)[0] + ".", "not a JWT")])
def test_a_license_that_is_not_signed_by_the_license_server(signed, spoil, why):
    headers = {check.HEADER: spoil(signed()[check.HEADER])}
    assert f"yours is not accepted: {why}" in post("/api/rdma/perftest/start", headers)[1]["error"]


def test_one_without_a_signature_or_with_the_public_key_as_a_secret(rsa_keypair):
    import base64
    import hashlib
    import hmac

    def part(said):
        return base64.urlsafe_b64encode(json.dumps(said).encode()).rstrip(b"=")
    body = part({"typ": "offline", "product_code": "netgen", "exp": 4e9})
    for alg, sign in (("none", lambda _m: b"x"), ("HS256", lambda m: hmac.new(
            rsa_keypair["pub_pem"].encode(), m, hashlib.sha256).digest())):
        message = part({"alg": alg, "typ": "JWT"}) + b"." + body
        token = message + b"." + base64.urlsafe_b64encode(sign(message)).rstrip(b"=")
        assert post("/api/rdma/perftest/start", {check.HEADER: token.decode()})[0] == 403, alg


def test_an_old_one_says_the_date_of_the_server(signed):
    """The clock of a server in a lab can be wrong"""
    error = post("/api/rdma/perftest/start", signed(end_date=LONG_AGO))[1]["error"]
    assert "expired" in error and f"{dt.date.today().day} {dt.date.today():%b %Y}" in error
    week = (dt.date.today() - dt.timedelta(days=3)).isoformat()
    assert post("/api/rdma/perftest/start", signed(end_date=week))[0] == 400, "the days of grace count here too"


def test_the_clock_of_the_server_may_be_behind(signed):
    soon = int(dt.datetime.now(dt.timezone.utc).timestamp()) + 600
    assert post("/api/rdma/perftest/start", signed(iat=soon))[0] == 400


def test_a_license_of_another_computer_counts(signed):
    """It is that of the client, and the server is another one"""
    headers = signed(device_fingerprint_hash="ab" * 32)
    assert post("/api/rdma/perftest/start", headers)[0] == 400
    assert not licenses.verify_jwt(headers[check.HEADER]).is_valid, "nobody can activate it there"


def test_what_the_license_server_sends_for_the_servers(signed):
    """typ "proof": a netgen server takes it, and it is no license key"""
    headers = signed(typ="proof", features=["ai"])
    assert post("/api/rdma/perftest/start", headers)[0] == 400
    assert post("/api/admin/dpdk/rx/start", headers)[1]["error"] == "Your license does not include DPDK."
    assert not licenses.verify_jwt(headers[check.HEADER]).is_valid
    licenses.save(headers[check.HEADER])
    assert not licenses.load().is_valid
    assert post("/api/rdma/perftest/start", signed(typ="access"))[0] == 403


def test_the_key_of_the_server_is_for_scripts(signed):
    licenses.save(signed(features=["ai"])[check.HEADER])
    assert post("/api/rdma/perftest/start")[0] == 400
    assert post("/api/admin/dpdk/rx/start")[1]["error"] == "The license of this server does not include DPDK."
    assert post("/api/admin/dpdk/rx/start", signed())[1].get("code") != "LICENSE", "that of who asks comes first"
    said = call("get", "/api/license")[1]
    assert said["text"] == "License key, until 1 Jan 2099" and said["includes"] == ["Netgen AI", "RDMA", "RFC 2544"]


def test_the_free_trial_begins_with_the_first_use(nothing_here, signed, monkeypatch):
    (nothing_here / "used").unlink()
    assert call("get", "/api/license")[1]["text"].startswith("None yet. The free trial of 60 days begins when")
    post("/api/rdma/perftest/start", signed())
    assert not (nothing_here / "trial.json").exists(), "nobody needed it"
    answers = []
    threads = [threading.Thread(target=lambda: answers.append(check.why_not(["dpdk", "ai"]))) for _ in range(8)]
    [t.start() for t in threads], [t.join() for t in threads]
    assert answers == [""] * 8
    said = call("get", "/api/license")[1]
    assert said["trial"] and said["text"].startswith("Free trial, until ") and len(said["includes"]) == 4
    # it ends
    trial = json.loads((nothing_here / "trial.json").read_text())
    (nothing_here / "trial.json").write_text(json.dumps({**trial, "expires_at": f"{LONG_AGO}T00:00:00+00:00"}))
    assert "RDMA needs a license, and the free trial of this server ended on " in post(
        "/api/rdma/perftest/start")[1]["error"]
    assert call("get", "/api/license")[1]["text"].startswith("The free trial ended on ")


def test_no_trial_after_a_license(nothing_here, signed):
    (nothing_here / "used").unlink()
    (nothing_here / "license.jwt").write_text(signed(end_date=LONG_AGO)[check.HEADER])
    assert post("/api/rdma/perftest/start")[0] == 403 and not (nothing_here / "trial.json").exists()


def test_a_disk_that_is_full_is_named(nothing_here, monkeypatch):
    (nothing_here / "used").unlink()
    with patch.object(Path, "write_text", side_effect=OSError(28, "No space left on device")):
        assert "No space left on device" in check.why_not(["dpdk"])


def test_a_viewer_starts_no_trial(nothing_here, monkeypatch):
    (nothing_here / "used").unlink()
    monkeypatch.setattr(srv, "_role_for_request", lambda: "viewer")
    assert post("/api/rdma/perftest/start")[1].get("code") != "LICENSE"
    assert not (nothing_here / "trial.json").exists()


def test_a_stream_that_another_server_counts(wire, there, signed):
    """That one is asked by a server, which has no license to show. It goes by
    the one of the client that got the ticket there."""
    how = {"rx_engine": "dpdk"}
    status, _row, said = start(there, **how)
    assert status == 409 and "DPDK needs a license" in said["error"], "this server needs one as well"
    body = {"stream": {"stream_id": "s1", **how}, "interface": "eth1"}
    for headers, refused in ((None, True), (signed(), False)):
        ticket = post("/api/receive/ticket", headers)[1]["ticket"]
        status, said = post("/api/receive/by-ticket/start", {"X-Netgen-Ticket": ticket}, body)
        assert ("DPDK needs a license" in str(said)) is refused, said
    assert srv.far_receivers.license_of("no ticket") == ""


# ───────── the client sends it along

class Answer:
    status_code = 200


@pytest.fixture
def sent(monkeypatch):
    """What the programs of the client send, [(method, address, license)]"""
    import requests
    prepare, rebuild, got = requests.Session.prepare_request, requests.Session.rebuild_auth, []
    monkeypatch.setattr(server_login, "_servers", {})
    monkeypatch.setattr(server_login, "_license", [lambda: ""])
    monkeypatch.setattr(requests.Session, "send", lambda self, r, **_kw: got.append(
        (r.method, r.url, r.headers.get(check.HEADER))) or Answer())
    for name, its in (("prepare_request", prepare), ("rebuild_auth", rebuild)):
        monkeypatch.setattr(requests.Session, name, its)       # and back after this test
    server_login.install(license=licenses.proof)
    server_login.add("http://tgen-1:5050")
    return got


def test_only_netgen_servers_get_the_license(sent, signed, nothing_here):
    import requests
    key = signed()[check.HEADER]
    requests.post("http://tgen-1:5050/a", timeout=1)
    licenses.LICENSE_FILE.write_text(key + "\n")
    requests.post("http://tgen-1:5050/b", timeout=1)
    requests.Session().put("http://tgen-1:5050/c", timeout=1)
    requests.get("http://tgen-1:5050/d", timeout=1)
    requests.post("https://api.github.com/e", timeout=1)
    requests.post("http://tgen-1:8000/f", timeout=1)
    assert [one[2] for one in sent] == [None, key, key, None, None, None]


def test_it_does_not_follow_to_another_host(sent, signed):
    import requests
    with requests.Session() as session:
        for address, kept in (("http://tgen-1:5050/x", True), ("http://elsewhere:5050/x", False)):
            went = requests.Request("POST", address, headers={check.HEADER: "x"}).prepare()
            came = type("Response", (), {"request": requests.Request("POST", "http://tgen-1:5050/").prepare()})
            session.rebuild_auth(went, came)
            assert (check.HEADER in went.headers) is kept


def test_who_signs_in_gets_a_signed_license(signed, nothing_here):
    from tests.test_license_online import VALID, _resp
    first, second = signed(jti="1")[check.HEADER], signed(jti="2")[check.HEADER]

    def ask(what, **said):
        with patch("requests.post", return_value=_resp(200, said)):
            return what()
    ask(lambda: online.sign_in("pat@example.com", "pw"), **VALID)
    assert licenses.proof() == "", "the license server of today sends none"
    licenses.LICENSE_FILE.write_text("spoiled\nkey")
    assert licenses.proof() == "", "nothing that requests would refuse"
    ask(lambda: online.sign_in("pat@example.com", "pw"), **VALID, license_proof=first)
    assert licenses.proof() == first
    ask(online.heartbeat, status="VALID", access_token="b", license_proof=second)
    assert licenses.proof() == second
    ask(online.heartbeat, status="VALID", access_token="c")
    assert licenses.proof() == second, "it holds until it ends"
    ask(online.sign_out)
    assert licenses.proof() == ""


def test_the_package_brings_the_public_key():
    """It did not: an installed server could check no license at all"""
    import tomllib
    data = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    files = {file for one in data["tool"]["setuptools"]["package-data"]["resources"]
             for file in (REPO / "resources").glob(one)}
    assert REPO / "resources" / "license" / "tlink-public.pem" in files


def test_the_client_hands_its_license_over():
    code = (REPO / "run_tgen_client.py").read_text(encoding="utf-8")
    assert "server_login.install(license=licenses.proof)" in code


@pytest.mark.parametrize("said, shown", [
    ({"checked": False, "text": "None yet."}, [True, "None yet.", ""]), (None, [True, "", ""]),
    ({"checked": True, "valid": True, "until": "2099-01-01", "text": "Free trial, until 1 Jan 2099"},
     [False, "Free trial, until 1 Jan 2099", ""]),
    ({"checked": True, "valid": False, "until": "2026-01-01", "text": "The free trial ended on 1 Jan 2026"},
     [False, "The free trial ended on 1 Jan 2026", "t-warn"])])
def test_the_console_says_what_the_server_has(said, shown):
    from tests._admin_page import health, run_page
    assert run_page("""const v = t.$('#p-svc-license');
        return [t.$('#lic-row').hidden, v.textContent, (v.querySelector('span') || {}).className || ''];""",
                    health_answer=health(**({"license": said} if said else {}))) == shown
