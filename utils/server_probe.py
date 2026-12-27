"""What is on a server before netgen gets installed there, and what an
install would do to it.

One small read-only sh script, run over SSH, answers everything at once.
It has to work on any Linux and on servers with any older netgen, so it
relies on nothing that netgen itself ships. No Qt import, so it can be
tested without a display.
"""
from __future__ import annotations

import os
import re
import socket
import time
from dataclasses import dataclass, field
from shlex import quote as _shquote
from typing import Dict, List, Optional

from utils.install_log import UNSUPPORTED_REASON

# The script limits every step that could hang. This is for a server that
# stops answering altogether.
PROBE_LIMIT = 45

# "ng-" in front of every answer, so that anything a login shell prints is
# ignored. Nothing here may write, start or load anything.
_SCRIPT = r"""
PATH="$PATH:/usr/local/bin:/usr/local/sbin:/usr/sbin:/sbin"
say() { printf 'ng-%s\n' "$*"; }
have() { command -v "$1" >/dev/null 2>&1; }
if have timeout; then lim() { timeout "$@"; }; else lim() { shift; "$@"; }; fi
if [ "$(id -u)" = 0 ]; then as=; say sudo root
elif lim 5 sudo -n true >/dev/null 2>&1; then as='sudo -n'; say sudo yes
else as=; say sudo no; fi

p=$(cat /var/run/netgen-install.pid 2>/dev/null)
if [ -n "$p" ] && { kill -0 "$p" 2>/dev/null || [ -d "/proc/$p" ]; }; then say running "$p"; fi

see() {
  if have curl; then curl -s -o /dev/null --connect-timeout 4 --max-time 5 "$1"
  else
    wget -q --tries=1 --timeout=4 -O /dev/null "$1"
    rc=$?; [ $rc = 0 ] || [ $rc = 8 ]
  fi
}
# Takes up to 10 seconds behind a firewall that drops everything: meanwhile
# the rest is looked at.
(
  if ! have curl && ! have wget; then say internet notool
  elif see https://github.com/robots.txt && see https://release-assets.githubusercontent.com/
  then say internet yes; else say internet no; fi
) &

say arch "$(uname -m)"
say kernel "$(uname -r)"
say os "$(sed -n 's/^PRETTY_NAME=//p' /etc/os-release 2>/dev/null | tr -d '"')"
say osid "$(sed -n 's/^ID=//p' /etc/os-release 2>/dev/null | tr -d '"')" \
  "$(sed -n 's/^VERSION_ID=//p' /etc/os-release 2>/dev/null | tr -d '"')"
if [ -d /run/systemd/system ]; then say systemd yes; else say systemd no; fi
have python3 && say python "$(python3 --version 2>&1 | tr -d '\r' | sed -n 's/^Python //p')"

unit=; file=; exe=
for u in netgen-server ostg-server; do
  for d in /etc/systemd/system /lib/systemd/system /usr/lib/systemd/system; do
    if [ -z "$unit" ] && [ -e "$d/$u.service" ]; then unit=$u; file=$d/$u.service; fi
  done
done
if [ -n "$unit" ]; then
  exe=$(sed -n 's/^ExecStart=//p' "$file" 2>/dev/null | head -n 1)
  say service "$unit $(lim 5 systemctl is-active "$unit" 2>/dev/null | head -n 1)"
fi
if [ -x /opt/netgen-server/bin/netgen-install ]; then
  say files package
  if grep -q -e --dpdk-only /opt/netgen-server/bin/netgen-install 2>/dev/null
  then say dpdkonly yes; else say dpdkonly no; fi
elif [ -d /opt/netgen ] || [ -d /opt/OSTG ]; then say files old
fi

version() {
  for i in "$@"; do
    [ -d "$i" ] || continue
    v=${i##*/ostg_trafficgen-}
    say version "${v%.dist-info}"
    return 0
  done
  return 1
}
package() { version /opt/netgen-server/netgen-venv/lib/python3*/site-packages/ostg_trafficgen-*.dist-info; }
wheel() {
  version /usr/local/lib/python3*/dist-packages/ostg_trafficgen-*.dist-info \
    /usr/local/lib/python3*/site-packages/ostg_trafficgen-*.dist-info \
    /usr/lib/python3*/dist-packages/ostg_trafficgen-*.dist-info \
    /usr/lib/python3*/site-packages/ostg_trafficgen-*.dist-info \
    /opt/netgen/*/lib/python3*/site-packages/ostg_trafficgen-*.dist-info \
    /opt/OSTG/*/lib/python3*/site-packages/ostg_trafficgen-*.dist-info
}
# Both may be there; the service says which one is in use.
case $exe in */opt/netgen-server/*|'') package || wheel ;; *) wheel || package ;; esac

port=$(printf '%s\n' "$exe" | sed -n 's/.*--port[ =]\([0-9][0-9]*\).*/\1/p')
[ -n "$port" ] || port=$(sed -n 's/^Environment="*PORT=\([0-9][0-9]*\).*/\1/p' "$file" 2>/dev/null | tail -n 1)
api() {
  if have curl; then curl -s -f --noproxy '*' --connect-timeout 3 --max-time 6 "http://127.0.0.1:${port:-5050}$1"
  else http_proxy= HTTP_PROXY= wget -q --tries=1 --timeout=6 -O - "http://127.0.0.1:${port:-5050}$1"
  fi 2>/dev/null | tr -d ' \n'
}
h=$(api /api/health)
case $h in *'"status":"ok"'*)
  say api "$(printf '%s\n' "$h" | sed -n 's/.*"netgen_version":"\([^"]*\)".*/\1/p')"
  say devices "$(api /api/device/database/devices |
    sed -n -e 's/^{"count":\([0-9]*\),.*/\1/p' -e 's/.*,"count":\([0-9]*\)}$/\1/p' | head -n 1)"
  s=$(api '/api/streams/stats?status=Running')
  case $s in *'"active_streams"'*)
    say streams "$(printf '%s\n' "$s" | sed 's/"status":"Running"/\
&/g' | grep -c '^"status":"Running"')" ;;
  esac ;;
esac

# Who has the port that netgen needs? Its own service may: it is restarted.
if have ss; then
  l=$(lim 5 $as ss -Hltnp 'sport = :5050' 2>/dev/null | head -n 1)
  if [ -n "$l" ]; then
    who=
    for i in $(printf '%s\n' "$l" | tr ',' '\n' | sed -n 's/^pid=\([0-9]*\).*/\1/p'); do
      case $(cat "/proc/$i/cgroup" 2>/dev/null) in
        */netgen-server.service*) who=netgen; break ;;
        */ostg-server.service*) who=older ;;
        *) case $(tr '\0' ' ' 2>/dev/null <"/proc/$i/cmdline") in
             *ostg-server*|*run_tgen_server*) who=${who:-byhand} ;;
           esac ;;
      esac
    done
    name=$(printf '%s\n' "$l" | sed -n 's/.*users:(("\([^"]*\)",pid=\([0-9]*\).*/\2 \1/p')
    say port "${who:-other} $name"
  else say port free; fi
fi

if have docker; then
  v=$(lim 6 $as docker version --format '{{.Server.Version}}' 2>/dev/null | head -n 1)
  if [ -n "$v" ]; then say docker running "$v"
  elif [ "$(lim 5 systemctl is-active docker 2>/dev/null)" = active ]; then say docker running
  else say docker stopped; fi
else say docker missing; fi

# A dry run (-n): loads nothing, and knows a module built into the kernel.
if [ -d /sys/module/vrf ]; then say vrf yes
elif have modprobe; then
  if lim 5 modprobe -n vrf >/dev/null 2>&1; then say vrf yes; else say vrf no; fi
fi

# As the netgen server looks for it (pkg_config_env() in utils/dpdk_tx_worker.py):
# netgen's own DPDK first. install_dpdk.sh puts it there when the usual place
# has one of somebody else.
m=$(uname -m)-linux-gnu
PKG_CONFIG_PATH=/opt/netgen-dpdk/lib/$m/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}
for d in /usr/local/lib/$m /usr/local/lib /usr/local/lib64; do
  PKG_CONFIG_PATH="$PKG_CONFIG_PATH:$d/pkgconfig"
done
export PKG_CONFIG_PATH
v=$(lim 5 pkg-config --modversion libdpdk 2>/dev/null)
libs=$(lim 5 pkg-config --variable=libdir libdpdk 2>/dev/null)
if [ -z "$v" ] && ldconfig -p 2>/dev/null | grep -q 'librte_eal'; then v=yes; fi
say dpdklibs "${v:-no}"
# The program that the server would start (_resolve_tx_worker_bin() there).
starts() {
  [ -n "$1" ] && [ -e "$1" ] || return 1
  w="ok $1"
  # Built for another DPDK version it is there, but does not start. The
  # server tells it where the libraries are; ldd does not know that.
  if have ldd && (
    LD_LIBRARY_PATH="${libs:+$libs:}/usr/local/lib/$m:/usr/local/lib"
    export LD_LIBRARY_PATH
    lim 5 ldd "$1" 2>/dev/null
  ) | grep -q 'not found'; then w="broken $1"; fi
}
# In the Python that netgen runs in: what the netgen package brought.
brought() {
  for i in "$@"; do starts "$i/resources/dpdk/tx_worker/build/tx_worker" && return; done
  return 1
}
in_package() { brought /opt/netgen-server/netgen-venv/lib/python3*/site-packages; }
in_wheel() {
  brought /usr/local/lib/python3*/dist-packages /usr/local/lib/python3*/site-packages \
    /usr/lib/python3*/dist-packages /usr/lib/python3*/site-packages \
    /opt/netgen/*/lib/python3*/site-packages /opt/OSTG/*/lib/python3*/site-packages
}
set_by_user=
if [ -n "$unit" ]; then
  set_by_user=$(lim 5 systemctl show -p Environment "$unit" 2>/dev/null |
    sed -n 's/^Environment=\(.* \)*TX_WORKER_BIN=\([^ ]*\).*/\2/p')
fi
w=no
starts "$set_by_user" || starts /usr/local/bin/tx_worker ||
  starts /opt/netgen/resources/dpdk/tx_worker/build/tx_worker ||
  starts /opt/OSTG/resources/dpdk/tx_worker/build/tx_worker ||
  case $exe in */opt/netgen-server/*|'') in_package || in_wheel ;; *) in_wheel || in_package ;; esac
say worker "$w"
n=0
for f in /sys/kernel/mm/hugepages/hugepages-*/nr_hugepages; do
  if [ -r "$f" ]; then n=$((n + $(cat "$f"))); fi
done
say hugepages "$n"

if have ollama; then
  if [ "$(lim 5 systemctl is-active ollama 2>/dev/null)" = active ]; then say ollama running
  else say ollama stopped; fi
else say ollama missing; fi

for d in /opt /tmp; do
  t=$d; [ -d "$t" ] || t=/
  # What a failed attempt left is removed before the next one.
  case $d in
    /opt) set -- /opt/netgen-server.failed /opt/netgen-server.new /opt/netgen-server.deleting ;;
    *) set -- /tmp/netgen-install.* ;;
  esac
  old=$(lim 6 $as du -skx "$@" 2>/dev/null | awk '{n += $1} END {print n + 0}')
  say space "$d $(df -Pk "$t" 2>/dev/null | awk -v old="${old:-0}" \
    'NR==2 && $4 ~ /^[0-9]+$/ {printf "%.0f", $4 + old}')"
done
wait
say end
"""


def probe_command() -> str:
    return f"sh -c {_shquote(_SCRIPT)}"


# ───────────────────────────────────────────────────────────── the answer


@dataclass
class ServerState:
    """What the server said. None or "" = it did not say."""
    host: str = ""
    user: str = "root"
    complete: bool = False          # the script ran to its end
    sudo: Optional[bool] = None     # may act as root
    install_pid: str = ""           # an install that is running right now
    arch: str = ""
    kernel: str = ""
    os_name: str = ""
    os_id: str = ""                 # "ubuntu 24.04"
    systemd: Optional[bool] = None
    port: str = ""                  # who has port 5050: free, netgen, older, byhand, other
    port_owner: str = ""            # "1234 nginx"
    python: str = ""
    version: str = ""               # installed netgen
    unit: str = ""                  # its systemd service, and
    service: str = ""               # what systemd says about it
    files: str = ""                 # "package", "old" or ""
    dpdk_only: bool = False         # its installer can add DPDK alone
    api: bool = False               # the netgen server answers
    devices: Optional[int] = None
    streams: Optional[int] = None
    docker: str = ""                # running, stopped, missing
    docker_version: str = ""
    vrf: Optional[bool] = None
    dpdk_libs: str = ""             # a version, "yes", "no"
    worker: str = ""                # ok, broken, no
    worker_path: str = ""
    hugepages: Optional[int] = None
    ollama: str = ""                # running, stopped, missing
    internet: Optional[bool] = None  # can reach GitHub
    can_download: Optional[bool] = None  # ... and has curl or wget
    space: Dict[str, int] = field(default_factory=dict)  # free KB
    # Who answered, see expect_host_key().
    host_key: list = field(default_factory=list, compare=False, repr=False)

    @property
    def installed(self) -> bool:
        return bool(self.version or self.unit or self.files or self.api)

    @property
    def running(self) -> bool:
        return self.api or self.service == "active"

    @property
    def dpdk_missing(self) -> List[str]:
        """The parts of DPDK known to be missing."""
        parts = []
        if self.dpdk_libs == "no":
            parts.append("libraries")
        if self.worker == "no":
            parts.append("traffic program")
        elif self.worker == "broken":
            parts.append("traffic program that fits the libraries")
        if self.hugepages == 0:
            parts.append("reserved memory (hugepages)")
        return parts

    @property
    def dpdk_ready(self) -> bool:
        return bool(self.dpdk_libs and self.worker == "ok"
                    and self.hugepages and not self.dpdk_missing)

    @property
    def dpdk_partly(self) -> bool:
        """Some of it is there, and something is missing. A program that does
        not start is no part of it: every netgen package brings one, and it
        needs the libraries."""
        return bool(self.dpdk_missing) and not (
            self.dpdk_libs == "no" and self.worker in ("no", "broken"))


def _number(text: str) -> Optional[int]:
    return int(text) if re.fullmatch(r"[0-9]{1,15}", text) else None


def _plain(text: str) -> str:
    """The server's own words are shown to the user: one short line."""
    return re.sub(r"[^\w .,:()/+~@-]", "", text).strip()[:80]


def parse_probe(text: str, host: str = "", user: str = "root") -> ServerState:
    s = ServerState(host=host, user=user)
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw.startswith("ng-"):
            continue
        key, _, value = raw[3:].partition(" ")
        value = _plain(value)
        first, _, rest = value.partition(" ")
        if key == "sudo":
            s.sudo = value in ("root", "yes")
        elif key == "running":
            s.install_pid = value if value.isdigit() else ""
        elif key in ("arch", "kernel", "python"):
            setattr(s, key, value)
        elif key == "os":
            s.os_name = value
        elif key == "osid":
            s.os_id = value.lower()
        elif key == "systemd":
            s.systemd = value == "yes"
        elif key == "port":
            s.port, s.port_owner = first, rest
        elif key == "service":
            s.unit, s.service = first, rest
        elif key == "files":
            s.files = value
        elif key == "dpdkonly":
            s.dpdk_only = value == "yes"
        elif key == "version":
            if not s.version and version_key(value):
                s.version = value
        elif key == "api":
            s.api = True
            # Two Pythons may each hold a netgen: this is the one in use.
            if version_key(value):
                s.version = value
        elif key == "devices":
            s.devices = _number(value)
        elif key == "streams":
            s.streams = _number(value)
        elif key == "docker":
            s.docker, s.docker_version = first, rest
        elif key == "vrf":
            s.vrf = value == "yes"
        elif key == "dpdklibs":
            s.dpdk_libs = value
        elif key == "worker":
            s.worker, s.worker_path = first, rest
        elif key == "hugepages":
            s.hugepages = _number(value)
        elif key == "ollama":
            s.ollama = value
        elif key == "internet":
            s.internet = {"yes": True, "no": False}.get(value)
            s.can_download = {"yes": True, "no": False, "notool": False}.get(value)
        elif key == "space":
            free = _number(rest)
            if free is not None:
                s.space[first] = free
        elif key == "end":
            s.complete = True
    return s


GET_DOCKER = ("Install it in the admin console, under Basic tools. Or on the "
              "server: sudo apt update && sudo apt install docker.io")   # new: no lists yet
START_DOCKER = "sudo systemctl enable --now docker"

# What the installer in the package insists on. Checked here as well: before
# 230 MB are copied, and before the server that is there is touched.
SUPPORTED_SYSTEMS = ("ubuntu 22.04", "ubuntu 24.04", "ubuntu 26.04")   # SUPPORTED_DISTROS there
# The last release whose installer refuses a system that was added later.
TOO_OLD_FOR = {"ubuntu 26.04": (0, 5, 429)}
SERVER_PORT = 5050
# In KB. The unpacked package has 700 MB, and the installer wants 1 GB beside it.
NEEDED_IN_OPT = 1750 * 1024
NEEDED_IN_TMP = 260 * 1024
NEEDED_FOR_DPDK = 2048 * 1024


def _in_the_way(s: ServerState, source: Source) -> List[str]:
    """What the package can't be installed with, a sentence or two each."""
    out, host = [], s.host
    if s.arch and s.arch != "x86_64":
        out.append(f"{host} has a {s.arch} processor. The server package only runs on x86_64.")
    if s.os_id and s.os_id not in SUPPORTED_SYSTEMS:
        out.append(f"{host} runs {s.os_name or s.os_id}. netgen needs Ubuntu 22.04, 24.04 or 26.04.")
    elif source.kind == "release" and version_key(source.version) \
            and version_key(source.version) <= TOO_OLD_FOR.get(s.os_id, ()):
        out.append(f"{host} runs {s.os_name or s.os_id}. The newest release on GitHub, "
                   f"v{source.version}, does not know that system yet. Install a newer "
                   f"server package with \"File on this computer\".")
    if s.systemd is False:
        out.append(f"{host} does not run systemd, which starts netgen. A container, for "
                   f"example, has none. Use a real or a virtual server.")
    if s.port == "older":
        out.append(f"The older netgen service ostg-server runs on {host} and uses port "
                   f"{SERVER_PORT}. Its devices are not taken over. To replace it, first run "
                   f"on the server: sudo systemctl disable --now ostg-server")
    elif s.port == "byhand":
        pid = s.port_owner.partition(" ")[0]
        out.append(f"netgen was started by hand on {host} and uses port {SERVER_PORT}. "
                   f"Stop it first, on the server: sudo kill {pid}")
    elif s.port == "other":
        pid, _, name = s.port_owner.partition(" ")
        who = f"another program ({name}, process {pid})" if name else "another program"
        out.append(f"Port {SERVER_PORT} on {host} is used by {who}, and netgen needs it. "
                   f"Stop that program first.")
    for place, needed in (("/opt", NEEDED_IN_OPT), ("/tmp", NEEDED_IN_TMP)):
        free = s.space.get(place)
        if free is not None and free < needed:
            out.append(f"Not enough disk space in {place} on {host}: netgen needs "
                       f"{_size(needed)}, {_size(free)} is free.")
    return out


def _size(kb: int) -> str:
    return f"{kb / 1048576:.1f} GB" if kb >= 1048576 else f"{kb // 1024} MB"


class ProbeError(Exception):
    """str(error) is a plain reason why the server could not be checked."""


def expect_host_key(client, known: list) -> None:
    """Have ``client`` log in only to the computer that answered first.
    ``known`` is empty before the first login and holds its host key after
    that. Any other computer gives paramiko.BadHostKeyException, before it is
    sent the user or the password."""
    import paramiko

    class First(paramiko.MissingHostKeyPolicy):
        def missing_host_key(self, _client, name, key):
            if known:
                raise paramiko.BadHostKeyException(name, key, known[0][1])
            known.append((name, key))

    for name, key in known:
        client.get_host_keys().add(name, key.get_name(), key)
    client.set_missing_host_key_policy(First())


def login_problem(error: Exception) -> str:
    """Why an SSH login failed, in words that help. paramiko says for example
    "No existing session" when the server is still starting."""
    import paramiko
    text = str(error) or repr(error)
    if isinstance(error, paramiko.PasswordRequiredException):
        return "The key file is locked with a passphrase."
    if isinstance(error, paramiko.AuthenticationException):
        return "The server refused the user, or the password or key."
    if isinstance(error, socket.gaierror):
        return "This computer can't find a server with that name."
    if isinstance(error, TimeoutError):
        return "It did not answer in time. Is it switched on and reachable?"
    if isinstance(error, (ConnectionRefusedError,
                          paramiko.ssh_exception.NoValidConnectionsError)):
        return "Connection refused. No SSH server answers on this port."
    if isinstance(error, (paramiko.SSHException, EOFError, ConnectionError)) \
            and re.search(r"banner|No existing session|reset by peer", text):
        return ("The port is open, but no SSH server answers yet. If the "
                "server was just started, try again in a minute.")
    return text


def check(host: str, user: str, port: int = 22, password: Optional[str] = None,
          key_path: Optional[str] = None) -> ServerState:
    """Log in, run the script, log out. Blocks: call it off the UI thread.
    Raises ProbeError when the login does not work."""
    try:
        import paramiko
    except Exception as e:
        raise ProbeError(f"This client can't use SSH: {e}. "
                         f"Install paramiko (pip install paramiko).") from e
    client = paramiko.SSHClient()
    host_key: list = []
    expect_host_key(client, host_key)
    try:
        login = dict(hostname=host, username=user, port=int(port), timeout=10)
        if key_path:
            login["key_filename"] = key_path
        else:
            login["password"] = password or ""
        try:
            client.connect(**login)
        except Exception as e:
            raise ProbeError(f"Can't log in to {user}@{host}:{port}: "
                             f"{login_problem(e)}") from e
        try:
            text = _run_limited(client, probe_command(), PROBE_LIMIT)
        except Exception as e:
            raise ProbeError(
                f"Could not run commands on {host}: {str(e) or repr(e)}") from e
        state = parse_probe(text, host, user)
        state.host_key = host_key
        return state
    finally:
        try:
            client.close()
        except Exception:
            pass


def _run_limited(client, command: str, seconds: float) -> str:
    """The command's output, or what there is of it after ``seconds``."""
    _, out, _ = client.exec_command(command, timeout=15)
    channel = out.channel
    channel.settimeout(1.0)
    data, end = b"", time.monotonic() + seconds
    try:
        while time.monotonic() < end:
            try:
                part = channel.recv(32768)
            except socket.timeout:
                continue
            if not part:
                break
            data += part
            if b"ng-end" in data:
                break
    finally:
        channel.close()
    return data.decode("utf-8", errors="replace")


# ───────────────────────────────────────────────────── as a list to read

OK, NONE, WARN, UNKNOWN = "ok", "none", "warn", "unknown"
MARKS = {OK: "✓", NONE: "–", WARN: "!", UNKNOWN: "?"}


@dataclass(frozen=True)
class Check:
    mark: str
    name: str
    text: str

    @property
    def log_line(self) -> str:
        tag = "[warn] " if self.mark == WARN else f"{MARKS[self.mark]} "
        return f"[check] {tag}{self.name}: {self.text}"


def count(n: int, what: str) -> str:
    return f"{n} {what}" if n == 1 else f"{n} {what}s"


def _gb(kb: int) -> str:
    gb = kb / (1024 * 1024)
    return f"{gb:.0f} GB" if gb >= 10 else f"{gb:.1f} GB"


def checks(s: ServerState) -> List[Check]:
    """What is there and what is missing, one short line each."""
    unknown = "could not be checked"
    out = []

    if not s.installed:
        out.append(Check(NONE, "netgen server", "not installed") if s.complete
                   else Check(UNKNOWN, "netgen server", unknown))
    else:
        parts = [f"v{s.version}" if s.version else "installed, version unknown",
                 "running" if s.running else "not running"]
        if s.api and s.devices is not None:
            parts.append(count(s.devices, "device"))
        if s.api and s.streams is not None:
            parts.append(count(s.streams, "running stream"))
        out.append(Check(OK if s.running else WARN, "netgen server", ", ".join(parts)))

    if s.sudo is False:
        out.append(Check(WARN, "Rights", f"user {s.user} needs sudo without a password"))

    if s.docker == "running":
        version = f" ({s.docker_version})" if s.docker_version else ""
        out.append(Check(OK, "Docker", f"running{version}"))
    elif s.docker == "stopped":
        out.append(Check(WARN, "Docker", "installed but not running. "
                                         "BGP, OSPF, IS-IS and DHCP need it. "
                                         f"On the server: {START_DOCKER}"))
    elif s.docker == "missing":
        out.append(Check(WARN, "Docker", "not installed. "
                                         "BGP, OSPF, IS-IS and DHCP need it. "
                                         f"{GET_DOCKER}"))
    else:
        out.append(Check(UNKNOWN, "Docker", unknown))

    if s.vrf:
        out.append(Check(OK, "VRF kernel module", "found"))
    elif s.vrf is False:
        out.append(Check(
            WARN, "VRF kernel module", "missing. BGP, OSPF and IS-IS need it. "
            f"On Ubuntu: sudo apt install linux-modules-extra-{s.kernel}"))
    else:
        out.append(Check(UNKNOWN, "VRF kernel module", unknown))

    out.append(_dpdk_check(s, unknown))

    if s.ollama in ("running", "stopped"):
        out.append(Check(OK, "Ollama (AI assistant)",
                         "running" if s.ollama == "running" else "installed, not running"))
    elif s.ollama == "missing":
        out.append(Check(NONE, "Ollama (AI assistant)", "not installed (optional)"))
    else:
        out.append(Check(UNKNOWN, "Ollama (AI assistant)", unknown))

    if s.internet:
        out.append(Check(OK, "Internet", "the server can reach GitHub"))
    elif s.internet is False:
        out.append(Check(NONE, "Internet", "the server can't reach GitHub"))
    elif s.can_download is False:
        out.append(Check(UNKNOWN, "Internet",
                         "can't be checked, the server has no curl or wget"))
    else:
        out.append(Check(UNKNOWN, "Internet", unknown))

    if s.space:
        low = s.space.get("/opt", 1 << 40) < 4 * 1024 * 1024
        text = ", ".join(f"{_gb(kb)} in {place}" for place, kb in s.space.items())
        out.append(Check(WARN if low else OK, "Free space", text))
    else:
        out.append(Check(UNKNOWN, "Free space", unknown))
    return out


def missing_for_protocols(s: Optional[ServerState]) -> List[str]:
    """What the installed server still needs for BGP, OSPF, IS-IS and DHCP,
    a sentence each with what to do. netgen itself runs without it, and finds
    it as soon as it is there."""
    out = []
    if s is not None and s.docker == "missing":
        out.append("Docker is not installed. BGP, OSPF, IS-IS and DHCP need it. "
                   f"{GET_DOCKER}")
    elif s is not None and s.docker == "stopped":
        out.append("Docker is not running. BGP, OSPF, IS-IS and DHCP need it. "
                   f"On the server: {START_DOCKER}")
    if s is not None and s.vrf is False:
        out.append("The VRF kernel module is missing. BGP, OSPF and IS-IS need it. "
                   f"On the server: sudo apt update && "
                   f"sudo apt install linux-modules-extra-{s.kernel}")
    return out


def _dpdk_check(s: ServerState, unknown: str) -> Check:
    if s.dpdk_ready:
        version = f" ({s.dpdk_libs})" if s.dpdk_libs != "yes" else ""
        return Check(OK, "DPDK", f"installed{version}")
    if s.dpdk_partly:
        return Check(NONE, "DPDK", "incomplete, missing: " + ", ".join(s.dpdk_missing))
    if s.dpdk_missing:
        return Check(NONE, "DPDK", "not installed")
    return Check(UNKNOWN, "DPDK", unknown)


# ───────────────────────────────────────────────── what an install will do


def version_key(version: str) -> tuple:
    """(0, 5, 428) for "0.5.428"; () when it is no version."""
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)+[\w.+-]*", version or ""):
        return ()
    return tuple(int(x) for x in re.findall(r"\d+", version)[:4])


def is_older(a: str, b: str) -> bool:
    """a is an older version than b. 0.5.430rc1 comes before 0.5.430. False
    when one of them is no version."""
    def key(version):
        release, rest = re.match(r"([\d.]*)(.*)", version).groups()
        numbers = version_key(release)
        return numbers and (numbers + (0,) * 4)[:4] + (not re.match(r"[._-]?(dev|a|b|rc)", rest),)
    first, second = key(a or ""), key(b or "")
    return bool(first and second) and first < second


def version_in_name(path: str) -> str:
    """The version in a package's or wheel's file name, else ""."""
    m = re.search(r"-(\d+(?:\.\d+)+)(?:-|\.tar\.gz$)", os.path.basename(path or ""))
    return m.group(1) if m else ""


@dataclass(frozen=True)
class Source:
    """What gets installed, and from where."""
    kind: str                   # "release", "package" (a file) or "wheel" (a file)
    version: str = ""
    label: str = ""             # "v0.5.428, 196 MB" or the file's name
    automatic: bool = False     # release: the server downloads it if it can


FRESH, UPGRADE, REINSTALL, OLDER, REPLACE, UNSURE = (
    "fresh", "upgrade", "reinstall", "older", "replace", "unsure")


@dataclass
class Plan:
    host: str
    kind: str
    title: str
    action: str                             # text of the button that starts it
    steps: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    blockers: List[str] = field(default_factory=list)  # can't be done at all
    default_cancel: bool = False
    offer_dpdk_only: bool = False
    server_downloads: bool = False
    dpdk: bool = False                      # ask the installer for DPDK
    dpdk_not_asked: str = ""                # ticked, but this is in the way


NO_INTERNET_FOR_DPDK = "the server has no internet connection"


def make_plan(s: ServerState, source: Source, dpdk: bool) -> Plan:
    host, new, old = s.host, source.version, s.version
    to = f"v{new}" if new else "the picked version"
    if not s.complete and not s.installed:
        plan = Plan(host, UNSURE, f"Install netgen {to} on {host}", "Install")
        plan.warnings.append("The server could not be checked completely.")
    elif not s.installed:
        plan = Plan(host, FRESH, f"Install netgen {to} on {host}", "Install")
    elif not (version_key(old) and version_key(new)):
        plan = Plan(host, REPLACE, f"Replace netgen on {host} with {to}", "Replace")
        plan.warnings.append(
            "netgen is already on the server, but its version is unknown."
            if not version_key(old) else
            f"netgen v{old} is already on the server.")
    elif is_older(old, new):
        plan = Plan(host, UPGRADE, f"Upgrade netgen on {host} from v{old} to {to}", "Upgrade")
    elif not is_older(new, old):
        plan = Plan(host, REINSTALL, f"netgen {to} is already on {host}", "Reinstall")
    else:
        plan = Plan(host, OLDER, f"{host} has a newer netgen (v{old}) than this package ({to})",
                    "Install older version", default_cancel=True)
        plan.warnings.append(f"This would replace v{old} with the older {to}.")

    if s.sudo is False:
        plan.blockers.append(
            f"User {s.user} needs sudo without a password on {host}. "
            f"Set that up, or log in as root.")
    if source.kind != "wheel":
        plan.blockers += _in_the_way(s, source)

    _plan_transfer(plan, s, source)
    if plan.kind == REINSTALL:
        plan.steps.append(f"Install the same version ({to}) again.")
        if s.dpdk_ready:
            plan.default_cancel = True  # nothing is missing
    if s.installed and (s.running or not s.complete):
        plan.steps.append("Restart the netgen server.")
        interrupted = _interrupted(s)
        if interrupted:
            plan.warnings.append(interrupted)
    _plan_dpdk(plan, s, source, dpdk)
    return plan


def _plan_transfer(plan: Plan, s: ServerState, source: Source) -> None:
    if source.kind != "release":
        plan.steps.append(f"This computer copies {source.label} to the server.")
        if source.kind == "wheel":
            if s.internet is False:
                plan.warnings.append(
                    "This older kind of package needs internet on the server. "
                    "The server has none, so the install will probably fail. "
                    "Use the full package instead.")
            if s.complete and version_key(s.python) < (3, 9):
                plan.warnings.append(
                    "This older kind of package needs Python 3.9 or newer on the server.")
        return
    # Unknown: let the server try. This computer steps in when that fails.
    plan.server_downloads = source.automatic and s.can_download is not False
    what = f"the full package ({source.label})"
    if plan.server_downloads:
        plan.steps.append(f"The server downloads {what} from GitHub.")
    elif source.automatic:
        why = ("the server can't reach GitHub" if s.internet is False
               else "the server has no curl or wget")
        plan.steps.append(f"This computer downloads {what} from GitHub and "
                          f"copies it over, because {why}.")
    else:
        plan.steps.append(f"This computer downloads {what} from GitHub and copies it over.")


def _interrupted(s: ServerState) -> str:
    if not s.running:
        return ""
    if s.devices is None and s.streams is None:
        return "Devices and streams that are running now will be interrupted."
    parts = [count(n, what) for n, what in (
        (s.devices, "device"), (s.streams, "running stream")) if n]
    if not parts:
        return ""
    return " and ".join(parts) + " will be interrupted."


def _plan_dpdk(plan: Plan, s: ServerState, source: Source, wanted: bool) -> None:
    if not wanted:
        plan.steps.append("Leave DPDK as it is." if s.dpdk_ready
                          else "Do not install DPDK (not ticked).")
        return
    # The package that is on the server now is this one or a newer one, so
    # its installer shows what this one can do. (Not for a picked file: a
    # newer build may carry the same version.)
    can_not = (plan.kind in (REINSTALL, OLDER) and source.kind == "release"
               and s.files == "package" and not s.dpdk_only)
    if s.dpdk_ready and (s.internet is False or can_not):
        plan.steps.append("Leave DPDK as it is.")
        return
    if s.internet is False:
        plan.dpdk_not_asked = NO_INTERNET_FOR_DPDK
        plan.warnings.append(
            "DPDK will not be installed: it needs internet on the server.")
        return
    if can_not:
        plan.dpdk_not_asked = UNSUPPORTED_REASON
        plan.default_cancel = True  # it would not bring what is missing
        plan.warnings.append(
            f"DPDK will not be installed: netgen v{source.version} can't do that. "
            f"To get DPDK, use Tools > DPDK > Setup DPDK.")
        return
    plan.dpdk = True
    if not s.dpdk_ready and s.space.get("/opt", 1 << 40) < NEEDED_IN_OPT + NEEDED_FOR_DPDK:
        plan.warnings.append(
            f"DPDK needs {_size(NEEDED_FOR_DPDK)} more in /opt. With too little space only "
            f"netgen is installed.")
    plan.steps.append(
        "Check DPDK and bring it up to date." if s.dpdk_ready else
        "Install DPDK: 10 to 30 minutes, reserves memory (hugepages).")
    plan.offer_dpdk_only = bool(
        plan.kind in (REINSTALL, OLDER) and s.dpdk_only and s.dpdk_missing
        and not plan.blockers)


ONLY_DPDK_STEP = ("Install DPDK: 10 to 30 minutes, reserves memory "
                  "(hugepages). netgen stays as it is.")
