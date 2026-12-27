"""FRR 8.5.2 model + Flask rig shared by the test_v05428_ospf_* files.

Every rule in ``FakeFrr`` was read off a real FRR 8.5.2 (the lab's own
container image), including the exact answers:

* ``shutdown`` / ``no shutdown`` do not exist under ``router ospf`` or
  ``router ospf6``.
* OSPFv2 has two forms that exclude each other, and the refusals carry no
  "%": ``network N area A`` under the router ("Please remove all ip ospf
  area x.x.x.x commands first.") and ``ip ospf area A`` on the interface
  ("Please remove all network commands first."). A device starts in the
  interface form, because frr.conf.template says so.
* a different area on an interface is refused, not replaced, by both
  daemons ("Must remove previous area config ...", "X already attached to
  Area Y"), again without a "%".
* entering ``router ospf6`` creates the instance, and the template's
  ``ipv6 ospf6 area`` line then brings OSPFv3 up.
* a line unknown in the current node is tried in the parent node, so one
  bogus ``interface TG 0 - ngt0`` moves every following line and ``exit``
  one level up.
* with a static default route in the VRF (the gateway of the device),
  ``redistribute static`` starts a timer in ospfd that "no router ospf" leaves
  behind: signal 11, also after "no redistribute static". Only ``no
  default-information originate`` after ``... originate always`` stops it, and
  the neighbors see that default route unless a route-map denies it.
  ospf6d has no such timer.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch


REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
os.environ.setdefault(
    "NETGEN_DB_PATH",
    str(Path(tempfile.gettempdir()) / f"netgen_v05428_ospf_{os.getpid()}.db"),
)

DEVICE_ID = "49ee7342-fd01-4a51-9d3f-000000000001"
DEVICE_NAME = "ospfA"
VRF = "vrf-49ee7342fd0"
VRF_SUFFIX = f" vrf {VRF}"
V4, V6 = f"router ospf{VRF_SUFFIX}", f"router ospf6{VRF_SUFFIX}"
FAMILY = {"IPv4": ("router ospf", "ip ospf area"), "IPv6": ("router ospf6", "ipv6 ospf6 area")}

BGP_ISIS_BLOCKS = [
    [f"router bgp 65001{VRF_SUFFIX}", " bgp router-id 192.255.0.11",
     " neighbor 10.77.0.2 remote-as 65002", " !", " address-family ipv4 unicast",
     "  neighbor 10.77.0.2 route-map RM-EXPORT-10-77-0-2 out", " exit-address-family"],
    [f"router isis CORE{VRF_SUFFIX}", " is-type level-2-only", " net 49.0001.1922.5500.0011.00"],
]


class ExecResult:
    def __init__(self, exit_code=0, output=b""):
        self.exit_code = exit_code
        self.output = output


def _area(value):
    from utils.ospf import normalize_ospf_area_id
    return normalize_ospf_area_id(value)


class FakeFrr:
    def __init__(self, iface="ngt0", template=True):
        self.ifaces = {}        # name -> list of lines
        self.routers = {}       # "router ospf vrf X" -> list of lines
        self.route_maps = {}    # name -> list of lines
        self.prefix_lists = []  # full lines
        self.routes = []        # "ip route P Null0" (all in the device's VRF)
        self.static_blocks = []
        self.sessions = []
        self.answers = []       # vtysh output of every session
        self.reject = {}        # line -> answer
        self.running_config_result = None
        self.saved = None
        self.neighbors = {"IPv4": 0, "IPv6": 0}
        self.denying = set()    # route-maps that permit nothing
        self.timers = set()     # the "router ospf" lines that ospfd would crash with
        self._lock = threading.Lock()
        self.ifaces["lo"] = [
            "ip address 192.255.0.11/32", "ip ospf passive",
            "ip router isis CORE", "ipv6 ospf6 passive"]
        if iface:
            self.ifaces[iface] = ["description Uplink-interface", "ip router isis CORE"]
            if template:  # ostg_docker/frr.conf.template
                self.ifaces[iface] += [
                    "ip ospf area 0.0.0.0", "ip ospf dead-interval 40",
                    "ipv6 ospf6 area 0.0.0.0", "no ip ospf passive"]

    # -- container API ----------------------------------------------------

    def exec_run(self, cmd, *_a, **_kw):
        text = cmd if isinstance(cmd, str) else " ".join(cmd)
        heredoc = re.search(r"<< 'EOF'\n(.*?)\nEOF", text, re.S)
        if heredoc:
            return ExecResult(0, self.session(heredoc.group(1)).encode())
        if "show running-config" in text:
            if isinstance(self.running_config_result, Exception):
                raise self.running_config_result
            return self.running_config_result or ExecResult(0, self.running_config().encode())
        show = re.search(r"show (ip ospf|ipv6 ospf6)( vrf \S+)?( neighbor)?( json)?'", text)
        if show:
            return ExecResult(0, self._show(*show.groups()).encode())
        return ExecResult(1 if "/proc" in text else 0, b"")

    def _show(self, what, vrf, neighbor, _json):
        family = "IPv4" if what == "ip ospf" else "IPv6"
        header = FAMILY[family][0] + (vrf or "")
        running = header in self.routers
        if neighbor:
            return json.dumps({} if not running else {"neighbors": {} if family == "IPv4" else []})
        if not running:
            return f"% {what} is not enabled"
        return (" OSPF Routing Process, Router ID: 192.255.0.11\n" if family == "IPv4"
                else " OSPFv3 Routing Process (0) with Router-ID 192.255.0.11\n Running 00:00:09\n")

    # -- vtysh ------------------------------------------------------------

    def session(self, script):
        with self._lock:
            lines = [l.strip() for l in script.splitlines() if l.strip()]
            self.sessions.append(lines)
            self._node, self._cur = "exec", None
            out = []
            for line in lines:
                answer = self.reject[line] if line in self.reject else self._run(line)
                out.append(f"x({self._node})# {line}")
                if answer:
                    out.append(answer)
            self.answers.append("\n".join(out))
            return self.answers[-1]

    def _run(self, line):
        node = self._node
        while node:
            answer = getattr(self, f"_in_{node}")(line, line.split())
            if answer is not None:
                return answer
            node = {"interface": "config", "router": "config", "map": "config"}.get(node)
        return f"% Unknown command:  {line}"

    def _in_exec(self, line, w):
        if line == "configure terminal":
            self._node = "config"
        elif line in ("write", "write memory"):
            self.saved = self.running_config()
            return "[OK]"
        elif line not in ("end", "exit"):
            return None
        return ""

    def _in_config(self, line, w):
        no = w[0] == "no"
        body = line[3:] if no else line
        b = body.split()
        if line in ("end", "exit"):
            self._node = "exec"
        elif line in ("write", "write memory"):
            self.saved = self.running_config()
        elif re.fullmatch(r"interface \S+( vrf \S+)?", line):
            self._node, self._cur = "interface", w[1]
            self.ifaces.setdefault(w[1], [])
        elif re.fullmatch(r"router ospf6?( vrf \S+)?", body):
            if not no:
                self._node, self._cur = "router", body
                self.routers.setdefault(body, [])
            elif body in self.timers:
                return "% ospfd: Received signal 11"
            elif self.routers.pop(body, None) is None and b[1] == "ospf6":
                return "OSPFv3 is not configured"
        elif b[0] == "route-map" and len(b) >= 2:
            if no:
                self.route_maps.pop(b[1], None)
            else:
                self._node, self._cur = "map", b[1]
                if b[2:3] == ["deny"]:
                    self.denying.add(b[1])
                self.route_maps.setdefault(b[1], [])
        elif b[1:2] == ["prefix-list"]:
            if no:
                self.prefix_lists = [p for p in self.prefix_lists
                                     if not p.startswith(f"{b[0]} prefix-list {b[2]} ")]
            else:
                self.prefix_lists.append(body)
        elif b[1:2] == ["route"] and len(b) >= 4:
            route = f"{b[0]} route {b[2]} Null0"
            if not no:
                if route not in self.routes:
                    self.routes.append(route)
            elif route in self.routes:
                self.routes.remove(route)
            else:
                return "% Refusing to remove a non-existent route"
        else:
            return None
        return ""

    def _in_map(self, line, w):
        if line == "exit":
            self._node = "config"
        elif w[0] == "match":
            self.route_maps[self._cur] = [line]
        else:
            return None
        return ""

    def _in_router(self, line, w):
        lines = self.routers[self._cur]
        no = w[0] == "no"
        body = line[3:] if no else line
        v4 = self._cur.startswith("router ospf ") or self._cur == "router ospf"
        if line == "exit":
            self._node = "config"
            return ""
        net = re.fullmatch(r"network (\S+) area (\S+)", body)
        if net and v4:
            have = [l for l in lines if l.startswith(f"network {net[1]} area ")
                    and _area(l.split()[-1]) == _area(net[2])]
            if no:
                if not have:
                    return "Can't find specified network area configuration."
                lines.remove(have[0])
            elif any(self.area("IPv4", name) for name in self.ifaces):
                return "Please remove all ip ospf area x.x.x.x commands first."
            elif not have:
                lines.append(body)
            return ""
        if v4 and w[no:no + 2] == ["default-information", "originate"]:
            if no:
                self.timers.discard(self._cur)
            elif w[-2:-1] != ["route-map"] or w[-1] not in self.denying:
                return "% a neighbor was sent a default route"
            return ""
        if v4 and line.startswith("redistribute static"):
            self.timers.add(self._cur)
        for prefix in (("ospf router-id" if v4 else "ospf6 router-id"),
                       "graceful-restart", "redistribute static"):
            if body == prefix or body.startswith(prefix + " "):
                lines[:] = [l for l in lines if not l.startswith(prefix)]
                if not no:
                    lines.append(body)
                return ""
        return None

    def _in_interface(self, line, w):
        lines = self.ifaces[self._cur]
        no = w[0] == "no"
        body = line[3:] if no else line
        if line == "exit":
            self._node = "config"
            return ""
        area = re.fullmatch(r"(ip ospf|ipv6 ospf6) area(?: (\S+))?", body)
        if area:
            family = "IPv4" if area[1] == "ip ospf" else "IPv6"
            have = self.area(family, self._cur)
            if no:
                if have and (family == "IPv4" or not area[2] or _area(area[2]) == _area(have)):
                    lines[:] = [l for l in lines if not l.startswith(f"{area[1]} area")]
                    return ""
                return "" if family == "IPv6" else "Can't find specified interface area configuration."
            if family == "IPv4" and any(
                    l.startswith("network ") for r in self.routers.values() for l in r):
                return "Please remove all network commands first."
            if have:
                if family == "IPv6":
                    return f"{self._cur} already attached to Area {have}"
                return "" if _area(have) == _area(area[2]) else \
                    "Must remove previous area config before changing ospf area "
            lines.append(body)
            return ""
        for prefix in ("ip ospf hello-interval", "ip ospf dead-interval", "ip ospf network",
                       "ip ospf passive", "ipv6 ospf6 hello-interval", "ipv6 ospf6 dead-interval",
                       "ipv6 ospf6 network", "ipv6 ospf6 passive"):
            if body == prefix or body.startswith(prefix + " "):
                lines[:] = [l for l in lines if l not in (body, f"no {body}")
                            and not (l.startswith(prefix + " "))]
                if not no or body == "ip ospf passive":
                    default = body in ("ip ospf hello-interval 10", "ipv6 ospf6 hello-interval 10",
                                       "ipv6 ospf6 dead-interval 40")
                    if not default:
                        lines.append(line)
                return ""
        return None

    # -- state --------------------------------------------------------------

    def running_config(self):
        out = ["Building configuration...", "", "Current configuration:", "!",
               "frr version 8.5.2", "frr defaults traditional", "hostname x", "!"]
        # Pools in a fixed order: one thread per family restores them, so
        # either may come first.
        if self.routes:
            out += [f"vrf {VRF}", *(f" {r}" for r in sorted(self.routes)), "exit-vrf", "!"]
        for name, lines in self.ifaces.items():
            header = f"interface {name}" + ("" if name == "lo" else VRF_SUFFIX)
            out += [header, *(f" {l}" for l in sorted(lines)), "exit", "!"]
        for block in self.static_blocks:
            out += block + ["exit", "!"]
        for header, lines in sorted(self.routers.items()):  # ospfd, then ospf6d
            out += [header, *(f" {l}" for l in sorted(lines)), "exit", "!"]
        out += sorted(self.prefix_lists, key=lambda p: p.split()[:3]) + (["!"] if self.prefix_lists else [])
        for name, lines in sorted(self.route_maps.items()):
            out += [f"route-map {name} permit 10", *(f" {l}" for l in lines), "exit", "!"]
        return "\n".join(out + ["end"]) + "\n"

    def area(self, family, name):
        prefix = FAMILY[family][1] + " "
        return next((l[len(prefix):] for l in self.ifaces.get(name, ()) if l.startswith(prefix)), None)

    def attached(self, family):
        """{interface or network: area} OSPF of that family really runs on."""
        header, _ = FAMILY[family]
        router = self.routers.get(header + VRF_SUFFIX)
        if router is None:
            return {}
        found = {n: self.area(family, n) for n in self.ifaces if self.area(family, n)}
        if family == "IPv4":
            found.update({l.split()[1]: l.split()[3] for l in router if l.startswith("network ")})
        return found

    def ospf_lines(self, *families):
        """What the running-config still says about these families."""
        text = self.running_config()
        words = [w for f in (families or FAMILY) for w in
                 ((r"^router ospf( |$)", r"^ ip ospf area") if f == "IPv4"
                  else (r"^router ospf6", r"^ ipv6 ospf6 area"))]
        return [l for l in text.splitlines() if any(re.search(w, l) for w in words)]

    def other_protocols(self):
        """The running-config without any OSPF line, for a byte compare."""
        out, skip = [], False
        for line in self.running_config().splitlines():
            if line.startswith("router ospf"):
                skip = True
            if not skip and "ospf" not in line.lower():
                out.append(line)
            if line == "!":
                skip = False
        return "\n".join(out)

    def sent(self):
        return [l for s in self.sessions for l in s]

    def refusals(self):
        """Any line of any session FRR did not take."""
        return [l for a in self.answers for l in a.splitlines()
                if l.startswith(("%", "Please remove", "Must remove"))]


# ─── Flask routes + real DeviceDatabase on top of the model ────────────


class Rig:
    def __init__(self, frr, db, srv, mgr, container):
        self.frr, self.db, self.srv, self.mgr, self.container = frr, db, srv, mgr, container
        self.pool_calls = []

    def row(self):
        return self.db.get_device(DEVICE_ID)

    def add_device(self, **over):
        row = {
            "device_id": DEVICE_ID, "device_name": DEVICE_NAME,
            "interface": "ngt0", "vlan": "0",
            "ipv4_address": "10.77.0.1", "ipv4_mask": "30",
            "ipv6_address": "2001:db8:77::1", "ipv6_mask": "64",
            "loopback_ipv4": "192.255.0.11", "loopback_ipv6": "",
            "protocols": ["OSPF", "BGP", "IS-IS"], "status": "Running",
            "bgp_config": {"bgp_asn": 65001, "bgp_neighbor_ipv4": "10.77.0.2"},
            "isis_config": {"area_id": "49.0001.1922.5500.0011.00"},
        }
        row.update(over)
        assert self.db.add_device(row)

    def post(self, path, body):
        with self.srv.app.test_client() as client:
            return client.post(path, json=body)

    def configure(self, ospf_config, **over):
        """Apply OSPF: devices_tab_ospf sends the UI label top-level."""
        body = {
            "device_id": DEVICE_ID, "device_name": DEVICE_NAME,
            "interface": "TG 0 - ngt0", "vlan": "0",
            "ipv4": "10.77.0.1", "ipv6": "2001:db8:77::1",
            "ospf_config": ospf_config, "route_pools_per_area": {},
        }
        body.update(over)
        return self.post("/api/device/ospf/configure", body)

    def toggle(self, action, ospf_config=None, **over):
        """The Start/Stop button (widgets/devices_tab.py)."""
        body = {
            "device_id": DEVICE_ID, "device_name": DEVICE_NAME,
            "interface": "ngt0", "mac": "00:11:22:33:44:55", "vlan": "0",
            "ipv4": "10.77.0.1", "ipv6": "2001:db8:77::1", "protocols": ["OSPF"],
            "ipv4_mask": "30", "ipv6_mask": "64",
            "ospf_config": ui_config() if ospf_config is None else ospf_config,
        }
        body.update(over)
        return self.post(f"/api/device/ospf/{action}", body)

    def cleanup(self):
        return self.post("/api/ospf/cleanup", {"device_id": DEVICE_ID})


def ui_config(interface="TG 0 - ngt0", **over):
    """What Add Device stores in the client for OSPF on VLAN 0."""
    cfg = {
        "area_id": "0.0.0.0", "area_id_ipv4": "0.0.0.0", "area_id_ipv6": "0.0.0.0",
        "hello_interval": "10", "dead_interval": "40", "router_id": "",
        "graceful_restart": False, "p2p": False, "interface": interface,
        "ipv4_enabled": True, "ipv6_enabled": True,
    }
    cfg.update(over)
    if interface is None:
        del cfg["interface"]
    return cfg


def make_rig(tmp_path, monkeypatch, frr=None):
    """Generator: the body of the ``rig`` fixture."""
    import run_tgen_server as srv
    from utils import ospf
    from utils.device_database import DeviceDatabase

    frr = frr or FakeFrr()
    db = DeviceDatabase(str(tmp_path / "devices.db"))
    container = MagicMock()
    container.status = "running"
    container.name = f"ostg-frr-{DEVICE_ID}"

    def _exec(cmd, *a, **kw):
        if container.status != "running":
            raise RuntimeError("409 Client Error: Conflict (container is not running)")
        return frr.exec_run(cmd, *a, **kw)

    container.exec_run.side_effect = _exec
    mgr = MagicMock()
    mgr.container_prefix = "ostg-frr"
    mgr._get_container_name.side_effect = (
        lambda device_id, device_name=None, dhcp_mode=None: f"ostg-frr-{device_id}")
    mgr.vrf_name_for_device.side_effect = lambda device_id: VRF
    mgr.client.containers.get.return_value = container

    def _stop_container(*_a, **_kw):
        container.status = "exited"
        return True

    mgr.stop_frr_container.side_effect = _stop_container
    monkeypatch.setattr(
        subprocess, "run",
        lambda cmd, *_a, **_kw: subprocess.CompletedProcess(cmd, 0, f"7: {VRF}: <UP>", ""))
    # The handlers pause up to 5 s for FRR; the model answers at once.
    monkeypatch.setattr("time.sleep", lambda *_a: None)
    ospf.OSPF_INSTANCES.pop(DEVICE_ID, None)
    rig = Rig(frr, db, srv, mgr, container)
    with patch.object(srv, "device_db", db), \
         patch.object(srv, "ospf_monitor"), patch.object(srv, "bgp_monitor"), \
         patch.object(srv, "isis_monitor"), \
         patch("utils.frr_docker.FRRDockerManager", return_value=mgr), \
         patch("utils.device_database.DeviceDatabase", return_value=db):
        yield rig
    ospf.OSPF_INSTANCES.pop(DEVICE_ID, None)


def ospf_lock_is_held():
    """Whether another thread would have to wait for the device's lock."""
    from utils import ospf
    lock, got = ospf._ospf_device_lock(DEVICE_ID), []

    def probe():
        got.append(lock.acquire(blocking=False))
        if got[0]:
            lock.release()

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join()
    return not got[0]


def join_threads(timeout=10):
    """Wait for the route-pool threads the handlers start."""
    for t in threading.enumerate():
        if t is not threading.current_thread() and t.daemon and \
                getattr(t, "_target", None) is not None and \
                "run_tgen_server" in getattr(t._target, "__module__", ""):
            t.join(timeout)
