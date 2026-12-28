"""The captures of the server: one tcpdump for each port."""
import os
import shutil
import subprocess
import sys
import threading
import time

GB = 1024 ** 3
MAX_BYTES = 2 * GB      # a port at full speed fills a disk in minutes
KEEP_FREE = 2 * GB

_running = {}           # {port: _Capture}, also one that has ended by itself
_lock = threading.Lock()


class _Capture:
    def __init__(self, port, path):
        self.path = path
        self.ended = ""     # why it ended, when nobody stopped it
        self.said = []      # what tcpdump wrote
        self._listens = threading.Event()
        # It would give the file to its own user, which our service has no right
        # to do: "Couldn't change ownership of savefile", with 4.99.6.
        stay = ["-Z", "root"] if sys.platform.startswith("linux") else []
        self.proc = subprocess.Popen(
            ["tcpdump", *stay, "-i", port, "-w", path], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace")
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self):
        for line in self.proc.stderr:
            line = line.strip()
            if "listening on" in line:
                self._listens.set()
            elif line:
                self.said.append(line.removeprefix("tcpdump: "))
        self.proc.stderr.close()
        self.proc.wait()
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
        return False

    def watch(self):
        """End it before it fills the disk."""
        while self.runs():
            if _size(self.path) > MAX_BYTES:
                self.ended = f"it reached {MAX_BYTES // GB} GB"
            elif _free(self.path) < KEEP_FREE:
                self.ended = f"the server's disk has less than {KEEP_FREE // GB} GB free"
            if self.ended:
                return self.end()
            time.sleep(1)

    def end(self):
        """End it, and wait until its file is complete."""
        if self.runs():
            time.sleep(1.2)     # it gets the packets once a second: the last are on the way
            self.proc.terminate()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self._reader.join(2)

    def reason(self):
        """The last thing it said, without its counts and notes in brackets."""
        said = [line for line in self.said if not line[:1].isdigit() and line[:1] != "("]
        return said[-1].rstrip(".") if said else f"tcpdump ended with {self.proc.returncode}"

    def count(self, what):
        """"12 packets captured", "0 packets dropped by kernel" """
        for line in self.said:
            if line.endswith(what) and line.split()[0].isdigit():
                return int(line.split()[0])
        return None


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _free(path):
    try:
        return shutil.disk_usage(os.path.dirname(path)).free
    except OSError:
        return KEEP_FREE


def start(port, path):
    """Capture this port into the file. What went wrong, or ""."""
    with _lock:
        last = _running.get(port)
        if last and last.runs():
            return "Capture already running"
        if _free(path) < KEEP_FREE:
            return f"the server's disk has less than {KEEP_FREE // GB} GB free"
        try:
            one = _Capture(port, path)
        except FileNotFoundError:
            return "tcpdump is not installed on the server"
        except OSError as why:
            return f"tcpdump does not start: {why.strerror or why}"
        if not one.begins():
            _running.pop(port, None)
            return one.reason()
        _running[port] = one
    threading.Thread(target=one.watch, daemon=True).start()
    return ""


def stop(port):
    """End the capture of this port. {filepath, packets, dropped, ended}, or
    None when there is none. ``ended``: why it was over before."""
    with _lock:
        one = _running.pop(port, None)
    if one is None:
        return None
    if not one.runs() and not one.ended:
        one._reader.join(2)
        one.ended = one.reason()
    one.end()
    return {"filepath": one.path, "packets": one.count("captured"),
            "dropped": one.count("dropped by kernel"), "ended": one.ended}
