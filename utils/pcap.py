"""Sends the frames of a PCAP file instead of packets that netgen builds."""
import logging
import os
import threading
import time
from bisect import bisect_right

_ETHERNET = 1
_MAGIC = {bytes.fromhex(one) for one in (
    "a1b2c3d4", "d4c3b2a1", "a1b23c4d", "4d3cb2a1", "0a0d0d0a")}
_RECORDED = ("original timing", "inter-packet gap")

_ready, _lock = {}, threading.Lock()    # what check() has read, for the sender


def settings_of(stream):
    """The PCAP settings of a stream that sends a file, else None. An older
    Edit left them only inside protocol_selection."""
    for place in (stream, stream.get("protocol_selection") or {}):
        pcap = place.get("pcap_stream")
        if isinstance(pcap, dict) and pcap:
            return pcap if pcap.get("pcap_enabled") or pcap.get("enabled") else None
    return None


def as_recorded(pcap):
    """Whether the time between the frames is that of the file. Else they are
    sent as fast as possible, also for "Fixed Delay", which had no delay."""
    return (pcap.get("pcap_rate_mode") or _RECORDED[0]).strip().lower() in _RECORDED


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


class Recording:
    """The frames of a file. ``times``: when each one is due, in seconds from
    the first. ``length``: when the next round begins."""

    def __init__(self, path):
        why = why_no_file(path)
        if why:
            raise ValueError(f"The PCAP file {os.path.basename(path)} {why}")
        self.frames, self.times = [], []
        for frame, second in _frames(path):
            self.frames.append(frame)
            # A clock that was set back does not hold up the rest.
            self.times.append(max(second, self.times[-1] if self.times else second))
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


def _frames(path):
    """(the bytes, the time in seconds) of each frame"""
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
                yield frame, second
    except ValueError:
        raise
    except Exception as error:
        raise ValueError(f"The PCAP file {os.path.basename(path)} can't be read: {error}")


def _version(path):
    about = os.stat(path)
    return path, about.st_mtime_ns, about.st_size


def mtu_of(interface):
    """0 when it can't be read"""
    try:
        with open(f"/sys/class/net/{interface}/mtu") as file:
            return int(file.read())
    except (OSError, ValueError):
        return 0


def check(pcap, interface):
    """Read the file before the stream starts. Raises ValueError with what is
    wrong, and returns the average length of its frames."""
    path = str(pcap.get("pcap_file_path") or "").strip()
    recording = Recording(path)
    mtu = mtu_of(interface)
    if mtu:
        most = mtu + 14
        for number, frame in enumerate(recording.frames, 1):
            if len(frame) > most + 4 * (frame[12:14] in (b"\x81\x00", b"\x88\xa8")):
                raise ValueError(
                    f"Frame {number} of the PCAP file has {len(frame):,} bytes, and {interface} "
                    f"sends up to {most:,}. Raise the MTU of the port, or use a file with "
                    f"shorter frames.")
    with _lock:
        while len(_ready) > 3:
            _ready.pop(next(iter(_ready)))
        _ready[_version(path)] = recording
    return recording.average


def load(pcap):
    """The file for the sender. Raises ValueError with what is wrong."""
    path = str(pcap.get("pcap_file_path") or "").strip()
    try:
        with _lock:
            recording = _ready.pop(_version(path), None)
    except OSError:
        recording = None
    return recording or Recording(path)


def replay(recording, pcap, send, stop_event, ends=lambda: False, at_once=100):
    """Send the file as often as the settings say, 0: until it is stopped.
    ``send(frames)`` raises OSError. ``ends()``: whether the time is over.
    Returns the last thing that went wrong, or None."""
    try:
        loops = int(pcap.get("pcap_loop_count", 1))
    except (TypeError, ValueError):
        loops = 1
    frames, times = recording.frames, recording.times
    recorded, wrong = as_recorded(pcap), None
    begins, done = time.perf_counter(), 0
    while loops <= 0 or done < loops:
        at = 0
        while at < len(frames):
            if stop_event.is_set() or ends():
                return wrong
            upto = at + at_once
            if recorded:
                now = time.perf_counter() - begins
                if times[at] > now:
                    stop_event.wait(min(times[at] - now, .5))
                    continue
                upto = min(upto, bisect_right(times, now, at))
            try:
                send(frames[at:upto])
            except OSError as error:
                if str(error) != str(wrong):
                    logging.warning(f"[PCAP] frames could not be sent: {error}")
                wrong = error
                stop_event.wait(.2)     # such as a link that is down
            at = upto
        done += 1
        begins += recording.length
        if recorded:
            while (done < loops or loops <= 0) and not stop_event.is_set() and not ends():
                now = time.perf_counter()
                if now >= begins:
                    break
                stop_event.wait(min(begins - now, .5))
    return wrong
