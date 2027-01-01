"""Facts about this server for the admin console.

Everything here only reads, except set_reboot_reason. Paths are module
constants, so tests can point them at a pretend server.
"""
import glob
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime

from utils import grub_iommu

SYS_IOMMU = "/sys/class/iommu"
PROC_CMDLINE = "/proc/cmdline"
PROC_CPUINFO = "/proc/cpuinfo"
PROC_MOUNTS = "/proc/mounts"
PROC_MODULES = "/proc/modules"
LIB_MODULES = "/lib/modules"
REBOOT_MARKER = "/run/netgen-reboot-required"
VENDOR_DPDK = "/opt/mellanox/dpdk"
DEFAULT_DOCKER_ROOT = "/var/lib/docker"

DISK_WARN_PERCENT = 15
DISK_BAD_PERCENT = 10
DISK_BAD_MB = 1024

# A service that started again within this time is not settled yet.
RESTARTING_SECONDS = 3600


def _read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _iso(timestamp):
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(
        timespec="seconds")


# ─── Slow checks ─────────────────────────────────────────────────────

class Checks:
    """Runs checks side by side, each with its own time limit.

    A check that hangs keeps its one thread. It is not started again and
    nobody waits for it a second time; its last answer is used while that
    is not too old.
    """
    KEEP_SECONDS = 600
    SLOW_WAIT = 0.3     # for a check that was too slow last time

    class _Run:
        def __init__(self):
            self.started, self.done = time.monotonic(), threading.Event()
            self.value = None

    def __init__(self):
        self._lock = threading.Lock()
        self._running = {}
        self._kept = {}     # name -> (when, how long it took, value)

    def _work(self, name, function, run):
        try:
            run.value = function()
            now = time.monotonic()
            self._kept[name] = (now, now - run.started, run.value)
        except Exception as exc:
            logging.warning(f"[ADMIN HEALTH] check {name}: {exc!r}")
        finally:
            with self._lock:
                self._running.pop(name, None)
            run.done.set()

    def run(self, checks):
        """({name: value}, {name: seconds}) for {name: (function, limit)}.

        A value is None when the check failed. The second dict names the
        checks that did not answer in time, with how long they run by now.
        """
        waits = {}
        with self._lock:
            for name, (function, limit) in checks.items():
                run = self._running.get(name)
                if run is None:
                    run = self._running[name] = self._Run()
                    threading.Thread(target=self._work, daemon=True,
                                     name=f"check-{name}",
                                     args=(name, function, run)).start()
                    kept = self._kept.get(name)
                    if kept and kept[1] > limit:
                        limit = self.SLOW_WAIT
                waits[name] = (run, run.started + limit)
        values, late = {}, {}
        for name, (run, until) in waits.items():
            now = time.monotonic()
            if run.done.wait(max(0.0, until - now)):
                values[name] = run.value
                continue
            now = time.monotonic()
            late[name] = now - run.started
            kept = self._kept.get(name)
            fresh = kept and now - kept[0] < self.KEEP_SECONDS
            values[name] = kept[2] if fresh else None
        return values, late


# ─── IOMMU ───────────────────────────────────────────────────────────

def cpu_vendor():
    """"amd", "intel", or None when the processor is something else."""
    vendors = set(re.findall(r"^vendor_id\s*:\s*(\S+)", _read(PROC_CPUINFO),
                             re.MULTILINE))
    if vendors & {"AuthenticAMD", "HygonGenuine"}:
        return "amd"
    return "intel" if "GenuineIntel" in vendors else None


def boot_options():
    """What the running kernel was started with."""
    return _read(PROC_CMDLINE).split()


IOMMU_OFF_IN_BIOS = ("IOMMU is asked for at boot, but it is not on. Turn on "
                     "VT-d or AMD-Vi in the BIOS.")


def iommu_state():
    """{"enabled", "requested", "details", "cmdline_excerpt"}.

    The kernel lists the IOMMUs that it uses. The boot options only say
    what was asked for: AMD servers have it on without any option, and an
    option does nothing while the BIOS has it off.
    """
    cmdline = _read(PROC_CMDLINE).strip()
    asked = any(grub_iommu.in_effect(cmdline.split(), f"{cpu}_iommu=on")
                for cpu in ("intel", "amd"))
    try:
        enabled = bool(os.listdir(SYS_IOMMU))
    except OSError:
        enabled = False
    if enabled:
        name = {"intel": "Intel ", "amd": "AMD "}.get(cpu_vendor(), "")
        details = f"{name}IOMMU enabled"
        if re.search(r"\biommu=pt\b", cmdline):
            details += " (passthrough mode)"
    elif asked:
        details = IOMMU_OFF_IN_BIOS
    else:
        details = "IOMMU not enabled in kernel (required for vfio-pci)"
    return {"enabled": enabled, "requested": asked, "details": details,
            "cmdline_excerpt": cmdline[:200]}


# ─── Reboot marker (install_dpdk.sh writes the same file) ────────────

def reboot_reasons():
    """Why the server needs a reboot; None when it needs none."""
    for path in (REBOOT_MARKER, "/var" + REBOOT_MARKER):
        if os.path.isfile(path):
            return re.findall(r"^\s*#   - (.*\S)", _read(path), re.MULTILINE)
    return None


def set_reboot_reason(about, reason=""):
    """Ask for a reboot, or with no `reason` take the request back.

    Reasons that begin with `about` are replaced: only the last change
    counts, also when the DPDK install wrote the one before it. The file
    is in /run, so the reboot removes it.
    """
    old = reboot_reasons()
    reasons = [r for r in old or [] if not r.startswith(about)]
    if not reason and reasons == (old or []):
        return
    if reason:
        reasons.append(reason)
    try:
        if not reasons:
            for path in (REBOOT_MARKER, "/var" + REBOOT_MARKER):
                if os.path.isfile(path):
                    os.remove(path)
            return
        with open(REBOOT_MARKER, "w", encoding="utf-8") as f:
            f.write("# Marker written by netgen\n"
                    "# Reboot is required for these changes to take effect:\n")
            f.writelines(f"#   - {r}\n" for r in reasons)
    except OSError as exc:
        logging.warning(f"[REBOOT MARKER] not written: {exc}")


# ─── Disks ───────────────────────────────────────────────────────────

def _disk_of(path):
    """(disk, mount point) of `path`, or of the nearest folder above it
    that exists."""
    path = os.path.realpath(path)
    while not os.path.exists(path) and path != "/":
        path = os.path.dirname(path)
    number = os.stat(path).st_dev
    while path != "/" and os.stat(os.path.dirname(path)).st_dev == number:
        path = os.path.dirname(path)
    # Two folders of one btrfs disk have different numbers.
    for line in _read(PROC_MOUNTS).splitlines():
        device, _, rest = line.partition(" ")
        if rest.split(" ")[0] == path and device.startswith("/dev/"):
            return device, path
    return number, path


def _disk_level(free_mb, free_percent):
    if free_percent < DISK_BAD_PERCENT:
        return "bad"
    if free_mb < DISK_BAD_MB:
        # A /tmp of 1 GB that is almost empty is small, not full.
        return "bad" if free_percent <= 50 else "warn"
    return "warn" if free_percent < DISK_WARN_PERCENT else "ok"


def file_behind(path):
    """The file that holds the disk of `path`, for example a /tmp of its own
    in /data2/tmp.img. None for a disk that is no file."""
    try:
        dev = os.stat(path).st_dev
        with open(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}/loop/backing_file") as f:
            return f.read().strip() or None
    except OSError:
        return None


def disks(places):
    """One entry for each disk that has one of `places`, [(what is there,
    path), ...]."""
    found = {}
    for what, path in places:
        try:
            disk, mount = _disk_of(path)
        except OSError:
            continue
        entry = found.setdefault(disk, {"path": mount, "holds": []})
        if len(mount) < len(entry["path"]):
            entry["path"] = mount
        if what not in entry["holds"]:
            entry["holds"].append(what)
    out = []
    for entry in found.values():
        try:
            space = shutil.disk_usage(entry["path"])
        except OSError:
            continue
        if not space.total:
            continue
        free_mb = space.free // (1024 * 1024)
        # What the system keeps back is not free, and not used either.
        percent = round(100.0 * space.free / space.total, 1)
        out.append({
            "name": ("Main disk" if entry["path"] == "/"
                     else " and ".join(entry["holds"])),
            "path": entry["path"],
            "free_mb": free_mb,
            "total_mb": space.total // (1024 * 1024),
            "free_percent": percent,
            "level": _disk_level(free_mb, percent),
        })
        file = file_behind(entry["path"])
        if file:
            out[-1]["file"] = file
    return out


# ─── Docker and its services ─────────────────────────────────────────

def service_states(names, clock=time.monotonic, now=time.time):
    """{name: {"active", "restarts", "since", "restarting"}} from systemd;
    None for a service that it does not know."""
    out = dict.fromkeys(names)
    try:
        result = subprocess.run(
            ["systemctl", "show", *names,
             "--property=Id,LoadState,ActiveState,NRestarts,"
             "ActiveEnterTimestampMonotonic,InactiveExitTimestampMonotonic"],
            capture_output=True, text=True, timeout=2)
    except FileNotFoundError:
        return out      # a server without systemd
    for block in (result.stdout or "").strip().split("\n\n"):
        values = dict(line.split("=", 1) for line in block.splitlines()
                      if "=" in line)
        name = values.get("Id", "").removesuffix(".service")
        if name not in out or values.get("LoadState") != "loaded":
            continue
        # Microseconds since the server started; 0 for "never".
        started = max(int(values.get(key) or 0) for key in (
            "ActiveEnterTimestampMonotonic", "InactiveExitTimestampMonotonic"))
        age = max(0.0, clock() - started / 1e6) if started else None
        restarts = int(values.get("NRestarts") or 0)
        out[name] = {
            "active": values.get("ActiveState") == "active",
            "restarts": restarts,
            "since": "" if age is None else _iso(now() - age),
            "restarting": bool(restarts and age is not None
                               and age < RESTARTING_SECONDS),
        }
    return out


def with_restart_notes(engine, late=None, kubernetes=False):
    """`engine`, with what the restarts of its services mean at this moment:
    "affects_devices", and "note" in words ("" without restarts).

    Restarts that nobody can notice are no fault of the protocol engine: on
    a server that also runs Kubernetes, containerd can restart all day while
    no device uses it. Containers that run already are not stopped by that.
    `late`: seconds that Docker has not answered for, or None.
    """
    answers = engine["docker_ok"] and (late or 0) <= 30
    unused = answers and engine["containers"]["running"] == 0
    out = dict(engine)
    for key, meaning in (
            ("containerd", "Devices keep running, but starting or changing "
                           "one can fail at that moment. Try it again then."),
            ("docker_service", "Devices can stop or lose their sessions.")):
        service = out.get(key)
        if not service:
            continue
        note = ""
        if service["restarting"]:
            note = ("No device uses it now, so nothing is affected." if unused
                    else meaning if answers
                    else "Docker may not answer while it restarts.")
            if kubernetes and key == "containerd":
                note += " Kubernetes on this server can cause the restarts."
        out[key] = {**service, "note": note,
                    "affects_devices": bool(note) and not unused}
    return out


def _docker_client():
    import docker
    return docker.from_env(timeout=2)


# Asked for once: it does not change while Docker runs, and the question
# makes Docker look at everything it has.
_docker_root = None


def docker_root():
    return _docker_root or DEFAULT_DOCKER_ROOT


def _why_no_docker(exc):
    """One sentence. Docker's library puts Python's own words in its text:
    ('Connection aborted.', FileNotFoundError(2, 'No such file or directory'))
    """
    text = str(exc)
    if "FileNotFoundError" in text or "No such file" in text:
        return ("Its service is not running." if shutil.which("docker")
                else "It is not installed on this server.")
    if "ConnectionRefusedError" in text:
        return "Its service is not running."
    if "PermissionError" in text or "Permission denied" in text:
        return "netgen has no permission to use it."
    return (text.splitlines() or ["no answer"])[0][:200]


def engine_state():
    """Docker, the FRR image and netgen's containers.

    "docker_ok" is true only when Docker answered every question. A fault
    in its containers can leave it telling its version and nothing else.
    """
    out = no_engine("")
    client = None
    try:
        client = _docker_client()
        out["docker_version"] = str(client.version().get("Version") or "")
        out["containers"] = _netgen_containers(client)
        out["frr_image"] = _frr_image(client)
        out["docker_ok"] = True
        _ask_docker_root(client)
    except Exception as exc:
        out["docker_error"] = _why_no_docker(exc)
    finally:
        try:
            client.close()
        except Exception:
            pass
    return out


def no_engine(error):
    """The answer while Docker gives none. None means "not known"."""
    return {"docker_ok": False, "docker_version": "", "docker_error": error,
            "frr_image": {"present": None, "created": ""},
            "containers": {"running": None, "stopped": None}}


def _netgen_containers(client):
    from utils import frr_docker
    counts = {"running": 0, "stopped": 0}
    # One request, however many containers there are.
    for container in client.api.containers(all=True):
        names = [n.lstrip("/") for n in container.get("Names") or []]
        if any(n.startswith(frr_docker._MANAGED_CONTAINER_PREFIXES)
               for n in names):
            running = container.get("State") == "running"
            counts["running" if running else "stopped"] += 1
    return counts


def _frr_image(client):
    from utils import frr_docker
    chosen = (os.environ.get("NETGEN_FRR_IMAGE")
              or os.environ.get("OSTG_FRR_IMAGE") or "").strip()
    for name in ([chosen] if chosen else [
            frr_docker._FRR_IMAGE_TAG, frr_docker._FRR_LEGACY_IMAGE_TAG]):
        images = client.api.images(name=name)
        if images:
            try:
                created = _iso(images[0]["Created"] or None)
            except (KeyError, TypeError, ValueError, OSError, OverflowError):
                created = ""    # the image is there, whatever its date
            return {"present": True, "created": created}
    return {"present": False, "created": ""}


def _ask_docker_root(client):
    global _docker_root
    if _docker_root is None:
        try:
            _docker_root = (client.info().get("DockerRootDir")
                            or DEFAULT_DOCKER_ROOT)
        except Exception as exc:
            # Only the check of its disk needs it. Devices do not.
            logging.info(f"[ADMIN HEALTH] folder of Docker not known: {exc}")


# ─── DPDK ────────────────────────────────────────────────────────────

def vendor_dpdk():
    """The DPDK of NVIDIA DOCA, or None. netgen does not use it."""
    for path in sorted(glob.glob(f"{VENDOR_DPDK}/lib*/**/libdpdk.pc",
                                 recursive=True)):
        version = re.search(r"^Version:\s*(\S+)", _read(path), re.MULTILINE)
        if version:
            return {"version": version.group(1), "path": VENDOR_DPDK}
    return None


def dpdk_next_step(health, vendor_copy):
    """(ready, what to do next). Ready: DPDK streams can start."""
    if not health["dpdk"].get("installed"):
        if vendor_copy:
            return False, (
                f"This server has DPDK {vendor_copy['version']} from NVIDIA "
                f"({vendor_copy['path']}), but netgen can't use it: it needs "
                f"its own copy. Install DPDK; both can stay.")
        return False, "Install DPDK."
    if not health["tx_worker"].get("present"):
        return False, ("The netgen program for DPDK is missing. Run Install "
                       "DPDK again.")
    pages = health["hugepages"]
    memory = any((pages.get("per_size")
                  or {"": pages.get("total")}).values())
    if memory and pages.get("mounted"):
        return True, ""
    if not memory and pages.get("saved") and health.get("reboot_needed"):
        # Only a saved number comes back by itself at the next start.
        return False, "Reboot the server to finish the setup."
    if not pages.get("mounted"):
        return False, "Set aside memory (hugepages). It is not mounted."
    return False, "Set aside memory (hugepages)."


def loaded_modules(names):
    """{name: whether the kernel has it now}, loaded or built in.

    Read from files: modinfo and lsmod would start two programs for each
    name, each time a client asks.
    """
    here = {line.split(" ")[0] for line in _read(PROC_MODULES).splitlines()}
    built_in = _read(f"{LIB_MODULES}/{os.uname().release}/modules.builtin")
    here |= {os.path.basename(line).removesuffix(".ko")
             for line in built_in.splitlines()}
    here = {name.replace("-", "_") for name in here}
    return {name: name.replace("-", "_") in here for name in names}


# ─── Build ───────────────────────────────────────────────────────────

def build_stamp(program_dir):
    """{"commit", "date"} of the running program, or None for a package
    without this information."""
    if os.path.exists(os.path.join(program_dir, ".git")):
        result = subprocess.run(
            ["git", "-C", program_dir, "log", "-1", "--format=%h %cI"],
            capture_output=True, text=True, timeout=2)
        commit, _, date = result.stdout.strip().partition(" ")
        return {"commit": commit, "date": date} if commit else None
    # setup.py puts this into the package.
    text = _read(os.path.join(program_dir, "utils", "build_stamp.json"))
    stamp = json.loads(text) if text else {}
    commit = str(stamp.get("commit") or "")
    return ({"commit": commit, "date": str(stamp.get("date") or "")}
            if commit else None)


# ─── What is wrong ───────────────────────────────────────────────────

def _size(mb):
    return f"{mb / 1024:,.0f} GB" if mb >= 10 * 1024 else (
        f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb} MB")


def _times(number):
    return "once" if number == 1 else f"{number} times"


def _engine_problems(engine, late):
    """`late`: seconds that Docker has not answered for, or None."""
    if late is not None and (late > 30 or not engine["docker_ok"]):
        yield ("bad" if late > 30 else "warn"), (
            "Docker does not answer. Devices may not start.")
    elif not engine["docker_ok"] and engine["docker_version"]:
        yield "bad", ("Docker runs, but it does not answer all questions. "
                      "Devices may not start.")
    elif not engine["docker_ok"]:
        yield "bad", "Docker is not running or can't be reached. Devices " \
                     "can't start."
    elif not engine["frr_image"]["present"]:
        yield "warn", ("The FRR image is missing. The first device that "
                       "starts makes it, which takes a few minutes and may "
                       "need internet access.")
    for key, name in (("containerd", "containerd, which Docker needs,"),
                      ("docker_service", "Docker")):
        service = engine.get(key)
        if service and service["affects_devices"]:
            yield "warn", (f"{name} restarted by itself "
                           f"{_times(service['restarts'])}, last within the "
                           f"past hour. {service['note']}")


def _dpdk_problems(health):
    dpdk = health.get("dpdk") or {}
    if not dpdk.get("installed"):
        return
    if not dpdk.get("ready"):
        yield "warn", ("DPDK is installed but not ready. "
                       + dpdk.get("next_step", "")).strip()
    iommu = health.get("iommu") or {}
    if iommu.get("requested") and not iommu.get("enabled"):
        yield "warn", (f"{IOMMU_OFF_IN_BIOS} Until then DPDK may not work "
                       f"with cards that are not from NVIDIA.")
    if dpdk.get("version_mismatch"):
        yield "warn", (f"DPDK {dpdk.get('version')} is installed, but netgen "
                       f"is made for {dpdk.get('target_version')}. If DPDK "
                       f"streams do not start, run Install DPDK again.")
    if dpdk.get("old_programs"):
        yield "warn", ("The DPDK programs of netgen on this server are from an "
                       "older version. DPDK streams run, but some faults of that "
                       "version stay. Rebuild DPDK.")


# Linux drivers of network cards that can do RDMA. A card is known by them
# also while the RDMA modules are not loaded; with these the kernel lists it
# in /sys/class/infiniband.
_RDMA_DRIVERS = {"mlx5_core", "mlx4_core", "bnxt_en", "ice", "cxgb4", "qede",
                 "hns3", "ionic", "efa", "mana"}


def can_do_rdma(cards, hca_count=0):
    """Has the server a card for RDMA? ``cards``: (PCI class, driver) each."""
    return bool(hca_count) or any(
        str(kind or "").startswith("0207") or driver in _RDMA_DRIVERS
        for kind, driver in cards)


def _rdma_problems(rdma):
    if rdma.get("install_problem"):
        yield "warn", rdma["install_problem"]
    # Without a card for it RDMA is not used, whatever is installed.
    if not rdma.get("perftest_installed") or not rdma.get("usable", True):
        return
    missing = [name for name, loaded in
               (rdma.get("modules_loaded") or {}).items() if loaded is False]
    if missing:
        yield "warn", ("The RDMA tools are installed, but these kernel "
                       f"modules are not loaded: {', '.join(missing)}.")
    # A port without a cable is no problem of the server: the card shows it.


def _server_problems(health):
    if health.get("reboot_needed"):
        why = "; ".join(health.get("reboot_reasons") or [])
        yield "warn", "The server needs a reboot" + (
            f": {why}." if why else ".")
    if health.get("netgen_restart_pending"):
        yield "warn", (f"netgen {health.get('netgen_version')} is installed, "
                       f"but {health.get('netgen_running_version')} still "
                       f"runs. Restart netgen.")


def problems(health, late=None, more=()):
    """[{"level", "text", "card"}], the bad ones first. `more` has ready
    (level, card, text) entries."""
    late = late or {}
    found = [{"level": level, "text": text, "card": card}
             for level, card, text in more]
    for card, entries in (
            ("engine", _engine_problems(health["engine"], late.get("engine"))),
            ("disk", ((d["level"], f"{d['name']}: only {_size(d['free_mb'])} "
                                   f"of {_size(d['total_mb'])} free "
                                   f"({d['free_percent']:.0f} %).")
                      for d in health.get("disks") or []
                      if d["level"] != "ok")),
            ("dpdk", _dpdk_problems(health)),
            ("rdma", _rdma_problems(health.get("rdma") or {})),
            ("server", _server_problems(health))):
        found.extend({"level": level, "text": text, "card": card}
                     for level, text in entries)
    found.sort(key=lambda problem: problem["level"] != "bad")
    return found


def summary(found):
    """One line about the whole server."""
    if not found:
        return {"level": "ok", "text": "Ready. No problems found."}
    level = found[0]["level"]
    text = (("Not ready. " if level == "bad" else "Ready, but: ")
            + found[0]["text"])
    more = len(found) - 1
    if more:
        text += f" And {more} more."
    return {"level": level, "text": text}
