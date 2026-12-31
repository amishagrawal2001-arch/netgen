"""resources/examples/netgen_example.py: users save it and start it as it is, so
it needs nothing but Python, and a stream that it makes is one that the server
takes. The server here answers what a real one answered."""
import ast
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "resources" / "examples" / "netgen_example.py"


class Pretend(HTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Answers)
        self.ports = [{"name": n, "status": s, "speed": 400000, "mac_address": f"02:00:00:00:00:0{i}"}
                      for i, (n, s) in enumerate((("ens1f0", "up"), ("ens1f1", "up"), ("ens1f2", "down")))]
        self.end = {"status": "Stopped", "tx_count": 5000, "rx_count": 5000}
        self.asked, self.token, self.refuses, self.polls, self.states = [], None, None, 0, {}
        self.url = f"http://127.0.0.1:{self.server_port}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def started(self):
        body = next(body for path, body in self.asked if path == "/api/traffic/start")
        (port, (stream,)), = body["streams"].items()
        return port, stream


class Answers(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def say(self, what, code=200):
        data = json.dumps(what).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        s = self.server
        if s.token and self.headers.get("Authorization") != f"Bearer {s.token}":
            return self.say({"error": "Unauthorized"}, 401)
        if self.path == "/api/health":
            return self.say({"netgen_version": "0.5.437"})
        if self.path == "/api/interfaces":
            return self.say(s.ports)
        for path, answers in s.states.items():
            if self.path.startswith(path):
                return self.say(answers.pop(0) if len(answers) > 1 else answers[0])
        s.polls += 1
        row = {"stream_name": "x", "interface": "ens1f0", "last_error": None}
        for path, body in s.asked:
            if path == "/api/traffic/start":
                row["stream_id"] = body["streams"]["ens1f0"][0]["stream_id"]
        stopped = any(path == "/api/traffic/stop" for path, _body in s.asked)
        row.update(s.end if s.polls > 1 or stopped else
                   {"status": "Running", "tx_count": 100, "rx_count": 90})
        self.say({"active_streams": [row] if "stream_id" in row else []})

    def do_POST(self):
        s = self.server
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "{}")
        s.asked.append((self.path, body))
        if self.path == "/api/receive/ticket":
            return self.say({"ticket": "t1", "at": "127.0.0.1:5050"})
        if s.refuses:
            return self.say({"error": s.refuses}, 409)
        if self.path == "/api/traffic/stop":
            return self.say({"stopped": body["streams"], "not_found": []})
        self.say({"started_streams": [{"status": "started"}]})


@pytest.fixture
def server():
    one = Pretend()
    yield one
    one.shutdown()


def run(*args, **env):
    # -I: without anything from this environment, as on the computer of a user
    return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], capture_output=True, text=True,
                          timeout=60, env={"PATH": os.environ["PATH"], **env})


def send(server, *more, **env):
    return run(server.url, "--send", "ens1f0", "--receive", "ens1f1", *more, **env)


def test_it_needs_nothing_but_python():
    used = {name.split(".")[0] for node in ast.walk(ast.parse(SCRIPT.read_text()))
            for name in ([a.name for a in node.names] if isinstance(node, ast.Import)
                         else [node.module] if isinstance(node, ast.ImportFrom) else [])}
    assert used <= set(sys.stdlib_module_names)
    ast.parse(SCRIPT.read_text(), feature_version=(3, 8))


def test_without_ports_it_only_looks(server):
    done = run(server.url)
    assert done.returncode == 0, done.stderr
    assert "netgen 0.5.437" in done.stdout and "400 Gbit/s" in done.stdout
    assert not server.asked


def test_all_arrived(server):
    done = send(server)
    assert (done.returncode, done.stdout.splitlines()[-1]) == (
        0, "Sent 5000, received 5000, lost 0 (0.0 %)"), done.stderr
    port, stream = server.started()
    assert port == "ens1f0" and stream["rx_port"] == "ens1f1"
    mac = stream["protocol_data"]["mac"]
    assert (mac["mac_source_address"], mac["mac_destination_address"]) == (
        "02:00:00:00:00:00", "02:00:00:00:00:01")


def test_loss_ends_with_1(server):
    server.end["rx_count"] = 4501
    done = send(server, "--json")
    assert done.returncode == 1
    said = json.loads(done.stdout)
    assert (said["lost"], said["loss_percent"]) == (499, 9.98)


@pytest.mark.parametrize("key", ["loss_not_measured", "loss_not_known"])
def test_not_counted_is_not_lost(server, key):
    server.end.update({"rx_count": 0, key: "The other server does not answer."})
    done = send(server)
    assert done.returncode == 2 and "lost" not in done.stdout
    assert "What arrived is not known" in done.stdout and "does not answer" in done.stderr


def test_a_stream_that_cannot_send_is_ended_at_once(server):
    server.end = {"status": "Running", "tx_count": 0, "rx_count": 0, "last_error": "Too large."}
    kept = server.end

    def stopped_after_stop():
        while not any(path == "/api/traffic/stop" for path, _b in server.asked):
            pass
        kept["status"] = "Stopped"
    threading.Thread(target=stopped_after_stop, daemon=True).start()
    done = send(server, "--seconds", "600")
    assert (done.returncode, done.stderr) == (2, "Too large.\n")
    assert "Nothing was sent." in done.stdout


@pytest.mark.parametrize("args, says", [
    (("--receive", "ens9"), "has no port ens9. It has: ens1f0, ens1f1, ens1f2"),
    (("--receive", "ens1f2"), "Port ens1f2 of"),
    (("--receive", "ens1f0"), "Take two ports"),
    (("--source", "1.2.3"), "1.2.3 is not an IPv4 address."),
    (("--vlan", "5000"), "from 1 to 4094"),
])
def test_mistakes_are_told_before_anything_starts(server, args, says):
    done = send(server, *args)
    assert done.returncode == 2 and says in done.stderr
    assert not server.asked


def test_the_reason_of_the_server_is_shown(server):
    server.refuses = "python-example: DPDK has ens1f0."
    done = send(server)
    assert (done.returncode, done.stderr) == (2, "netgen: python-example: DPDK has ens1f0.\n")


def test_no_server_there(server):
    done = run("http://127.0.0.1:9")
    assert done.returncode == 2 and "can't be reached" in done.stderr and "Traceback" not in done.stderr


def test_login(server):
    server.token = "secret"
    done = run(server.url)
    assert done.returncode == 2 and "NETGEN_AUTH_TOKEN" in done.stderr
    assert run(server.url, NETGEN_AUTH_TOKEN="secret").returncode == 0
    assert run(server.url, "--token", "secret").returncode == 0


def test_received_on_another_server(server):
    there = Pretend()
    try:
        # the port of the same name is another one there
        done = run(server.url, "--send", "ens1f0", "--receive-on", there.url, "--receive", "ens1f0")
        assert done.returncode == 0, done.stderr
        assert [path for path, _body in there.asked] == ["/api/receive/ticket"]
        assert server.started()[1]["rx_elsewhere"] == {
            "url": there.url, "interface": "ens1f0", "ticket": "t1", "at": "127.0.0.1:5050"}
    finally:
        there.shutdown()


@pytest.mark.parametrize("more", [(), ("--vlan", "100", "--size", "1500")])
def test_the_real_server_takes_the_stream(server, more):
    from multithreaded_traffic_gen import calculate_interval, check_packets, generate_packets  # noqa: F401
    from utils.far_rx import FarReceiver
    from utils.vlan_helpers import resolve_tx_vlan_id
    assert send(server, "--pps", "2000", *more).returncode == 0
    stream = server.started()[1]
    check_packets(stream)
    assert calculate_interval(stream["stream_rate_type"], stream) == (0.1, 200)
    assert resolve_tx_vlan_id(stream) == (100 if more else None)
    FarReceiver("x", {"url": server.url, "interface": "ens1f0", "ticket": "t1", "at": "127.0.0.1:5050"})


# ---- routers ----

@pytest.fixture
def example(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    import netgen_example
    monkeypatch.setattr(netgen_example.time, "sleep", lambda _s: None)
    return netgen_example


def test_a_router_with_bgp_and_ospf(server, example):
    netgen = example.Netgen(server.url)
    router = netgen.add_router("ens1f0", "192.0.2.10/24", "192.0.2.1", vlan=100, bgp=(65001, 65100),
                               ospf_area="0.0.0.0")
    netgen.remove_router(router)
    (made, body), (removed, which) = server.asked
    assert (made, removed) == ("/api/device/apply", "/api/device/remove")
    assert which == {"device_id": router} and body["device_id"] == router
    assert (body["interface"], body["vlan"], body["ipv4"], body["ipv4_mask"], body["ipv4_gateway"]) == \
        ("ens1f0", "100", "192.0.2.10", "24", "192.0.2.1")
    assert body["protocols"] == ["BGP", "OSPF"] and body["ospf_config"]["area_id"] == "0.0.0.0"
    assert body["bgp_config"]["bgp_asn"] == 65001 and body["bgp_config"]["bgp_remote_asn"] == 65100
    assert body["bgp_config"]["bgp_neighbor_ipv4"] == "192.0.2.1"


# How a real server (0.5.436) answered: BGP has its state on top, the other two in a part of its own.
@pytest.mark.parametrize("protocol, down, up", [
    ("bgp", {"bgp_established": False, "status": "ok"}, {"bgp_established": True, "status": "ok"}),
    ("ospf", {"ospf_status": {"ospf_established": False}}, {"ospf_status": {"ospf_established": True}}),
    ("isis", {"isis_status": None}, {"isis_status": {"isis_established": True}}),
])
def test_wait_until_a_protocol_is_up(server, example, protocol, down, up):
    netgen = example.Netgen(server.url)
    path = f"/api/{protocol}/status/"
    server.states = {path: [down, down, up]}
    assert netgen.wait_for("r1", protocol, 30) is True
    server.states = {path: [down]}
    assert netgen.wait_for("r1", protocol, 0) is False


def test_an_address_needs_its_mask(server, example):
    netgen = example.Netgen(server.url)
    for wrong in ("192.0.2.10", "192.0.2.10/33", "leaf-1/24"):
        with pytest.raises(example.NetgenError, match="with a mask, like 192.0.2.10/24"):
            netgen.add_router("ens1f0", wrong, "192.0.2.1")
    assert server.asked == []


@pytest.mark.parametrize("protocol", ["ospf", "isis"])
def test_the_real_server_answers_as_the_example_reads_it(server, example, monkeypatch, protocol):
    import tests.admin_console_host  # noqa: F401  sets the database before the server's import
    import run_tgen_server as srv
    monkeypatch.setattr(srv.device_db, "get_device", lambda _id: {"device_id": "r1", "device_name": "r1"})
    monkeypatch.setattr(srv, "_isis_device_container_name", lambda *_a: ("r1", "ostg-frr-r1", None))
    for name in ("ospf", "isis"):
        monkeypatch.setattr(f"utils.{name}.get_{name}_status", lambda *_a, n=name: {f"{n}_established": True})
    path = f"/api/{protocol}/status/"
    server.states = {path: [srv.app.test_client().get(path + "r1").get_json()]}
    assert example.Netgen(server.url).wait_for("r1", protocol, 0) is True
