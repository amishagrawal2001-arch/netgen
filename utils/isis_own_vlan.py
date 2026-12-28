"""v0.5.432: the IS-IS of an untagged device hears untagged frames only.

FRR's isisd reads its hellos from a packet socket on the interface. Linux
hands such a socket on a network card every frame of the card, those of its
VLANs too, with the VLAN tag taken off. isisd does not look at the tag. So
with an untagged device and VLAN devices on one card, the untagged one took
the hellos of all VLANs for its own. On a point-to-point link each foreign
hello takes the neighbor down: it never came up, or named a neighbor of
another VLAN.

isisd sets a filter on its socket. Here it gets the same filter with one
more check in front: a frame with a VLAN tag is not let through. That needs
no other FRR image. It has to happen while isisd opens the socket: FRR 8.5
never drops a point-to-point neighbor that goes down before it was up, and
takes no other one in its place. So own_frames_only() goes around the
commands that enable IS-IS, and the monitor calls look_after() for sockets
opened without it (a link that came back, a container that started) and for
a neighbor stuck that way.

Run as a program, this file sets the filter for one process. The netgen
service may not reach into another user's process, so it starts this file
with systemd-run. Standard library only, for that reason."""
import ctypes
import errno
import logging
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from typing import Callable, Dict, List, Optional, Set

logger = logging.getLogger(__name__)

_SO_ATTACH_FILTER = 26
_SYS_PIDFD_OPEN = 434           # the same numbers on every architecture;
_SYS_PIDFD_GETFD = 438          # some builds of Python have no os.pidfd_open
_AD_VLAN_TAG = 0xFFFFF000 + 44  # what the kernel knows about the frame,
_AD_VLAN_PRESENT = 0xFFFFF000 + 48  # not bytes of it

# (code, jump if true, jump if false, value)
FILTER = (
    (0x20, 0, 0, _AD_VLAN_PRESENT),  # a tag?
    (0x15, 3, 0, 0),                 # none: to the LLC check
    (0x20, 0, 0, _AD_VLAN_TAG),
    (0x54, 0, 0, 0x0FFF),
    (0x15, 0, 5, 0),                 # VLAN 0 is a priority only
    (0x28, 0, 0, 0),                 # from here on isisd's own filter
    (0x15, 0, 3, 0xFEFE),
    (0x30, 0, 0, 2),
    (0x15, 0, 1, 3),
    (0x06, 0, 0, 0x40000),
    (0x06, 0, 0, 0),
)


def set_filter(sock) -> None:
    """Attach FILTER to a packet socket."""
    code = ctypes.create_string_buffer(b"".join(struct.pack("HBBI", *line) for line in FILTER))
    sock.setsockopt(socket.SOL_SOCKET, _SO_ATTACH_FILTER, struct.pack("HL", len(FILTER), ctypes.addressof(code)))


def _sockets(pid: int) -> Dict[str, int]:
    """{"socket:[inode]": descriptor} of a process."""
    folder = f"/proc/{pid}/fd"
    found = {}
    for name in os.listdir(folder):
        try:
            target = os.readlink(f"{folder}/{name}")
        except OSError:
            continue
        if target.startswith("socket:"):
            found[target] = int(name)
    return found


def _call(number: int, *arguments: int) -> int:
    libc = ctypes.CDLL(None, use_errno=True)
    result = libc.syscall(ctypes.c_long(number), *arguments)
    if result < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return result


def filter_process(pid: int, seconds: float = 0) -> int:
    """Set the filter on isisd's packet sockets, and for ``seconds`` on each
    new one at once; how many there were."""
    done = 0
    seen = set()
    end = time.monotonic() + seconds
    pidfd = _call(_SYS_PIDFD_OPEN, pid, 0)
    try:
        while True:
            for name, fd in _sockets(pid).items():
                if name in seen:
                    continue
                try:
                    copy = _call(_SYS_PIDFD_GETFD, pidfd, fd, 0)
                except OSError as e:
                    if e.errno == errno.EBADF:  # closed since the list was read
                        continue
                    raise
                with socket.socket(fileno=copy) as sock:
                    if sock.family == socket.AF_PACKET and sock.type == socket.SOCK_DGRAM:
                        set_filter(sock)
                        done += 1
                seen.add(name)
            if not seconds:
                return done
            if seconds > 0:
                print("ready", flush=True)
                seconds = -1
            if time.monotonic() >= end:
                return done
            time.sleep(0.02)
    finally:
        os.close(pidfd)


def main(arguments: List[str]) -> int:
    """PID [SECONDS]"""
    try:
        print(filter_process(int(arguments[0]), float(arguments[1]) if len(arguments) > 1 else 0), flush=True)
    except (ProcessLookupError, FileNotFoundError):  # it has ended
        return 0
    except OSError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


# --- in the server -------------------------------------------------------

_PACKET_SOCKETS = "/proc/net/packet"
_CAP_SYS_PTRACE = 19
_handled: Dict[str, Set[str]] = {}  # device id: sockets that have the filter
_said: Set[str] = set()


def is_vlan_interface(interface: str) -> bool:
    return os.path.exists(f"/proc/net/vlan/{interface}")


def _isis_sockets(interface: str) -> Set[str]:
    """The sockets on an interface that can be isisd's."""
    try:
        with open(f"/sys/class/net/{interface}/ifindex") as f:
            index = f.read().strip()
        with open(_PACKET_SOCKETS) as f:
            rows = [line.split() for line in f.readlines()[1:]]
    except OSError:
        return set()
    # sk RefCnt Type Proto Iface R Rmem User Inode; type 2 is SOCK_DGRAM
    return {row[8] for row in rows if len(row) > 8 and row[2] == "2" and row[3] == "0003" and row[4] == index}


def _isisd_pid(container) -> Optional[int]:
    for row in container.top(ps_args="-eo pid,comm")["Processes"]:
        if row[1] == "isisd":
            return int(row[0])
    return None


def _command(pid: int, seconds: float) -> Optional[List[str]]:
    command = [sys.executable, "-I", os.path.abspath(__file__), str(pid), str(seconds)]
    try:
        with open("/proc/self/status") as f:
            rights = int(re.search(r"^CapEff:\s*([0-9a-f]+)", f.read(), re.M).group(1), 16)
    except (OSError, AttributeError):
        return None
    if rights >> _CAP_SYS_PTRACE & 1:
        return command
    if not shutil.which("systemd-run"):
        return None
    return ["systemd-run", "--quiet", "--pipe", "--wait", "--collect", *command]


def _start(container, seconds: float) -> Optional[subprocess.Popen]:
    """The helper, once the sockets that are open have the filter. It keeps
    looking for new ones for ``seconds``."""
    pid = _isisd_pid(container)
    command = _command(pid, seconds) if pid else None
    if not command:
        return None
    helper = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    timer = threading.Timer(seconds + 10, helper.kill)
    timer.daemon = True
    timer.start()
    first = helper.stdout.readline().strip()
    if first != "ready":
        _, problem = helper.communicate()
        timer.cancel()
        raise RuntimeError(problem.strip() or f"exit code {helper.returncode}")

    def reap():
        helper.communicate()
        timer.cancel()
    threading.Thread(target=reap, daemon=True).start()
    return helper


def _say_once(what: str) -> None:
    if what not in _said:
        _said.add(what)
        logger.warning(what)


@contextmanager
def own_frames_only(container, interface: str, seconds: float = 6):
    """isisd's sockets on this interface that open within, or in the seconds
    after, hear untagged frames only. Nothing to do on a VLAN interface.
    Without the filter IS-IS runs as before, so no failure here stops it."""
    try:
        if interface and os.path.exists(_PACKET_SOCKETS) and not is_vlan_interface(interface):
            _start(container, seconds)
    except Exception as e:
        _say_once(f"[ISIS] {interface}: IS-IS may take hellos of the VLANs on this card for its own: {e}")
    yield


def look_after(container, device_id: str, interface: str, stuck: bool, reopen: Callable[[], None]) -> None:
    """From the monitor. ``stuck``: a neighbor went down and FRR keeps it;
    ``reopen`` takes the link down and up in isisd, which drops it."""
    if not interface:
        return
    if not is_vlan_interface(interface):
        sockets = _isis_sockets(interface)
        if sockets - _handled.get(device_id, set()):
            _handled[device_id] = sockets
            with own_frames_only(container, interface, 0.1):
                pass
    if stuck:
        logger.info(f"[ISIS] {interface}: dropping a neighbor that is down and holds the link of device {device_id}")
        with own_frames_only(container, interface):
            reopen()


def forget(device_id: str) -> None:
    _handled.pop(device_id, None)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
