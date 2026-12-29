"""Sends the frames of a PCAP file instead of packets that netgen builds."""
import logging
import os
import re
import struct
import threading
import time
from bisect import bisect_right

_ETHERNET = 1
_MAGIC = {bytes.fromhex(one) for one in (
    "a1b2c3d4", "d4c3b2a1", "a1b23c4d", "4d3cb2a1", "0a0d0d0a")}
_VLAN = (b"\x81\x00", b"\x88\xa8")
_TCP, _UDP = 6, 17
# pcap_rate_mode, as it is stored
RECORDED, RATE, FASTEST = "Original Timing", "Packets Per Second (PPS)", "Line Rate"
_RECORDED = (RECORDED.lower(), "inter-packet gap")
PREVIEW = 200_000       # frames that the window reads of a file

_ready, _lock = {}, threading.Lock()    # what check() has read, for the sender


def settings_of(stream):
    """The PCAP settings of a stream that sends a file, else None. An older
    Edit left them only inside protocol_selection."""
    for place in (stream, stream.get("protocol_selection") or {}):
        pcap = place.get("pcap_stream")
        if isinstance(pcap, dict) and pcap:
            return pcap if pcap.get("pcap_enabled") or pcap.get("enabled") else None
    return None


def _mode(pcap):
    return (pcap.get("pcap_rate_mode") or RECORDED).strip().lower()


def as_recorded(pcap):
    """Whether the time between the frames is that of the file, or in
    proportion to it. Else they are sent at a rate, or as fast as possible. That
    is also so for "Fixed Delay", which had no delay."""
    return _mode(pcap) in _RECORDED


def _number(pcap, key):
    try:
        return max(float(pcap.get(key) or 0), 0)
    except (TypeError, ValueError):
        return 0


def speed_of(pcap):
    """How many times as fast as it was recorded: 1 is as recorded."""
    return as_recorded(pcap) and _number(pcap, "pcap_speed") or 1


def rate_of(pcap):
    """The frames per second that the user chose, else 0."""
    return _mode(pcap) == RATE.lower() and _number(pcap, "pcap_pps") or 0


def why_no_file(path):
    """What is wrong with the name of a file that the user typed, or None"""
    if not path:
        return "is empty. Choose the file."
    if not os.path.isfile(path):
        return "is not there."
    try:
        with open(path, "rb") as file:
            return None if file.read(4) in _MAGIC else "is no PCAP file."
    except OSError as error:
        return f"can't be read: {error.strerror}."


def _layers(frame):
    """(where IP begins, where TCP or UDP begins, which of them, where it
    ends), or None for another frame or a fragment"""
    at = 12
    while frame[at:at + 2] in _VLAN:
        at += 4
    kind, ip = frame[at:at + 2], at + 2
    if kind == b"\x08\x00" and len(frame) >= ip + 20:
        if frame[ip + 6] & 0x3f or frame[ip + 7]:
            return None
        which, begins = frame[ip + 9], ip + (frame[ip] & 15) * 4
        ends = ip + (frame[ip + 2] << 8 | frame[ip + 3])
    elif kind == b"\x86\xdd" and len(frame) >= ip + 40:
        which, begins = frame[ip + 6], ip + 40
        ends = begins + (frame[ip + 4] << 8 | frame[ip + 5])
    else:
        return None
    if which not in (_TCP, _UDP) or len(frame) < begins + (20 if which == _TCP else 8):
        return None
    # The length of a packet of more than 64 KB, which a card divides, is 0.
    return ip, begins, which, ends if begins < ends <= len(frame) else len(frame)


def _sum(data):
    """The sum of its 16-bit words, as for a checksum"""
    return int.from_bytes(data + b"\0" * (len(data) & 1), "big") % 0xffff


def _of_addresses(frame, ip, begins, which, ends):
    """What the addresses add to the checksum of TCP and UDP"""
    addresses = frame[ip + 8:ip + 40] if frame[ip] >> 4 == 6 else frame[ip + 12:ip + 20]
    return (_sum(addresses) + which + ends - begins) % 0xffff


def _with_checksum(frame, layers):
    ip, begins, which, ends = layers
    at = begins + (16 if which == _TCP else 6)
    whole = (_of_addresses(frame, *layers) + _sum(frame[begins:at])
             + _sum(frame[at + 2:ends])) % 0xffff
    # 0 says that a UDP packet has none.
    return frame[:at] + struct.pack(">H", 0xffff - whole or 0xffff * (which == _UDP)) + frame[at + 2:]


def _lacks_checksum(frame, layers):
    """Recorded on the computer that sent it, before its card has put in the
    checksum: up to then, there is only the part of the addresses."""
    ip, begins, which, ends = layers
    at = begins + (16 if which == _TCP else 6)
    return (frame[at] << 8 | frame[at + 1]) == _of_addresses(frame, *layers) != 0


def _filled(frame, size):
    """A frame of which only the beginning was recorded, in its full length.
    Without the rest, each router on its way would drop it."""
    frame += bytes(size - len(frame))
    layers = _layers(frame)
    return _with_checksum(frame, layers) if layers else frame


def _divided(frame, layers, most):
    """The packets that were on the wire. The card of a computer divides large
    TCP packets and joins those that come, so a recording has the large ones."""
    ip, begins, _, ends = layers
    data = begins + (frame[begins + 12] >> 4) * 4
    first, room = int.from_bytes(frame[begins + 4:begins + 8], "big"), most - data
    parts = []
    for at in range(data, ends, room):
        part = bytearray(frame[:data] + frame[at:min(at + room, ends)])
        if frame[ip] >> 4 == 6:
            part[ip + 4:ip + 6] = struct.pack(">H", len(part) - begins)
        else:
            number = (frame[ip + 4] << 8 | frame[ip + 5]) + len(parts)
            part[ip + 2:ip + 6] = struct.pack(">HH", len(part) - ip, number & 0xffff)
            part[ip + 10:ip + 12] = b"\0\0"
            part[ip + 10:ip + 12] = struct.pack(">H", 0xffff - _sum(bytes(part[ip:begins])))
        part[begins + 4:begins + 8] = struct.pack(">I", (first + at - data) & 0xffffffff)
        if at + room < ends:
            part[begins + 13] &= ~0x09      # FIN and PSH: only in the last one
        if parts:
            part[begins + 13] &= ~0x80      # CWR: only in the first one
        part = bytes(part)
        parts.append(_with_checksum(part, (ip, begins, _TCP, len(part))))
    return parts


class Recording:
    """The frames of a file. ``times``: when each one is due, in seconds from
    the first. ``length``: when the next round begins.

    ``port``: the one that will send it. ``to``, ``by``: the MAC addresses
    (bytes) to send to and by, instead of those in the file. ``only``: read no
    more frames than that; ``more`` then says that there are others."""

    def __init__(self, path, port="", to=b"", by=b"", only=0):
        why = why_no_file(path)
        if why:
            raise ValueError(f"The PCAP file {os.path.basename(path)} {why}")
        self.frames, self.times, self.more = [], [], False
        self.filled = self.divided = self.completed = 0
        memory, needed, mtu = _free_memory(), 0, port and mtu_of(port)
        for number, (frame, second, size) in enumerate(_frames(path), 1):
            if only and number > only:
                self.more = True
                break
            if size > len(frame) and frame[14:]:
                frame = _filled(frame, size)
                self.filled += 1
            layers = _layers(frame)
            if layers and _lacks_checksum(frame, layers):
                frame = _with_checksum(frame, layers)
                self.completed += 1
            if to or by:
                frame = (to or frame[:6]) + (by or frame[6:12]) + frame[12:]
            parts = [frame]
            most = mtu and mtu + 14 + 4 * (frame[12:14] in _VLAN)
            if most and len(frame) > most:
                if not layers or layers[2] != _TCP:
                    raise ValueError(
                        f"Frame {number:,} of the PCAP file has {len(frame):,} bytes, and {port} "
                        f"sends up to {most:,}. Raise the MTU of the port, or use a file with "
                        f"shorter frames.")
                parts = _divided(frame, layers, most)
                self.divided += 1
            # A clock that was set back does not hold up the rest.
            second = max(second, self.times[-1] if self.times else second)
            for part in parts:
                self.frames.append(part)
                self.times.append(second)
                needed += len(part) + 100       # with what Python adds
            if memory and needed > memory / 2:
                raise ValueError(f"The PCAP file {os.path.basename(path)} is too large for the "
                                 f"memory of this server.")
        if not self.frames:
            raise ValueError(f"The PCAP file {os.path.basename(path)} is empty.")
        first = self.times[0]
        self.times = [second - first for second in self.times]
        gaps = len(self.times) - 1
        # The pause before the next round is the usual one. A single frame has
        # none: it is sent once a second.
        self.length = self.times[-1] * (gaps + 1) / gaps if gaps else 1.0
        self.longest = max(map(len, self.frames))
        self.average = round(sum(map(len, self.frames)) / len(self.frames))


def _free_memory():
    """In bytes, 0 when it can't be read"""
    try:
        with open("/proc/meminfo") as file:
            return next(int(line.split()[1]) * 1024 for line in file if line.startswith("MemAvailable"))
    except (OSError, StopIteration, ValueError):
        return 0


def _frames(path):
    """(the bytes, the time in seconds, how long it was) of each frame"""
    from scapy.utils import RawPcapReader
    try:
        with RawPcapReader(path) as reader:
            for frame, about in reader:
                kind = getattr(about, "linktype", None)
                if kind is None:
                    kind = reader.linktype
                if kind != _ETHERNET:
                    raise ValueError(
                        f"The PCAP file {os.path.basename(path)} was not recorded on an "
                        f"Ethernet port (link type {kind}), so its frames can't be sent.")
                if hasattr(about, "tshigh"):
                    second = ((about.tshigh or 0) << 32 | (about.tslow or 0)) / (
                        about.tsresol or 1e6)
                else:
                    second = about.sec + about.usec * (1e-9 if reader.nano else 1e-6)
                yield frame, second, getattr(about, "wirelen", None) or 0
    except ValueError:
        raise
    except Exception as error:
        raise ValueError(f"The PCAP file {os.path.basename(path)} can't be read: {error}")


def _version(path, interface, *macs):
    about = os.stat(path)
    return path, about.st_mtime_ns, about.st_size, interface, mtu_of(interface), *macs


def mtu_of(interface):
    """0 when it can't be read"""
    try:
        with open(f"/sys/class/net/{interface}/mtu") as file:
            return int(file.read())
    except (OSError, ValueError):
        return 0


def for_today(pcap):
    """What only servers after 0.5.434 can do, in words, or "". An older one
    would send as fast as possible instead."""
    return " and ".join(what for what, uses in (
        ("send it at another speed", speed_of(pcap) != 1 or rate_of(pcap)),
        ("change its MAC addresses", pcap.get("pcap_dst_mac") or pcap.get("pcap_src_mac"))) if uses)


def what_is_in(path):
    """What the frames of a file are, for the one who chooses it. Raises
    ValueError when they can't be sent."""
    file = Recording(path, only=PREVIEW)
    count, sizes = len(file.frames), sorted({min(map(len, file.frames)), file.longest})
    size = " to ".join(f"{one:,}" for one in sizes)
    said = (f"{'The first ' * file.more}{count:,} frame{'s' * (count != 1)}"
            f" {'have' if file.more else 'of'} {size} bytes")
    lasts = file.times[-1]
    if lasts:
        said += (f"{' and take' if file.more else ', in'} {lasts:,.{0 if lasts >= 100 else 3 if lasts < 1 else 1}f} s"
                 f" ({(count - 1) / lasts:,.0f} per second)")
    lines = [said + "."]
    if file.filled:
        lines.append(f"Of {_frames_of(file.filled)}, only the beginning was recorded. The rest is sent as zeros.")
    if file.longest > 1518:
        lines.append("Some are larger than a port with an MTU of 1,500 sends. TCP packets are "
                     "divided there, as a network card does it. Others need a port with a larger MTU.")
    return " ".join(lines)


def _frames_of(count):
    return f"{count:,} frame{'s' * (count != 1)}"


def mac_of(text):
    """The bytes of a MAC address, b"" for none. Raises ValueError."""
    text = str(text or "").strip()
    if text and not re.fullmatch(r"[0-9a-fA-F]{2}([:-][0-9a-fA-F]{2}){5}", text):
        raise ValueError(f"{text!r} is no MAC address.")
    return bytes.fromhex(re.sub("[:-]", "", text))


def _about(pcap, interface):
    """What to read, and how: the arguments of Recording"""
    return (str(pcap.get("pcap_file_path") or "").strip(), interface,
            mac_of(pcap.get("pcap_dst_mac")), mac_of(pcap.get("pcap_src_mac")))


def check(pcap, interface):
    """Read the file before the stream starts. Raises ValueError with what is
    wrong, and returns the average length of its frames."""
    about = _about(pcap, interface)
    recording = Recording(*about)
    with _lock:
        while len(_ready) > 3:
            _ready.pop(next(iter(_ready)))
        _ready[_version(*about)] = recording
    return recording.average


def load(pcap, interface):
    """The file for the sender. Raises ValueError with what is wrong."""
    about = _about(pcap, interface)
    try:
        with _lock:
            recording = _ready.pop(_version(*about), None)
    except OSError:
        recording = None
    return recording or Recording(*about)


def replay(recording, pcap, send, stop_event, ends=lambda: False, at_once=100):
    """Send the file as often as the settings say, 0: until it is stopped.
    ``send(frames)`` raises OSError. ``ends()``: whether the time is over.
    Returns the last thing that went wrong, or None."""
    try:
        loops = int(pcap.get("pcap_loop_count", 1))
    except (TypeError, ValueError):
        loops = 1
    frames, wrong, rate, speed = recording.frames, None, rate_of(pcap), speed_of(pcap)
    if rate:
        due, length = _Steps(1 / rate), len(frames) / rate
    elif as_recorded(pcap):
        due, length = recording.times, recording.length / speed
    else:
        due, length = None, 0
    begins, done = time.perf_counter(), 0
    while loops <= 0 or done < loops:
        at = 0
        while at < len(frames):
            if stop_event.is_set() or ends():
                return wrong
            upto = at + at_once
            if due is not None:
                now = (time.perf_counter() - begins) * speed
                if due[at] > now:
                    stop_event.wait(min((due[at] - now) / speed, .5))
                    continue
                upto = min(upto, bisect_right(due, now, at, len(frames)))
            try:
                send(frames[at:upto])
            except OSError as error:
                if str(error) != str(wrong):
                    logging.warning(f"[PCAP] frames could not be sent: {error}")
                wrong = error
                stop_event.wait(.2)     # such as a link that is down
            at = upto
        done += 1
        begins += length
        if due is not None:
            while (done < loops or loops <= 0) and not stop_event.is_set() and not ends():
                now = time.perf_counter()
                if now >= begins:
                    break
                stop_event.wait(min(begins - now, .5))
    return wrong


class _Steps:
    """When each frame is due at a fixed rate"""

    def __init__(self, step):
        self.step = step

    def __getitem__(self, number):
        return number * self.step
