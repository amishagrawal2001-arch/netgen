"""The disks of this server, for the console: what fills one, and a main disk
that gets bigger.

largest_start() only looks. grow_start() changes the server for good: it takes
space that the main disk does not use yet, or a whole empty drive. A drive that
has anything on it is never offered, and the script looks once more itself.
"""
from __future__ import annotations

import collections
import functools
import glob
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from utils import systemd_scope

logger = logging.getLogger(__name__)

PROC_MOUNTS = "/proc/mounts"
INITRAMFS = "/etc/initramfs-tools"
LVM_DEVICES = "/etc/lvm/devices/system.devices"
SYS = "/sys"
BOOT = "/boot"
MB = 1024 * 1024


class Wrong(ValueError):
    """What the user has to read"""


def _unescape(path: str) -> str:
    """A path of /proc/mounts: a space in it is \\040 there"""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), path)


def _mounts() -> List[List[str]]:
    """[[device, folder, type, options], ...]"""
    with open(PROC_MOUNTS, encoding="utf-8", errors="replace") as file:
        rows = [line.split() for line in file]
    return [[row[0], _unescape(row[1]), *row[2:4]] for row in rows if len(row) >= 4]


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# ─── What fills a disk ───────────────────────────────────────────────

LARGEST_LIMIT = 900         # seconds
SMALLEST_MB = 512
MOST = 12

# What a folder is for, and whether it is shown as one
_KNOWN = {
    "/var/lib/docker": ("Images and containers of Docker. Use docker, not rm.", True),
    "/var/lib/containerd": ("Images and containers. Use its own tools, not rm.", True),
    "/var/lib/rancher": ("Kubernetes (k3s or RKE2). Use its own tools, not rm.", True),
    "/var/lib/kubelet": ("Kubernetes. Use its own tools, not rm.", True),
    "/var/lib/snapd": ("Programs installed with snap.", True),
    "/var/log/journal": ("The log of the system. journalctl --vacuum-size=1G makes it small.", True),
    "/usr/share/ollama": ("Language models of Ollama, see Netgen AI on this page.", True),
    "/opt/netgen-server": ("netgen itself.", True),
    "/usr": ("Programs of the system.", False),
    "/snap": ("Programs installed with snap.", True),
    "/swap.img": ("Swap file: memory of the system. Don't delete it.", True),
    "/swapfile": ("Swap file: memory of the system. Don't delete it.", True),
}


def _known(path: str) -> tuple:
    for folder in sorted(_KNOWN, key=len, reverse=True):
        if path == folder or path.startswith(folder + "/"):
            return _KNOWN[folder]
    return "", False


def pick_largest(sizes: Dict[str, int], top: str, is_folder: Callable[[str], bool] = os.path.isdir,
                 most: int = MOST) -> List[str]:
    """Those of `sizes`, {path: kB}, that say best what fills `top`. /root says
    little when one folder in it has it all, and 25 alike ones say less than
    the folder that they are in."""
    inside: Dict[str, List[str]] = {}
    for path in sizes:
        if path != top:
            inside.setdefault(os.path.dirname(path), []).append(path)

    def opens(path: str) -> bool:
        parts = inside.get(path) or []
        if not parts or _known(path)[1]:
            return False
        biggest = max(parts, key=sizes.__getitem__)
        return (sum(sizes[p] for p in parts) >= .7 * sizes[path]
                and sizes[biggest] >= (.25 if is_folder(biggest) else .6) * sizes[path])

    shown = list(inside.get(top) or [])
    while len(shown) < most:
        path = max((p for p in shown if opens(p) and len(shown) - 1 + len(inside[p]) <= most),
                   key=sizes.__getitem__, default=None)
        if path is None:
            break
        shown.remove(path)
        shown += inside[path]
    return sorted(shown, key=lambda p: (-sizes[p], p))[:most]


_largest_lock = threading.Lock()
_largest: Dict[str, Any] = {"path": "", "running": False, "folders": [], "error": "", "when": ""}
_largest_process: Optional[subprocess.Popen] = None


def _du(top: str) -> List[str]:
    """Everything below `top` with SMALLEST_MB or more. What is mounted below it
    is left out: it is another disk, or the same folder a second time."""
    below = [folder for _device, folder, *_ in _mounts()
             if folder != top and folder.startswith(top.rstrip("/") + "/")]
    quiet = [*(["nice", "-n", "19"] if shutil.which("nice") else []),
             *(["ionice", "-c", "3"] if shutil.which("ionice") else [])]
    return [*quiet, "du", "--one-file-system", "--all", "--null", "--block-size=1K",
            f"--threshold={SMALLEST_MB}M",
            *("--exclude=" + re.sub(r"([\\*?\[\]])", r"\\\1", folder) for folder in below), "--", top]


def largest_state() -> Dict[str, Any]:
    state = {key: value for key, value in _largest.items() if key != "_since"}
    if state["running"]:
        state["seconds"] = int(time.monotonic() - _largest["_since"])
    return state


def largest_start(path: str) -> Dict[str, Any]:
    """Looks in a thread; see largest_state()."""
    global _largest_process
    if path not in {folder for _device, folder, *_ in _mounts()}:
        raise Wrong("There is no disk at this folder.")
    with _largest_lock:
        if _largest["running"]:
            if _largest["path"] == path:
                return largest_state()
            raise Wrong(f"It still looks at {_largest['path']}. Wait, or stop that first.")
        process = subprocess.Popen(_du(path), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
        _largest_process = process
        _largest.update(path=path, running=True, folders=[], error="", when="", hidden_mb=0,
                        stopped=False, _since=time.monotonic())
    threading.Thread(target=_largest_read, args=(process, path), daemon=True, name="largest-folders").start()
    return largest_state()


def largest_stop() -> Dict[str, Any]:
    with _largest_lock:
        if _largest["running"]:
            _largest["stopped"] = True
            _kill(_largest_process)
    return largest_state()


def _kill(process: Optional[subprocess.Popen]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (AttributeError, OSError):
        pass


def _largest_read(process: subprocess.Popen, top: str) -> None:
    found: Dict[str, Any] = {}
    try:
        try:
            out, _ = process.communicate(timeout=LARGEST_LIMIT)
        except subprocess.TimeoutExpired:
            _kill(process)
            found["error"] = (f"It was not done after {LARGEST_LIMIT // 60} minutes, so it was stopped. "
                              f"The disk is slow, or has very many files.")
            return
        if _largest["stopped"]:
            return
        sizes = {}
        for line in out.decode("utf-8", "replace").split("\0"):
            size, _, path = line.partition("\t")
            if path and size.isdigit():
                sizes[path] = int(size)
        # It ends with an error when a file went away meanwhile: that is no fault.
        if process.returncode and not sizes:
            used = shutil.disk_usage(top).used
            if used > SMALLEST_MB * MB:
                found["error"] = "The folders could not be read."
                return
        found["folders"] = [{"path": path, "size_mb": sizes[path] // 1024, "folder": os.path.isdir(path),
                             "note": _known(path)[0]} for path in pick_largest(sizes, top)]
        # Deleted files that a program has open, or files below a folder that has another disk now
        hidden = shutil.disk_usage(top).used // MB - sizes.get(top, 0) // 1024
        found["hidden_mb"] = hidden if sizes.get(top) and hidden > max(5 * 1024, sizes[top] // 1024 // 20) else 0
    except Exception as exc:  # noqa: BLE001
        logger.exception("[DISKS] the largest folders of %s", top)
        found["error"] = f"That did not work: {exc}"
    finally:
        _largest.update(found, running=False, when=_now())


# ─── A bigger main disk ──────────────────────────────────────────────

GROW_LOG = "/run/netgen_main_disk.log"      # gone after a restart of the server
GROW_UNIT = "netgen-main-disk"
SMALLEST_DRIVE = 10 * 1000 ** 3
# Not over a network, not USB: without it the server would not start
_LOCAL = {"", "sata", "ata", "sas", "nvme", "pcie", "spi", "scsi", "virtio", "mmc"}

# No ${...} in it: systemd would put values of its own there.
_GROW = r"""
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
vg=$1 lv=$2 device=$3 fs=$4 drive=$5 more=$6
exec >>"$7" 2>&1    # a file: nothing here fails when netgen ends meanwhile
fail() { echo "REASON: $*"; exit 1; }
give_back() {   # only while nothing of the main disk is on it
  [ "$(pvs --noheadings --nosuffix --units b -o pv_used "$drive" | tr -d ' ')" = 0 ] || return
  vgreduce "$vg" "$drive"; pvremove "$drive"
}
if [ -n "$drive" ]; then
  found=$(wipefs --no-act "$drive") || fail "$drive could not be read. Nothing was changed."
  [ -z "$found" ] || fail "$drive is not empty any more. Nothing was changed."
  # Never with --yes: it asks when it finds something, and here nobody answers.
  pvcreate "$drive" </dev/null || fail "$drive could not be prepared. The main disk is as it was."
  vgextend "$vg" "$drive" </dev/null || { pvremove "$drive"; fail "$drive could not be added. The main disk is as it was."; }
  lvextend -l +100%PVS "$vg/$lv" "$drive" </dev/null || { give_back; fail "The main disk could not be made bigger. It is as it was."; }
elif [ -n "$more" ]; then
  lvextend $more "$vg/$lv" </dev/null || fail "The main disk could not be made bigger. It is as it was."
fi
case $fs in
  ext?) resize2fs "$device" ;;
  xfs) xfs_growfs / ;;
  *) false ;;
esac || fail "The main disk has the new space, but its file system does not use it yet. Nothing is lost: take the unused space to try that again."
echo DONE
"""


def _ask(*command: str, limit: int = 15) -> str:
    return subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=limit,
                          check=True, stdin=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"}).stdout


def _report(command: str, what: str, *of: str) -> List[Dict[str, str]]:
    """The rows of pvs, vgs or lvs"""
    said = json.loads(_ask(command, "--reportformat", "json", "--units", "b", "--nosuffix", "-o", what, *of))
    return said["report"][0][command[:-1]]


def _yes(value: Any) -> bool:
    return value in (True, 1, "1")


def _drive_id(node: Dict[str, Any]) -> str:
    """The same name can be another drive after a restart."""
    return f"{node['name']}:{node.get('size')}:{(node.get('serial') or '').strip()}"


def _with_all_below(node: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [node, *(one for child in node.get("children") or [] for one in _with_all_below(child))]


def _ways_to(name: str) -> List[str]:
    """Its folders in /sys. An NVMe drive that could have several cards is
    below none of them, only its "device" names them."""
    here = os.path.join(SYS, "block", name)
    return [here, os.path.join(here, "device"), *glob.glob(os.path.join(here, "device", "nvme*"))]


def _transports(name: str) -> set:
    """"pcie" or "tcp" for an NVMe drive, none for the others"""
    found = set()
    for folder in _ways_to(name):
        try:
            with open(os.path.join(folder, "transport"), encoding="utf-8") as file:
                found.add(file.read().strip())
        except OSError:
            pass
    return found


def _is_blank(path: str, size: int) -> bool:
    """Only zeros at its start, at its end and in 256 places between. O_EXCL: it
    fails when something in the system has the drive, like RAID or a pool."""
    step, piece = max(MB, size // 256), 64 * 1024
    places = [*range(0, 4 * MB, MB), *range(0, size - MB, step), *range(max(0, size - 4 * MB), size, MB)]
    drive = os.open(path, os.O_RDONLY | getattr(os, "O_EXCL", 0))
    try:
        for place in sorted(set(places)):
            length = MB if place < 4 * MB or place >= size - 4 * MB else piece
            if os.pread(drive, length, place // 4096 * 4096).strip(b"\0"):
                return False
    finally:
        os.close(drive)
    return True


def _why_not(node: Dict[str, Any], sectors: set, twice: set) -> str:
    """Why this drive is no part of the main disk, "" when it can be one"""
    below = _with_all_below(node)
    mounted = [one["mountpoint"] for one in below if one.get("mountpoint")]
    if mounted:
        return f"In use: {', '.join(mounted)}."
    if len(below) > 1:
        kinds = sorted({one["fstype"] for one in below[1:] if one.get("fstype")})
        what = "partitions" if all(one.get("type") == "part" for one in below[1:]) else "RAID, LVM or partitions"
        return f"It has {what}" + (f" ({', '.join(kinds)})" if kinds else "") + ", so there can be files on it."
    if node.get("fstype"):
        return f"It is not empty: {node['fstype']}."
    if _yes(node.get("ro")):
        return "It can only be read."
    if _yes(node.get("rm")) or not {node.get("tran") or "", *_transports(node["name"])} <= _LOCAL:
        return "It can be unplugged, or comes over a network. The server would not start without it."
    if node.get("serial") in twice:
        return "It is there more than once, with the same serial number: two cables lead to it (multipath)."
    size = int(node.get("size") or 0)
    if size < SMALLEST_DRIVE:
        return "It is too small."
    if sectors and int(node.get("log-sec") or 512) not in sectors:
        return "Its blocks have another size than those of the main disk, so they can't be joined."
    try:
        found = _ask("wipefs", "--no-act", node["path"]).strip()
        if found:
            return "It is not empty: it has a partition table or a file system."
        if not _is_blank(node["path"], size):
            return "There is data on it, without a file system. If nobody needs it, erase all of the drive first."
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("[DISKS] %s: %s", node["path"], exc)
        return "Another part of the system uses it, or it can't be read."
    return ""


def _only_some_drivers() -> bool:
    """initramfs-tools can be set to take the drivers of today's drives only"""
    said = ""
    for path in [os.path.join(INITRAMFS, "initramfs.conf"), *sorted(glob.glob(os.path.join(INITRAMFS, "conf.d", "*")))]:
        try:
            with open(path, encoding="utf-8", errors="replace") as file:
                said += file.read() + "\n"
        except OSError:
            pass
    return (re.findall(r"^\s*MODULES=\"?(\w+)", said, re.M) or ["most"])[-1] != "most"


def _drivers(name: str) -> Optional[set]:
    """The modules that the kernel has to load for this drive, None when its
    drivers are not known. What is built into the kernel has no "initstate"."""
    found, any_ = set(), False
    top = os.path.realpath(SYS)
    for folder in map(os.path.realpath, _ways_to(name)):
        while folder.startswith(top + os.sep):
            any_ = any_ or os.path.exists(os.path.join(folder, "driver"))
            path = os.path.realpath(os.path.join(folder, "driver", "module"))
            if os.path.exists(os.path.join(path, "initstate")):
                found.add(os.path.basename(path).replace("-", "_"))
            folder = os.path.dirname(folder)
    return found if any_ else None


def _drivers_at_start() -> Optional[set]:
    """Those in the files that the server starts with, None when they can't be
    read. It can be another kernel than the one that runs now."""
    files = {os.path.realpath(path) for path in (os.path.join(BOOT, "initrd.img"),
                                                 os.path.join(BOOT, "initrd.img-" + os.uname().release))
             if os.path.exists(path)}
    try:
        return set.intersection(*(_drivers_in(file, os.stat(file).st_mtime_ns) for file in files)) if files else None
    except LookupError:
        return None


@functools.lru_cache(8)
def _drivers_in(file: str, _changed: int) -> set:
    """Reading such a file takes up to 20 seconds."""
    for program in ("lsinitramfs", "lsinitrd"):
        try:
            names = re.findall(r"([\w-]+)\.ko\b", _ask(program, file, limit=60))
        except (OSError, subprocess.SubprocessError):
            continue
        if names:
            return {name.replace("-", "_") for name in names}
    raise LookupError(file)         # not kept, so it is tried again


def growth() -> Dict[str, Any]:
    """Whether and how the main disk can get bigger: {"can", "why", "size_mb",
    "unused_mb": what it can take at once, "drives": [{"id", "name", "path",
    "size_mb", "model", "why": "" when it can be taken}], "drives_why": why none
    can}. Changes nothing."""
    out: Dict[str, Any] = {"can": False, "why": "", "size_mb": shutil.disk_usage("/").total // MB,
                           "unused_mb": 0, "drives": [], "drives_why": ""}
    device, _folder, fs, _options = [row for row in _mounts() if row[1] == "/"][-1]
    nodes = json.loads(_ask(
        "lsblk", "--json", "--bytes", "--output",
        "NAME,PATH,TYPE,SIZE,FSTYPE,MOUNTPOINT,MODEL,SERIAL,RO,RM,TRAN,LOG-SEC"))["blockdevices"]
    main = [node for node in nodes if any(one["path"] == device for one in _with_all_below(node))]
    ours = next((one for node in main for one in _with_all_below(node) if one["path"] == device), {})
    sectors = {int(node.get("log-sec") or 512) for node in main}
    drives = [node for node in nodes if node not in main and node.get("type") == "disk"
              and re.match(r"(sd|nvme|vd|xvd|hd|mmcblk)", node["name"])]
    if ours.get("type") != "lvm":
        out["why"] = ("The main disk was not set up with LVM, and only then can it get space of another "
                      "drive. Move large folders to another disk instead.")
    elif not (fs.startswith("ext") or fs == "xfs"):
        out["why"] = f"The file system of the main disk ({fs}) is not one that netgen can make bigger."
    else:
        volume = _report("lvs", "lv_name,vg_name,lv_size,lv_layout,vg_free,vg_missing_pv_count", device)[0]
        if volume["lv_layout"] != "linear":
            out["why"] = f"The main disk is set up in a special way ({volume['lv_layout']}), which netgen leaves alone."
        elif int(volume["vg_missing_pv_count"] or 0):
            out["why"] = "A drive of the main disk is missing. Repair that first."
        else:
            # A resize that stopped half way: the volume is bigger than its file system.
            size, used = int(volume["lv_size"]), out["size_mb"] * MB
            left = size - used if size - used > max(2 * 1024 * MB, size * .03) else 0
            unused = (int(volume["vg_free"]) + left) // MB
            out.update(can=True, unused_mb=unused if unused >= 1024 else 0, _left_mb=left // MB,
                       _volume=[volume["vg_name"], volume["lv_name"], device, fs])
    if out["can"]:
        if any(one["type"] == "crypt" for node in main for one in _with_all_below(node)
               if device in {x["path"] for x in _with_all_below(one)}):
            out["drives_why"] = "The main disk is encrypted. Files on an added drive would not be."
        elif os.stat(BOOT).st_dev == os.stat("/").st_dev:
            out["drives_why"] = ("This server has no boot partition of its own (/boot). With a second drive in the "
                                 "main disk it might not start any more.")
        elif os.path.exists(LVM_DEVICES) or _only_some_drivers():
            out["drives_why"] = ("It is not certain that this server finds a second drive when it starts (its start "
                                 "files are made for today's drives only, or LVM has a list of allowed drives).")
    seen = collections.Counter(node.get("serial") for node in nodes if node.get("serial"))
    twice = {serial for serial, times in seen.items() if times > 1}
    with ThreadPoolExecutor(8) as several:      # a slow drive needs some seconds
        reasons = list(several.map(lambda node: _why_not(node, sectors, twice), drives))
    if out["can"] and "" in reasons:
        there = _drivers_at_start()
        for at, node in enumerate(drives):
            drivers = _drivers(node["name"])
            missing = (drivers or set()) - (there or set())
            if not reasons[at] and (missing or there is None or drivers is None):
                reasons[at] = ("It is empty, but the server might not find it when it starts"
                               + (f": its start files don't have the driver {', '.join(sorted(missing))}. Write them again "
                                  "(update-initramfs -u), then look again." if there and missing else "."))
    for node, why in zip(drives, reasons):
        out["drives"].append({
            "id": _drive_id(node), "name": node["name"], "path": node["path"],
            "size_mb": int(node.get("size") or 0) // MB, "model": (node.get("model") or "").strip(), "why": why})
    return out


_grow_lock = threading.Lock()
_grow_process: Optional[subprocess.Popen] = None


def _grows() -> bool:
    """Very large drives take minutes, and it goes on when netgen restarts."""
    if _grow_process is not None and _grow_process.poll() is None:
        return True
    try:
        said = subprocess.run(["systemctl", "is-active", GROW_UNIT + ".service"], capture_output=True,
                              text=True, timeout=5, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return said.strip() in ("active", "activating", "deactivating")


def grow_state() -> Dict[str, Any]:
    """The last change since the server started: {"running", "error", "drive",
    "before_mb", "after_mb", "started_at", "ended_at"}"""
    running = _grows()          # before the log is read, so that its end is there
    try:
        with open(GROW_LOG, encoding="utf-8", errors="replace") as file:
            head, *said = file.read().splitlines()
            ended = os.fstat(file.fileno()).st_mtime
        state = json.loads(head)
    except (OSError, ValueError):
        return {"running": running, "error": ""}
    state.update(running=running, error="", after_mb=shutil.disk_usage("/").total // MB)
    if running:
        return state
    state["ended_at"] = datetime.fromtimestamp(ended).astimezone().isoformat(timespec="seconds")
    if said[-1:] != ["DONE"]:
        why = [line[8:] for line in said if line.startswith("REASON: ")]
        detail = [line.strip() for line in said if line.strip() and not line.startswith("REASON: ")]
        state["error"] = " ".join([*(why or ["It stopped before its end."]),
                                   *([f"The system said: {detail[-1]}"] if detail else [])])
    return state


def grow_start(drive: str = "", confirm: str = "", size_mb: Optional[int] = None) -> Dict[str, Any]:
    """`drive`: the "id" of an empty drive, and `confirm` its name. Without one
    the main disk takes the space that is not used yet, or `size_mb` of it."""
    with _grow_lock:
        if _grows():
            raise Wrong("The main disk is getting bigger now. Wait until that has ended.")
        now = growth()
        if not now["can"]:
            raise Wrong(now["why"])
        taken: Dict[str, Any] = {}
        more = ""
        if drive:
            taken = next((one for one in now["drives"] if one["id"] == drive), {})
            if not taken:
                raise Wrong("This drive is not there any more. Look again.")
            why = now["drives_why"] or taken["why"]
            if why:
                raise Wrong(f"{taken['path']} can't be added. {why}")
            if confirm != taken["name"]:
                raise Wrong(f"Type {taken['name']} to confirm.")
        elif not now["unused_mb"]:
            raise Wrong("There is no unused space that the main disk could take.")
        else:
            size_mb = now["unused_mb"] if size_mb is None else size_mb
            if not 1024 <= size_mb <= now["unused_mb"]:
                raise Wrong(f"The main disk can take 1 GB to {now['unused_mb'] // 1024} GB more.")
            # What a change that stopped half way has left is the first to be used.
            fresh = size_mb - now["_left_mb"]
            if now["unused_mb"] - size_mb < 64:
                more = "-l +100%FREE" if now["unused_mb"] - now["_left_mb"] >= 64 else ""
            elif fresh > 0:
                more = f"-L +{fresh}m"
        _grow_now(now["_volume"], taken.get("path", ""), more, now["size_mb"])
    return grow_state()


def _grow_now(volume: List[str], drive: str, more: str, before_mb: int) -> None:
    global _grow_process
    with open(GROW_LOG, "w", encoding="utf-8") as file:
        file.write(json.dumps({"drive": drive, "before_mb": before_mb, "started_at": _now()}) + "\n")
    with open(GROW_LOG, "ab") as file:
        _grow_process = process = subprocess.Popen(
            [*systemd_scope.outside_of_the_service("netgen makes the main disk bigger", unit=GROW_UNIT),
             "bash", "-c", _GROW, "netgen-grow", *volume, drive, more, GROW_LOG],
            stdin=subprocess.DEVNULL, stdout=file, stderr=subprocess.STDOUT, start_new_session=True)

    def tell():
        process.wait()
        try:
            with open(GROW_LOG, encoding="utf-8", errors="replace") as file:
                logger.info("[DISKS] main disk, exit code %s\n%s", process.returncode, file.read())
        except OSError:
            pass
    threading.Thread(target=tell, daemon=True, name="grow-main-disk").start()
