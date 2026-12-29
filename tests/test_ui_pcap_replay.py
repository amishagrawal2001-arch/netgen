"""PCAP Replay sends the frames of the file and nothing else. It sent one of
them after each 200 packets of its own, at the rate of the stream, and "Send a
PCAP file instead" could be saved without a file."""
import html
import os
import struct
import sys
import threading
import time
import types

import pytest

pytest.importorskip("scapy")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scapy.all import IP, UDP, Ether, Raw, wrpcap, wrpcapng       # noqa: E402

import multithreaded_traffic_gen as gen     # noqa: E402
import run_tgen_server as server    # noqa: E402
from tests.test_ui_dpdkpy2_server import STREAM, api, lab, stream_of      # noqa: E402,F401
from utils import pcap      # noqa: E402
from utils.stream_hints import duration_of, rate_of      # noqa: E402


def packets(times, size=100):
    made = []
    for number, second in enumerate(times):
        one = Ether(src="02:00:00:00:00:01", dst="02:00:00:00:00:02") / IP(
            src="192.0.2.1", dst="192.0.2.2") / UDP(sport=9, dport=number + 1)
        one = one / Raw(b"x" * (size - len(one)))
        one.time = 1700000000 + second
        made.append(one)
    return made


@pytest.fixture
def file(tmp_path):
    def write(times=(0, .5, 2), name="a.pcap", size=100, ng=False, **more):
        path = str(tmp_path / name)
        (wrpcapng if ng else wrpcap)(path, packets(times, size), **more)
        return path
    return write


# ------------------------------------------------------------ the file

@pytest.mark.parametrize("more", [{}, {"nano": True}, {"ng": True, "name": "a.pcapng"}])
def test_the_frames_and_their_times(file, more):
    recording = pcap.Recording(file(**more))
    assert recording.frames == [bytes(one) for one in packets([0, 1, 2])]
    assert recording.times == pytest.approx([0, .5, 2], abs=1e-5)
    assert recording.length == pytest.approx(3), "the next round after the usual gap"
    assert (recording.longest, recording.average) == (100, 100)


def test_a_clock_that_was_set_back_does_not_hold_up_the_rest(file):
    recording = pcap.Recording(file([5, 1, 6]))
    assert recording.times == pytest.approx([0, 0, 1])


def test_what_is_no_recording_of_an_ethernet_port(tmp_path, file):
    def why(path):
        with pytest.raises(ValueError) as error:
            pcap.Recording(str(path))
        return str(error.value)
    assert why(tmp_path / "none.pcap") == "The PCAP file none.pcap is not there."
    (tmp_path / "text.pcap").write_text("hello world")
    assert why(tmp_path / "text.pcap") == "The PCAP file text.pcap is no PCAP file."
    (tmp_path / "empty.pcap").write_bytes(struct.pack("<IHHiIII", 0xa1b2c3d4, 2, 4, 0, 0, 65535, 1))
    assert why(tmp_path / "empty.pcap") == "The PCAP file empty.pcap is empty."
    assert "link type 113" in why(file(linktype=113, name="any.pcap"))
    assert pcap.why_no_file("") == "is empty. Choose the file."


def test_where_the_settings_are():
    on, off = {"pcap_enabled": True, "pcap_file_path": "/a"}, {"pcap_enabled": False}
    assert pcap.settings_of({"pcap_stream": on}) == on
    assert pcap.settings_of({"protocol_selection": {"pcap_stream": on}}) == on
    assert pcap.settings_of({"pcap_stream": off, "protocol_selection": {"pcap_stream": on}}) is None
    assert pcap.settings_of({}) is None
    assert [pcap.as_recorded({"pcap_rate_mode": one}) for one in (
        "Original Timing", "Inter-Packet Gap", "", None, "Fixed Delay", "Line Rate")] == [
            True, True, True, True, False, False]


# ------------------------------------------------------------ the sending

class Clock:
    """Waiting takes no time here."""

    def __init__(self, monkeypatch):
        self.now, self.sent, self.stopped, self.fails = 0.0, [], False, lambda: False
        monkeypatch.setattr(pcap, "time", types.SimpleNamespace(perf_counter=lambda: self.now))

    def wait(self, seconds):
        assert seconds > 0
        self.now += seconds + 1e-6

    def is_set(self):
        return self.stopped

    def send(self, frames):
        if self.fails():
            raise OSError(100, "Network is down")
        self.sent += [(round(self.now, 3), frame[37]) for frame in frames]   # its UDP port
        self.stopped = len(self.sent) >= 1000


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


def replay(clock, path, **more):
    return pcap.replay(pcap.Recording(path), {"pcap_loop_count": 1, **more}, clock.send, clock,
                       more.get("ends", lambda: False))


def test_as_recorded(clock, file):
    assert replay(clock, file(), pcap_loop_count=2) is None
    assert clock.sent == [(0, 1), (.5, 2), (2, 3), (3, 1), (3.5, 2), (5, 3)]
    assert clock.now < 5.1, "it does not wait after the last frame"


def test_as_fast_as_possible(clock, file):
    replay(clock, file(), pcap_loop_count=3, pcap_rate_mode="Line Rate")
    assert clock.sent == [(0, 1), (0, 2), (0, 3)] * 3


def test_faster_or_slower_than_recorded(clock, file):
    replay(clock, file(), pcap_loop_count=2, pcap_speed=2)
    assert clock.sent == [(0, 1), (.25, 2), (1, 3), (1.5, 1), (1.75, 2), (2.5, 3)]
    assert pcap.speed_of({}) == pcap.speed_of({"pcap_speed": 5, "pcap_rate_mode": "Line Rate"}) == 1


def test_at_a_fixed_rate(clock, file):
    settings = {"pcap_loop_count": 2, "pcap_rate_mode": "Packets Per Second (PPS)", "pcap_pps": 4}
    replay(clock, file(), **settings)
    assert clock.sent == [(0, 1), (.25, 2), (.5, 3), (.75, 1), (1, 2), (1.25, 3)]
    assert not pcap.as_recorded(settings) and pcap.rate_of({"pcap_pps": 4}) == 0


def test_until_it_is_stopped(clock, file):
    replay(clock, file([0]), pcap_loop_count=0)
    assert len(clock.sent) == 1000 and clock.sent[999][0] == pytest.approx(999, abs=.1)


def test_the_duration_ends_it(clock, file):
    replay(clock, file(), pcap_loop_count=0, ends=lambda: clock.now >= 3.2)
    assert clock.sent == [(0, 1), (.5, 2), (2, 3), (3, 1)]


def test_a_link_that_is_down_for_a_while(clock, file):
    clock.fails = lambda: 1 <= clock.now < 3.2
    why = replay(clock, file(), pcap_loop_count=2)
    assert "Network is down" in str(why)
    assert [number for _, number in clock.sent] == [1, 2, 2, 3]


def test_a_sender_that_is_late_sends_all_that_is_due(clock, file):
    recording = pcap.Recording(file([n / 1000 for n in range(500)]))
    sizes = []

    def slow(frames):
        sizes.append(len(frames))
        clock.now += .05
    pcap.replay(recording, {}, slow, clock)
    assert sum(sizes) == 500 and max(sizes) <= 100 and len(sizes) < 20


# ------------------------------------------------------------ the server

@pytest.fixture
def cable(api, monkeypatch):     # noqa: F811
    sent = []
    monkeypatch.setattr(gen, "tx_line", lambda _iface: None)
    monkeypatch.setattr(gen, "sendp", lambda frames, **_kw: sent.extend(frames))
    monkeypatch.setattr(gen.subprocess, "run", lambda *a, **kw: types.SimpleNamespace(
        returncode=0, stdout="", stderr=""))
    api.sent = sent
    return api


@pytest.mark.parametrize("more", [
    {}, {"L4": "RoCEv2"}, {"L4": "UEC"}, {"L3": "ARP", "L4": "None"}, {"dpdk_enable": True},
    {"flow_tracking_enabled": True, "rx_port": "ngt0b"}], ids=str)
def test_only_the_file_is_sent(cable, file, more):
    cable.ports["ngt0b"] = types.SimpleNamespace(isup=True)
    code, said = cable.start(engine="scapy", stream_pps_rate=1000, pcap_stream={
        "pcap_enabled": True, "pcap_file_path": file([0, .01, .02], size=300),
        "pcap_loop_count": 2, "pcap_rate_mode": "Original Timing"}, **more)
    assert (code, said["started_streams"][0]["actual_engine"]) == (200, "scapy")
    row = cable.until(lambda row: row["status"] == "Stopped")
    assert [bytes(one) for one in cable.sent] == [bytes(one) for one in packets(range(3), 300)] * 2
    assert (row["tx_count"], row["frame_size"]) == (6, 300), "its bytes count, not those of the stream"
    assert not row["flow_tracking_enabled"] and not row.get("last_error")


def test_a_stream_that_runs_until_stop(cable, file):
    cable.start(engine="scapy", pcap_stream={
        "pcap_enabled": True, "pcap_file_path": file([0, .01]), "pcap_loop_count": 0})
    cable.until(lambda _row: len(cable.sent) > 10)
    cable.stop()
    row = cable.until(lambda row: row["status"] == "Stopped")
    assert row["tx_count"] == len(cable.sent)


def test_start_says_what_is_wrong_with_the_file(cable, file, monkeypatch, tmp_path):
    def why(path):
        code, said = cable.start(engine="scapy", pcap_stream={
            "pcap_enabled": True, "pcap_file_path": path})
        assert code == 409 and cable.sent == []
        return said["refused_streams"][0]["error"]
    assert why("/none.pcap") == "The PCAP file none.pcap is not there."
    real = open

    def mtu(path, *more, **kw):
        return real(tmp_path / "mtu", *more, **kw) if str(path).startswith("/sys/class/net/ngt0") \
            else real(path, *more, **kw)
    (tmp_path / "mtu").write_text("1500\n")
    monkeypatch.setattr("builtins.open", mtu)
    assert why(file(size=1600)) == (
        "Frame 1 of the PCAP file has 1,600 bytes, and ngt0 sends up to 1,514. Raise the MTU "
        "of the port, or use a file with shorter frames.")


def test_frames_that_could_not_be_sent(cable, file, monkeypatch):
    def down(_frames, **_kw):
        raise OSError(100, "Network is down")
    monkeypatch.setattr(gen, "sendp", down)
    cable.start(engine="scapy", pcap_stream={
        "pcap_enabled": True, "pcap_file_path": file([0, .01])})
    row = cable.until(lambda row: row["status"] == "Stopped")
    assert row["tx_count"] == 0 and "Network is down" in row["last_error"]


def test_the_file_is_read_once(file, monkeypatch):
    settings, reads = {"pcap_file_path": file()}, []
    real = pcap.Recording
    monkeypatch.setattr(pcap, "Recording", lambda path, *how: reads.append(path) or real(path, *how))
    for _ in range(6):
        pcap.check(settings, "none0")
    assert pcap.load(settings, "none0").frames and len(reads) == 6 and len(pcap._ready) <= 4
    assert pcap.load(settings, "none0").frames and len(reads) == 7
    pcap.check(settings, "none0")
    assert pcap.load({**settings, "pcap_dst_mac": "02:00:00:00:00:09"}, "none0").frames[0][5] == 9


# ------------------------------------------------------------ the client

def test_the_table_says_rate_and_duration():
    def said(**more):
        return rate_of(more), duration_of(more)
    file = {"pcap_enabled": True}
    assert said(stream_rate_type="Packets Per Second (PPS)", stream_pps_rate="25000") == (
        "25,000 pps", "Until stopped")
    assert said(protocol_selection={"stream_rate_type": "Load (%)", "stream_load_percentage": 10,
                                    "stream_duration_mode": "Seconds", "stream_duration_seconds": 30}) == (
        "10 %", "30 s")
    assert said(stream_rate_type="Bit Rate", stream_bit_rate="1500")[0] == "1,500 Mbit/s"
    assert said(stream_rate_type="Bit Rate (Mbps)", stream_bit_rate="0.5")[0] == "0.5 Mbit/s"
    assert said(stream_rate_type="Line Rate")[0] == "Line Rate"
    assert said() == ("—", "Until stopped")
    assert said(engine="rdma", stream_pps_rate="5")[0] == "—"
    assert said(pcap_stream=file) == ("As recorded", "1 loop")
    assert said(pcap_stream={**file, "pcap_loop_count": 0, "pcap_rate_mode": "Line Rate"}) == (
        "Fastest", "Until stopped")
    assert said(pcap_stream={**file, "pcap_speed": 0.5})[0] == "0.5× as recorded"
    assert said(pcap_stream={**file, "pcap_rate_mode": pcap.RATE, "pcap_pps": 5000})[0] == "5,000 pps"
    assert said(pcap_stream={**file, "pcap_loop_count": 5}, stream_duration_mode="Seconds",
                stream_duration_seconds="9")[1] == "5 loops or 9 s"


def test_the_window_and_the_table():
    pytest.importorskip("PyQt5")
    from tests.test_ui_addstream3_engine import WINDOW
    from tests.ui_stream_ports import run
    out = run(WINDOW + """
from scapy.all import Ether, wrpcap
FILE = TMP + "/mine.pcap"; wrpcap(FILE, [Ether() / b"x" * 60])
def look(d):
    use(d, "dpdk"); d.rx_port_dropdown.setCurrentIndex(2); pump(.1)
    wrong = lambda: [one[1] for one in d._wrong_fields()]
    seen = [[d.flow_tracking_checkbox.isEnabled(), wrong()]]
    d.enable_pcap_checkbox.click(); pump(.4)
    seen.append([d.flow_tracking_checkbox.isEnabled(), wrong(), d._loss_hint.text(), d._rate_hint.text(), said(d)[0]])
    d.pcap_file_path.setText(TMP + "/none"); seen.append([wrong(), d.pcap_metadata_label.text()])
    d.pcap_file_path.setText(FILE); wait(lambda: "Reading" not in d.pcap_metadata_label.text())
    seen.append([wrong(), d.pcap_metadata_label.text()])
    use(d, "rdma"); seen.append(wrong()[:1]); use(d, "scapy")
    d.pcap_loop_count.setValue(0); d.pcap_rate_mode.setCurrentIndex(3)
    seen.append([d.pcap_loop_count.text(), d.pcap_rate_mode.currentText()]); return seen, ok(d)
seen, saved = new(look); s = everything()[0]; pump(.3)
say(seen=seen, saved=saved, stored=s["pcap_stream"], loss=s.get("flow_tracking_enabled"),
    head=[T.horizontalHeaderItem(c).text() for c in (9, 16)],
    row=[T.item(0, c).text() for c in (5, 6, 7, 8, 9, 10, 12, 16)], flow=T.cellWidget(0, 15).isEnabled())
again = edit(s["stream_id"], lambda d: BOXES.append([d.pcap_loop_count.value(), d.pcap_rate_mode.currentText(), d.enable_pcap_checkbox.isChecked()]))
say(again=[one for one in BOXES if len(one) == 3][-1])
""")
    before, ticked, gone, there, rdma, end = out["seen"]
    assert before == [True, []]
    assert ticked[:2] == [False, ["is empty. Choose the file."]]
    assert "carry no number" in ticked[2] and "The PCAP file is sent" in ticked[3]
    assert "can't send a PCAP file; Scapy sends it" in ticked[4]
    assert gone == [["is not there."], "The file is not there."]
    assert there[0] == [] and "mine.pcap" in there[1]
    assert there[1].endswith("60 frames of 15 bytes.")
    assert rdma == ["can't be sent by RDMA. Choose Scapy on the tab Engine."]
    assert end == ["Until stopped", "As fast as possible"] and out["saved"]
    assert (out["stored"]["pcap_loop_count"], out["stored"]["pcap_rate_mode"]) == (0, "Line Rate")
    assert out["head"] == ["Rate", "Duration"]
    assert out["row"] == ["PCAP file", "—", "—", "—", "Fastest", "—", "—", "Until stopped"]
    assert not out["flow"] and not out["loss"]
    assert out["again"] == [0, "As fast as possible", True]


def test_speed_rate_and_mac_addresses_in_the_window():
    pytest.importorskip("PyQt5")
    from tests.test_ui_addstream3_engine import WINDOW
    from tests.ui_stream_ports import run
    out = run(WINDOW + """
from scapy.all import Ether, wrpcap
FILE = TMP + "/mine.pcap"; wrpcap(FILE, [Ether() / b"x" * 60])
ANY = TMP + "/any.pcap"; wrpcap(ANY, [Ether() / b"x" * 60], linktype=113)
fields = lambda d: [d.pcap_rate_mode.currentText(), d.pcap_speed.isVisibleTo(d.pcap_tab), d.pcap_pps.isVisibleTo(d.pcap_tab), d.pcap_speed.value(), d.pcap_pps.value(), d.pcap_dst_mac.text(), d.pcap_src_mac.text()]
def make(number, mac=""):
    def look(d):
        use(d, "scapy"); d.enable_pcap_checkbox.click(); d.pcap_file_path.setText(FILE); d.pcap_rate_mode.setCurrentIndex(number)
        d.pcap_speed.setValue(4); d.pcap_pps.setValue(250); d.pcap_dst_mac.setText("nobody")
        wrong = [one[:2] for one in d._wrong_fields()]; d.pcap_dst_mac.setText(mac); return wrong, ok(d)
    made = new(look); s = everything()[-1]; edit(s["stream_id"], lambda d: SEEN.append(fields(d))); return [made, s["pcap_stream"], SEEN[-1]]
SEEN = []
say(speed=make(1), pps=make(2, "0a:00:00:00:00:01"))
def other(d):
    d.enable_pcap_checkbox.click(); d.pcap_file_path.setText(ANY); wait(lambda: "Reading" not in d.pcap_metadata_label.text())
    SEEN.append([d.pcap_metadata_label.text(), [one[1] for one in d._wrong_fields()]])
new(other); say(other=SEEN[-1])
""")
    (wrong, saved), stored, seen = out["speed"]
    assert saved and wrong == [["PCAP destination MAC", wrong[0][1]]] and "'nobody'" in wrong[0][1]
    assert stored["pcap_speed"] == 4 and stored["pcap_rate_mode"] == "Original Timing"
    assert not {"pcap_pps", "pcap_dst_mac", "pcap_src_mac"} & set(stored)
    assert seen == ["Faster or slower", True, False, 4, 1000, "", ""]
    _, stored, seen = out["pps"]
    assert (stored["pcap_pps"], stored["pcap_dst_mac"]) == (250, "0a:00:00:00:00:01") and "pcap_speed" not in stored
    assert seen == ["Frames per second", False, True, 2, 250, "0a:00:00:00:00:01", ""]
    label, wrong = html.unescape(out["other"][0]), out["other"][1]
    assert "was not recorded on an Ethernet port (link type 113)" in label and wrong and wrong[0] in label


def test_what_is_in_a_file(file, monkeypatch):
    assert pcap.what_is_in(file()) == "3 frames of 100 bytes, in 2.0 s (1 per second)."
    assert pcap.what_is_in(file([0])) == "1 frame of 100 bytes."
    assert "larger than a port with an MTU of 1,500" in pcap.what_is_in(file(size=2000))
    monkeypatch.setattr(pcap, "PREVIEW", 2)
    assert pcap.what_is_in(file()) == "The first 2 frames have 100 bytes and take 0.500 s (2 per second)."


def test_an_older_server_would_send_it_too_fast():
    assert pcap.for_today({"pcap_rate_mode": "Line Rate", "pcap_loop_count": 0}) == ""
    assert pcap.for_today({"pcap_speed": 2, "pcap_dst_mac": "02:00:00:00:00:01"}) == (
        "send it at another speed and change its MAC addresses")
