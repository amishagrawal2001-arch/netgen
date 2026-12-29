"""What a recording has that never was on a wire like this: TCP packets that a
network card divides or joins, checksums that it puts in, and frames of which
only the beginning was kept."""
import struct

import pytest

pytest.importorskip("scapy")
from scapy.all import IP, TCP, UDP, Dot1Q, Ether, IPv6, Raw      # noqa: E402

from utils import pcap      # noqa: E402

DATA = bytes(range(256)) * 20
ETHER = Ether(src="02:00:00:00:00:01", dst="02:00:00:00:00:02")
IP4, IP6 = IP(src="192.0.2.1", dst="192.0.2.2", id=65535), IPv6(src="2001:db8::1", dst="2001:db8::2")


def write(path, frames, wire=None):
    """(the frame, how long it was)"""
    with open(path, "wb") as file:
        file.write(struct.pack("<IHHiIII", 0xa1b2c3d4, 2, 4, 0, 0, 65535, 1))
        for second, frame in enumerate(frames):
            size = wire or len(frame)
            file.write(struct.pack("<IIII", second, 0, len(frame), size) + frame)
    return str(path)


def as_the_kernel_has_it(packet, which):
    """With only the part of the addresses in its checksum"""
    frame = bytes(packet)
    layers = pcap._layers(frame)
    at = layers[1] + (16 if which == TCP else 6)
    return frame[:at] + struct.pack(">H", pcap._of_addresses(frame, *layers)) + frame[at + 2:]


def correct(frame):
    """Whether Scapy makes the same checksums and lengths"""
    again = Ether(frame)
    for one in (IP, TCP, UDP):
        if one in again:
            del again[one].chksum
            if one is not TCP:
                del again[one].len
    return bytes(again) == frame


@pytest.fixture
def port(monkeypatch):
    monkeypatch.setattr(pcap, "mtu_of", lambda name: {"eth0": 1500}.get(name, 0))


@pytest.mark.parametrize("before", [
    ETHER / IP4, ETHER / IP6, ETHER / Dot1Q(vlan=5) / IP4, ETHER / Dot1Q(vlan=5) / Dot1Q(vlan=6) / IP6])
def test_a_joined_tcp_packet_is_sent_as_the_packets_it_was(tmp_path, port, before):
    large = before / TCP(sport=80, dport=9, seq=0xfffffff0, flags="FPAC", options=[("Timestamp", (1, 2)),
                                                                                  ("NOP", 0), ("NOP", 0)])
    file = write(tmp_path / "a.pcap", [as_the_kernel_has_it(large / Raw(DATA), TCP)])
    recording = pcap.Recording(file, "eth0")
    parts = [Ether(one) for one in recording.frames]
    assert len(parts) == 4 and recording.divided == 1 and recording.times == [0] * 4
    assert all(map(correct, recording.frames))
    tags = 4 if Dot1Q in before else 0      # the port takes 4 bytes more with a VLAN
    assert len(parts[0]) == 1514 + tags and recording.longest <= 1514 + tags
    assert b"".join(bytes(one[TCP].payload) for one in parts) == DATA
    assert [one[TCP].seq for one in parts] == [
        (0xfffffff0 + sum(len(p[TCP].payload) for p in parts[:n])) & 0xffffffff for n in range(4)]
    assert [str(one[TCP].flags) for one in parts] == ["AC", "A", "A", "FPA"]
    if IP in parts[0]:
        assert [one[IP].id for one in parts] == [65535, 0, 1, 2]


def test_a_packet_of_more_than_64_kb_has_no_length(tmp_path, port):
    frame = bytearray(bytes(ETHER / IP4 / TCP() / Raw(DATA)))
    frame[16:18] = b"\0\0"
    parts = pcap.Recording(write(tmp_path / "a.pcap", [bytes(frame)]), "eth0").frames
    assert b"".join(bytes(Ether(one)[TCP].payload) for one in parts) == DATA


def test_what_cannot_be_divided_is_refused(tmp_path, port):
    file = write(tmp_path / "a.pcap", [bytes(ETHER / IP4 / UDP() / Raw(DATA))])
    with pytest.raises(ValueError, match=r"^Frame 1 of the PCAP file has 5,162 bytes, and eth0 sends up to 1,514\."):
        pcap.Recording(file, "eth0")
    assert len(pcap.Recording(file).frames) == 1, "without a port, nothing is too long"


@pytest.mark.parametrize("which", [TCP, UDP])
@pytest.mark.parametrize("ip", [IP4, IP6])
def test_the_checksum_that_the_card_puts_in(tmp_path, ip, which):
    whole = bytes(ETHER / ip / which(sport=1, dport=2) / Raw(b"abc"))
    wrong = bytes(ETHER / ip / which(sport=1, dport=2, chksum=0x1234) / Raw(b"abc"))
    recording = pcap.Recording(write(tmp_path / "a.pcap", [
        as_the_kernel_has_it(ETHER / ip / which(sport=1, dport=2) / Raw(b"abc"), which), whole, wrong]))
    assert recording.frames == [whole, whole, wrong], "one that is wrong on purpose stays"
    assert recording.completed == 1


def test_a_frame_of_which_only_the_beginning_was_kept(tmp_path):
    kept = bytes(ETHER / IP4 / UDP(sport=1, dport=2) / Raw(b"abcd" * 200))[:60]
    recording = pcap.Recording(write(tmp_path / "a.pcap", [kept], wire=842))
    assert [len(one) for one in recording.frames] == [842] and recording.filled == 1
    assert recording.frames[0][:40] == kept[:40] and correct(recording.frames[0])


def test_a_part_of_a_packet_and_other_frames_stay_as_they_are(tmp_path):
    frames = [bytes(ETHER / IP(flags="MF") / UDP() / Raw(b"x" * 80)), bytes(ETHER / IP(frag=5) / Raw(b"x" * 80)),
              bytes(Ether(type=0x88cc) / Raw(b"y" * 60)), b"short", bytes(ETHER / IP4)[:30], bytes(ETHER / IP(proto=89))]
    assert pcap.Recording(write(tmp_path / "a.pcap", frames)).frames == frames


def test_other_mac_addresses(tmp_path):
    file = write(tmp_path / "a.pcap", [bytes(ETHER / IP4 / UDP())])
    sent = pcap.Recording(file, "", pcap.mac_of("0A-00-00-00-00-09"), pcap.mac_of("")).frames[0]
    assert Ether(sent).dst == "0a:00:00:00:00:09" and Ether(sent).src == "02:00:00:00:00:01"
    assert Ether(pcap.Recording(file, by=pcap.mac_of("0a:00:00:00:00:08")).frames[0]).src == "0a:00:00:00:00:08"
    with pytest.raises(ValueError, match="'nobody' is no MAC address"):
        pcap.check({"pcap_file_path": file, "pcap_dst_mac": "nobody"}, "eth0")


def test_only_the_beginning_is_read(tmp_path):
    file = write(tmp_path / "a.pcap", [bytes(ETHER / IP4 / UDP())] * 9)
    some, whole = pcap.Recording(file, only=5), pcap.Recording(file, only=9)
    assert (len(some.frames), some.more, len(whole.frames), whole.more) == (5, True, 9, False)


def test_a_file_that_does_not_fit_into_the_memory(tmp_path, monkeypatch):
    file = write(tmp_path / "a.pcap", [bytes(ETHER / IP4 / UDP())] * 9)
    monkeypatch.setattr(pcap, "_free_memory", lambda: 1000)
    with pytest.raises(ValueError, match="too large for the memory of this server"):
        pcap.Recording(file)
