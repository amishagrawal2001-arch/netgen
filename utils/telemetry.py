"""The collector on a netgen server.

Telegraf reads the switches, Prometheus stores what comes, together with the
numbers of netgen itself (utils/telemetry_metrics.py). Users query Prometheus
with their own client. One server collects for all others.

Both programs run as the user netgen-telemetry in services of their own, so
they go on while netgen restarts. This module writes their settings and says
how they are. The installer calls it as well:

    python -m utils.telemetry files        what to download, one line for each
    python -m utils.telemetry prepare      user, folders, settings, services
    python -m utils.telemetry start        starts both and waits for an answer
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import http.client
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from utils import telemetry_forward as forward, telemetry_gnmi as gnmi
from utils.telemetry_gnmi import Wrong

logger = logging.getLogger(__name__)

ROOT = ""                   # the tests work in a folder
PROGRAMS = "/opt/netgen-telemetry"
SETTINGS = "/etc/netgen-telemetry"
DATA = "/var/lib/netgen-telemetry"
BROUGHT = "/var/tmp/netgen-telemetry-files"     # by the client, for a server without internet
UNITS = "/etc/systemd/system"
USER = "netgen-telemetry"
COLLECTOR, DATABASE = "netgen-telegraf.service", "netgen-prometheus.service"
QUERY_USER = "netgen"

GB, MB = 1024 ** 3, 1024 ** 2
KEEP_FREE = 2 * GB          # of the disk
FULL = 500 * MB             # with less than this the database stops
KEEP_DAYS, KEEP_GB = 7, 10
PORT, INNER_PORT = 9090, 9273
SCRAPE = 5                  # seconds

# The versions that netgen is tested with, with the checksums of their files.
VERSIONS = {"telegraf": "1.41.0", "prometheus": "3.17.0"}
_TELEGRAF = "https://dl.influxdata.com/telegraf/releases/"
_PROMETHEUS = "https://github.com/prometheus/prometheus/releases/download/v3.17.0/"
FILES = {
    "x86_64": (
        {"program": "telegraf", "name": "telegraf-1.41.0_linux_amd64.tar.gz",
         "from": _TELEGRAF, "size": 91809530,
         "sha256": "8e10ad9f5e9fec08050bdefb435fb34618cc86fde6d0fabb0eae1ace3192ccdd"},
        {"program": "prometheus", "name": "prometheus-3.17.0.linux-amd64.tar.gz",
         "from": _PROMETHEUS, "size": 116601677,
         "sha256": "9a73a05033c76ccec9dba2285eabdd897d347186908fa79417356f915fdb9427"}),
    "aarch64": (
        {"program": "telegraf", "name": "telegraf-1.41.0_linux_arm64.tar.gz",
         "from": _TELEGRAF, "size": 81057565,
         "sha256": "c7cc404ac022246f6a1d02b697954013a902366296943237b828b286602e1b5c"},
        {"program": "prometheus", "name": "prometheus-3.17.0.linux-arm64.tar.gz",
         "from": _PROMETHEUS, "size": 106473632,
         "sha256": "149efa3659ecb9b656f49ed1c3f6527e5d069730a0f7f54e072afa8f2377ae04"}),
}

_LOCK = threading.RLock()


class NotThere(Exception):
    """The database does not answer; the text is for the user."""


def _path(*parts: str) -> str:
    return ROOT + os.path.join(*parts)


# ─── files ───────────────────────────────────────────────────────────────────

def files() -> List[Dict[str, Any]]:
    """What this server needs, and if the client has brought it already."""
    found = []
    for entry in FILES.get(os.uname().machine, ()):
        path = _path(BROUGHT, entry["name"])
        found.append({**entry, "url": entry["from"] + entry["name"],
                      "here": os.path.isfile(path)})
    return found


def take_file(name: str, stream, size: int = 0) -> Dict[str, Any]:
    """Keep a program that the client brings. It has to be the one that netgen
    knows: nothing else can get onto the server this way."""
    entry = next((e for e in files() if e["name"] == name), None)
    if entry is None:
        raise Wrong(f"{name[:100]} is not a file that this server needs.")
    folder = _path(BROUGHT)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    free = shutil.disk_usage(folder).free
    if free < (size or entry["size"]) + FULL:
        raise Wrong(f"There is no room for the file: {free // MB} MB are free in {BROUGHT}.")
    digest, done = hashlib.sha256(), 0
    fd, path = tempfile.mkstemp(dir=folder, prefix=".coming-")
    try:
        with os.fdopen(fd, "wb") as f:
            while True:
                part = stream.read(1 << 20)
                if not part:
                    break
                done += len(part)
                if done > 400 * MB:
                    raise Wrong("The file is larger than the one that belongs here.")
                digest.update(part)
                f.write(part)
        if digest.hexdigest() != entry["sha256"]:
            raise Wrong(f"{name} did not arrive as it should: its checksum is wrong. Try again.")
        os.replace(path, os.path.join(folder, name))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return {"name": name, "size": done}


def _write(path: str, text: str, mode: int = 0o640) -> bool:
    """True if the file changed. It is there whole or not at all, also when the
    server is switched off meanwhile."""
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == text:
                return False
    except (OSError, UnicodeDecodeError):
        pass
    fd, new = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".new-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(new, mode)
        os.replace(new, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(new)
        raise
    return True


# ─── settings ────────────────────────────────────────────────────────────────

STOPPED = ("The telemetry server is stopped. Start it in the client in the Telemetry tab, or in the "
           "server console.")


def _settings_file() -> str:
    return _path(SETTINGS, "settings.json")


def installed() -> bool:
    return (os.path.isfile(_settings_file())
            and all(os.access(_path(PROGRAMS, "bin", p), os.X_OK) for p in VERSIONS))


def settings() -> Dict[str, Any]:
    with _LOCK:
        try:
            with open(_settings_file(), encoding="utf-8") as f:
                found = json.load(f)
        except OSError:
            found = {}
        except ValueError:
            logger.error("[TELEMETRY] %s can't be read; starting with new settings",
                         _settings_file())
            with contextlib.suppress(OSError):
                os.replace(_settings_file(), _settings_file() + ".unreadable")
            found = {}
    return {"port": PORT, "inner_port": INNER_PORT, "password": "", "hash": "",
            "keep_days": KEEP_DAYS, "keep_gb": KEEP_GB, "switches": [], "servers": [],
            "destinations": [], "found": {}, "stopped": True, **found}


def _save(new: Dict[str, Any]) -> None:
    _write(_settings_file(), json.dumps(new, indent=1), 0o600)


def _hash(password: str) -> str:
    import bcrypt
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(10)).decode()


def new_password() -> str:
    """Prometheus takes it at once, without a restart."""
    with _LOCK:
        new = settings()
        new["password"] = secrets.token_urlsafe(12)
        new["hash"] = _hash(new["password"])
        _save(new)
        _write_web(new)
    return new["password"]


def set_storage(days: Any, gb: Any) -> Dict[str, Any]:
    try:
        days, gb = int(days), int(gb)
    except (TypeError, ValueError):
        raise Wrong("Days and GB have to be numbers.") from None
    if not 1 <= days <= 3650:
        raise Wrong("Keep the data for 1 to 3650 days.")
    if not 1 <= gb <= 100000:
        raise Wrong("Keep 1 to 100000 GB at most.")
    with _LOCK:
        new = settings()
        new.update(keep_days=days, keep_gb=gb)
        _save(new)
        write_all()
    return new


# ─── the settings of both programs ───────────────────────────────────────────

def own_name() -> str:
    return socket.gethostname().split(".")[0]


def room(new: Dict[str, Any]) -> Tuple[int, bool]:
    """(bytes that the data may take, True if that is less than the user said
    because the disk is too full)"""
    wanted = new["keep_gb"] * GB
    try:
        free = shutil.disk_usage(_path(DATA)).free
    except OSError:
        return wanted, False
    possible = max(stored() + free - KEEP_FREE, GB // 2)
    return min(wanted, possible), possible < wanted


def stored() -> int:
    """Bytes that the database takes."""
    total = 0
    for folder, _folders, names in os.walk(_path(DATA, "prometheus")):
        for name in names:
            with contextlib.suppress(OSError):
                total += os.stat(os.path.join(folder, name)).st_blocks * 512
    return total


def _prometheus_yml(new: Dict[str, Any]) -> str:
    size, _less = room(new)
    targets = [{"targets": [f"127.0.0.1:{new.get('netgen_port') or 5050}"],
                "token": _own_metrics_token(), "scheme": "http"}]
    for server in new["servers"]:
        if not server.get("started"):
            continue
        address = urllib.parse.urlsplit(server["address"])
        targets.append({"targets": [address.netloc], "scheme": address.scheme,
                        "token": server.get("token") or ""})
    jobs: List[Dict[str, Any]] = [{
        "job_name": "switches", "honor_labels": True,
        "static_configs": [{"targets": [f"127.0.0.1:{new['inner_port']}"]}]}]
    for n, target in enumerate(targets):
        job = {"job_name": "netgen" if not n else f"netgen-{n}", "honor_labels": True,
               "scheme": target["scheme"], "metrics_path": "/metrics",
               "static_configs": [{"targets": target["targets"]}]}
        if target["token"]:
            job["authorization"] = {"credentials": target["token"]}
        jobs.append(job)
    # JSON is YAML too, and needs no care with special characters.
    sends = forward.settings_for(new["destinations"])
    return json.dumps({
        # The label is on what leaves this server: two collectors can send to
        # the same place.
        "global": {"scrape_interval": f"{SCRAPE}s", "scrape_timeout": f"{SCRAPE - 1}s",
                   "external_labels": {"collector": own_name()}},
        # Steps of 100 MB: a file that grows does not change this all the time.
        "storage": {"tsdb": {"retention": {
            "time": f"{new['keep_days']}d", "size": f"{max(size // (100 * MB), 5) * 100}MB"}}},
        **({"remote_write": sends} if sends else {}),
        "scrape_configs": jobs}, indent=1) + "\n"


def _telegraf_conf(new: Dict[str, Any]) -> str:
    running = [s for s in new["switches"] if s.get("started")]
    slowest = max([gnmi.slowest_of(s) for s in running] or [0])
    return "\n".join([
        "# Written by netgen, which writes it again after every change.",
        "[agent]",
        '  interval = "10s"',
        '  flush_interval = "1s"',
        "  omit_hostname = true",
        "  metric_batch_size = 5000",
        "  metric_buffer_limit = 200000",
        f"  logfile = {gnmi.quoted(DATA + '/telegraf.log')}",
        '  logfile_rotation_max_size = "5MB"',
        "  logfile_rotation_max_archives = 1",
        "",
        "# Telegraf does not start without any input.",
        "[[inputs.internal]]",
        "  collect_memstats = false",
        '  namepass = ["internal_gnmi*"]',
        "",
        "[[outputs.prometheus_client]]",
        f'  listen = "127.0.0.1:{new["inner_port"]}"',
        '  path = "/metrics"',
        # Longer than the pause between two values, or they come and go.
        f'  expiration_interval = "{max(60, 3 * slowest + 10)}s"',
        '  collectors_exclude = ["gocollector", "process"]',
        "  string_as_label = false",
        "",
        *(gnmi.inputs_for(s, switch_paths(s)) for s in running),
        gnmi.normalizer()])


def switch_paths(switch: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Those that the switch had in its last test; without one, all."""
    return [tuple(p) for p in switch.get("paths") or ()] or \
        gnmi.paths_for(switch["data"], switch["own_paths"])


def _write_web(new: Dict[str, Any]) -> bool:
    return _write(_path(SETTINGS, "web.yml"), json.dumps(
        {"basic_auth_users": {QUERY_USER: new["hash"]}}, indent=1) + "\n")


def write_all(reload: bool = True) -> None:
    """The files of both programs from the settings, and tell the programs."""
    with _LOCK:
        new = settings()
        _write_web(new)
        database = _write(_path(SETTINGS, "prometheus.yml"), _prometheus_yml(new))
        collector = _write(_path(SETTINGS, "telegraf.conf"), _telegraf_conf(new))
    if not reload or new["stopped"]:
        return
    changed = [unit for unit, wrote in ((DATABASE, database and not new.get("full")),
                                        (COLLECTOR, collector)) if wrote]
    if changed:
        code, said = _systemctl("reload-or-restart", *changed)
        if code:
            logger.error("[TELEMETRY] new settings not taken over: %s", said)


# ─── services ────────────────────────────────────────────────────────────────

def _systemctl(*args: str, seconds: int = 90) -> Tuple[Optional[int], str]:
    try:
        done = subprocess.run(["systemctl", *args], capture_output=True, text=True,
                              timeout=seconds, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    return done.returncode, (done.stdout + done.stderr).strip()


def _unit(what: str, command: str, extra: str = "") -> str:
    return f"""[Unit]
Description={what}
Wants=network-online.target
After=network-online.target

[Service]
User={USER}
Group={USER}
{extra}ExecStart={command}
ExecReload=/bin/kill -HUP $MAINPID
Restart=always
RestartSec=5
TimeoutStopSec=120
# Traffic tests come first: a card at line rate needs its processors.
Environment=GOMAXPROCS=4
Nice=5
CPUWeight=20
IOWeight=20
MemoryMax=4G
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ReadWritePaths={DATA}

[Install]
WantedBy=multi-user.target
"""


def _write_units() -> bool:
    prometheus = (
        f"{PROGRAMS}/bin/prometheus --config.file={SETTINGS}/prometheus.yml "
        f"--web.config.file={SETTINGS}/web.yml --web.listen-address=:${{PORT}} "
        f"--storage.tsdb.path={DATA}/prometheus --log.level=warn")
    changed = [
        _write(_path(UNITS, DATABASE), _unit(
            "Telemetry database of netgen (Prometheus)", prometheus,
            f"EnvironmentFile={SETTINGS}/service.env\n"), 0o644),
        _write(_path(UNITS, COLLECTOR), _unit(
            "Telemetry collector of netgen (Telegraf)",
            f"{PROGRAMS}/bin/telegraf --config {SETTINGS}/telegraf.conf"), 0o644)]
    return any(changed)


def prepare(netgen_port: int = 0) -> None:
    """Everything but the programs. Needs all rights of root: the installer
    runs outside of the service of netgen, which has only some."""
    if not ROOT and subprocess.run(["id", USER], capture_output=True).returncode:
        subprocess.run(["useradd", "--system", "--user-group", "--no-create-home",
                        "--home-dir", DATA, "--shell", "/usr/sbin/nologin", USER], check=True)
    for path, owner, mode in ((SETTINGS, "root", 0o2750), (DATA, USER, 0o750),
                              (DATA + "/prometheus", USER, 0o750)):
        os.makedirs(_path(path), exist_ok=True)
        if not ROOT:
            shutil.chown(_path(path), owner, USER)
        os.chmod(_path(path), mode)     # after the owner, which would take the group's bit away
    with _LOCK:
        new = settings()
        if not new["password"]:
            new["password"] = secrets.token_urlsafe(12)
        if not new["hash"]:
            new["hash"] = _hash(new["password"])
        if netgen_port:
            new["netgen_port"] = netgen_port
        _show_own_row(new)
        _take_ports(new)
        _save(new)
        write_all(reload=False)
        if _write_units() and not ROOT:
            _systemctl("daemon-reload")


def _take_ports(new: Dict[str, Any]) -> None:
    for key, unit in (("port", DATABASE), ("inner_port", COLLECTOR)):
        new[key] = free_port(new[key], unit)
    _write(_path(SETTINGS, "service.env"), f"PORT={new['port']}\n", 0o644)


def free_port(wanted: int, unit: str = "") -> int:
    """The port, or the next one that nobody uses. Cockpit has 9090 too."""
    if unit and _unit_state([unit])[unit]["running"]:
        return wanted           # it is ours already
    for port in range(wanted, wanted + 20):
        if port_free(port):
            return port
    return wanted


def port_free(port: int) -> bool:
    for family, address in ((socket.AF_INET, ""), (socket.AF_INET6, "::")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6:
                    s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                s.bind((address, port))
        except OSError as exc:
            import errno
            if exc.errno == errno.EADDRINUSE:
                return False
    return True


def start(wait: float = 60.0) -> None:
    """Start both. From then on they also come up with the server, until
    stop(). Raises NotThere."""
    with _LOCK:
        new = settings()
        if new["stopped"]:
            new["stopped"] = False
            _show_own_row(new)
            _take_ports(new)        # another program can have one of them by now
            _save(new)
        write_all(reload=False)
    _systemctl("enable", DATABASE, COLLECTOR)
    _systemctl("reset-failed", DATABASE, COLLECTOR)
    code, said = _systemctl("restart", DATABASE, COLLECTOR)
    if code:
        raise NotThere(f"The services did not start: {said[:300]}")
    until = time.monotonic() + wait
    while True:
        try:
            query("vector(1)")
            break
        except NotThere as exc:
            if time.monotonic() > until:
                raise NotThere(last_words(DATABASE) or str(exc)) from None
        time.sleep(1)
    while not _unit_state([COLLECTOR])[COLLECTOR]["running"]:
        if time.monotonic() > until:
            raise NotThere(last_words(COLLECTOR) or "Telegraf does not keep running.")
        time.sleep(1)


def stop() -> None:
    with _LOCK:
        new = settings()
        new["stopped"] = True
        _save(new)
    code, said = _systemctl("disable", "--now", COLLECTOR, DATABASE, seconds=150)
    if code:
        raise NotThere(f"The services could not be stopped: {said[:300]}")


def delete_data() -> None:
    """Everything that was stored. The settings and the switches stay."""
    running = not settings()["stopped"]
    code, said = _systemctl("stop", DATABASE, seconds=150)
    if code:
        raise NotThere(f"The database could not be stopped: {said[:300]}")
    folder = _path(DATA, "prometheus")
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.unlink(path)
    if running:
        _systemctl("start", DATABASE)


def last_words(unit: str) -> str:
    """The last error of a service that does not run."""
    lines = []
    if unit == COLLECTOR:
        lines = _log().splitlines()[-40:]
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        lines += subprocess.run(
            ["journalctl", "-u", unit, "-n", "30", "-o", "cat", "--no-pager"],
            capture_output=True, text=True, timeout=10).stdout.splitlines()
    for line in reversed(lines):
        found = re.search(r'level=ERROR.*?(?:err=|msg=)"?([^"]+)', line) or \
            re.search(r"E! (.*)", line) or re.search(r"([^:]*(?:error|failed).*)", line, re.I)
        if found and "systemd" not in line and "Main process exited" not in line \
                and "Failed with result" not in line:
            return found[1].strip()[:300]
    return ""


def _unit_state(units: List[str]) -> Dict[str, Dict[str, Any]]:
    found = {unit: {"running": False, "since": None, "restarts": 0} for unit in units}
    code, said = _systemctl(
        "show", "-p", "Id,ActiveState,SubState,NRestarts,ActiveEnterTimestampMonotonic",
        *units, seconds=10)
    if code != 0:
        return found
    for part in said.split("\n\n"):
        facts = dict(line.split("=", 1) for line in part.splitlines() if "=" in line)
        entry = found.get(facts.get("Id", ""))
        if entry is None:
            continue
        entry["running"] = facts.get("ActiveState") == "active" and \
            facts.get("SubState") == "running"
        entry["restarts"] = int(facts.get("NRestarts") or 0)
        with contextlib.suppress(ValueError):
            began = int(facts.get("ActiveEnterTimestampMonotonic") or 0) / 1e6
            if began and entry["running"]:
                entry["since"] = max(0.0, time.monotonic() - began)
    return found


# ─── the database ────────────────────────────────────────────────────────────

def _ask(path: str, arguments: Dict[str, Any], seconds: float = 10.0) -> Any:
    try:
        return json.loads(_page(path, arguments, seconds))["data"]
    except (ValueError, KeyError, TypeError) as exc:
        raise NotThere(f"The database does not answer: {exc}") from None


def _page(path: str, arguments: Dict[str, Any], seconds: float) -> bytes:
    now = settings()
    if now["stopped"]:
        raise NotThere(STOPPED)
    request = urllib.request.Request(
        f"http://127.0.0.1:{now['port']}{path}",
        urllib.parse.urlencode(arguments).encode() if arguments else None)
    request.add_header("Authorization", "Basic " + base64.b64encode(
        f"{QUERY_USER}:{now['password']}".encode()).decode())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=seconds) as answer:
            return answer.read()
    except urllib.error.HTTPError as exc:
        said = f"The database answered with an error (HTTP {exc.code})."
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            said = str(json.load(exc)["error"])[:300]
        raise NotThere(said) from None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise NotThere(f"The database does not answer: {getattr(exc, 'reason', exc)}") from None


def query(text: str, at: Optional[float] = None) -> List[Tuple[Dict[str, str], float]]:
    """[(labels, value)] of a query at one time."""
    said = _ask("/api/v1/query", {"query": text, **({"time": f"{at:.3f}"} if at else {})})
    if said["resultType"] == "scalar":
        return [({}, float(said["result"][1]))]
    return [(row["metric"], float(row["value"][1])) for row in said["result"]]


def query_range(text: str, start: float, end: float, step: float
                ) -> List[Tuple[Dict[str, str], List[Tuple[float, float]]]]:
    """[(labels, [(time, value)])]"""
    said = _ask("/api/v1/query_range", {
        "query": text, "start": f"{start:.3f}", "end": f"{end:.3f}", "step": f"{step:g}"}, 30.0)
    return [(row["metric"], [(float(at), float(v)) for at, v in row["values"]])
            for row in said["result"]]


def _oldest() -> Optional[float]:
    """When the oldest value was stored."""
    times = []
    folder = _path(DATA, "prometheus")
    with contextlib.suppress(OSError):
        for name in os.listdir(folder):
            with contextlib.suppress(OSError, ValueError, KeyError):
                with open(os.path.join(folder, name, "meta.json"), encoding="utf-8") as f:
                    times.append(json.load(f)["minTime"] / 1000)
    with contextlib.suppress(NotThere, KeyError, TypeError):
        first = _ask("/api/v1/status/tsdb", {}, 5.0)["headStats"]["minTime"] / 1000
        if 0 < first <= time.time():        # an empty one says a time far away
            times.append(first)
    return min(times) if times else None


# ─── switches ────────────────────────────────────────────────────────────────

def _fingerprint(switch: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps([switch[k] for k in (
        "address", "port", "user", "password", "encryption", "data", "own_paths")]
    ).encode()).hexdigest()


_TESTED: Dict[str, Dict[str, Any]] = {}      # {fingerprint: what the last test found}


def _find(new: Dict[str, Any], switch_id: str) -> Dict[str, Any]:
    for switch in new["switches"]:
        if switch["id"] == switch_id:
            return switch
    raise KeyError(switch_id)


def switch_of(switch_id: str) -> Dict[str, Any]:
    """With its password: not for an answer. KeyError when there is none."""
    return _find(settings(), switch_id)


def _with_test(switch: Dict[str, Any], before: Dict[str, Any]) -> Dict[str, Any]:
    """The switch with what its test found: the paths that it has."""
    found = _TESTED.get(_fingerprint(switch))
    if found is None and before.get("fingerprint") == _fingerprint(switch):
        found = {k: before.get(k) for k in ("paths", "encoding", "hostname", "together")}
    found = found or {}
    return {**switch, "fingerprint": _fingerprint(switch),
            "paths": found.get("paths") or [], "encoding": found.get("encoding") or "proto",
            "together": bool(found.get("together")),
            "hostname": found.get("hostname") or before.get("hostname") or ""}


def save_switch(given: Dict[str, Any], switch_id: str = "") -> Dict[str, Any]:
    """Add a switch, or change the one with this id."""
    with _LOCK:
        new = settings()
        before = _find(new, switch_id) if switch_id else {}
        switch = gnmi.checked_switch(given, before)
        for other in new["switches"]:
            if other["id"] == switch_id:
                continue
            if other["name"].lower() == switch["name"].lower():
                raise Wrong(f"There is a switch with the name {other['name']} already.")
            if (other["address"], other["port"]) == (switch["address"], switch["port"]):
                raise Wrong(f"{other['name']} has this address and port already.")
        switch = {**_with_test(switch, before), "id": switch_id or "s" + secrets.token_hex(4)}
        if before:
            new["switches"][new["switches"].index(before)] = switch
        else:
            new["switches"].append(switch)
        _save(new)
        write_all()
    return shown(switch)


def remove_switch(switch_id: str) -> None:
    """What was stored of it stays until it is too old."""
    with _LOCK:
        new = settings()
        new["switches"].remove(_find(new, switch_id))
        _save(new)
        write_all()


def shown(switch: Dict[str, Any]) -> Dict[str, Any]:
    """A switch for an answer: without its password."""
    return {**{k: v for k, v in switch.items() if k not in (
        "password", "fingerprint", "paths", "encoding", "together")},
        "has_password": bool(switch.get("password"))}


# netgen's service may start a program as another user, but not stop it. This
# shell runs as the same user and does it as soon as its input is closed. Only
# the program has the output: when that ends, the program has ended.
_STOPPABLE = ('exec 3>&1 >/dev/null 2>&1; "$@" >&3 2>&1 3>&- & exec 3>&-; read -r _; '
              'kill -9 $!; wait')


def _telegraf_try(conf: str, seconds: int,
                  each: Callable[[str], Optional[float]] = lambda line: None,
                  began: Callable[[Callable[[], None]], None] = lambda end: None) -> str:
    """What Telegraf prints when it runs with these settings for a moment.
    `each(line)`: in how many seconds it can end, or None to go on.
    `began(end)`: gets a function that ends it, whatever it prints."""
    folder = _path(SETTINGS)
    fd, path = tempfile.mkstemp(dir=folder, prefix=".try-", suffix=".conf")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(conf)
        os.chmod(path, 0o640)       # the folder gives it the group of the programs
        as_user: Dict[str, Any] = {}
        if os.geteuid() == 0 and not ROOT:
            import grp
            import pwd
            as_user = {"user": pwd.getpwnam(USER).pw_uid, "group": grp.getgrnam(USER).gr_gid,
                       "extra_groups": []}
        run = subprocess.Popen(
            ["/bin/sh", "-c", _STOPPABLE, "sh", _path(PROGRAMS, "bin", "telegraf"), "--config",
             path, "--test", "--test-wait", str(seconds)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
            stdin=subprocess.PIPE, cwd="/",
            env={"PATH": "/usr/bin:/bin", "HOME": "/", "GOMAXPROCS": "4"}, **as_user)
        ends = [threading.Timer(seconds + 20, run.stdin.close)]
        ends[0].start()
        began(run.stdin.close)
        out = []
        try:
            for line in run.stdout:
                if line.endswith("\n"):     # else it was ended in the middle of it
                    out.append(line)
                    more = each(line)
                    if more == 0:
                        break
                    if more and len(ends) == 1:
                        ends.append(threading.Timer(more, run.stdin.close))
                        ends[1].start()
        finally:
            for timer in ends:
                timer.cancel()
            run.stdin.close()
            run.stdout.close()
            run.wait()
        return "".join(out)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


_TEST_AGENT = "[agent]\n  omit_hostname = true\n"
_ONE_TEST = threading.Semaphore(3)


class Try:
    """How far the test of a switch is, for the window that waits for it"""

    def __init__(self, switch: Dict[str, Any]):
        self.text = f"Connects to {switch['address']}, port {switch['port']}…"
        self.wanted, self.began = list(switch["data"]), time.monotonic()
        self.came: List[str] = []
        self.refused: List[str] = []

    def said(self) -> Dict[str, Any]:
        return {"text": self.text, "wanted": self.wanted, "came": self.came,
                "refused": self.refused, "seconds": round(time.monotonic() - self.began, 1)}


# {what the window calls its test: how far it is}, only while it runs
_TRIES: Dict[str, Try] = {}


def test_progress(called: str) -> Dict[str, Any]:
    """{} when there is no such test, or when it has ended."""
    now = _TRIES.get(called)
    return now.said() if now else {}


def test_switch(given: Dict[str, Any], switch_id: str = "") -> Dict[str, Any]:
    """Ask a switch before it is saved. {"ok", "code", "text", "have",
    "missing", "hostname", "ports"}: `ok` says that the login works and values
    come. With "progress" in `given`, test_progress() tells of it meanwhile."""
    before = _find(settings(), switch_id) if switch_id else {}
    switch = {**gnmi.checked_switch({"name": "test", **given}, before), "id": "test"}
    if not installed():
        raise Wrong("Telemetry is not installed on this server yet.")
    called, so_far = str(given.get("progress") or "")[:64], Try(switch)
    if called:
        _TRIES[called] = so_far
    try:
        trouble = gnmi.reach(switch["address"], switch["port"])
        if trouble:
            return {"ok": False, **trouble}
        so_far.text = "It answers. Waits until other tests have ended…"
        with _ONE_TEST:
            return _test_reached(switch, so_far)
    finally:
        _TRIES.pop(called, None)


def _test_reached(switch: Dict[str, Any], so_far: Try) -> Dict[str, Any]:
    everything: List[tuple] = []        # all values of all requests
    names: set = set()

    def each(line):
        if re.search(rf"\bE! .*({gnmi.NO_SUCH_DATA})", line):
            return 0
        new = {name for name, _labels, _value in gnmi.values_of(line)}
        if not new:
            return None
        names.update(new)
        came = gnmi.kinds_in(names)
        so_far.came = [k for k in switch["data"] if k in came]
        so_far.text = "The switch sends values. Waits for the rest…"
        # Its name and its neighbours come last and are not worth more time.
        return 1.5 if not set(switch["data"]) - set(came) - set(so_far.refused) and (
            not switch["own_paths"] or any(n.startswith("switch_own_") for n in names)) else None

    def ask(paths, seconds=12):
        out = _telegraf_try(_TEST_AGENT + gnmi.inputs_for(switch, paths, every=2)
                            + gnmi.normalizer(), seconds, each)
        said = [e for errors in gnmi.errors_of(out).values() for e in errors]
        values = gnmi.values_of(out)
        everything.extend(values)
        return values, gnmi.explain(said[-1], switch["address"], switch["port"]) \
            if said else None, said[-1] if said else ""

    so_far.text = "It answers. Logs in and asks for the data…"
    paths = gnmi.paths_for(switch["data"], switch["own_paths"])
    values, trouble, said = ask(paths)
    if trouble and trouble["code"] == "encoding":
        switch["encoding"] = "json_ietf"
        values, trouble, said = ask(paths)
    # One path that a switch does not have can end the whole request. Most of
    # them name it: the rest is asked for without it.
    while trouble and trouble["code"] in ("no_such_data", "too_many"):
        if trouble["code"] == "too_many":
            if switch.get("together"):
                break
            switch["together"] = True       # it allows fewer connections
            values, trouble, said = ask(paths)
            continue
        left = [p for p in paths if not gnmi.is_named(p[1], said)]
        if len(left) in (0, len(paths)):
            break
        paths = left
        so_far.refused = gnmi.refused(switch["data"], paths)
        values, trouble, said = ask(paths)
    # The other connections can bring their values all the same.
    lacks = set(switch["data"]) - set(gnmi.kinds_in(v[0] for v in values)) - set(so_far.refused)
    by_themselves = bool(trouble) and (not values or bool(lacks)) and \
        trouble["code"] in ("no_such_data", "other", "lost")
    if by_themselves:
        paths, one_by_one = _paths_that_work(switch, paths, so_far)
        everything.extend(one_by_one)
        so_far.refused = gnmi.refused(switch["data"], paths) if paths else []
        if paths:
            so_far.text = "Asks for all that it has at once…"
            values, trouble, said = ask(paths, 8)
    if not values:
        return {"ok": False, **(trouble or gnmi.explain(""))}
    # Asked for everything at once, a switch can take longer than this test for
    # some of it: what came when it was asked for less counts too.
    late = [k for k in switch["data"] if k not in gnmi.kinds_in(v[0] for v in everything)]
    late = [p for k in late for p in gnmi.PATHS[k] if p in paths and p[0] != "port"]
    if late and not by_themselves:
        so_far.text = "Asks once more for what has not come yet…"
        ask(late, 6)
    names = {name for name, _labels, _value in everything}
    have = [k for k in gnmi.kinds_in(names) if k in switch["data"]]
    missing = [k for k in switch["data"] if k not in have]
    own_missing = bool(switch["own_paths"]) and not any(n.startswith("switch_own_")
                                                        for n in names)
    hostname = next((labels.get("hostname", "") for name, labels, _value in everything
                     if name == "switch_host_info"), "")
    found = {"ok": bool(have) or bool(switch["own_paths"]) and not own_missing, "code": "",
             "have": have, "missing": missing, "own_missing": own_missing,
             "hostname": hostname, "paths": paths,
             "encoding": switch.get("encoding") or "proto",
             "together": bool(switch.get("together")),
             "ports": len({labels.get("port") for name, labels, _value in everything
                           if name.startswith("switch_port_")})}
    found["text"] = _test_text(found)
    if found["ok"]:
        if len(_TESTED) > 200:
            _TESTED.clear()
        _TESTED[_fingerprint(switch)] = found
    return {k: v for k, v in found.items() if k not in ("paths", "encoding", "together")}


def _paths_that_work(switch: Dict[str, Any], paths: List[Tuple[str, str]], so_far: Try
                     ) -> Tuple[List[Tuple[str, str]], List[tuple]]:
    """(the paths that the switch accepts, the values that came). Each path on
    a connection of its own, three at a time: a switch allows only a few."""
    good, values = [], []
    for at in range(0, len(paths), 3):
        some = paths[at:at + 3]
        so_far.text = f"It refuses a part. Asks for each path by itself, {at} of {len(paths)}…"
        out = _telegraf_try(_TEST_AGENT + "".join(
            gnmi.input_for(switch, [path], every=2, alias=f"p{n}")
            for n, path in enumerate(some)) + gnmi.normalizer(), 4)
        refused = gnmi.errors_of(out)
        good += [path for n, path in enumerate(some) if f"p{n}" not in refused]
        values += gnmi.values_of(out)
        came = gnmi.kinds_in(name for name, _labels, _value in values)
        so_far.came = [k for k in switch["data"] if k in came]
    return good, values


def _test_text(found: Dict[str, Any]) -> str:
    if not found["ok"]:
        lost = [gnmi.KIND_NAMES[k] for k in found["missing"]] + \
            ["your own path"] * found["own_missing"]
        return ("The switch accepts the login, but it sends nothing of what you chose: "
                f"{'; '.join(lost)}.")
    lost = " ".join(filter(None, [
        gnmi.lost_text("It", found["missing"], found["paths"]),
        "Nothing comes for your own path." if found["own_missing"] else ""]))
    if lost:
        return f"The switch answers. {lost}"
    count = len(found["have"])
    return ("The switch answers and has the data." if count < 2 else
            f"The switch answers and has all {count}.")


# ─── how it is ───────────────────────────────────────────────────────────────

def _log() -> str:
    """The end of Telegraf's log, since its last start."""
    try:
        with open(_path(DATA, "telegraf.log"), "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 262144))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return text[max(0, text.rfind("Starting Telegraf")):]


_REACHED: Dict[Tuple[str, int], Tuple[float, Optional[Dict[str, str]]]] = {}


def _reach_now_and_then(address: str, port: int) -> Optional[Dict[str, str]]:
    at, found = _REACHED.get((address, port), (0.0, None))
    if time.monotonic() - at > 15 or not at:
        found = gnmi.reach(address, port, 2.0)
        _REACHED[(address, port)] = (time.monotonic(), found)
    return found


_LABELS = {
    "receiving": "Receiving", "off": "Stopped", "connecting": "Connecting",
    "waiting": "Waiting", "login_refused": "Login refused", "not_allowed": "Not allowed",
    "no_tls": "No encryption", "certificate": "Certificate", "needs_tls": "Needs encryption",
    "no_such_data": "Data refused", "silent": "Not reachable", "refused": "Not reachable",
    "unknown_name": "Unknown name", "no_route": "Not reachable", "not_gnmi": "No gNMI",
    "too_many": "No room", "lost": "Connection lost", "no_data": "No data"}


def newest(switch: str = "") -> Dict[str, Dict[str, Tuple[float, float]]]:
    """{switch: {connection: (the time of its newest value, how many seconds
    late its values come)}}"""
    which = f"{{switch={json.dumps(switch, ensure_ascii=False)}}}" if switch else ""
    late = {(la.get("switch", ""), la.get("part", "")): value for la, value in
            query(f"switch_seen_late_seconds{which}")}
    found: Dict[str, Dict[str, Tuple[float, float]]] = {}
    for la, value in query(f"switch_seen_time_seconds{which}"):
        key = la.get("switch", ""), la.get("part", "")
        found.setdefault(key[0], {})[key[1]] = (value, late.get(key, 0.0))
    return found


def _late_text(late: float, every: int) -> str:
    return (f"Its values come {_time_text(late)} late: the switch sends them more slowly than "
            f"they are asked for. Press Edit… and choose more than {every} s for New values "
            "every, or less data.")


def _time_text(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s} s" if s < 120 else f"{round(s / 60)} min"


def _state_of(switch: Dict[str, Any], seen: Dict[str, Tuple[float, float]],
              errors: Dict[str, List[str]], running: Optional[float], why_not: str,
              has: Iterable[Dict[str, str]]) -> Dict[str, Any]:
    """{"state", "label", "text", "ago", "late"} of a switch. `running`: for
    how many seconds the collector has run with these settings."""
    # The counts are what a test needs: their time is shown when there are any.
    value, late = seen.get("counts") or max(seen.values(), default=(None, 0.0))
    ago = None if value is None else max(0.0, time.time() - value)
    late = max([late] + [one[1] for one in seen.values()])
    late = late if late > max(10, switch["every"]) else 0.0
    found: Dict[str, Any] = {"ago": ago, "late": round(late, 1)}
    if not switch.get("started"):
        found.update(state="off", text="Nothing is read from it.")
    elif running is None:
        found.update(state="waiting", text=why_not or "The collector does not run.")
    elif ago is not None and ago - late <= max(3 * switch["every"], 15) + SCRAPE:
        comes = gnmi.kinds_in(labels.get("__name__", "") for labels in has)
        lost = [k for k in switch["data"] if k not in comes]
        if running < 3 * switch["every"] + 20:      # the rest can still come
            lost = gnmi.refused(lost, switch.get("paths") or ())
        found.update(state="receiving", missing=lost, comes=comes,
                     protocols=sorted({labels["protocol"] for labels in has
                                       if labels.get("protocol")}),
                     text=gnmi.lost_text("The switch", lost, switch.get("paths") or ()))
        # A connection of its own can fail while the others bring their values.
        fails = [errors[alias][-1] for part in gnmi.PARTS if lost and part not in seen
                 for alias in [gnmi.alias_of(switch, part)] if errors.get(alias)]
        if fails:
            why = gnmi.explain(fails[-1], switch["address"], switch["port"])["text"]
            found["text"] = (f"Not all of its data comes. {why} Press Edit… and Test Connection: "
                             "netgen finds out what this switch allows.")
        if late:
            found["text"] = f"{_late_text(late, switch['every'])} {found['text']}".strip()
    else:
        trouble = _reach_now_and_then(switch["address"], switch["port"])
        if trouble is None and errors.get(switch["id"]):
            trouble = gnmi.explain(errors[switch["id"]][-1], switch["address"], switch["port"])
        if trouble:
            found.update(state=trouble["code"], text=trouble["text"],
                         said=trouble.get("said", ""))
        elif running < 25:
            found.update(state="connecting", text="The first values come in some seconds.")
        else:
            found.update(state="no_data", text="The switch takes the connection, but sends "
                         "nothing. Select it, press Edit… and then Test Connection.")
    found["label"] = "Late" if found["state"] == "receiving" and found["late"] else \
        _LABELS.get(found["state"], "Error")
    return found


def versions() -> Dict[str, str]:
    """Those that are installed."""
    with contextlib.suppress(OSError, ValueError):
        with open(_path(PROGRAMS, "versions.json"), encoding="utf-8") as f:
            return json.load(f)
    return {}


def status() -> Dict[str, Any]:
    """For the console and the Telemetry tab. Never raises."""
    if not installed():
        return {"installed": False, "state": "not_installed", "text": "Not installed.",
                "switches": [], "servers": []}
    now = settings()
    units = _unit_state([COLLECTOR, DATABASE])
    problems, answers = [], False
    if not now["stopped"]:
        for unit, name in ((DATABASE, "The database"), (COLLECTOR, "The collector")):
            if not units[unit]["running"]:
                why = last_words(unit)
                problems.append(f"{name} does not run" + (f": {why}" if why else "."))
    seen: Dict[str, Dict[str, Tuple[float, float]]] = {}
    up: Dict[str, float] = {}
    has: Dict[str, List[Dict[str, str]]] = {}
    if not now["stopped"] and units[DATABASE]["running"]:
        try:
            seen = newest()
            up = {labels.get("instance", ""): value for labels, value in
                  query('up{job=~"netgen.*"}')}
            for labels, _count in query(gnmi.ARRIVES):
                has.setdefault(labels.get("switch", ""), []).append(labels)
            answers = True
        except NotThere as exc:
            if (units[DATABASE]["since"] or 0) > 30:
                problems.append(str(exc))
    log = _log()
    began = units[COLLECTOR]["since"]
    # A reload does not start the service again, but all connections.
    match = re.findall(r"^(\S+) .*Loaded inputs", log, re.M)
    if match and began is not None:
        with contextlib.suppress(ValueError):
            from datetime import datetime, timezone
            loaded = datetime.strptime(match[-1], "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc).timestamp()
            began = min(began, max(0.0, time.time() - loaded))
    errors = gnmi.errors_of(log)
    why_not = "The telemetry server is stopped." if now["stopped"] else " ".join(problems)
    # Side by side: one that does not answer takes two or three seconds.
    with ThreadPoolExecutor(16) as several:
        switches = list(several.map(lambda s: {**shown(s), **_state_of(
            s, seen.get(s["name"]) or {}, errors, began if answers else None, why_not,
            has.get(s["name"]) or ())},
            now["switches"]))
        destinations = list(several.map(_destination_state(
            units[DATABASE]["since"] if answers else None, why_not), now["destinations"]))
    servers = [{"name": s["name"], "address": s["address"], "started": bool(s.get("started")),
                "up": up.get(urllib.parse.urlsplit(s["address"]).netloc) == 1.0}
               for s in now["servers"]]
    beside = _beside() if answers else {}
    for switch in switches:
        switch["beside"] = beside.get(switch["name"], [])
    size, less = room(now)
    try:
        free = shutil.disk_usage(_path(DATA)).free
    except OSError:
        free = 0
    if now.get("full"):
        problems.insert(0, f"The disk is full: {free // MB} MB are free. The database is stopped "
                           f"until {KEEP_FREE // GB} GB are free again.")
    receiving = sum(s["state"] == "receiving" for s in switches)
    state = "stopped" if now["stopped"] else "problem" if problems else "ready"
    here = versions()
    return {
        "installed": True, "state": state,
        "text": STOPPED if now["stopped"] else " ".join(problems) or
        _summary(switches, receiving, servers, destinations),
        "collector": {"running": units[COLLECTOR]["running"], "version": here.get("telegraf", ""),
                      "since": units[COLLECTOR]["since"]},
        "database": {"running": units[DATABASE]["running"],
                     "version": here.get("prometheus", ""), "since": units[DATABASE]["since"]},
        "newer": {p: v for p, v in VERSIONS.items() if here.get(p) and here[p] != v},
        "port": now["port"], "user": QUERY_USER, "keep_days": now["keep_days"],
        "keep_gb": now["keep_gb"], "limited_to": size if less else None,
        "stored": stored(), "free": free, "oldest": _oldest() if answers else None,
        "switches": switches, "receiving": receiving, "servers": servers,
        "destinations": destinations, "found": now["found"], "now": time.time()}


# ─── what netgen found by itself ─────────────────────────────────────────────

OWN_ROW = "collector"


def set_found(given: List[Dict[str, Any]]) -> Dict[str, Any]:
    """What the user did with devices that LLDP finds again and again: {"key",
    "hidden"} takes one out of the list, {"key", "name", "address"} corrects
    what LLDP says of it, both empty takes that back. The key of the telemetry
    server itself is OWN_ROW. Only the list is meant: nothing changes there."""
    with _LOCK:
        new = settings()
        found = {k: dict(v) for k, v in new["found"].items()}
        for one in given:
            key = gnmi._text(one.get("key"), "The key", 300).strip().lower()
            if not key:
                raise Wrong("The request does not say which device is meant.")
            now = found.setdefault(key, {})
            if "hidden" in one:
                if key == OWN_ROW and one["hidden"] and not new["stopped"]:
                    raise Wrong("Stop the telemetry server first.")
                now["hidden"] = bool(one["hidden"])
            if "name" in one or "address" in one:
                now["name"] = gnmi._text(one.get("name"), "The name", 64).strip()
                now["address"] = gnmi.checked_address(one["address"]) if one.get("address") else ""
            found[key] = {k: v for k, v in now.items() if v}
        found = {k: v for k, v in found.items() if v}
        if len(found) > 1000:
            raise Wrong("There are too many changes to the devices that were found.")
        new["found"] = found
        _save(new)
    return found


def _show_own_row(new: Dict[str, Any]) -> None:
    """The telemetry server is in the list again when it is started or
    installed: it never runs unseen."""
    if new["found"].get(OWN_ROW):
        new["found"] = {k: v for k, v in new["found"].items() if k != OWN_ROW}


def _beside() -> Dict[str, List[Dict[str, Any]]]:
    """{switch: what it sees at its ports}, from the LLDP of the switches"""
    found: Dict[str, Dict[Tuple[str, str], Dict[str, Any]]] = {}
    with contextlib.suppress(NotThere):
        for labels, _value in query("switch_neighbor_info"):
            port, name = labels.get("port", ""), labels.get("neighbor", "")
            one = found.setdefault(labels.get("switch", ""), {}).setdefault(
                (port, name), {"port": port, "name": name, "address": "", "about": ""})
            # It comes in parts: for a minute there is one with less as well.
            one["address"] = one["address"] or labels.get("neighbor_address", "")
            one["about"] = one["about"] or labels.get("neighbor_about", "")
            one["gnmi_port"] = gnmi.guess_port(one["about"])
    return {switch: [ports[key] for key in sorted(ports)] for switch, ports in found.items()}


def _summary(switches: List[Dict[str, Any]], receiving: int, servers: List[Dict[str, Any]],
             destinations: List[Dict[str, Any]]) -> str:
    wanted = [s for s in switches if s["state"] != "off"]
    if not switches:
        text = "No switch was added yet: that is done in the client, in the Telemetry tab."
    elif not wanted:
        text = "No switch is started: that is done in the client, in the Telemetry tab."
    elif receiving == len(wanted) and wanted:
        text = f"{receiving} switch{'es send' if receiving > 1 else ' sends'} data."
    else:
        text = f"{receiving} of {len(wanted)} switches send data."
    servers = [s for s in servers if s["started"]]
    good = sum(s["up"] for s in servers)
    if servers:
        text += f" {good} of {len(servers)} other netgen servers answer." if good < len(servers) \
            else f" {good} more netgen server{'s are' if good > 1 else ' is'} read as well."
    fails = [d["name"] for d in destinations if d["state"] not in ("sending", "off",
                                                                   "connecting", "behind")]
    if fails:
        text += f" {', '.join(fails)} {'do' if len(fails) > 1 else 'does'} not get the data."
    return text


def values(switch_id: str) -> Dict[str, Any]:
    """All values of a switch now, and how fast the counters rise."""
    switch = _find(settings(), switch_id)
    label = json.dumps(switch["name"], ensure_ascii=False)
    rows = []
    names = {}
    times = _stored_at(f"{{switch={label}}}")
    for labels, value in query(f"{{switch={label}}}"):
        name = labels.pop("__name__", "")
        if name.startswith(("switch_seen_", "scrape_")) or name == "switch_host_info":
            continue
        for key in ("switch", "instance", "job"):
            labels.pop(key, None)
        names.setdefault(name, []).append((labels, value))
    window = max(30, 4 * switch["every"])
    for name in sorted(names):
        rates = {}
        if name.endswith("_total"):
            for labels, value in query(f"rate({name}{{switch={label}}}[{window}s])"):
                rates[_key(labels)] = value
        for labels, value in names[name]:
            rows.append({"name": name, "labels": labels, "value": value,
                         "rate": rates.get(_key(labels)), "time": times.get((name, _key(labels)))})
    return {"switch": switch["name"], "values": rows, "now": time.time()}


def _stored_at(which: str) -> Dict[Tuple[str, str], float]:
    """{(name, _key()): when its last value was stored}"""
    rows = _ask("/api/v1/query", {"query": f"{which}[{4 * SCRAPE}s]"}, 15.0)["result"]
    return {(row["metric"].get("__name__", ""), _key(row["metric"])): float(row["values"][-1][0])
            for row in rows if row.get("values")}


HISTORY_NAMES = 16
HISTORY_DAYS = 400


def history(switch_id: str, minutes: Any, names: Iterable[str], where: Dict[str, Any],
            points: Any = 240) -> Dict[str, Any]:
    """The values of a switch over time: {"step", "start", "end", "now", "mean",
    "series": [{"name", "labels", "points": [[time, value]]}]}. Counters as how
    much they rise a second, as the mean of the last "mean" seconds. `where`:
    labels that it has to have."""
    switch = _find(settings(), switch_id)
    try:
        minutes, points = float(minutes), int(points)
    except (TypeError, ValueError):
        raise Wrong("The time has to be a number of minutes.") from None
    if not 1 <= minutes <= HISTORY_DAYS * 1440 or not 2 <= points <= 1000:
        raise Wrong("There are values of the last minute up to the last "
                    f"{HISTORY_DAYS} days, in 2 to 1000 steps.")
    names = list(dict.fromkeys(str(n) for n in names))
    if not names or len(names) > HISTORY_NAMES or not isinstance(where, dict) or not all(
            re.fullmatch(r"switch_\w+", n, re.A) for n in names) or not all(
            re.fullmatch(r"[A-Za-z_]\w*", str(k), re.A) for k in where):
        raise Wrong("Give the names of 1 to 16 values of the switch.")
    labels = ",".join(f"{k}={json.dumps(str(v), ensure_ascii=False)}"
                      for k, v in {**where, "switch": switch["name"]}.items())
    step = max(SCRAPE, minutes * 60 / points)
    step = float(next((s for s in (5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400,
                                   21600, 43200) if s >= step), 86400))
    now = time.time()
    # Whole steps: else each new look would be at other moments, and flicker.
    end = now // step * step
    start = end - round(minutes * 60 / step) * step
    window = max(30, 4 * switch["every"], int(step))
    series = []
    for name in names:
        what = f"{name}{{{labels}}}"
        for has, values_ in query_range(
                f"rate({what}[{window}s])" if name.endswith("_total") else what, start, end, step):
            series.append({
                "name": name, "labels": {k: v for k, v in has.items() if k not in (
                    "__name__", "switch", "instance", "job")},
                "points": [[at, v] for at, v in values_ if v == v and abs(v) != float("inf")]})
    return {"switch": switch["name"], "step": step, "start": start, "end": end, "now": now,
            "mean": window, "series": series}


def _key(labels: Dict[str, str]) -> str:
    return json.dumps(sorted((k, v) for k, v in labels.items()
                             if k not in ("switch", "instance", "job", "__name__")))


# ─── other netgen servers ────────────────────────────────────────────────────

METRICS_TOKEN = "/etc/netgen/metrics-token"


def _own_metrics_token() -> str:
    """What reads /metrics of this server, and nothing else. It is there so
    that no login of a person has to be stored on another server."""
    path = _path(METRICS_TOKEN)
    with _LOCK:
        try:
            with open(path, encoding="ascii") as f:
                token = f.read().strip()
                if len(token) >= 20:
                    return token
        except (OSError, UnicodeDecodeError):
            pass
        token = secrets.token_urlsafe(24)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            _write(path, token + "\n", 0o600)
        except OSError as exc:
            logger.warning("[TELEMETRY] no token for /metrics: %s", exc)
            return ""
        return token


def metrics_token() -> str:
    return _own_metrics_token()


def reads_metrics(authorization: str) -> bool:
    """Is this the header of a collector that may read /metrics?"""
    import hmac
    kind, _space, given = authorization.partition(" ")
    if kind != "Bearer" or not given.strip():
        return False
    return hmac.compare_digest(given.strip().encode("utf-8", "replace"),
                               (_own_metrics_token() or secrets.token_urlsafe()).encode())


def _server_address(given: Any) -> Tuple[str, str]:
    """(address, its host and port) of another netgen server"""
    address = str(given or "").strip().rstrip("/")
    try:
        parts = urllib.parse.urlsplit(address)
        good = parts.scheme in ("http", "https") and parts.hostname and \
            (parts.port or 1) and not parts.path and "@" not in address
    except ValueError:
        good = False
    if not good:
        raise Wrong(f"{address[:100]} is not the address of a netgen server.")
    return address, parts.netloc


def _found_at(address: str, name: str, token: str) -> bool:
    """Whether this server finds that one there, and not another one."""
    ask = urllib.request.Request(address + "/metrics", headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(ask, timeout=4) as said:
            return f'server="{name}"' in said.read(4 * MB).decode("utf-8", "replace")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        logger.info("[TELEMETRY] %s is not at %s: %s", name, address, exc)
        return False


def set_servers(given: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The other netgen servers whose numbers are stored here as well. With
    "addresses", the first one that works from here is taken: the client can
    know a server by a name or by a VPN address that means nothing here.
    Only those that are "started" are read."""
    found, seen = [], set()
    for server in given:
        some = [_server_address(a) for a in [server.get("address"), *(server.get("addresses") or ())]]
        name = gnmi._text(server.get("name") or urllib.parse.urlsplit(some[0][0]).hostname,
                          "The name", 100)
        token = gnmi._text(server.get("token"), "The token", 200)
        address, place = next((a for a in some if _found_at(a[0], name, token)), some[0]) \
            if len(some) > 1 else some[0]
        if place in seen:
            continue
        seen.add(place)
        found.append({"name": name, "address": address, "token": token,
                      "started": server.get("started")})
    with _LOCK:
        new = settings()
        # What is not said about a server stays.
        known = {s["address"]: s for s in new["servers"]}
        for server in found:
            before = known.get(server["address"]) or {}
            server["token"] = server["token"] or before.get("token") or ""
            server["started"] = bool(before.get("started") if server["started"] is None
                                     else server["started"])
        new["servers"] = found
        _save(new)
        write_all()
    return [{k: s[k] for k in ("name", "address", "started")} for s in found]


# ─── telemetry servers of the user, elsewhere ────────────────────────────────

def _destination(new: Dict[str, Any], one_id: str) -> Dict[str, Any]:
    for one in new["destinations"]:
        if one["id"] == one_id:
            return one
    raise KeyError(one_id)


def test_destination(given: Dict[str, Any], one_id: str = "") -> Dict[str, Any]:
    """Send one value to a telemetry server before it is saved."""
    before = _destination(settings(), one_id) if one_id else {}
    return forward.test(forward.checked({"name": "test", **given}, before), own_name())


def save_destination(given: Dict[str, Any], one_id: str = "") -> Dict[str, Any]:
    """Send everything that is stored here to this server too, or change how."""
    with _LOCK:
        new = settings()
        before = _destination(new, one_id) if one_id else {}
        one = forward.checked(given, before)
        for other in new["destinations"]:
            if other["id"] == one_id:
                continue
            if other["name"].lower() == one["name"].lower():
                raise Wrong(f"There is a telemetry server with the name {other['name']} already.")
            if other["address"] == one["address"]:
                raise Wrong(f"{other['name']} has this address already.")
        one["id"] = one_id or "d" + secrets.token_hex(4)
        if before:
            new["destinations"][new["destinations"].index(before)] = one
        else:
            new["destinations"].append(one)
        _save(new)
        write_all()
    forward.changed(one["id"])
    return forward.shown(one)


def remove_destination(one_id: str) -> None:
    """What that server has already stays there."""
    with _LOCK:
        new = settings()
        new["destinations"].remove(_destination(new, one_id))
        _save(new)
        write_all()
    forward.changed(one_id)


def _destination_state(running: Optional[float], why_not: str):
    """What says of one of them how it does"""
    numbers: Dict[str, Dict[str, float]] = {}
    if running is not None and settings()["destinations"]:
        try:
            numbers = forward.numbers_of(_page("/metrics", {}, 5.0).decode("utf-8", "replace"))
        except NotThere as exc:
            running, why_not = None, str(exc)

    def state(one: Dict[str, Any]) -> Dict[str, Any]:
        return {**forward.shown(one), **forward.state_of(
            one, numbers.get(one["id"]), running, why_not, own_name(),
            lambda: _last_refusal(one["id"]))}
    return state


def _last_refusal(one_id: str) -> str:
    """What a telemetry server said last when it refused values"""
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        lines = subprocess.run(
            ["journalctl", "-u", DATABASE, "--since", "-2min", "-o", "cat", "--no-pager"],
            capture_output=True, text=True, timeout=10).stdout.splitlines()
        for line in reversed(lines):
            if f"remote_name={one_id} " in line and "non-recoverable" in line:
                said = re.search(r'err="((?:[^"\\]|\\.)*)"', line)
                if said:
                    return said[1].replace("\\n", " ").replace('\\"', '"').strip()[:300]
    return ""


# ─── while netgen runs ───────────────────────────────────────────────────────

def watch_disk() -> None:
    """Once a minute: the oldest data goes before the disk is full, and with
    nothing left the database stops instead of taking the server down."""
    now = settings()
    if now["stopped"]:
        return
    free = shutil.disk_usage(_path(DATA)).free
    if free < FULL and not now.get("full"):
        logger.error("[TELEMETRY] the disk has only %d MB free: the database stops", free // MB)
        with _LOCK:
            new = settings()
            new["full"] = True
            _save(new)
        _systemctl("stop", DATABASE, seconds=150)
        return
    if now.get("full"):
        if free < KEEP_FREE:
            return
        with _LOCK:
            new = settings()
            new.pop("full", None)
            _save(new)
        write_all(reload=False)
        _systemctl("start", DATABASE)
        return
    write_all()


def begin(netgen_port: int) -> threading.Thread:
    """At the start of netgen: a new version can have new settings for both
    programs. Then watches the disk."""
    def run():
        while True:
            try:
                if installed():
                    now = settings()
                    if now.get("netgen_port") != netgen_port:
                        with _LOCK:
                            new = settings()
                            new["netgen_port"] = netgen_port
                            _save(new)
                    watch_disk()
            except Exception as exc:  # noqa: BLE001
                logger.warning("[TELEMETRY] %s", exc)
            time.sleep(60)
    thread = threading.Thread(target=run, name="telemetry", daemon=True)
    thread.start()
    return thread


def main(args: List[str]) -> int:
    if args == ["files"]:
        for entry in files():
            print(entry["program"], entry["name"], entry["url"], entry["sha256"])
        return 0 if files() else 1
    if args == ["prepare"]:
        prepare(int(os.environ.get("NETGEN_SERVER_PORT") or 0))
        print(settings()["port"])
        return 0
    if args == ["restart"]:         # new programs run at once where the old ones did
        if settings()["stopped"]:
            print("stopped")
            return 0
        try:
            start()
        except NotThere as exc:
            print(exc)
            return 1
        print("running")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
