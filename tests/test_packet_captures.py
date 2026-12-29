"""The captures of the server, with a stand-in for tcpdump that says and does
what version 4.99.4 did on a server."""
import os
import sys
import threading
import time

import pytest

from utils import packet_captures as pc
from utils import pcap_files

TCPDUMP = f'''#!{sys.executable}
import signal, sys, time
rest = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
options = sys.argv[1:sys.argv.index("--")] if rest else sys.argv[1:]
given = dict(zip(options[::2], options[1::2])); port, path = given["-i"], given["-w"]
def say(text): print(text, file=sys.stderr, flush=True)
if port == "nosuch0":
    say("tcpdump: nosuch0: No such device exists")
    say("(No such device exists)"); sys.exit(1)
if "nonsense" in "".join(rest):
    say("tcpdump: can't parse filter expression: syntax error"); sys.exit(1)
file = open(path, "wb"); file.write(b"h" * 24); file.flush()
if port == "new0" and given.get("-Z") != "root":
    say("tcpdump: Couldn't change ownership of savefile"); sys.exit(1)
say("tcpdump: listening on " + port + ", link-type EN10MB (Ethernet), snapshot length 262144 bytes")
if port == "down0":
    say("tcpdump: pcap_loop: The interface went down"); say("0 packets captured"); sys.exit(1)
began = time.monotonic()
def end(*_):
    # The kernel hands packets over once a second.
    n = 0 if time.monotonic() - began < 1 else 7
    file.write(b"p" * n); file.close()
    for text in (f"{{n}} packets captured", "9 packets received by filter", "2 packets dropped by kernel"):
        say(text)
    sys.exit(0)
signal.signal(signal.SIGTERM, end)
signal.signal(getattr(signal, "SIGINFO", signal.SIGUSR1),
              lambda *_: say("tcpdump: 5 packets captured, 6 packets received by filter, 1 packet dropped by kernel"))
if "-c" in given:
    time.sleep(.5)
    for text in (given["-c"] + " packets captured", given["-c"] + " packets received by filter", "0 packets dropped by kernel"):
        say(text)
    sys.exit(0)
while True:
    if port == "fast0": file.write(b"p" * 5000); file.flush()
    time.sleep(.02)
'''


@pytest.fixture(autouse=True)
def tcpdump(tmp_path, monkeypatch):
    path = tmp_path / "bin" / "tcpdump"
    path.parent.mkdir()
    path.write_text(TCPDUMP)
    path.chmod(0o755)
    monkeypatch.setenv("PATH", str(path.parent), prepend=os.pathsep)
    monkeypatch.setattr(pcap_files, "KEEP_FREE", 1)
    monkeypatch.setattr(pc, "_running", {})
    monkeypatch.setattr(pc, "_stopped", {})
    yield
    for one in pc._running.values():
        one.proc.kill()
        one.proc.wait()


def test_tcpdump_keeps_the_file_as_it_is(tmp_path, monkeypatch):
    """Version 4.99.6 gives it to another user. The service must not do that,
    and no capture started on Ubuntu 26.04."""
    monkeypatch.setattr(pc.sys, "platform", "linux")
    assert pc.start("new0", str(tmp_path / "a.pcap")) == "" and pc.stop("new0")


def test_a_port_that_cannot_be_captured_is_an_error(tmp_path):
    """It said "Capture started", and then "Capture stopped"."""
    file = str(tmp_path / "a.pcap")
    assert pc.start("nosuch0", file) == "nosuch0: No such device exists"
    assert pc.start("down0", file) == "pcap_loop: The interface went down"
    assert pc.stop("nosuch0") is None and pc.stop("down0") is None


def test_the_last_second_is_in_the_file(tmp_path):
    """tcpdump was ended at once, and the file was fetched while it wrote."""
    file = str(tmp_path / "a.pcap")
    assert pc.start("eth0", file) == ""
    assert pc.start("eth0", file) == "Capture already running"
    assert pc.stop("eth0") == {"filepath": file, "packets": 7, "dropped": 2, "ended": ""}
    assert os.path.getsize(file) == 24 + 7


def test_a_stop_that_arrives_twice(tmp_path, monkeypatch):
    """When the network stood still for a moment, the client got only the
    answer to the second one: nothing is running."""
    file, said = str(tmp_path / "a.pcap"), []
    assert pc.start("eth0", file) == ""
    both = [threading.Thread(target=lambda: said.append(pc.stop("eth0"))) for _ in range(2)]
    for one in both:
        one.start()
    for one in both:
        one.join()
    assert said == [{"filepath": file, "packets": 7, "dropped": 2, "ended": ""}] * 2
    assert pc.stop("eth0") == said[0]
    assert pc.start("eth0", str(tmp_path / "b.pcap")) == ""
    assert pc.stop("eth0")["filepath"].endswith("b.pcap")
    real = time.monotonic
    monkeypatch.setattr(pc.time, "monotonic", lambda: real() + 61)
    assert pc.stop("eth0") is None


def test_it_ends_before_it_fills_the_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "MAX_BYTES", 20000)
    assert pc.start("fast0", str(tmp_path / "a.pcap")) == ""
    one = pc._running["fast0"]
    one.proc.wait(8)
    result = pc.stop("fast0")
    assert result["ended"].startswith("it reached") and result["packets"] == 7

    monkeypatch.setattr(pcap_files, "KEEP_FREE", 10 ** 18)
    assert "GB free" in pc.start("eth0", str(tmp_path / "a.pcap"))


def test_a_capture_that_ended_does_not_block_the_next(tmp_path):
    file = str(tmp_path / "a.pcap")
    assert pc.start("eth0", file) == ""
    pc._running["eth0"].proc.kill()
    pc._running["eth0"].proc.wait()
    assert pc.start("eth0", file) == ""
    pc._running["eth0"].proc.kill()
    pc._running["eth0"].proc.wait()
    assert pc.stop("eth0")["ended"] == "tcpdump ended with -9"


def arguments(monkeypatch, *given, **more):
    """What tcpdump is called with"""
    seen = []
    monkeypatch.setattr(pc.subprocess, "Popen", lambda call, **_: seen.extend(call) or 1 / 0)
    with pytest.raises(ZeroDivisionError):
        pc.start("eth0", "/a.pcap", *given, **more)
    return seen


def test_a_filter_finds_also_the_packets_in_a_vlan(monkeypatch):
    """tcpdump alone does not, and netgen sends many with a VLAN."""
    assert arguments(monkeypatch, "udp or tcp")[-2:] == ["--", "(udp or tcp) or (vlan and (udp or tcp))"]
    assert arguments(monkeypatch, "vlan 5 and udp")[-2:] == ["--", "(vlan 5 and udp)"]
    assert arguments(monkeypatch)[-2:] == ["-w", "/a.pcap"]
    evil = arguments(monkeypatch, "-z /bin/sh vlan")
    assert evil[-2] == "--" and evil[-1].startswith("("), "never an option of tcpdump"
    call = arguments(monkeypatch, packets=9, beginning=96)
    assert call[call.index("-c") + 1] == "9" and call[call.index("-s") + 1] == "96"


def test_a_filter_that_tcpdump_does_not_understand(tmp_path):
    file = tmp_path / "a.pcap"
    assert pc.start("eth0", str(file), "nonsense") == "can't parse filter expression: syntax error"
    assert pc.stop("eth0") is None and not file.exists()


def until(what, seconds=8):
    end = time.monotonic() + seconds
    while not what() and time.monotonic() < end:
        time.sleep(.05)
    return what()


def test_it_ends_after_so_many_packets_or_seconds(tmp_path):
    assert pc.start("eth0", str(tmp_path / "a.pcap"), packets=20) == ""
    assert pc.start("eth1", str(tmp_path / "b.pcap"), seconds=1) == ""
    assert until(lambda: not any(row["running"] for row in pc.listed(tmp_path)))
    rows = {row["port"]: row for row in pc.listed(tmp_path)}
    assert rows["eth0"]["ended"] == "it has its 20 packets" and rows["eth0"]["packets"] == 20
    assert rows["eth1"]["ended"] == "it ran for 1 second" and rows["eth1"]["packets"] == 7
    assert pc.stop("eth0")["ended"] == "it has its 20 packets"


def test_the_list(tmp_path, monkeypatch):
    (tmp_path / "old_capture.pcap").write_bytes(b"h" * 24)
    os.utime(tmp_path / "old_capture.pcap", (1000, 1000))
    (tmp_path / "notes.txt").write_text("no capture")
    assert pc.start("eth0", str(tmp_path / "eth0_1.pcap"), "udp", seconds=60) == ""
    live, old = pc.listed(tmp_path)
    assert (live["port"], live["filter"], live["running"], live["packets"], live["dropped"], live["until"]) == (
        "eth0", "udp", True, 5, 1, None) and live["limits"] == {"seconds": 60}
    assert (old["port"], old["running"], old["packets"], old["until"], old["size"]) == ("old", False, None, 1000, 24)
    assert pc.delete([live["filepath"]]) == 0, "one that runs stays"

    pc.stop("eth0")
    ended = pc.listed(tmp_path)[0]
    assert (ended["running"], ended["packets"], ended["dropped"], ended["ended"]) == (False, 7, 2, "")
    assert pc.delete([ended["filepath"], old["filepath"], str(tmp_path / "none.pcap")]) == 2
    assert sorted(os.listdir(tmp_path)) == ["bin", "notes.txt"]


def test_a_capture_that_the_server_did_not_see_ending(tmp_path, monkeypatch):
    assert pc.start("eth0", str(tmp_path / "eth0_1.pcap"), "udp") == ""
    pc._running.pop("eth0").proc.kill()     # as when the service is stopped
    time.sleep(.2)
    os.rename(tmp_path / "eth0_1.pcap.json", tmp_path / "x")
    (tmp_path / "eth0_1.pcap.json").write_text((tmp_path / "x").read_text().replace(
        '"running": false', '"running": true'))
    row = pc.listed(tmp_path)[0]
    assert (row["running"], row["ended"], row["filter"], row["packets"]) == (
        False, "the server was stopped", "udp", None)


def test_a_server_without_tcpdump_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert pc.start("eth0", str(tmp_path / "a.pcap")) == "tcpdump is not installed on the server"


@pytest.fixture
def server(tmp_path, monkeypatch):
    import run_tgen_server as server
    monkeypatch.setattr(server.device_db, "db_path", str(tmp_path / "data" / "database.db"))
    return server


def test_the_routes_pass_it_on(tmp_path, server):
    client = server.app.test_client()

    def ask(what, port):
        answer = client.post(f"/api/capture/{what}", json={"interface": port})
        return answer.status_code, answer.get_json()
    assert ask("start", "nosuch0") == (400, {"error": "nosuch0: No such device exists"})
    assert ask("stop", "eth0") == (400, {"error": "No capture running on interface"})
    code, begun = ask("start", "eth0")
    assert code == 200
    assert ask("start", "eth0") == (400, {"error": "Capture already running"})
    code, ended = ask("stop", "eth0")
    assert code == 200 and ended["packets"] == 7 and ended["filepath"] == begun["filepath"]
    got = client.get("/api/capture/download", query_string={"filepath": ended["filepath"]})
    assert got.status_code == 200 and len(got.data) == 24 + 7
    assert os.path.dirname(ended["filepath"]) == os.path.realpath(tmp_path / "data" / "captures")

    rows = client.get("/api/capture/list").get_json()
    assert [row["packets"] for row in rows["captures"]] == [7] and rows["free"] > 0
    gone = client.post("/api/capture/delete", json={"filepaths": [ended["filepath"]]})
    assert gone.get_json() == {"deleted": 1}
    assert client.get("/api/capture/list").get_json()["captures"] == []
    for paths in ([str(tmp_path / "data" / "database.db")], ["/etc/passwd"], [ended["filepath"] + ".json"]):
        assert client.post("/api/capture/delete", json={"filepaths": paths}).status_code == 404


def test_the_routes_check_what_they_get(server):
    client = server.app.test_client()

    def why(**more):
        answer = client.post("/api/capture/start", json={"interface": "eth0", **more})
        return answer.status_code, answer.get_json()["error"]
    assert why(filter="nonsense") == (400, "can't parse filter expression: syntax error")
    assert why(max_packets="many")[1] == "max_packets must be a number from 0 to 1,000,000,000"
    assert why(max_seconds=-1)[0] == why(max_bytes_of_each=10 ** 7)[0] == 400
    assert why(filter="x" * 1001) == (400, "the filter is too long")
