"""The telemetry collector of a server: its settings, its switches and how it
says what is wrong. Telegraf, Prometheus and systemctl are make-believe."""
import base64
import hashlib
import io
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils import telemetry, telemetry_gnmi as gnmi  # noqa: E402
from utils.telemetry_gnmi import Wrong  # noqa: E402

PASSWORD = 'Se"cre$t}'
SWITCH = {"name": "switch-a", "address": "192.0.2.1", "port": 32767, "user": "reader",
          "password": PASSWORD, "started": True}


class Prometheus(BaseHTTPRequestHandler):
    answers: dict = {}
    asked: list = []
    login = ""

    def do_POST(self):
        self.do_GET(parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()))

    def do_GET(self, given=None):
        if self.headers.get("Authorization") != "Basic " + base64.b64encode(
                self.login.encode()).decode():
            self.send_response(401)
            self.end_headers()
            return
        text = (given or {}).get("query", [""])[0]
        rows = self.answers.get(text, [])
        if self.path.endswith("query_range"):
            self.asked.append({k: v[0] for k, v in given.items()})
        if isinstance(rows, int):
            self.send_response(rows)
            self.end_headers()
            self.wfile.write(json.dumps({"status": "error", "error": "too much"}).encode())
            return
        data = {"resultType": "vector", "result": [
            {"metric": labels, **({"values": [[at, str(v)] for at, v in value]} if isinstance(
                value, list) else {"value": [0, str(value)]})} for labels, value in rows]}
        if text == "vector(1)":
            data["result"] = [{"metric": {}, "value": [0, "1"]}]
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"status": "success", "data": data}).encode())

    def log_message(self, *_):
        pass


@pytest.fixture
def server(tmp_path, monkeypatch):
    """Installed and running. `.runs`: the services that run, `.asked`: what
    systemctl was asked for, `.answers`: {query: [(labels, value)]}."""
    monkeypatch.setattr(telemetry, "ROOT", str(tmp_path))
    monkeypatch.setattr(telemetry, "_TESTED", {})
    monkeypatch.setattr(telemetry, "_REACHED", {})
    web = ThreadingHTTPServer(("127.0.0.1", 0), Prometheus)
    threading.Thread(target=web.serve_forever, args=(0.02,), daemon=True).start()

    class Server:
        root = tmp_path
        port = web.server_address[1]
        asked: list = []
        runs = {telemetry.COLLECTOR: 100.0, telemetry.DATABASE: 100.0}
        fails: dict = {}
        answers: dict = {}

        def read(self, name):
            return (tmp_path / name.lstrip("/")).read_text()

        def log(self, text):
            (tmp_path / "var/lib/netgen-telemetry/telegraf.log").write_text(text)

        def telegraf(self, body):
            """`body`: Python that prints; `conf` is the text of its settings."""
            path = tmp_path / "opt/netgen-telemetry/bin/telegraf"
            path.write_text(f"#!{sys.executable}\nimport sys\n"
                            "conf = open(sys.argv[2]).read().split('[[processors')[0]\n"
                            f"{body}\n")
            path.chmod(0o755)

    made = Server()
    made.asked, made.fails = [], {}
    made.runs, made.answers = dict(made.runs), {}

    def systemctl(*args, seconds=90):
        made.asked.append(args)
        units = [a for a in args if a.endswith(".service")]
        if args[0] in made.fails:
            return 1, made.fails[args[0]]
        if args[0] == "show":
            return 0, "\n\n".join(
                f"Id={u}\nActiveState={'active' if u in made.runs else 'failed'}\n"
                f"SubState=running\nNRestarts=0\nActiveEnterTimestampMonotonic="
                f"{int((time.monotonic() - made.runs.get(u, 0)) * 1e6)}" for u in units)
        if args[0] == "stop" or args[:2] == ("disable", "--now"):
            for u in units:
                made.runs.pop(u, None)
        if args[0] in ("start", "restart"):
            made.runs.update({u: 1.0 for u in units})
        return 0, ""
    monkeypatch.setattr(telemetry, "_systemctl", systemctl)
    monkeypatch.setattr(telemetry, "last_words", lambda unit: "address already in use")
    folder = tmp_path / "opt/netgen-telemetry/bin"
    folder.mkdir(parents=True)
    (tmp_path / telemetry.UNITS.lstrip("/")).mkdir(parents=True)
    for name in telemetry.VERSIONS:
        (folder / name).write_text("#!/bin/sh\n")
        (folder / name).chmod(0o755)
    telemetry.prepare(5050)
    now = telemetry.settings()
    now.update(port=made.port, stopped=False)
    telemetry._save(now)
    monkeypatch.setattr(Prometheus, "answers", made.answers)
    monkeypatch.setattr(Prometheus, "login", f"netgen:{now['password']}")
    monkeypatch.setattr(gnmi, "reach", lambda *a: None)
    made.asked.clear()
    yield made
    web.shutdown()
    web.server_close()


# ─── settings ────────────────────────────────────────────────────────────────

def test_a_password_from_the_start(server):
    now = telemetry.settings()
    assert len(now["password"]) >= 16
    web = json.loads(server.read("etc/netgen-telemetry/web.yml"))
    assert web == {"basic_auth_users": {"netgen": now["hash"]}}
    import bcrypt
    assert bcrypt.checkpw(now["password"].encode(), now["hash"].encode())
    # Nobody else may read the passwords.
    assert oct((server.root / "etc/netgen-telemetry/settings.json").stat().st_mode)[-3:] == "600"
    for name in ("web.yml", "prometheus.yml", "telegraf.conf"):
        assert oct((server.root / "etc/netgen-telemetry" / name).stat().st_mode)[-3:] == "640"


def test_a_new_password_works_without_a_restart(server):
    old = telemetry.settings()
    new = telemetry.new_password()
    assert new != old["password"] and telemetry.settings()["hash"] != old["hash"]
    assert telemetry.settings()["hash"] in server.read("etc/netgen-telemetry/web.yml")
    assert not server.asked


def test_the_database_keeps_to_its_room(server, monkeypatch):
    monkeypatch.setattr(telemetry.shutil, "disk_usage",
                        lambda p: type("Disk", (), {"free": 5 * telemetry.GB})())
    telemetry.set_storage(30, 100)
    said = json.loads(server.read("etc/netgen-telemetry/prometheus.yml"))
    # 2 GB of the 5 that are free stay free.
    assert said["storage"]["tsdb"]["retention"] == {"time": "30d", "size": "3000MB"}
    assert ("reload-or-restart", telemetry.DATABASE) in server.asked
    assert telemetry.status()["limited_to"] == 3 * telemetry.GB


@pytest.mark.parametrize("days, gb", [(0, 5), (4000, 5), (5, 0), ("x", 5), (None, 5), (5, 10**6)])
def test_storage_that_makes_no_sense(server, days, gb):
    with pytest.raises(Wrong):
        telemetry.set_storage(days, gb)
    assert telemetry.settings()["keep_days"] == telemetry.KEEP_DAYS


def test_settings_that_cannot_be_read_are_put_aside(server):
    path = server.root / "etc/netgen-telemetry/settings.json"
    path.write_text('{"switches": [')
    assert telemetry.settings()["switches"] == []
    assert path.with_name("settings.json.unreadable").exists()


def test_a_full_disk_stops_the_database_and_not_the_server(server, monkeypatch):
    free = [100 * telemetry.MB]
    monkeypatch.setattr(telemetry.shutil, "disk_usage",
                        lambda p: type("Disk", (), {"free": free[0]})())
    telemetry.watch_disk()
    assert telemetry.DATABASE not in server.runs and telemetry.COLLECTOR in server.runs
    said = telemetry.status()
    assert said["state"] != "ready" and "The disk is full: 100 MB are free." in said["text"]
    server.asked.clear()
    telemetry.save_switch(SWITCH)               # does not start it again
    telemetry.watch_disk()
    assert telemetry.DATABASE not in server.runs
    free[0] = 3 * telemetry.GB
    telemetry.watch_disk()
    assert telemetry.DATABASE in server.runs


# ─── switches ────────────────────────────────────────────────────────────────

def test_a_switch_is_added_changed_and_removed(server):
    made = telemetry.save_switch(SWITCH)
    assert made["has_password"] and made["data"] == list(gnmi.DEFAULT_KINDS)
    assert "password" not in made and PASSWORD not in json.dumps(telemetry.status())
    conf = server.read("etc/netgen-telemetry/telegraf.conf")
    assert "192.0.2.1:32767" in conf and '"reader"' in conf
    assert ("reload-or-restart", telemetry.COLLECTOR) in server.asked
    # Without a password in the request the old one stays.
    telemetry.save_switch({"every": 30}, made["id"])
    (now,) = telemetry.settings()["switches"]
    assert (now["password"], now["every"], now["name"]) == (PASSWORD, 30, "switch-a")
    telemetry.save_switch({"started": False}, made["id"])
    assert "192.0.2.1:32767" not in server.read("etc/netgen-telemetry/telegraf.conf")
    said = telemetry.status()
    assert said["switches"][0]["label"] == "Stopped" and "No switch is started" in said["text"]
    telemetry.remove_switch(made["id"])
    assert telemetry.settings()["switches"] == []
    with pytest.raises(KeyError):
        telemetry.remove_switch(made["id"])


@pytest.mark.parametrize("change, word", [
    ({"name": " "}, "name"), ({"address": ""}, "address"), ({"address": "a b"}, "not an address"),
    ({"address": 'x"]'}, "not an address"), ({"port": 0}, "port"), ({"port": "x"}, "port"),
    ({"encryption": "ssl3"}, "encryption"), ({"every": 0}, "seconds"),
    ({"data": ["secrets"]}, "no data"), ({"data": []}, "at least one"),
    ({"own_paths": ["interfaces"]}, "not a gNMI path"), ({"own_paths": ["/a/"]}, "not a gNMI"),
    ({"password": "@{store:key}"}, "password store"), ({"user": "a\nb"}, "user name"),
])
def test_a_switch_that_cannot_be(server, change, word):
    with pytest.raises(Wrong, match=word):
        telemetry.save_switch({**SWITCH, **change})
    assert telemetry.settings()["switches"] == []


def test_no_switch_twice(server):
    telemetry.save_switch(SWITCH)
    with pytest.raises(Wrong, match="with the name switch-a already"):
        telemetry.save_switch({**SWITCH, "name": "Switch-A", "address": "192.0.2.2"})
    with pytest.raises(Wrong, match="has this address and port already"):
        telemetry.save_switch({**SWITCH, "name": "other"})


GOOD = """
print("> switch_port_in_packets_total,switch=test,port=p1 gauge=5 1")
print("> switch_port_in_packets,port=p1,switch=test total=5 1700000000000000000")
print("> switch_host,switch=test,hostname=sw-1.lab info=1i 1700000000000000000")
"""


def test_the_test_of_a_switch(server):
    server.telegraf(GOOD)
    said = telemetry.test_switch({k: v for k, v in SWITCH.items() if k != "name"})
    assert said["ok"] and said["have"] == ["ports"]
    assert said["missing"] == ["drops", "queues", "sessions"]
    assert said["text"] == ("The switch answers. It sends nothing of: Drops; Queues, PFC and ECN. "
                            "It reports no BGP, OSPF or IS-IS neighbour.")
    assert "paths" not in said and PASSWORD not in json.dumps(said)
    # The switch is saved with what its test found.
    telemetry.save_switch(SWITCH)
    (now,) = telemetry.settings()["switches"]
    assert now["hostname"] == "sw-1.lab"
    # Nothing of the try is left, above all not its password.
    assert not list((server.root / "etc/netgen-telemetry").glob(".try-*"))


@pytest.mark.parametrize("line, code, word", [
    ("rpc error: code = Unauthenticated desc = authentication failed", "login_refused",
     "refused the user name or the password"),
    ("code = PermissionDenied desc = no", "not_allowed", "may not read"),
    ('desc = "transport: authentication handshake failed: EOF"', "no_tls", 'Choose "None"'),
    ("x509: certificate signed by unknown authority", "certificate", "certificate"),
    ('desc = "error reading server preface: EOF"', "needs_tls", "encryption"),
    ("http2: frame too large", "not_gnmi", "is not gNMI"),
    ("code = ResourceExhausted", "too_many", "no room"),
    ("something new", "other", "something new"),
])
def test_a_test_that_fails_says_what_to_do(server, line, code, word):
    server.telegraf(f"print('2026-12-30T04:00:00Z E! [inputs.gnmi::test] Error in plugin: ' "
                    f"+ {line!r})")
    said = telemetry.test_switch(SWITCH)
    assert (said["ok"], said["code"]) == (False, code) and word in said["text"]


def test_a_switch_that_allows_one_connection_only(server):
    server.telegraf("""
if conf.count("[[inputs.gnmi]]") > 1:
    print("> switch_port,port=p1,switch=test in_packets_total=5i,out_discards_total=1i 1")
    print("E! [inputs.gnmi::test.links] Error in plugin: code = ResourceExhausted desc = no")
else:
""" + GOOD.replace("\nprint", "\n    print"))
    said = telemetry.test_switch(SWITCH)
    assert said["ok"] and "together" not in said and said["hostname"] == "sw-1.lab"
    telemetry.save_switch({**SWITCH, "started": True})
    asks = server.read("etc/netgen-telemetry/telegraf.conf").split("[[processors")[0]
    assert asks.count("[[inputs.gnmi]]") == 1 and "/bgp/" in asks and "/counters" in asks


def test_an_address_that_is_silent(server, monkeypatch):
    monkeypatch.setattr(gnmi, "reach", lambda *a: gnmi.explain("i/o timeout", a[0], a[1]))
    said = telemetry.test_switch(SWITCH)
    assert said["code"] == "silent" and said["text"].startswith("192.0.2.1 doesn't answer.")


def test_one_refused_path_does_not_take_the_others_away(server):
    """A switch can end the whole request because of one path."""
    server.telegraf("""
if "qos" in conf and 'alias = "p0"' not in conf:
    print("> switch_session,switch=test,protocol=BGP,neighbor=n1 up=1i 1")
    print("E! [inputs.gnmi::test] Error in plugin: code = InvalidArgument desc = unknown path")
elif 'alias = "p0"' in conf:
    for part in conf.split("[[inputs.gnmi]]")[1:]:
        if "/qos/" in part:
            name = part.split('alias = "')[1].split('"')[0]
            print(f"E! [inputs.gnmi::{name}] Error in plugin: code = InvalidArgument desc = no")
else:
""" + GOOD.replace("\nprint", "\n    print"))
    said = telemetry.test_switch(SWITCH)
    assert said["ok"] and "queues" in said["missing"], said
    telemetry.save_switch(SWITCH)
    asks = server.read("etc/netgen-telemetry/telegraf.conf").split("[[processors")[0]
    assert "/interfaces/interface/state/counters" in asks and "/qos/" not in asks


def test_a_switch_that_is_slow_when_it_is_asked_for_everything(server, monkeypatch):
    """A real one gave only its port counters in time. Asked for each path by
    itself, it gave its BGP neighbours too, and they were said to be missing."""
    server.telegraf("""
several = 'alias = "p0"' in conf
if "/qos/" in conf and not several:
    print("2026 E! [inputs.gnmi::test] Error in plugin: code = InvalidArgument desc = Unsupported "
          "subscription path, /qos/x", flush=True)
    import time; time.sleep(60)
for part in conf.split("[[inputs.gnmi]]")[1:]:
    if several and "/qos/" in part:
        print("E! [inputs.gnmi::" + part.split('alias = "')[1].split('"')[0]
              + "] Error in plugin: code = InvalidArgument desc = no")
    if "/state/counters" in part:
        print("> switch_port,port=p1,switch=test in_packets_total=5i,out_discards_total=1i 1")
    if several and "/bgp/" in part:
        print("> switch_session,switch=test,protocol=BGP,neighbor=n1 up=1i 1")
""")
    def not_ours(*_):
        raise PermissionError(1, "Operation not permitted")     # it runs as another user
    monkeypatch.setattr(telemetry.subprocess.Popen, "send_signal", not_ours)
    began = time.monotonic()
    said = telemetry.test_switch(SWITCH)
    assert said["have"] == ["ports", "drops", "sessions"] and said["missing"] == ["queues"], said
    assert said["text"] == "The switch answers. It doesn't have: Queues, PFC and ECN."
    assert time.monotonic() - began < 20, "a refusal is not waited out"
    left = telemetry.subprocess.run(["ps", "-axo", "args"], capture_output=True, text=True).stdout
    assert str(server.root) not in left, "nothing of it runs on"


def test_what_a_switch_refuses_by_name_is_left_out_at_once(server):
    """The real one does so, one path after the other. Each path by itself took
    more than half a minute."""
    server.telegraf("""
import time
for path in ("/qos/interfaces/interface/output/queues/queue/state",
             "/qos/interfaces/interface/input/priority-group/state"):
    if path in conf:
        print("2026-12-30T04:00:00Z E! [inputs.gnmi::test] Error in plugin: aborted gNMI subscription: rpc error: "
              "code = InvalidArgument desc = Unsupported subscription path, " + path, flush=True)
        time.sleep(60)
assert 'alias = "p0"' not in conf, "nothing is asked for by itself"
print("> switch_port,port=p1,switch=test in_packets_total=5i,out_discards_total=1i 1", flush=True)
time.sleep(.6)
print("> switch_session,switch=test,protocol=BGP,neighbor=n1 up=1i 1", flush=True)
print("> switch_host,switch=test,hostname=sw-1 info=1i 1", flush=True)
time.sleep(60)
""")
    seen = []

    def watch():
        while not seen or seen[-1]:
            time.sleep(0.02)
            now = telemetry.test_progress("abc")
            if now and (not seen or now["came"] != seen[-1]["came"]):
                seen.append(now)
            elif seen and not now:
                return
    looks = threading.Thread(target=watch, daemon=True)
    looks.start()
    began = time.monotonic()
    said = telemetry.test_switch({**SWITCH, "progress": "abc"})
    assert time.monotonic() - began < 10, "it ends when everything is there"
    assert said["ok"] and said["missing"] == ["queues"] and said["hostname"] == "sw-1", said
    looks.join(5)
    assert [s["came"] for s in seen][-2:] == [["ports", "drops"], ["ports", "drops", "sessions"]]
    assert seen[-2]["refused"] == ["queues"] and seen[-1]["wanted"] == list(gnmi.DEFAULT_KINDS)
    assert PASSWORD not in json.dumps(seen) and telemetry.test_progress("abc") == {}
    telemetry.save_switch(SWITCH)
    asks = server.read("etc/netgen-telemetry/telegraf.conf").split("[[processors")[0]
    assert "/bgp/" in asks and "/qos/" not in asks


def test_what_is_late_is_asked_for_once_more(server):
    server.telegraf("""
if "/state/counters" in conf:
    print("> switch_port,port=p1,switch=test in_packets_total=5i,out_discards_total=1i 1")
elif "/bgp/" in conf:
    print("> switch_session,switch=test,protocol=BGP,neighbor=n1 up=0i 1")
""")
    said = telemetry.test_switch(SWITCH)
    assert said["ok"] and said["have"] == ["ports", "drops", "sessions"], said
    assert said["text"] == "The switch answers. It sends nothing of: Queues, PFC and ECN."


# ─── how it is ───────────────────────────────────────────────────────────────

def test_who_sends_and_who_does_not(server, monkeypatch):
    now = time.time()
    for n, name in enumerate(("switch-a", "switch-b", "switch-c", "switch-d"), 1):
        telemetry.save_switch({**SWITCH, "name": name, "address": f"192.0.2.{n}"})
    ids = {s["name"]: s["id"] for s in telemetry.settings()["switches"]}
    server.answers["switch_seen_time_seconds"] = [
        ({"switch": "switch-a"}, now - 2), ({"switch": "switch-d"}, now - 500)]
    server.log("2026-12-30T04:00:00Z I! Loaded inputs: gnmi\n"
               f"2026-12-30T04:00:01Z E! [inputs.gnmi::{ids['switch-b']}] Error in plugin: "
               "rpc error: code = Unauthenticated desc = authentication failed\n")
    monkeypatch.setattr(gnmi, "reach", lambda address, port, seconds=0: gnmi.explain(
        "connection refused", address, port) if address == "192.0.2.3" else None)
    said = telemetry.status()
    found = {s["name"]: (s["label"], s["text"]) for s in said["switches"]}
    assert found["switch-a"][0] == "Receiving"
    assert found["switch-a"][1].endswith("It reports no BGP, OSPF or IS-IS neighbour.")
    assert found["switch-b"] == ("Login refused",
                                 "The switch refused the user name or the password.")
    assert found["switch-c"][0] == "Not reachable" and "32767" in found["switch-c"][1]
    assert found["switch-d"][0] == "No data"
    assert said["state"] == "ready" and said["text"].startswith("1 of 4 switches send data.")
    assert PASSWORD not in json.dumps(said)


def test_values_that_come_late_are_said_to_be_late(server):
    """A real switch sent some 40 messages a second and was asked for more: the
    list said "3 s ago", and the values were from minutes before."""
    one = telemetry.save_switch({**SWITCH, "started": True})
    now = time.time()

    def look(late, error=""):
        server.answers["switch_seen_time_seconds"] = [
            ({"switch": "switch-a", "part": "counts"}, now - 2 - late),
            ({"switch": "switch-a", "part": "rest"}, now - 1)]
        server.answers["switch_seen_late_seconds"] = [
            ({"switch": "switch-a", "part": "counts"}, late),
            ({"switch": "switch-a", "part": "rest"}, 0.5)]
        server.log("2026-12-30T04:00:00Z I! Loaded inputs: gnmi\n" + error)
        (found,) = telemetry.status()["switches"]
        return found
    found = look(300)
    assert (found["state"], found["label"], found["late"]) == ("receiving", "Late", 300)
    assert 295 < found["ago"] < 310, "the time of the counts, not of what came last"
    assert found["text"].startswith("Its values come 5 min late: the switch sends them more slowly "
                                    "than they are asked for.")
    found = look(3)
    assert (found["label"], found["late"]) == ("Receiving", 0) and found["ago"] < 10
    # A connection that is refused, while the others bring their values
    found = look(3, f"2026 E! [inputs.gnmi::{one['id']}.links] Error in plugin: "
                    "code = ResourceExhausted desc = no\n")
    assert found["text"].startswith("Not all of its data comes. The switch has no room for one more")


def test_what_comes_is_what_is_stored(server):
    """Not what a test of some seconds found on the day it was added."""
    one = telemetry.save_switch(SWITCH)
    now = telemetry.settings()
    now["switches"][0]["paths"] = [["port", "/interfaces/interface/state/counters"],
                                   ["session", gnmi.PATHS["sessions"][0][1]]]
    telemetry._save(now)
    server.answers["switch_seen_time_seconds"] = [({"switch": "switch-a"}, time.time() - 2)]

    def look(*names, **more):
        server.answers[gnmi.ARRIVES] = [
            ({"switch": "switch-a", "__name__": n, **more}, 3) for n in names]
        (found,) = telemetry.status()["switches"]
        return found
    found = look("switch_port_in_packets_total", "switch_port_out_discards_total",
                 "switch_session_up", protocol="BGP")
    assert found["text"] == "The switch doesn't have: Queues, PFC and ECN."
    assert (found["comes"], found["missing"], found["protocols"]) == (
        ["ports", "drops", "sessions"], ["queues"], ["BGP"])
    found = look("switch_port_in_packets_total", "switch_port_out_discards_total")
    assert found["text"].endswith("It reports no BGP, OSPF or IS-IS neighbour.")
    # The first seconds: only what it refused is known.
    server.runs[telemetry.COLLECTOR] = 5.0
    assert look("switch_port_in_packets_total")["text"] == \
        "The switch doesn't have: Queues, PFC and ECN."
    assert one["id"] == found["id"]


def test_devices_that_were_found_can_be_taken_out_and_corrected(server):
    assert telemetry.status()["found"] == {}
    telemetry.set_found([{"key": "Mgmt-1", "hidden": True},
                         {"key": "sw-2", "name": " Leaf 2 ", "address": "192.0.2.9"}])
    assert telemetry.status()["found"] == {
        "mgmt-1": {"hidden": True}, "sw-2": {"name": "Leaf 2", "address": "192.0.2.9"}}
    # A correction stays while the device is out of the list.
    telemetry.set_found([{"key": "sw-2", "hidden": True}])
    telemetry.set_found([{"key": "sw-2", "hidden": False}, {"key": "mgmt-1", "hidden": False}])
    assert telemetry.settings()["found"] == {"sw-2": {"name": "Leaf 2", "address": "192.0.2.9"}}
    telemetry.set_found([{"key": "sw-2", "name": "", "address": ""}])
    assert telemetry.settings()["found"] == {}
    for wrong in ({"hidden": True}, {"key": "x", "name": "a", "address": "a b"},
                  {"key": "x", "name": "n" * 65, "address": "a"}):
        with pytest.raises(Wrong):
            telemetry.set_found([wrong])
    assert telemetry.settings()["found"] == {}


def test_the_telemetry_server_never_runs_unseen(server):
    own = [{"key": telemetry.OWN_ROW, "hidden": True}]
    with pytest.raises(Wrong, match="Stop the telemetry server first"):
        telemetry.set_found(own)
    telemetry.stop()
    telemetry.set_found([*own, {"key": "mgmt-1", "hidden": True}])
    assert telemetry.OWN_ROW in telemetry.status()["found"]
    telemetry.start(wait=5)
    assert telemetry.status()["found"] == {"mgmt-1": {"hidden": True}}
    telemetry.stop()
    telemetry.set_found(own)
    telemetry.prepare(5050)         # installed again
    assert telemetry.OWN_ROW not in telemetry.settings()["found"]


def test_a_service_that_does_not_run(server):
    telemetry.save_switch(SWITCH)
    del server.runs[telemetry.DATABASE]
    said = telemetry.status()
    assert said["state"] == "problem"
    assert "The database does not run: address already in use" in said["text"]
    assert said["switches"][0]["label"] == "Waiting"
    server.answers["up"] = 503
    with pytest.raises(telemetry.NotThere, match="too much"):
        telemetry.query("up")


def test_stop_start_and_delete(server, monkeypatch):
    data = server.root / "var/lib/netgen-telemetry/prometheus"
    (data / "01BLOCK").mkdir()
    (data / "01BLOCK/chunks").write_text("x" * 5000)
    (data / "lock").write_text("")
    assert telemetry.status()["stored"] > 0
    telemetry.delete_data()
    assert not list(data.iterdir()) and telemetry.DATABASE in server.runs
    telemetry.stop()
    assert not server.runs and telemetry.status()["state"] == "stopped"
    with pytest.raises(telemetry.NotThere, match="stopped"):
        telemetry.query("up")
    server.asked.clear()
    telemetry.save_switch(SWITCH)               # must not start it
    assert not server.runs
    telemetry.start(wait=5)
    assert len(server.runs) == 2 and telemetry.status()["state"] == "ready"
    telemetry.stop()
    with monkeypatch.context() as taken:
        taken.setattr(telemetry, "port_free", lambda port: port != server.port)
        with pytest.raises(telemetry.NotThere):     # the make-believe one is not at the next port
            telemetry.start(wait=0)
    assert telemetry.settings()["port"] == server.port + 1
    assert f"PORT={server.port + 1}" in server.read("etc/netgen-telemetry/service.env")
    server.fails["restart"] = "Unit is masked."
    with pytest.raises(telemetry.NotThere, match="masked"):
        telemetry.start(wait=1)


def test_nothing_starts_by_itself(server, monkeypatch, capsys):
    """An install, an added switch and an added server only wait for Start."""
    (server.root / "etc/netgen-telemetry/settings.json").unlink()
    server.runs.clear()
    server.asked.clear()
    telemetry.prepare(5050)
    assert telemetry.main(["restart"]) == 0 and capsys.readouterr().out.strip() == "stopped"
    said = telemetry.status()
    assert said["state"] == "stopped" and "Start it in the client" in said["text"]
    without = {k: v for k, v in SWITCH.items() if k != "started"}
    made = telemetry.save_switch(without)
    telemetry.save_destination({"name": "central", "address": "metrics.example"})
    telemetry.set_servers([{"name": "tgen-b", "address": "http://192.0.2.9:5050"}])
    telemetry.watch_disk()
    assert not server.runs and not [a for a in server.asked if a[0] in ("start", "restart", "enable")]
    now = telemetry.settings()
    assert [now[k][0]["started"] for k in ("switches", "destinations", "servers")] == [False] * 3
    now["port"] = server.port
    telemetry._save(now)
    monkeypatch.setattr(Prometheus, "login", f"netgen:{now['password']}")
    monkeypatch.setattr(telemetry, "_take_ports", lambda new: None)     # the make-believe one
    telemetry.start(wait=5)
    said = telemetry.status()
    assert said["state"] == "ready"
    assert [said[k][0].get("state", "") for k in ("switches", "destinations")] == ["off", "off"]
    for name in ("telegraf.conf", "prometheus.yml"):
        text = server.read(f"etc/netgen-telemetry/{name}")
        assert not any(w in text for w in ("192.0.2.1", "192.0.2.9", "metrics.example")), name
    telemetry.save_switch({"started": True}, made["id"])
    assert "192.0.2.1:32767" in server.read("etc/netgen-telemetry/telegraf.conf")
    telemetry.set_servers([{"name": "tgen-b", "address": "http://192.0.2.9:5050", "started": True}])
    telemetry.set_servers([{"name": "tgen-b", "address": "http://192.0.2.9:5050"}])     # stays so
    assert "192.0.2.9:5050" in server.read("etc/netgen-telemetry/prometheus.yml")


def test_new_programs_run_where_the_old_ones_did(server, capsys):
    telemetry.prepare(5050)
    assert telemetry.settings()["stopped"] is False
    assert telemetry.main(["restart"]) == 0 and capsys.readouterr().out.strip() == "running"
    assert len(server.runs) == 2


def test_the_latest_values(server):
    made = telemetry.save_switch(SWITCH)
    name = "switch_port_in_packets_total"
    one = {"switch": "switch-a", "instance": "x", "job": "switches", "port": "p1"}
    server.answers['{switch="switch-a"}'] = [({"__name__": name, **one}, 900),
                                             ({"__name__": "switch_port_up", **one}, 1)]
    server.answers[f'rate({name}{{switch="switch-a"}}[40s])'] = [(one, 12.5)]
    server.answers['{switch="switch-a"}[20s]'] = [({"__name__": name, **one}, [(95, 899), (100, 900)])]
    assert telemetry.values(made["id"])["values"] == [
        {"name": name, "labels": {"port": "p1"}, "value": 900.0, "rate": 12.5, "time": 100.0},
        {"name": "switch_port_up", "labels": {"port": "p1"}, "value": 1.0, "rate": None, "time": None}]


def test_the_values_over_time(server, monkeypatch):
    made = telemetry.save_switch(SWITCH)
    monkeypatch.setattr(telemetry.time, "time", lambda: 1_000_007.0)
    labels = {"switch": "switch-a", "instance": "x", "job": "switches", "port": 'p"1'}
    which = '{port="p\\"1",switch="switch-a"}'
    server.answers[f"rate(switch_port_in_bytes_total{which}[40s])"] = [
        (labels, [(999995, 7), (1000000, "NaN"), (1000005, 8)])]
    server.answers[f"switch_port_up{which}"] = [({"__name__": "switch_port_up", **labels}, [(1000005, 1)])]
    asked = []
    monkeypatch.setattr(Prometheus, "asked", asked)
    said = telemetry.history(made["id"], "15", ["switch_port_in_bytes_total", "switch_port_up",
                                                "switch_port_up", "switch_nothing"],
                             {"port": 'p"1', "switch": "another"})
    assert said == {"switch": "switch-a", "step": 5.0, "start": 999105.0, "end": 1000005.0,
                    "now": 1000007.0, "mean": 40, "series": [
                        {"name": "switch_port_in_bytes_total", "labels": {"port": 'p"1'},
                         "points": [[999995.0, 7.0], [1000005.0, 8.0]]},
                        {"name": "switch_port_up", "labels": {"port": 'p"1'},
                         "points": [[1000005.0, 1.0]]}]}
    assert len(asked) == 3 and asked[0]["step"] == "5"
    # A longer time has bigger steps, and each value stands for all of its step.
    week = telemetry.history(made["id"], 7 * 1440, ["switch_port_in_bytes_total"], {})
    assert week["step"] == 3600 and week["mean"] == 3600 and asked[-1]["query"].endswith("[3600s])")
    assert (week["end"] - week["start"]) / week["step"] == 168 and week["end"] % 3600 == 0


@pytest.mark.parametrize("minutes, names, where, points, word", [
    ("x", ["switch_port_up"], {}, 240, "number of minutes"), (0, ["switch_port_up"], {}, 240, "last minute"),
    (float("nan"), ["switch_port_up"], {}, 240, "last minute"),
    (60, ["switch_port_up"], {}, 100000, "2 to 1000 steps"), (60, [], {}, 240, "Give the names"),
    (60, ["switch_port_up"] * 2 + [f"switch_{n}" for n in range(16)], {}, 240, "Give the names"),
    (60, ["up"], {}, 240, "Give the names"), (60, ["switch_x} or up"], {}, 240, "Give the names"),
    (60, ["switch_port_up"], {"a}": 1}, 240, "Give the names"),
    (60, ["switch_port_up"], ["port"], 240, "Give the names")])
def test_what_can_not_be_looked_up_over_time(server, minutes, names, where, points, word):
    made = telemetry.save_switch(SWITCH)
    with pytest.raises(Wrong, match=word):
        telemetry.history(made["id"], minutes, names, where, points)


# ─── the programs of a server without internet, other servers, /metrics ──────

def test_only_netgens_own_programs_can_be_brought(server, monkeypatch):
    good = b"telegraf" * 1000
    monkeypatch.setattr(telemetry.os, "uname", lambda: type("U", (), {"machine": "x86_64"})())
    entry = {"program": "telegraf", "name": "telegraf.tar.gz", "from": "https://example/",
             "size": len(good), "sha256": hashlib.sha256(good).hexdigest()}
    monkeypatch.setattr(telemetry, "FILES", {"x86_64": (entry,)})
    assert telemetry.files()[0]["here"] is False
    with pytest.raises(Wrong, match="checksum is wrong"):
        telemetry.take_file("telegraf.tar.gz", io.BytesIO(good[:-1]))
    with pytest.raises(Wrong, match="not a file that this server needs"):
        telemetry.take_file("../../etc/passwd", io.BytesIO(good))
    assert not list((server.root / "var/tmp/netgen-telemetry-files").iterdir())
    telemetry.take_file("telegraf.tar.gz", io.BytesIO(good), len(good))
    assert telemetry.files()[0]["here"] is True


def test_the_pinned_files_are_complete():
    for machine, entries in telemetry.FILES.items():
        assert {e["program"] for e in entries} == set(telemetry.VERSIONS), machine
        for entry in entries:
            assert len(entry["sha256"]) == 64 and entry["from"].startswith("https://")
            assert telemetry.VERSIONS[entry["program"]] in entry["name"]


def test_other_netgen_servers(server):
    telemetry.set_servers([
        {"name": "tgen-b", "address": "http://192.0.2.9:5050/", "token": "t" * 30,
         "started": True},
        {"name": "twice", "address": "http://192.0.2.9:5050"},
        {"name": "tgen-c", "address": "https://tgen-c:5051", "started": True}])
    said = json.loads(server.read("etc/netgen-telemetry/prometheus.yml"))
    jobs = {j["job_name"]: j for j in said["scrape_configs"]}
    assert jobs["netgen"]["static_configs"] == [{"targets": ["127.0.0.1:5050"]}]
    assert jobs["netgen-1"]["authorization"] == {"credentials": "t" * 30}
    assert jobs["netgen-2"]["scheme"] == "https" and len(jobs) == 4
    # Named again without its token: that stays.
    telemetry.set_servers([{"name": "tgen-b", "address": "http://192.0.2.9:5050"}])
    assert telemetry.settings()["servers"][0]["token"] == "t" * 30
    assert "t" * 30 not in json.dumps(telemetry.status())
    for bad in ("tgen-b", "ftp://x", "http://a:b@x", "http://x/path", "http://x:99999"):
        with pytest.raises(Wrong):
            telemetry.set_servers([{"name": "x", "address": bad}])


def test_the_first_address_that_works_is_taken(server, monkeypatch):
    """The client knows it by a VPN address, or by a name of its own."""
    import http.server
    import threading

    class Other(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            good = self.headers["Authorization"] == "Bearer " + "t" * 30
            self.send_response(200 if good else 401)
            self.end_headers()
            self.wfile.write(b'netgen_info{server="tgen-b",version="1"} 1\n' if good else b"")

        def log_message(self, *_a):
            pass
    there = http.server.HTTPServer(("127.0.0.1", 0), Other)
    threading.Thread(target=there.serve_forever, daemon=True).start()
    works = f"http://127.0.0.1:{there.server_port}"
    given = {"address": "http://no-such-name.invalid:5050", "addresses": [works], "token": "t" * 30}
    try:
        assert telemetry.set_servers([{**given, "name": "tgen-b"}])[0]["address"] == works
        # Another server that answers there is not the right one.
        assert telemetry.set_servers([{**given, "name": "tgen-c"}])[0]["address"] == given["address"]
    finally:
        there.shutdown()
        there.server_close()


def test_the_token_for_metrics_is_for_nothing_else(server):
    token = telemetry.metrics_token()
    assert token == telemetry.metrics_token() and len(token) >= 30
    assert telemetry.reads_metrics(f"Bearer {token}")
    for wrong in ("", "Bearer ", f"Basic {token}", "Bearer x", f"Bearer {token}x", "Bearer é"):
        assert not telemetry.reads_metrics(wrong)
    assert oct((server.root / "etc/netgen/metrics-token").stat().st_mode)[-3:] == "600"


def test_a_port_that_another_program_has(server, monkeypatch):
    taken = {9090, 9091}
    monkeypatch.setattr(telemetry, "port_free", lambda port: port not in taken)
    del server.runs[telemetry.DATABASE]
    assert telemetry.free_port(9090, telemetry.DATABASE) == 9092
    server.runs[telemetry.DATABASE] = 5.0
    assert telemetry.free_port(9090, telemetry.DATABASE) == 9090      # that is ours


def test_the_services_leave_room_for_traffic(server):
    for unit in (telemetry.COLLECTOR, telemetry.DATABASE):
        text = server.read(f"{telemetry.UNITS}/{unit}")
        assert "User=netgen-telemetry" in text and "MemoryMax=4G" in text
        assert "GOMAXPROCS=4" in text and "NoNewPrivileges=yes" in text
        assert PASSWORD not in text and telemetry.settings()["password"] not in text


def test_not_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(telemetry, "ROOT", str(tmp_path))
    said = telemetry.status()
    assert (said["installed"], said["state"], said["switches"]) == (False, "not_installed", [])
    with pytest.raises(Wrong, match="not installed"):
        telemetry.test_switch(SWITCH)
    assert os.listdir(tmp_path) == []       # looking does not write anything
