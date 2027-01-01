"""A login that works once somebody switches it on.

The server's own calls carry a token, a mistake in the setting never opens
the server, every route that changes something asks for a role, and no
secret leaves the server in the support files.
"""
import ast
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from tests.admin_console_host import server  # noqa: F401  (fixture)

REPO = pathlib.Path(__file__).resolve().parents[1]
CHANGING = {"POST", "PUT", "PATCH", "DELETE"}

ADMIN = "admin-token-0123456789"
OPERATOR = "operator-token-0123456789"
VIEWER = "viewer-token-0123456789"
LOGINS = {ADMIN: "admin", OPERATOR: "operator", VIEWER: "viewer"}


def with_settings(server, monkeypatch, **env):
    """The server as if it had been started with these settings."""
    logins, faults = server.srv._load_token_map(env)
    monkeypatch.setattr(server.srv, "_AUTH_TOKEN_MAP", logins)
    monkeypatch.setattr(server.srv, "_AUTH_PROBLEM",
                        "" if logins else "; ".join(faults))
    return faults


def as_(token, caller="127.0.0.1"):
    return {"headers": {"Authorization": f"Bearer {token}"},
            "environ_base": {"REMOTE_ADDR": caller}}


@pytest.fixture
def locked(server, monkeypatch):
    """The server with one token for each role."""
    with_settings(server, monkeypatch,
                  NETGEN_AUTH_TOKENS_JSON=json.dumps(LOGINS))
    # Another test file loads the server a second time, and the routes in
    # server/ then ask that copy, which has no logins. A check that was
    # never set stays as it is.
    for name, module in list(sys.modules.items()):
        check = getattr(module, "_require_role", None)
        if name.startswith("server.") and \
                getattr(check, "__name__", "") == "require_role":
            monkeypatch.setattr(module, "_require_role",
                                server.srv.require_role)
    return server


# ── The setting ────────────────────────────────────────────────────

@pytest.mark.parametrize("env, logins", [
    ({}, {}),
    ({"NETGEN_AUTH_TOKEN": "abc"}, {"abc": "admin"}),
    ({"NETGEN_AUTH_TOKEN": " abc\n"}, {"abc": "admin"}),
    ({"NETGEN_AUTH_TOKENS_JSON": '{"a": "Viewer", "b": "admin"}'},
     {"a": "viewer", "b": "admin"}),
    # the list is preferred, as before
    ({"NETGEN_AUTH_TOKEN": "abc", "NETGEN_AUTH_TOKENS_JSON": '{"a": "viewer"}'},
     {"a": "viewer"}),
])
def test_a_good_setting_has_no_faults(server, env, logins):
    assert server.srv._load_token_map(env) == (logins, [])


BROKEN = {
    "not json": {"NETGEN_AUTH_TOKENS_JSON": "{'s3cret-one': 'admin'}"},
    "not a map": {"NETGEN_AUTH_TOKENS_JSON": '["s3cret-one"]'},
    "empty map": {"NETGEN_AUTH_TOKENS_JSON": "{}"},
    "empty list text": {"NETGEN_AUTH_TOKENS_JSON": ""},
    "unknown role": {"NETGEN_AUTH_TOKENS_JSON": '{"s3cret-one": "root"}'},
    "role and token swapped":
        {"NETGEN_AUTH_TOKENS_JSON": '{"admin": "s3cret-one"}'},
    "empty token in the list": {"NETGEN_AUTH_TOKENS_JSON": '{" ": "admin"}'},
    "empty": {"NETGEN_AUTH_TOKEN": ""},
    "blank": {"NETGEN_AUTH_TOKEN": "  "},
    # what systemd makes of the old recipe in INSTALL.md
    "command not run": {"NETGEN_AUTH_TOKEN": "$(openssl"},
    "name not filled in": {"NETGEN_AUTH_TOKEN": "${TOKEN}"},
}


@pytest.mark.parametrize("env", BROKEN.values(), ids=BROKEN)
def test_a_broken_setting_refuses_the_api(server, monkeypatch, env):
    with_settings(server, monkeypatch, **env)
    # Nothing that could be guessed from the setting opens it either.
    for guess in ("", "$(openssl", "admin", "s3cret-one", "${TOKEN}"):
        for call in (server.client.get("/api/interfaces", **as_(guess)),
                     server.client.post("/api/system/reboot", json={},
                                        **as_(guess))):
            assert call.status_code == 503
            body = call.get_json()
            assert body["code"] == "LOGIN_SETTINGS"
            assert "Correct the setting on the server" in body["error"]
            assert "s3cret" not in body["error"]
    assert not server.host.commands


@pytest.mark.parametrize("env", BROKEN.values(), ids=BROKEN)
def test_health_still_answers_with_a_broken_setting(server, monkeypatch, env):
    with_settings(server, monkeypatch, **env)
    r = server.client.get("/api/health")
    assert r.status_code == 200
    assert r.get_json()["auth_required"] is True


def test_health_says_that_a_token_list_needs_a_login(locked):
    assert locked.client.get("/api/health").get_json()["auth_required"] is True


def test_health_says_that_an_open_server_needs_none(server, monkeypatch):
    with_settings(server, monkeypatch)
    assert server.client.get("/api/health").get_json()["auth_required"] is False


def test_one_bad_line_does_not_lock_out_the_others(server, monkeypatch):
    faults = with_settings(
        server, monkeypatch,
        NETGEN_AUTH_TOKENS_JSON=json.dumps({ADMIN: "admin", "other": "boss"}))
    assert len(faults) == 1 and "other" not in faults[0]
    ask = server.client.get
    assert ask("/api/admin/actions", **as_(ADMIN)).status_code == 200
    assert ask("/api/admin/actions", **as_("other")).status_code == 401


def test_a_good_single_token_works_next_to_a_broken_list(server, monkeypatch):
    faults = with_settings(server, monkeypatch, NETGEN_AUTH_TOKEN=ADMIN,
                           NETGEN_AUTH_TOKENS_JSON="{")
    assert faults
    ask = server.client.get
    assert ask("/api/admin/actions", **as_(ADMIN)).status_code == 200
    assert ask("/api/admin/actions").status_code == 401


def test_a_token_with_other_letters_does_not_crash(locked):
    r = locked.client.get("/api/admin/actions", **as_("t\u00f6ken"))
    assert r.status_code == 401


def test_a_real_start_with_a_broken_setting(tmp_path):
    """The setting is read when the program starts, and the log says what is
    wrong with it, without the token."""
    ask = ("import run_tgen_server as s; c = s.app.test_client();"
           "print(c.get('/api/health').get_json()['auth_required'],"
           " c.get('/api/interfaces').status_code)")
    r = subprocess.run(
        [sys.executable, "-c", ask], cwd=REPO, capture_output=True, text=True,
        timeout=90,
        env={**os.environ, "NETGEN_DB_PATH": str(tmp_path / "d.db"),
             "PYTHONPATH": str(REPO), "PYTHONDONTWRITEBYTECODE": "1",
             "NETGEN_AUTH_TOKENS_JSON": '{"s3cret-one": "root"}'})
    printed = r.stdout + r.stderr
    assert "True 503" in r.stdout, printed[-2000:]
    assert "a role in NETGEN_AUTH_TOKENS_JSON is not" in printed
    assert "s3cret" not in printed


def test_the_install_guide_writes_a_real_token():
    text = (REPO / "INSTALL.md").read_text()
    # systemd does not run the command in such a line
    assert not re.search(r"^Environment=.*\$\(", text, re.M)
    assert 'echo "NETGEN_AUTH_TOKEN=$(openssl rand -hex 32)"' in text
    assert "EnvironmentFile=/etc/netgen/auth.env" in text
    assert "install -m 600 /dev/null /etc/netgen/auth.env" in text


# ── The server's own calls ─────────────────────────────────────────

@pytest.fixture
def own_calls_in(locked, monkeypatch):
    """`requests` calls of the server arrive at the server, with a login set.
    `answers` collects (path, status)."""
    import requests
    answers = []

    def send(_session, method, url, params=None, json=None, headers=None,
             timeout=None, **_options):
        assert url.startswith("http://127.0.0.1:"), url
        path = "/" + url.split("/", 3)[3]
        r = locked.client.open(
            path, method=method, query_string=params, json=json,
            headers=headers, environ_base={"REMOTE_ADDR": "127.0.0.1"})
        answers.append((path, r.status_code))
        return SimpleNamespace(
            status_code=r.status_code, ok=r.status_code < 400,
            json=r.get_json, text=r.get_data(as_text=True))
    monkeypatch.setattr(requests.Session, "request", send)
    return answers


@pytest.mark.parametrize("name, check, path, endpoint", [
    ("bgp_monitor", "_check_single_device_bgp_status",
     "/api/bgp/status/d1", "get_device_bgp_status"),
    ("ospf_monitor", "_check_single_device_ospf_status",
     "/api/ospf/status/d1", "get_ospf_status"),
    ("arp_monitor", "_check_single_device_arp_status",
     "/api/device/arp/d1", "get_device_arp_status"),
])
def test_the_monitors_are_let_in(locked, own_calls_in, monkeypatch, name,
                                 check, path, endpoint):
    srv = locked.srv
    # What the status itself says is not the point here.
    with srv.app.test_request_context(path):
        from flask import request
        found = request.endpoint
    monkeypatch.setitem(srv.app.view_functions, found,
                        lambda **_k: ({"status": "ok"}, 200))
    monitor = getattr(srv, name)
    monitor = getattr(monitor, "monitor", None) or monitor
    getattr(monitor, check)({"device_id": "d1", "device_name": "d1"})
    assert own_calls_in == [(path, 200)]


def test_an_import_is_let_in(locked, own_calls_in, monkeypatch):
    applied = []

    def apply_():
        from flask import request
        applied.append(request.get_json()["device_id"])
        return {"status": "ok"}, 200
    with locked.srv.app.test_request_context("/api/device/apply",
                                             method="POST"):
        from flask import request
        found = request.endpoint
    # with the role check of the real route around it
    monkeypatch.setitem(locked.srv.app.view_functions, found,
                        locked.srv.require_role("operator")(apply_))
    r = locked.client.post(
        "/api/devices/import", **as_(OPERATOR),
        json={"devices": [{"device_id": "d1", "device_name": "d1",
                           "interface": "ens2f0"}]})
    assert r.get_json()["imported"] == 1, r.get_json()
    assert applied == ["d1"]


def test_stopping_an_rfc2544_test_is_let_in(locked, own_calls_in, monkeypatch):
    srv = locked.srv
    with srv.app.test_request_context("/api/traffic/stop", method="POST"):
        from flask import request
        found = request.endpoint
    role = srv.app.view_functions[found].required_role
    monkeypatch.setitem(srv.app.view_functions, found,
                        srv.require_role(role)(lambda: ({"ok": True}, 200)))
    monkeypatch.setattr(srv, "_RFC2544_STATE", {
        **srv._RFC2544_STATE, "running": True, "active_stream_id": "s1",
        "active_tx_iface": "ens2f0"})
    r = locked.client.post("/api/rfc2544/stop", json={}, **as_(OPERATOR))
    assert r.status_code == 200
    assert own_calls_in == [("/api/traffic/stop", 200)]


def test_every_own_call_has_the_login():
    """A new call of the server to itself goes through own_calls too."""
    files = [REPO / "run_tgen_server.py", *(REPO / "server").glob("*.py"),
             *(REPO / "utils").glob("*_monitor.py")]
    calls = 0
    for file in files:
        for node in ast.walk(ast.parse(file.read_text())):
            if not isinstance(node, ast.Call):
                continue
            called = ast.unparse(node.func).split(".")
            if called in (["own_calls", "get"], ["own_calls", "post"]):
                calls += 1
            assert not (called[0] in ("requests", "_requests", "_req") and
                        called[-1] in ("get", "post", "put", "delete",
                                       "request")), (
                f"{file.name}:{node.lineno}")
    assert calls == 7


def test_own_calls_do_not_go_to_the_proxy_of_the_company(
        locked, monkeypatch, tmp_path):
    """The proxy got the server's own token, and no status came back."""
    import http.server
    import threading
    from utils import own_calls
    asked, answered = [], []

    class Listener(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            (asked if self.path.startswith("http") else answered).append(
                self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_a):
            pass
    proxy = http.server.HTTPServer(("127.0.0.1", 0), Listener)
    target = http.server.HTTPServer(("127.0.0.1", 0), Listener)
    for listener in (proxy, target):
        threading.Thread(target=listener.serve_forever, daemon=True).start()
    try:
        for name in list(os.environ):
            if name.lower().endswith("_proxy"):
                monkeypatch.delenv(name)
        monkeypatch.setenv("http_proxy",
                           f"http://127.0.0.1:{proxy.server_port}")
        monkeypatch.setenv("NETRC", str(tmp_path / "netrc"))
        (tmp_path / "netrc").write_text(
            "machine 127.0.0.1 login a password b\n")
        monitor = locked.srv.arp_monitor
        monkeypatch.setattr(monitor, "server_url",
                            f"http://127.0.0.1:{target.server_port}")
        monitor._check_single_device_arp_status(
            {"device_id": "d1", "device_name": "d1"})
    finally:
        for listener in (proxy, target):
            listener.shutdown()
            listener.server_close()
    assert (asked, answered) == ([], [own_calls.login()["Authorization"]])


# ── A key and a measurement that everybody could have ──────────────

def test_the_key_of_the_ai_is_for_its_owner_only(server, monkeypatch,
                                                 tmp_path):
    srv, old = server.srv, tmp_path / "source_ai_settings.sh"
    settings = tmp_path / "new folder" / "ai.env"
    monkeypatch.setenv("NETGEN_AI_SETTINGS_PATH", str(settings))
    monkeypatch.setattr(srv, "_OLD_AI_SCRIPT", str(old), raising=False)
    old.write_text("export OPENAI_API_KEY='sk-old'\n")
    old.chmod(0o755)
    srv._hide_old_ai_script()       # at every start
    assert old.stat().st_mode & 0o777 == 0o600
    modes, real = [], os.fdopen
    monkeypatch.setattr(os, "fdopen", lambda fd, *a: (
        modes.append(os.fstat(fd).st_mode & 0o777), real(fd, *a))[1])
    for key in ("sk-first", "sk-it's"):
        assert srv._save_ai_settings({
            "openai_api_key": key, "openai_api_base": None}) == str(settings)
    # Private before the key was in it, and no copy is left.
    assert modes == [0o600, 0o600]
    assert settings.stat().st_mode & 0o777 == 0o600
    assert os.listdir(settings.parent) == ["ai.env"]
    assert not old.exists()
    assert settings.read_text() == (
        "export OPENAI_API_KEY='sk-it'\"'\"'s'\n")


def test_the_ai_settings_are_written_in_one_place_only():
    """main() holds the route, so it is read and not called."""
    text = (REPO / "run_tgen_server.py").read_text()
    route = text[text.index("def set_ai_settings():"):]
    route = route[:route.index("# Initialize AI Troubleshooting")]
    assert "_persist_ai_settings(ai_settings)" in route
    assert '"persisted": persisted' in route and '"message": message' in route
    assert "open(" not in route
    assert text.count('"/opt/OSTG/source_ai_settings.sh"') == 1


def test_two_people_save_the_ai_settings_at_once(server, monkeypatch,
                                                 tmp_path):
    """One save failed, and both were told that it worked. The settings of
    the first one could also be missing in the file."""
    path = tmp_path / "ai.env"
    monkeypatch.setenv("NETGEN_AI_SETTINGS_PATH", str(path))
    monkeypatch.setattr(server.srv, "_OLD_AI_SCRIPT", str(tmp_path / "none"))
    settings, faults = {}, []

    def save(name):
        for n in range(200):
            settings[name] = f"{name}-{n}"
            try:
                server.srv._save_ai_settings(settings)
                if f"{name}-{n}'" not in path.read_text():
                    faults.append(f"{name}-{n} is not in the file")
            except OSError as exc:
                faults.append(str(exc))
    people = [threading.Thread(target=save, args=(name,))
              for name in ("openai_api_key", "openai_api_base")]
    for p in people:
        p.start()
    for p in people:
        p.join()
    assert faults == []


def test_ai_settings_that_were_not_saved_are_not_called_saved(
        server, monkeypatch, tmp_path):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("NETGEN_AI_SETTINGS_PATH", str(tmp_path / "file/ai.env"))
    saved, text = server.srv._persist_ai_settings({"openai_api_key": "sk-x"})
    assert saved is False
    assert "could not save them" in text and "gone after a restart" in text
    assert "sk-x" not in text


def test_no_part_of_the_ai_key_is_in_the_log():
    """main() holds the route, so it is read and not called."""
    text = (REPO / "run_tgen_server.py").read_text()
    for line in re.findall(r"logging\.\w+\(f?\"\[AI.*", text):
        assert not re.search(r"\{(api_key|key)\b|preview|length", line), line
    assert not re.search(r"api_key\[", text)


@pytest.mark.parametrize("path", [
    "/api/device/isis/start", "/api/device/isis/configure"])
def test_no_request_writes_its_login_to_the_log(locked, caplog, path):
    caplog.set_level("DEBUG")
    locked.client.post(path, json={}, **as_(OPERATOR))
    assert caplog.messages
    assert OPERATOR not in caplog.text


@pytest.fixture
def samplers(locked, monkeypatch):
    """Which measurements were started, as (card, port)."""
    from utils import latency_sampler
    started = []

    class Sampler:
        def __init__(self, iface, udp_port, window_size):
            self.what = (iface, udp_port)

        def start(self):
            started.append(self.what)

        def is_over(self):
            return False

        def stats(self):
            return {"samples_seen": 1}

        def stats_by_stream(self):
            return {}
    monkeypatch.setattr(latency_sampler, "LatencySampler", Sampler)
    monkeypatch.setattr(latency_sampler, "_list_local_interfaces",
                        lambda: ["eno1", "ens2f0"])
    monkeypatch.setattr(locked.srv, "_LATENCY_SAMPLERS", {})
    return started


def latency(server, token, query="iface=ens2f0", **headers):
    call = as_(token)
    call["headers"].update(headers)
    r = server.client.get(f"/api/latency/stats?{query}", **call)
    return r.status_code, r.get_json()


def test_the_client_starts_the_measurement_by_reading(locked, samplers):
    for _ in range(2):
        status, answer = latency(locked, OPERATOR)
        assert (status, answer["ok"], answer["samples_seen"]) == (200, True, 1)
    assert samplers == [("ens2f0", 5001)]
    # Now a viewer and a browser may look at it.
    assert latency(locked, VIEWER)[0] == 200
    assert latency(locked, VIEWER, **{"User-Agent": "Mozilla/5.0"})[0] == 200
    assert latency(locked, OPERATOR, "iface=ens2f0&udp_port=99999")[0] == 200
    assert samplers == [("ens2f0", 5001)]


@pytest.mark.parametrize("token, query, headers, words", [
    (VIEWER, "iface=ens2f0", {}, "not measured yet"),
    # a picture on any website, on a server without a login
    (ADMIN, "iface=ens2f0", {"User-Agent": "Mozilla/5.0"}, "not measured yet"),
    (OPERATOR, "iface=nothere", {}, "no network card named nothere"),
])
def test_not_everybody_starts_a_measurement(locked, samplers, token, query,
                                            headers, words):
    """Each one is a thread that never ends."""
    status, answer = latency(locked, token, query, **headers)
    assert (status, answer["ok"]) == (404, False)
    assert words in answer["error"]
    assert samplers == []


def test_measurements_are_limited(locked, samplers):
    for port in range(1, 70):
        status, answer = latency(locked, OPERATOR,
                                 f"iface=ens2f0&udp_port={port}")
    assert status == 503 and "too many" in answer["error"]
    assert len(samplers) == 64
    assert latency(locked, OPERATOR, "iface=ens2f0&udp_port=1")[0] == 200


def test_many_measurements_at_once_are_limited_too(locked, samplers,
                                                   monkeypatch):
    from utils import latency_sampler
    start = latency_sampler.LatencySampler.start
    monkeypatch.setattr(latency_sampler.LatencySampler, "start",
                        lambda self: (time.sleep(0.01), start(self))[1])
    with ThreadPoolExecutor(100) as pool:
        answers = list(pool.map(
            lambda port: latency(locked, OPERATOR,
                                 f"iface=ens2f0&udp_port={port}"),
            range(1, 101)))
    assert len(samplers) == 64
    assert [status for status, _ in answers].count(200) == 64
    for status, answer in answers:
        assert status == 200 or "too many places" in answer["error"]


def test_the_own_token_works_only_on_the_server(locked):
    from utils import own_calls
    token = own_calls.login()["Authorization"].split()[1]
    ask = locked.client.get
    assert ask("/api/admin/actions", **as_(token)).status_code == 200
    assert ask("/api/admin/actions",
               **as_(token, "10.9.9.9")).status_code == 401


def test_the_own_token_cannot_do_what_an_admin_can(locked):
    from utils import own_calls
    token = own_calls.login()["Authorization"].split()[1]
    r = locked.client.post("/api/system/reboot", json={}, **as_(token))
    assert r.status_code == 403
    assert not locked.host.commands


def test_own_calls_follow_the_port(server, monkeypatch):
    srv = server.srv
    monitors = [srv.bgp_monitor.monitor, srv.ospf_monitor.monitor,
                srv.arp_monitor]
    for monitor in monitors:
        monkeypatch.setattr(monitor, "server_url", monitor.server_url)
    monkeypatch.setattr(srv, "_SELF_PORT", srv._SELF_PORT)
    monkeypatch.setattr(srv, "_SELF_URL", srv._SELF_URL)
    srv._call_self_on(5999)
    assert {m.server_url for m in monitors} == {"http://127.0.0.1:5999"}
    assert srv._SELF_URL == "http://127.0.0.1:5999"
    main = (REPO / "run_tgen_server.py").read_text()
    assert "_call_self_on(args.port)" in main


# ── Roles ──────────────────────────────────────────────────────────

# They only read; the question is in the body.
ONLY_READ = {
    "/api/device/arp/check", "/api/device/arp/check/batch",
    "/api/device/check", "/api/bgp/status/batch",
    "/api/rdma/test_ifaces/validate", "/api/telemetry/report",
    "/api/telemetry/switches/<switch_id>/check",        # keeps nothing for a viewer
}


def changing_routes():
    """(path, role) of every route that changes something, from the source:
    many are only registered when the server starts."""
    for file in (REPO / "run_tgen_server.py", *(REPO / "server").glob("*.py")):
        for node in ast.walk(ast.parse(file.read_text())):
            if not isinstance(node, ast.FunctionDef):
                continue
            paths, role = [], None
            for deco in node.decorator_list:
                if not isinstance(deco, ast.Call):
                    continue
                name = ast.unparse(deco.func).split(".")[-1]
                if name == "route":
                    methods = next((ast.literal_eval(k.value)
                                    for k in deco.keywords
                                    if k.arg == "methods"), ["GET"])
                    if CHANGING & set(methods):
                        paths.append(ast.literal_eval(deco.args[0]))
                elif name == "require_role":
                    role = ast.literal_eval(deco.args[0])
            # server/*.py learn the check later and use it in the body
            inside = re.search(r"_require_role\('(\w+)'\)", ast.unparse(node))
            for path in paths:
                yield path, role or (inside and inside[1])


def test_every_changing_route_has_a_role():
    routes = list(changing_routes())
    assert len(routes) > 120
    # Another server calls these. It has no login here, but a ticket.
    by_ticket = {"/api/receive/by-ticket/start", "/api/receive/by-ticket/stop"}
    without = sorted({path for path, role in routes if not role} - by_ticket)
    assert not without, f"add @require_role(...) to: {without}"


def test_only_reading_routes_are_open_to_a_viewer():
    # bind_history reads with GET, and asks for an admin when it writes
    assert {path for path, role in changing_routes() if role == "viewer"} == {
        *ONLY_READ, "/api/admin/bind_history"}


def test_a_viewer_can_change_nothing(locked):
    """The same on the running server, where a decorator could be missing its
    effect by being on the wrong side of the route."""
    refused = 0
    for rule in locked.srv.app.url_map.iter_rules():
        for method in CHANGING & rule.methods:
            if rule.rule in ONLY_READ:
                continue
            path = re.sub(r"<(?:\w+:)?\w+>", "x", rule.rule)
            r = locked.client.open(path, method=method, json={},
                                   **as_(VIEWER))
            assert r.status_code == 403, (method, rule.rule, r.status_code)
            refused += 1
    assert refused > 90
    assert not locked.host.commands


@pytest.mark.parametrize("who, kept", [("VIEWER", False), ("OPERATOR", True)])
def test_the_telemetry_check_of_a_viewer_is_not_kept(locked, monkeypatch, who, kept):
    from server import telemetry_routes
    from utils import telemetry_check
    asked = []
    monkeypatch.setattr(telemetry_routes, "_installed", lambda: None)
    monkeypatch.setattr(telemetry_routes.telemetry, "switch_of", lambda _id: {"id": "s1"})
    monkeypatch.setattr(telemetry_check, "check", lambda *args, keep: asked.append(keep) or {})
    r = locked.client.post("/api/telemetry/switches/s1/check", json={}, **as_(globals()[who]))
    assert (r.status_code, asked) == (200, [kept])


# What the desktop client sends in normal work: add and edit devices,
# protocols, routes, pools, streams, captures, RDMA and RFC 2544 tests.
CLIENT_WORK = """
/api/device/apply /api/device/start /api/device/stop /api/device/check
/api/device/ping /api/device/arp/request /api/devices/import
/api/device/bgp/configure /api/device/bgp/start /api/device/bgp/stop
/api/device/ospf/configure /api/device/ospf/start /api/device/ospf/stop
/api/device/isis/configure /api/device/isis/start /api/device/isis/stop
/api/device/dhcp/restart /api/device/dhcp/server/attach_pools
/api/device/vxlan/remove /api/dhcp/pools /api/dhcp/pools/<pool_name>
/api/bgp/pools /api/ospf/pools /api/bgp/routes/advertise
/api/bgp/routes/withdraw /api/bgp/routes/generate
/api/bgp/monitor/force-check /api/ospf/monitor/force-check
/api/isis/monitor/force-check /api/arp/monitor/force-check
/api/dhcp/monitor/force-check /api/traffic/start /api/traffic/stop
/api/traffic/restart /api/streams/update /api/pcap/upload
/api/rdma/perftest/start /api/rdma/perftest/stop
/api/rdma/test_ifaces/validate /api/rdma/test_ifaces/configure
/api/rdma/test_ifaces/cleanup /api/rfc2544/start /api/rfc2544/stop
/api/latency/stop /api/stateful_tcp/start /api/stateful_tcp/stop
/api/l2/<protocol>/start /api/l2/stop
/api/evpn/type2/inject /api/evpn/type5/inject
""".split()

# What an operator may not do. Each removes devices or works on the whole
# server.
ADMIN_ONLY = {
    "/api/device/remove", "/api/device/cleanup", "/api/devices/clear_all",
    "/api/interface/reset", "/api/interfaces/<iface>/admin",
    "/api/system/reboot", "/api/system/restart_service",
    "/api/dpdk/bind", "/api/dpdk/unbind", "/api/dpdk/hugepages",
    "/api/dpdk/iommu", "/api/admin/install_dpdk", "/api/admin/install_rdma",
    "/api/admin/install_tool/<kind>",
    "/api/admin/upgrade_wheel", "/api/device/database/restore",
    "/api/device/database/cleanup", "/api/debug/populate_mapping",
}


def test_an_operator_can_do_the_work_of_the_client():
    roles = {}
    for path, role in changing_routes():
        roles.setdefault(path, set()).add(role)
    missing = [p for p in CLIENT_WORK if p not in roles]
    assert not missing
    for path in CLIENT_WORK:
        assert roles[path] <= {"viewer", "operator"}, (path, roles[path])
    for path in ADMIN_ONLY:
        assert roles[path] == {"admin"}, (path, roles[path])


# ── Secrets in the support files ───────────────────────────────────

UNIT = f"""# /etc/systemd/system/netgen-server.service.d/auth.conf
[Service]
Environment=NETGEN_AUTH_TOKEN={ADMIN}
Environment="NETGEN_AUTH_TOKENS_JSON={{\\"{OPERATOR}\\": \\"operator\\", \\"old-one\\": \\"admin\\"}}"
Environment='NETGEN_AUTH_TOKENS_JSON={{ \\
    "old-two": "admin", \\
    "old-three": "viewer" }}'
Environment=OPENAI_API_KEY=sk-abcdefghijklmnopqrstuv HTTPS_PROXY=http://joe:pr0xypw@proxy:3128
Environment="DB_PASSWORD=pw with words" LAB_SECRET='s1' OSTG_LOG_LEVEL=INFO
LimitMEMLOCK=infinity
"""
SHOW = f"""MainPID=77
Environment=NETGEN_AUTH_TOKEN={ADMIN} "NETGEN_AUTH_TOKENS_JSON={{\\"old-one\\": \\"admin\\"}}"
Restart=always
"""
JOURNAL = f"""Dec 24 10:00:00 h netgen[77]: 2026 - INFO - headers {{'Authorization': 'Bearer {VIEWER}'}}
Dec 24 10:00:01 h netgen[77]: 2026 - INFO - started with {OPERATOR} as argument
Dec 24 10:00:02 h netgen[77]: 2026 - INFO - pull https://ghp_{'a' * 30}@github.com/x and ?token=abc123&x=1
Dec 24 10:00:03 h netgen[77]: 2026 - INFO - all is well
"""
SECRETS = [ADMIN, OPERATOR, VIEWER, "old-one", "old-two", "old-three",
           "sk-abc", "pr0xypw", "pw with words", "'s1'", "ghp_aaa", "abc123"]


def files_of(blob):
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        return {m.name: tar.extractfile(m).read().decode()
                for m in tar.getmembers()}


@pytest.fixture
def bundle(locked, monkeypatch):
    """Downloads the support files of a server full of secrets."""
    from utils import own_calls

    def run(cmd, **_kw):
        out = {"systemctl cat": UNIT, "systemctl show": SHOW,
               "journalctl -u": JOURNAL + own_calls.login()["Authorization"],
               "hostname -s": "h",
               }.get(" ".join(cmd[:2]), f"secret: {ADMIN}\n")
        return SimpleNamespace(returncode=0, stdout=out, stderr="")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setitem(
        locked.srv.app.view_functions, "get_interfaces",
        lambda: ({"note": "x", "password": "in-json", "tokens": 5,
                  "key": {"api_key": None}}, 200))

    def download():
        r = locked.client.get("/api/admin/diag_bundle", **as_(ADMIN))
        assert r.status_code == 200, r.get_json()
        return files_of(r.data)
    return download


def test_no_file_of_the_bundle_holds_a_secret(bundle):
    from utils import own_calls
    files = bundle()
    assert len(files) > 10
    for name, text in files.items():
        for secret in (*SECRETS, "in-json",
                       own_calls.login()["Authorization"].split()[1]):
            assert secret not in text, (name, secret)


def test_the_rest_of_the_bundle_is_still_there(bundle):
    files = bundle()
    unit = files["systemd/netgen-server-unit.txt"]
    assert "NETGEN_AUTH_TOKEN=[REDACTED]" in unit
    assert "OSTG_LOG_LEVEL=INFO" in unit
    assert "LimitMEMLOCK=infinity" in unit
    assert "Restart=always" in files["systemd/netgen-server-properties.txt"]
    log = files["journal/netgen-server-last-hour.txt"]
    assert "all is well" in log
    assert len(log.splitlines()) >= len(JOURNAL.splitlines())


def test_json_in_the_bundle_is_still_json(bundle, locked):
    name = next(n for n in bundle() if n == "api/api-interfaces.json")
    assert json.loads(bundle()[name]) is not None


def test_cleaning_twice_changes_nothing(server):
    clean = server.srv._redact_journal_secrets
    for text in (UNIT, SHOW, JOURNAL, '{"password": "a\\"b", "tokens": 5}'):
        assert clean(clean(text)) == clean(text)


@pytest.mark.parametrize("text, clean", [
    ('{"password": "a\\"b", "tokens": 5, "x": 1}',
     '{"password": "[REDACTED]", "tokens": 5, "x": 1}'),
    ('{"api_key": null, "log": "{\\"secret\\": \\"abc\\"}"}',
     '{"api_key": null, "log": "{\\"secret\\": \\"[REDACTED]\\"}"}'),
    ("neighbor up, no secrets here", "neighbor up, no secrets here"),
    ("password: 12345", "password: [REDACTED]"),
    ("http://10.0.0.1:5050/api/health", "http://10.0.0.1:5050/api/health"),
    ("Dec 24 10:00:00 - 00:1b:21:aa:bb:cc up",
     "Dec 24 10:00:00 - 00:1b:21:aa:bb:cc up"),
])
def test_only_the_secret_is_removed(server, text, clean):
    assert server.srv._redact_journal_secrets(text) == clean


def test_text_that_cannot_be_cleaned_is_left_out(server, monkeypatch):
    monkeypatch.setattr(server.srv, "_known_secrets", lambda: [None])
    assert "abc" not in server.srv._redact_journal_secrets("Bearer abc")


def test_half_a_token_at_a_cut_is_dropped(monkeypatch):
    """A long log is cut. The line that is cut in two would start with the
    second half of a token, which nothing recognises any more."""
    from utils import diag_bundle
    line = f"NETGEN_AUTH_TOKEN={ADMIN}\n"
    text = line * (diag_bundle._PER_FILE_CAP_BYTES // len(line) + 50)
    monkeypatch.setattr(
        diag_bundle.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=text, stderr=""))
    for tail in (True, False):
        out = diag_bundle._run_capture(["journalctl"], tail_truncate=tail)
        kept = [ln for ln in out.splitlines()
                if ln and not ln.startswith(("...", "$"))]
        assert len(kept) > 1000
        assert set(kept) == {line.strip()}
