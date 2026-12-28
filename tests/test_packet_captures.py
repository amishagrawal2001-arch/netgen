"""The captures of the server, with a stand-in for tcpdump that says and does
what version 4.99.4 did on a server."""
import os
import sys
import time

import pytest

from utils import packet_captures as pc

TCPDUMP = f'''#!{sys.executable}
import signal, sys, time
given = dict(zip(sys.argv[1::2], sys.argv[2::2])); port, path = given["-i"], given["-w"]
def say(text): print(text, file=sys.stderr, flush=True)
if port == "nosuch0":
    say("tcpdump: nosuch0: No such device exists")
    say("(No such device exists)"); sys.exit(1)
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
    monkeypatch.setattr(pc, "KEEP_FREE", 1)
    monkeypatch.setattr(pc, "_running", {})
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
    assert pc.stop("eth0") is None


def test_it_ends_before_it_fills_the_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "MAX_BYTES", 20000)
    assert pc.start("fast0", str(tmp_path / "a.pcap")) == ""
    one = pc._running["fast0"]
    one.proc.wait(8)
    result = pc.stop("fast0")
    assert result["ended"].startswith("it reached") and result["packets"] == 7

    monkeypatch.setattr(pc, "KEEP_FREE", 10 ** 18)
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


def test_a_server_without_tcpdump_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert pc.start("eth0", str(tmp_path / "a.pcap")) == "tcpdump is not installed on the server"


def test_the_routes_pass_it_on(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    import run_tgen_server as server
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
