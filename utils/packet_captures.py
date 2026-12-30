"""The captures of the server: one tcpdump for each port."""
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

from utils import pcap_files
from utils.pcap_files import GB

MAX_BYTES = 2 * GB      # a port at full speed fills a disk in minutes
# tcpdump says how many packets it has when it gets this signal, and goes on.
_HOW_MANY = getattr(signal, "SIGINFO", None) or getattr(signal, "SIGUSR1", None)
_COUNTS = re.compile(r"(\d+) packets? (captured|dropped by kernel|dropped by interface)")

_running = {}           # {port: _Capture}, also one that has ended by itself
_stopped = {}           # {port: (when, _Capture)}, the last one that stop() ended
_lock = threading.Lock()


def _with_vlans(expression):
    """The filter, also for the packets in a VLAN. tcpdump alone finds those
    only after the word vlan."""
    if not expression:
        return []
    # "--" and "(": it can't be an option of tcpdump.
    if re.search(r"\b(vlan|mpls|pppoes|pppoed)\b", expression):
        return ["--", f"({expression})"]
    return ["--", f"({expression}) or (vlan and ({expression}))"]


class _Capture:
    def __init__(self, port, path, expression="", packets=0, seconds=0, beginning=0):
        self.path, self.port, self.filter = path, port, expression
        self.packets, self.seconds = packets, seconds       # when it ends by itself
        self._ending = threading.Lock()
        self.began, self.until = time.time(), None
        self.stopped = False
        self.ended = ""     # why it ended, when nobody stopped it
        self.said = []      # what tcpdump wrote
        self.counts = {}
        self._listens, self._counted, self._asked = threading.Event(), threading.Event(), 0
        options = ["-c", str(packets)] if packets else []
        if beginning:
            options += ["-s", str(beginning)]
        if sys.platform.startswith("linux"):
            # It would give the file to its own user, which our service has no
            # right to do: "Couldn't change ownership of savefile", with 4.99.6.
            # And 2 MB of memory are full in a moment at a high rate.
            options += ["-Z", "root", "-B", str(64 * 1024)]
        self.proc = subprocess.Popen(
            ["tcpdump", *options, "-i", port, "-w", path, *_with_vlans(expression)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, errors="replace")
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self):
        for line in self.proc.stderr:
            line = line.strip().removeprefix("tcpdump: ")
            if "listening on" in line:
                self._listens.set()
            elif found := _COUNTS.findall(line):
                counts = dict.fromkeys(("captured", "dropped"), 0)
                for number, what in found:
                    counts["captured" if what == "captured" else "dropped"] += int(number)
                # At its end it says them one by one
                self.counts = counts if len(found) > 1 else {
                    **self.counts, **{key: n for key, n in counts.items()
                                      if key == ("captured" if found[0][1] == "captured" else "dropped")}}
                self._counted.set()
            elif line:
                self.said.append(line)
        self.proc.stderr.close()
        self.proc.wait()
        self.until = time.time()
        self._listens.set()

    def runs(self):
        return self.proc.poll() is None

    def begins(self):
        """Wait until it captures. False when it could not."""
        self._listens.wait(5)
        try:
            self.proc.wait(.3)      # a port that is down ends it just after
        except subprocess.TimeoutExpired:
            return True
        self._reader.join(2)
        return bool(self.packets and self.counts.get("captured"))     # it has them already

    def watch(self):
        """End it before it fills the disk, or when its time is over."""
        while self.runs():
            if _size(self.path) > MAX_BYTES:
                self.ended = f"it reached {MAX_BYTES // GB} GB"
            elif why := pcap_files.why_no_room(os.path.dirname(self.path)):
                self.ended = why
            elif self.seconds and time.time() - self.began >= self.seconds:
                self.ended = f"it ran for {_amount(self.seconds, 'second')}"
            if self.ended:
                break
            time.sleep(min(1, max(.05, self.seconds - (time.time() - self.began)))
                       if self.seconds else 1)
        self.end()

    def end(self):
        """End it, and wait until its file is complete."""
        with self._ending:      # two requests to stop can come at once
            self._end()

    def _end(self):
        if self.runs():
            time.sleep(1.2)     # it gets the packets once a second: the last are on the way
            self.proc.terminate()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self._reader.join(2)
        self.note()

    def ended_alone(self):
        """Why it is over although nobody stopped it"""
        self._reader.join(2)
        if self.packets and self.counts.get("captured", 0) >= self.packets:
            return f"it has its {_amount(self.packets, 'packet')}"
        return self.reason()

    def reason(self):
        """The last thing it said, without its notes in brackets."""
        said = [line for line in self.said if not line[:1].isdigit() and line[:1] != "("]
        return said[-1].rstrip(".") if said else f"tcpdump ended with {self.proc.returncode}"

    def ask(self):
        """Let it say how many packets it has by now."""
        if _HOW_MANY and self.runs() and time.monotonic() - self._asked > .7:
            self._asked = time.monotonic()
            self._counted.clear()
            self.proc.send_signal(_HOW_MANY)
            self._counted.wait(.3)

    def about(self):
        runs = self.runs()
        if not (runs or self.ended or self.stopped):
            self.ended = self.ended_alone()
        return {"filepath": self.path, "port": self.port, "filter": self.filter, "running": runs,
                "began": self.began, "until": None if runs else self.until,
                "packets": self.counts.get("captured"), "dropped": self.counts.get("dropped"),
                "size": _size(self.path), "ended": self.ended,
                "limits": {key: value for key, value in (
                    ("packets", self.packets), ("seconds", self.seconds)) if value}}

    def note(self):
        """Keep what is known of it beside the file, for the list."""
        try:
            with open(self.path + ".json", "w") as file:
                json.dump({**self.about(), "size": None}, file)
        except OSError:
            pass


def _amount(number, what):
    return f"{number:,} {what}{'' if number == 1 else 's'}"


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def start(port, path, expression="", packets=0, seconds=0, beginning=0):
    """Capture this port into the file. What went wrong, or "".

    ``expression``: the filter of tcpdump. It ends after so many ``packets`` or
    ``seconds``. ``beginning``: keep only so many bytes of each packet. 0: all."""
    with _lock:
        last = _running.get(port)
        if last and last.runs():
            return "Capture already running"
        why = pcap_files.why_no_room(os.path.dirname(path))
        if why:
            return why
        try:
            one = _Capture(port, path, expression, packets, seconds, beginning)
        except FileNotFoundError:
            return "tcpdump is not installed on the server"
        except OSError as error:
            return f"tcpdump does not start: {error.strerror or error}"
        if not one.begins():
            _running.pop(port, None)
            _remove(path)       # it is empty
            return one.reason()
        one.note()
        _running[port] = one
        _stopped.pop(port, None)
    threading.Thread(target=one.watch, daemon=True).start()
    return ""


def stop(port):
    """End the capture of this port. {filepath, packets, dropped, ended}, or
    None when there is none. ``ended``: why it was over before.

    When the network stands still for a moment, the same request can arrive
    twice, and only the second answer: it is the first one again."""
    with _lock:
        one = _running.pop(port, None)
        if one:
            one.stopped = one.runs() and not one.ended
            _stopped[port] = time.monotonic(), one
        else:
            when, one = _stopped.get(port, (0, None))
            if one is None or time.monotonic() - when > 60:
                return None
    one.end()
    about = one.about()
    return {key: about[key] for key in ("filepath", "packets", "dropped", "ended")}


def listed(folder):
    """What is known of each capture in the folder, the last one first."""
    with _lock:
        here = {one.path: one for one in _running.values()}
    for one in here.values():
        one.ask()
    rows = []
    for entry in os.scandir(folder):
        if not entry.name.endswith(".pcap") or not entry.is_file():
            continue
        path = os.path.join(folder, entry.name)
        rows.append(here[path].about() if path in here else _of_file(path, entry.stat()))
    return sorted(rows, key=lambda row: row["began"] or row["until"] or 0, reverse=True)


def _of_file(path, stat):
    about = {"port": re.sub(r"_(capture|[\d-]+)\.pcap$", "", os.path.basename(path)), "filter": "",
             "began": None, "until": None, "packets": None, "dropped": None, "ended": "", "limits": {}}
    try:
        with open(path + ".json") as file:
            about.update(json.load(file))
        if about.get("running"):    # and nobody noted its end
            about.update(ended="the server was stopped", packets=None, dropped=None)
    except (OSError, ValueError, TypeError):
        pass
    return {**about, "filepath": path, "size": stat.st_size, "running": False,
            "until": about["until"] or stat.st_mtime}


def delete(paths):
    """Remove captures that are over. How many."""
    removed = 0
    for path in paths:
        with _lock:
            one = next((one for one in _running.values() if one.path == path), None)
            if one and one.runs():
                continue
            if one:
                del _running[one.port]
        removed += _remove(path)
    return removed


def _remove(path):
    found = os.path.isfile(path)
    for one in (path, path + ".json"):
        try:
            os.unlink(one)
        except FileNotFoundError:
            pass
    return found
