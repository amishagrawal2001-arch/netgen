"""Ends an install of this server at a moment that does no harm.

A download or a build can end at any time. Two things can't: the package system
while it sets up packages, which then needs a repair by hand, and an install
script that puts new files in the place of old ones. For the second one there is
a file, the turn: whoever makes it first goes on. The scripts make it before
such a part (hold_cancel in resources/dpdk/apt_wait.sh), this makes it before it
ends them."""
from __future__ import annotations

import os
import signal
import subprocess
from typing import Callable, List, NamedTuple, Optional

PACKAGES = "The server sets up packages. It finishes that first, so that nothing is left half done."
FILES = "The server puts files in their place. It finishes that first, so that nothing is left half done."


class Process(NamedTuple):
    pid: int
    program: str        # with its path when it was started with one


def _read(path: str) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return b""


def _program(pid: int) -> str:
    """"dpkg", "/usr/lib/apt/methods/http"; for a script its interpreter"""
    line = _read(f"/proc/{pid}/cmdline").split(b"\0")[0].decode("utf-8", "replace")
    return line or _read(f"/proc/{pid}/comm").decode("utf-8", "replace").strip()


def in_unit(unit: str) -> List[int]:
    """The processes of a systemd unit"""
    try:
        group = subprocess.run(["systemctl", "show", unit, "--property=ControlGroup", "--value"],
                               capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return []
    if not group.startswith("/") or group == "/":
        return []
    pids: List[int] = []
    for root in ("/sys/fs/cgroup", "/sys/fs/cgroup/systemd"):
        for folder, _folders, files in os.walk(root + group):
            if "cgroup.procs" in files:
                pids += [int(p) for p in _read(f"{folder}/cgroup.procs").split()]
        if pids:
            break
    return pids


def in_group(leader: int) -> List[int]:
    """The processes that a process started which leads its own group"""
    found = []
    for name in os.listdir("/proc") if os.path.isdir("/proc") else ():
        if name.isdigit():
            try:
                if os.getpgid(int(name)) == leader:
                    found.append(int(name))
            except OSError:
                pass
    return found


def everyone() -> List[int]:
    return [int(n) for n in os.listdir("/proc") if n.isdigit()] if os.path.isdir("/proc") else []


def sets_up_packages(processes: List[Process]) -> bool:
    """dpkg works, or apt is between two calls of it. While apt downloads it
    has helpers, and then nothing is changed yet."""
    names = [p.program.rsplit("/", 1)[-1] for p in processes]
    if any(n.startswith("dpkg") for n in names):
        return True
    return any(n in ("apt", "apt-get", "aptitude") for n in names) and \
        not any("/apt/methods/" in p.program for p in processes)


def _signal(processes: List[Process], number: int) -> None:
    for p in processes:
        if p.program.rsplit("/", 1)[-1] in ("apt", "apt-get", "aptitude"):
            try:
                os.kill(p.pid, number)
            except OSError:
                pass


def take_turn(path: Optional[str]) -> bool:
    """False while the script puts files in their place"""
    if not path:
        return True         # it was started by an older netgen
    try:
        with open(path, "x") as f:
            f.write("cancel")
        return True
    except FileExistsError:
        return _read(path) == b"cancel"
    except OSError:
        return True


def end_when_harmless(pids: Callable[[], List[int]], turn: Optional[str], end: Callable[[], None]) -> str:
    """Ends it with end() and answers "", or says why not yet."""
    def look() -> List[Process]:
        return [Process(pid, _program(pid)) for pid in pids()]
    if sets_up_packages(look()):
        return PACKAGES
    # apt stands still for the second look: it could begin right after the first.
    # It is ended while it stands still.
    found = look()
    _signal(found, signal.SIGSTOP)
    if sets_up_packages(look()):
        _signal(found, signal.SIGCONT)
        return PACKAGES
    if not take_turn(turn):
        _signal(found, signal.SIGCONT)
        return FILES
    try:
        end()
    finally:
        _signal(found, signal.SIGCONT)      # one that is not of this install goes on
    return ""
