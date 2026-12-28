"""v0.5.428: BGP Stop / Start / Delete against real FRR 8.5 rules.

Seen live on FRR 8.5.2:

  B1  /api/bgp/cleanup called a method that does not exist, swallowed
      the exception and answered 200: BGP kept running in FRR and the
      database kept the config, so the next Device Start brought it back.
  B2  Deleting one address family never reached FRR: the client applies
      the other one with ``_apply_address_families``, and the family that
      is out of scope is deliberately left alone.
  B3  Stop picked neighbors by the database's "established" flags. A
      neighbor in Active / Connect was reported "already stopped" and
      kept trying; a "10.0.0.2,10.0.0.3" list never matched at all.
  B4  Stop and Start used the client's Local AS. When it was edited but
      not applied, FRR answers ``BGP is already running; AS is 65001``
      and rejects the lines after it, with exit code 0: HTTP 200, Idle in
      the database, session still up.

  B5  A "10.0.0.2, 10.0.0.3" list was sent to FRR as one neighbor, so
      configuring it was a 500. The route-pool cleanup for a neighbor
      without pools took the static routes of the other neighbor and of
      OSPF away.

The fake container below models the FRR rules these bugs depend on (each
one was checked on FRR 8.5.2), so the tests look at the resulting running
config and not at command strings. The database is a real one.
"""
from __future__ import annotations

import ipaddress
import os
import re
import shlex
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

os.environ.setdefault(
    "NETGEN_DB_PATH",
    str(Path(tempfile.gettempdir()) / f"netgen_v05428_bgp_life_{os.getpid()}.db"),
)

DEVICE_ID = "49ee7342-fd01-4a51-9d3f-000000000001"
VRF = "vrf-49ee7342fd0"
CLAUSE = f"router bgp 65001 vrf {VRF}"
A4, B4 = "10.77.0.2", "10.77.0.3"
A6 = "2001:db8:77::2"

# What OSPF and IS-IS have in the same FRR. 172.16.0.3 is in a pool that
# BGP and OSPF share, 172.20.0.1 belongs to OSPF alone.
OTHERS = f"""\
interface ngt0
 ip router isis CORE
 ipv6 ospf6 area 0.0.0.0
exit
!
router ospf vrf {VRF}
 ospf router-id 192.255.0.11
 redistribute static route-map RM-OSPF-EXPORT
 network 10.77.0.0/24 area 0.0.0.0
exit
!
router ospf6 vrf {VRF}
 ospf6 router-id 192.255.0.11
exit
!
router isis CORE vrf {VRF}
 is-type level-2-only
 net 49.0001.1922.5500.0011.00
exit
!
"""
OSPF_ROUTES = ("172.16.0.3/32", "172.20.0.1/32")


# ─── FRR model ───────────────────────────────────────────────────────


class FakeFrr:
    """bgpd / staticd / filter config as vtysh of FRR 8.5.2 handles it:

    * exit code 0 whatever happens; a rejected line prints ``% ...``.
    * ``router bgp B`` while AS A runs prints ``BGP is already running;
      AS is A`` (no ``%``) and does not enter the node, so the lines
      after it are unknown commands.
    * ``neighbor X ...`` needs ``neighbor X remote-as`` first, also for
      the ``no`` forms; ``no neighbor X`` alone is silent. X is one
      address in any spelling, never a list.
    * an IPv6 neighbor is active in ipv4 unicast too.
    * ``no router bgp`` of an instance that is not there, ``no ip route``
      of a missing route and ``no network`` of a missing network are
      errors; ``no route-map`` / ``no prefix-list`` are silent.
    * there is one ``redistribute static`` per address family; ``no
      route-map X permit N`` removes that entry only.
    * Linux takes at most 128 KiB in one argument, so a longer
      ``bash -c`` script never starts (exit code 255).
    * bgpd crashes (signal 11) when a route-map that was deleted and
      created again while BGP used it, as each re-apply of route pools
      does, is deleted after the `router bgp` that used it. Real FRR
      forgives that some seconds later; the model does not.
    * with bgpd down the running config has no BGP in it, ``show bgp``
      says so and config lines for it are swallowed.
    """

    name = "ostg-frr-" + DEVICE_ID
    attrs = {"Config": {"Env": ["INTERFACE=ngt0", "IP_ADDRESS=10.77.0.1", "IP_MASK=24"]}}

    def __init__(self):
        self.status = "running"
        self.bgpd_up = True
        self.bgp = {}            # vrf -> instance
        self.route_maps = {}     # name -> {seq: [lines]}
        self.prefix_lists = {}   # (af, name) -> {seq: rule}
        self.statics = {}        # {(af, prefix, vrf): None}, in order
        self.others = ""
        self._stale = {"deleted": set(), "recreated": set(), "dangling": set()}   # route-maps
        self.reject = {}         # command -> output instead of running it
        self.ignore = set()      # commands FRR accepts and does nothing for
        self.commands = []       # every config line sent
        self._lock = threading.Lock()

    # -- container API --

    def exec_run(self, cmd, *_a, **_kw):
        if self.status != "running":
            raise RuntimeError("container is not running")
        args = shlex.split(cmd) if isinstance(cmd, str) else list(cmd)
        if max(len(a.encode()) for a in args) >= 128 * 1024:
            return self._result(f"exec /bin/{args[0]}: argument list too long\n", 255)
        with self._lock:
            if args[:2] == ["bash", "-c"]:
                script = re.search(r"<< 'EOF'\n(.*)\nEOF", args[2], re.S).group(1)
                return self._result(self.session(script.splitlines()))
            lines = [args[i + 1] for i, a in enumerate(args[:-1]) if a == "-c"]
            if lines[0].startswith("show running-config"):
                return self._result(self.running_config())
            if lines[0].startswith("show "):
                return self._result("" if self.bgpd_up else "bgpd is not running\n",
                                    0 if self.bgpd_up else 1)
            return self._result(self.session(lines))

    @staticmethod
    def _result(output, code=0):
        return SimpleNamespace(exit_code=code, output=output.encode())

    # -- vtysh --

    def session(self, lines):
        self._node, self._inst, self._family, self._entry = "exec", None, None, None
        out = []
        for line in filter(None, (raw.strip() for raw in lines)):
            out.append(f"frr# {line}")
            self.commands.append(line)
            if line in self.ignore:
                continue
            res = self.reject[line] if line in self.reject else self._run(line)
            if res:
                out.append(res)
        return "\n".join(out) + "\n"

    def _run(self, line):
        m = re.match(r"((?:no )?neighbor )(\S*:\S*)(.*)", line)
        if m:
            line = m.group(1) + str(ipaddress.ip_address(m.group(2))) + m.group(3)
        if line in ("end", "configure terminal"):
            self._node = "exec" if line == "end" else "config"
            return None
        if line.startswith("write"):
            return "[OK]"
        if line.startswith("clear "):
            m = re.match(r"clear (?:ip )?bgp(?: vrf (\S+))?", line)
            return None if (m.group(1) or "") in self.bgp else "No BGP process is configured"
        if line == "exit":
            self._node = {"af": "router"}.get(self._node, "exec" if self._node == "config" else "config")
            return None
        # A command the node does not know is tried in its parents.
        while True:
            res = getattr(self, f"_in_{self._node}")(line)
            if res is not NotImplemented:
                return res
            if self._node in ("config", "exec"):
                return f"% Unknown command: {line}"
            self._node = {"af": "router"}.get(self._node, "config")

    def _in_exec(self, _line):
        return NotImplemented

    def _in_config(self, line):
        if line.startswith("router isis "):     # entered, and no more than that
            self._node = "deaf"
            return None
        m = re.fullmatch(r"(no )?router bgp (\d+)(?: vrf (\S+))?", line)
        if m:
            vrf = m.group(3) or ""
            inst = self.bgp.get(vrf)
            if not self.bgpd_up:
                self._node = "config" if m.group(1) else "deaf"
            elif m.group(1):
                if not inst or inst["asn"] != m.group(2):
                    return "% Can't find BGP instance"
                self._stale["dangling"] |= {n for n in self._stale["recreated"] if self._uses(inst, n)}
                del self.bgp[vrf]
            elif inst and inst["asn"] != m.group(2):
                return f"BGP is already running; AS is {inst['asn']}"
            else:
                self._inst = self.bgp.setdefault(vrf, {
                    "asn": m.group(2), "lines": [], "nbr": {},
                    "af": {f: {"networks": [], "redistribute": None, "nbr": {}} for f in ("ipv4", "ipv6")}})
                self._node = "router"
            return None
        m = re.fullmatch(r"route-map (\S+) permit (\d+)", line)
        if m:
            if m.group(1) in self._stale["deleted"]:
                self._stale["deleted"].remove(m.group(1))
                self._stale["recreated"].add(m.group(1))
            self._entry = self.route_maps.setdefault(m.group(1), {}).setdefault(m.group(2), [])
            self._node = "routemap"
            return None
        m = re.fullmatch(r"no route-map (\S+)(?: permit (\d+))?", line)
        if m:
            entries = self.route_maps.get(m.group(1), {})
            entries.pop(m.group(2), None)
            if m.group(2) and entries:
                return None
            self.route_maps.pop(m.group(1), None)
            if m.group(1) in self._stale["dangling"]:
                self.bgpd_up = False
                self.bgp.clear()
                return ("vtysh: error reading from bgpd: No error information (0)"
                        "Warning: closing connection to bgpd because of an I/O error!")
            if any(self._uses(inst, m.group(1)) for inst in self.bgp.values()):
                self._stale["deleted"].add(m.group(1))
            self._stale["recreated"].discard(m.group(1))
            return None
        m = re.fullmatch(r"(ip|ipv6) prefix-list (\S+) seq (\d+) (permit .+)", line)
        if m:
            self.prefix_lists.setdefault((m.group(1), m.group(2)), {})[int(m.group(3))] = m.group(4)
            return None
        m = re.fullmatch(r"no (ip|ipv6) prefix-list (\S+)", line)
        if m:
            self.prefix_lists.pop((m.group(1), m.group(2)), None)
            return None
        m = re.fullmatch(r"(no )?(ip|ipv6) route (\S+) null0(?: vrf (\S+))?", line, re.I)
        if m:
            key = (m.group(2), m.group(3), m.group(4) or "")
            if not m.group(1):
                self.statics[key] = None
            elif key in self.statics:
                del self.statics[key]
            else:
                return "% Refusing to remove a non-existent route"
            return None
        return NotImplemented

    @staticmethod
    def _uses(inst, route_map):
        return any(route_map in str(what).split() for af in inst["af"].values()
                   for what in [af["redistribute"], *(w for opts in af["nbr"].values() for w in opts.values())])

    def _in_routemap(self, line):
        if line.startswith(("match ", "set ")):
            if line not in self._entry:
                self._entry.append(line)
            return None
        return NotImplemented

    def _in_deaf(self, line):
        return None if re.match(r"(no )?(neighbor|bgp|address-family|exit-address|network|redist)", line) \
            else NotImplemented

    def _in_router(self, line):
        inst = self._inst
        if re.match(r"(no )?bgp ", line):
            if line not in inst["lines"]:
                inst["lines"].append(line)
            return None
        m = re.fullmatch(r"address-family (ipv4|ipv6) unicast", line)
        if m:
            self._node, self._family = "af", m.group(1)
            return None
        m = re.fullmatch(r"(no )?neighbor (\S+)(?: (.+))?", line)
        if not m:
            return NotImplemented
        no, ip, what = m.groups()
        if no and not what:
            inst["nbr"].pop(ip, None)
            for af in inst["af"].values():
                af["nbr"].pop(ip, None)
            return None
        verb, _, value = (what or "").partition(" ")
        if verb not in ("remote-as", "update-source", "timers", "shutdown"):
            return NotImplemented
        if verb == "remote-as" and not no:
            try:
                ipaddress.ip_address(ip)
            except ValueError:
                return "% Create the peer-group or interface first"
            inst["nbr"].setdefault(ip, {})["remote-as"] = value
            return None
        if ip not in inst["nbr"]:
            return "% Specify remote-as or peer-group commands first"
        if no:
            inst["nbr"][ip].pop(verb, None)
        else:
            inst["nbr"][ip][verb] = value
        return None

    def _af_neighbor(self, no, ip, what):
        if ip not in self._inst["nbr"]:
            return "% Specify remote-as or peer-group commands first"
        opts = self._inst["af"][self._family]["nbr"].setdefault(ip, {})
        words = what.split()
        key = words[-1] if words[0] == "route-map" else words[0]
        if no:
            opts.pop(key, None)
        else:
            opts[key] = what
        return None

    def _in_af(self, line):
        af = self._inst["af"][self._family]
        if line == "exit-address-family":
            self._node = "router"
            return None
        m = re.fullmatch(r"(no )?neighbor (\S+) (activate|next-hop-self|route-map \S+ (?:in|out))", line)
        if m:
            return self._af_neighbor(*m.groups())
        m = re.fullmatch(r"(no )?network (\S+)", line)
        if m:
            net = str(ipaddress.ip_network(m.group(2), strict=False))
            if not m.group(1):
                af["networks"] += [net] if net not in af["networks"] else []
            elif net in af["networks"]:
                af["networks"].remove(net)
            else:
                return "% Can't find static route specified"
            return None
        m = re.fullmatch(r"(no )?redistribute static(?: route-map \S+)?", line)
        if m:
            af["redistribute"] = None if m.group(1) else line
            return None
        return NotImplemented

    # -- show running-config --

    def running_config(self):
        out = ["Building configuration...", "", "Current configuration:", "!",
               "frr version 8.5.2", "frr defaults traditional", "!"]
        for af, prefix, vrf in self.statics:
            if not vrf:
                out += [f"{af} route {prefix} Null0"]
        vrf_routes = [s for s in self.statics if s[2]]
        if vrf_routes:
            out += [f"vrf {VRF}", *(f" {af} route {p} Null0" for af, p, _v in vrf_routes), "exit-vrf", "!"]
        body = self.others.split("router ospf vrf", 1)
        out += body[0].splitlines()
        for vrf, inst in (self.bgp.items() if self.bgpd_up else ()):
            out.append(f"router bgp {inst['asn']}" + (f" vrf {vrf}" if vrf else ""))
            out += [f" {line}" for line in inst["lines"]]
            for ip, opts in inst["nbr"].items():
                out += [f" neighbor {ip} {k}{' ' + v if v else ''}" for k, v in opts.items()]
            for name, af in inst["af"].items():
                lines = [f"  network {n}" for n in af["networks"]]
                lines += [f"  {af['redistribute']}"] if af["redistribute"] else []
                lines += [f"  neighbor {ip} {what}" for ip, opts in af["nbr"].items()
                          for key, what in opts.items() if (name, key) != ("ipv4", "activate")]
                if lines:
                    out += [" !", f" address-family {name} unicast", *lines, " exit-address-family"]
            out += ["exit", "!"]
        out += ("router ospf vrf" + body[1]).splitlines() if len(body) > 1 else []
        for (af, name), rules in self.prefix_lists.items():
            out += [f"{af} prefix-list {name} seq {seq} {rule}" for seq, rule in sorted(rules.items())]
        out.append("!")
        for name, entries in self.route_maps.items():
            for seq, lines in entries.items():
                out += [f"route-map {name} permit {seq}", *(f" {line}" for line in lines), "exit", "!"]
        return "\n".join(out + ["end", ""])

    # -- setup --

    def preload_others(self):
        self.others = OTHERS
        self.route_maps["RM-OSPF-EXPORT"] = {"10": ["match ip address prefix-list PL-OSPF-EXPORT"]}
        self.prefix_lists[("ip", "PL-OSPF-EXPORT")] = {
            100 + 5 * i: f"permit {p}" for i, p in enumerate(OSPF_ROUTES)}
        self.statics.update({("ip", p, VRF): None for p in OSPF_ROUTES})


# ─── rig: Flask app + real database + that FRR ───────────────────────


class Rig:
    def __init__(self, srv, db, frr, containers, threads):
        self.srv, self.db, self.frr = srv, db, frr
        self.containers, self.threads = containers, threads
        self.last = None

    def post(self, path, settle=True, **body):
        with self.srv.app.test_client() as client:
            resp = client.post(path, json={"device_id": DEVICE_ID, "device_name": "bgpA", **body})
        if settle:
            self.settle()
        self.last = resp.get_json()
        return resp.status_code

    def settle(self):
        """Wait for the background route-pool jobs."""
        while self.threads:
            self.threads.pop().join(timeout=20)

    # The payloads of the client's buttons.
    def configure(self, cfg, settle=True):
        return self.post("/api/device/bgp/configure", settle=settle, interface="TG 0 - ngt0", vlan="0",
                         ipv4="10.77.0.1", ipv6="2001:db8:77::1", ipv4_mask="24", ipv6_mask="64",
                         bgp_config=dict(cfg))

    def stop(self, cfg, *selected):
        return self._toggle("stop", cfg, selected)

    def start(self, cfg, *selected):
        return self._toggle("start", cfg, selected)

    def _toggle(self, action, cfg, selected):
        extra = {"selected_neighbors": list(selected)} if selected else {}
        return self.post(f"/api/device/bgp/{action}", interface="ngt0", vlan="0", protocols=["BGP"],
                         ipv4="10.77.0.1", ipv6="2001:db8:77::1", bgp=dict(cfg), **extra)

    def device_apply(self, cfg, **extra):
        return self.post("/api/device/apply", **{**dict(
            interface="TG 0 - ngt0", vlan="0", protocols=["BGP"],
            ipv4="10.77.0.1", ipv6="2001:db8:77::1", ipv4_mask="24", ipv6_mask="64",
            loopback_ipv4="192.255.0.11", bgp_config=dict(cfg)), **extra})

    def delete(self):
        return self.post("/api/bgp/cleanup")

    # What FRR runs.
    def blocks(self):
        out, block = {}, None
        for raw in self.frr.running_config().splitlines():
            if raw.strip() == "!":
                continue
            if raw[:1].isspace():
                out[block].append(" ".join(raw.split()))
            elif raw.strip() not in ("", "exit", "end", "exit-vrf"):
                block = raw.strip()
                out.setdefault(block, [])
        return out

    def bgp(self, clause=CLAUSE):
        return self.blocks().get(clause)

    def neighbors(self):
        """{neighbor: shut down?}"""
        lines = self.bgp() or []
        return {l.split()[1]: f"neighbor {l.split()[1]} shutdown" in lines
                for l in lines if re.match(r"neighbor \S+ remote-as ", l)}

    def statics(self):
        return sorted(l.split()[2] for l in self.blocks().get(f"vrf {VRF}", []) if " route " in f" {l}")

    def pools_sent_to(self, neighbor):
        """The static routes BGP announces to a neighbor: in each address
        family it is active in, those that are redistributed and that its
        outbound route-map lets through. An eBGP neighbor without one gets
        nothing (ebgp-requires-policy)."""
        blocks, lines = self.blocks(), self.bgp() or []
        remote_as = [l.split()[-1] for l in lines if l.startswith(f"neighbor {neighbor} remote-as ")][0]

        def permitted(route_map):
            lists = {l.split()[-1] for h, ls in blocks.items() if h.startswith(f"route-map {route_map} permit ")
                     for l in ls if " address prefix-list " in l}
            return {h.split()[-1] for h in blocks if " prefix-list " in h and h.split()[2] in lists}

        sent, family = set(), {}
        for line in lines:
            words = line.split()
            if words[0] == "address-family":
                family = {"active": True} if words[1] == "ipv4" else {}
            elif line == f"neighbor {neighbor} activate":
                family["active"] = True
            elif words[:2] == ["redistribute", "static"]:
                family["redistribute"] = words[-1]
            elif words[:3] == ["neighbor", neighbor, "route-map"] and words[-1] == "out":
                family["out"] = words[3]
            elif words[0] == "exit-address-family" and "redistribute" in family and "active" in family:
                if "out" in family:
                    sent |= permitted(family["redistribute"]) & permitted(family["out"])
                elif remote_as == CLAUSE.split()[2]:
                    sent |= permitted(family["redistribute"])
        return sorted(sent & set(self.statics()))

    def others(self):
        """Everything OSPF and IS-IS need."""
        keep = ("interface ngt0", "router ospf", "router isis", "route-map RM-OSPF", "ip prefix-list PL-OSPF")
        return ({h: ls for h, ls in self.blocks().items() if h.startswith(keep)},
                [r for r in self.statics() if r in OSPF_ROUTES])

    def bgp_leftovers(self):
        return [h for h in self.blocks()
                if h.startswith("router bgp") or re.match(r"(route-map|ip prefix-list|ipv6 prefix-list) "
                                                          r"(?!RM-OSPF|PL-OSPF)", h)]

    # What the database says.
    def row(self):
        return self.db.get_device(DEVICE_ID)

    def status(self):
        row = self.row()
        return {k: row[k] for k in ("bgp_established", "bgp_ipv4_established", "bgp_ipv6_established",
                                    "bgp_ipv4_state", "bgp_ipv6_state")}

    def established(self, *families):
        self.db.update_device(DEVICE_ID, {"bgp_established": True, **{
            k: v for f in families for k, v in ((f"bgp_{f}_established", True), (f"bgp_{f}_state", "Established"))}})


@pytest.fixture
def rig(monkeypatch, tmp_path):
    import time as _time
    import utils.device_database as ddb
    import utils.frr_docker as fd
    import run_tgen_server as srv

    db = ddb.DeviceDatabase(str(tmp_path / "devices.db"))
    db.add_device({"device_id": DEVICE_ID, "device_name": "bgpA", "interface": "ngt0", "vlan": "0",
                   "ipv4_address": "10.77.0.1", "ipv4_mask": "24",
                   "ipv6_address": "2001:db8:77::1", "ipv6_mask": "64",
                   "loopback_ipv4": "192.255.0.11", "protocols": ["OSPF", "IS-IS"],
                   "ospf_config": {"area_id": "0.0.0.0", "ipv4_enabled": True},
                   "isis_config": {"area_id": "49.0001"}, "status": "Running"})
    for name, subnet, count in (("p4", "172.16.0.0/24", 3), ("p5", "172.30.0.0/24", 2),
                                ("p6", "2001:db8:100::/64", 2),
                                ("p-ospf", "172.20.0.0/24", 1)):
        db.add_route_pool({"name": name, "subnet": subnet, "route_count": count, "increment_type": "host"})
    db.attach_route_pools_to_device(DEVICE_ID, "0.0.0.0", ["p-ospf"])   # OSPF's, keyed by area

    frr = FakeFrr()
    frr.preload_others()
    containers = {frr.name: frr}

    def get(name):
        if name not in containers:
            # Looked up at call time: other modules swap sys.modules["docker"].
            import docker.errors
            raise docker.errors.NotFound(f"No such container: {name}")
        if isinstance(containers[name], Exception):
            raise containers[name]
        return containers[name]

    client = SimpleNamespace(containers=SimpleNamespace(get=get))

    class FakeManager:
        container_prefix = "ostg-frr"

        def __init__(self, *_a, **_k):
            self.client = client

        def _get_container_name(self, device_id, device_name=None, dhcp_mode=None):
            return frr.name

        def vrf_name_for_device(self, _device_id):
            return VRF

        def ensure_vrf(self, *_a):      # it is there, see fake_run
            pass

    monkeypatch.setattr(fd, "FRRDockerManager", FakeManager)
    monkeypatch.setattr(ddb, "DeviceDatabase", lambda *_a, **_k: db)
    monkeypatch.setattr(srv, "device_db", db)
    monkeypatch.setattr(_time, "sleep", lambda *_a, **_k: None)

    def fake_run(cmd, *_a, **_k):   # `ip link show <vrf>`: the VRF is there
        return SimpleNamespace(returncode=0, stdout=f"7: {VRF}: <NOARP,MASTER,UP>\n", stderr="")

    monkeypatch.setattr(srv.subprocess, "run", fake_run)

    threads = []

    real_start = threading.Thread.start

    def recording_start(thread):
        """Remember the server's route-pool jobs (not other tests' threads)."""
        ours = getattr(getattr(thread, "_target", None), "__module__", "") == srv.__name__
        real_start(thread)
        if ours:
            threads.append(thread)

    monkeypatch.setattr(threading.Thread, "start", recording_start)

    # The lazy frr_manager proxy: shadow what the BGP helpers read.
    shadow = {"client": client, "_ensure_client": lambda *_a, **_k: None,
              "_get_container_name": lambda *_a, **_k: frr.name,
              "vrf_name_for_device": lambda *_a, **_k: VRF}
    for key, value in shadow.items():
        setattr(fd.frr_manager, key, value)
    rig = Rig(srv, db, frr, containers, threads)
    yield rig
    rig.settle()
    for key in shadow:
        try:
            delattr(fd.frr_manager, key)
        except AttributeError:
            pass


def config(v4=A4, v6=A6, pools=None, **extra):
    return {"bgp_asn": "65001", "bgp_remote_asn": "65000", "mode": "eBGP", "bgp_mode": "eBGP",
            "bgp_keepalive": "30", "bgp_hold_time": "90",
            "ipv4_enabled": bool(v4), "ipv6_enabled": bool(v6),
            "bgp_neighbor_ipv4": v4, "bgp_neighbor_ipv6": v6,
            "bgp_update_source_ipv4": "10.77.0.1" if v4 else "",
            "bgp_update_source_ipv6": "2001:db8:77::1" if v6 else "",
            "route_pools": pools or {}, **extra}


IBGP = {"bgp_remote_asn": "65001", "mode": "iBGP", "bgp_mode": "iBGP"}
P4 = ["172.16.0.1/32", "172.16.0.2/32", "172.16.0.3/32"]
P5 = ["172.30.0.1/32", "172.30.0.2/32"]
P6 = ["2001:db8:100::1/128", "2001:db8:100::2/128"]


# ─── several neighbors of one address family ─────────────────────────


def test_several_neighbors_keep_their_own_pool_routes(rig):
    """The cleanup for a neighbor without pools removed the static routes
    of every pool the server knows: the other neighbor's, and OSPF's."""
    others = rig.others()
    assert rig.configure(config(v4=f"{A4},{B4}", pools={A4: ["p4"]})) == 200, rig.last
    assert [r for r in rig.statics() if r.startswith("172.16.")] == P4
    assert f"neighbor {A4} route-map RM-EXPORT-10_77_0_2 out" in rig.bgp()
    assert rig.pools_sent_to(A4) == P4 and rig.pools_sent_to(B4) == []
    assert rig.others() == others


@pytest.mark.parametrize("pools,sent", [
    ({A4: ["p4"], B4: ["p5"], A6: ["p6"]}, {A4: P4, B4: P5, A6: P6}),
    ({A4: ["p4", "p5"], B4: ["p5"]}, {A4: P4 + P5, B4: P5, A6: []}),        # a pool both have
], ids=["own", "shared"])
def test_every_neighbor_gets_its_own_pools(rig, pools, sent):
    """FRR has one `redistribute static` per address family, and each
    neighbor's pool job pointed it at its own route-map: only the pools of
    the last one were in BGP, and Start of one neighbor withdrew the
    routes of the others."""
    others, cfg = rig.others(), config(v4=f"{A4},{B4}", pools=pools)

    def advertised():
        return {n: rig.pools_sent_to(n) for n in sent}

    for _ in range(2):
        assert rig.configure(cfg) == 200, rig.last
        assert advertised() == sent
    for neighbor in sent:
        assert rig.stop(cfg, neighbor) == 200 and rig.start(cfg, neighbor) == 200, rig.last
        assert advertised() == sent

    # Detach the pools of one, attach them again.
    without = config(v4=f"{A4},{B4}", pools={n: p for n, p in pools.items() if n != A4})
    assert rig.configure(without) == 200
    assert advertised() == {**sent, A4: []}
    assert [ls for h, ls in rig.blocks().items() if h.startswith("route-map RM-EXPORT-ALL ")] == [
        ["match ip address prefix-list PL-EXPORT-10_77_0_3"]]
    assert rig.configure(cfg) == 200
    assert advertised() == sent
    assert rig.others() == others

    assert rig.configure(config(v4=f"{A4},{B4}")) == 200
    assert advertised() == {A4: [], B4: [], A6: []}
    assert not [l for l in rig.bgp() if l.startswith("redistribute")]
    assert rig.delete() == 200, rig.last
    assert rig.bgp_leftovers() == [] and rig.others() == others


def test_an_ipv4_pool_on_an_ipv6_neighbor(rig):
    cfg = config(pools={A4: ["p4"], A6: ["p5", "p6"]})
    assert rig.configure(cfg) == 200, rig.last
    assert rig.pools_sent_to(A4) == P4 and rig.pools_sent_to(A6) == sorted(P5 + P6)
    assert rig.configure(config(v6="", pools={A4: ["p4"]})) == 200, rig.last
    assert rig.pools_sent_to(A4) == P4 and rig.statics() == sorted({*P4, *OSPF_ROUTES})


def test_pools_change_the_route_maps_where_they_are(rig):
    """Start deleted each map and created it again. On real FRR that crashed
    bgpd while the sessions came up; it came back without its neighbors."""
    cfg = config(v4=f"{A4},{B4}", pools={A4: ["p4"], B4: ["p5"], A6: ["p6"]})
    assert rig.configure(cfg) == 200
    before = {h: sorted(ls) for h, ls in rig.blocks().items()}
    for _ in range(2):
        assert rig.stop(cfg) == 200 and rig.start(cfg) == 200, rig.last
        assert {h: sorted(ls) for h, ls in rig.blocks().items()} == before
    assert rig.configure(config(v4=f"{A4},{B4}", pools={A4: ["p5"], B4: ["p4"], A6: ["p6"]})) == 200
    assert rig.pools_sent_to(A4) == P5 and rig.pools_sent_to(B4) == P4
    assert rig.frr._stale["recreated"] == set()


def test_route_map_lines_replace_what_is_there():
    from utils.bgp import bgp_route_map_lines
    match, old = "match ipv6 address prefix-list PL", "set ipv6 next-hop global 2001:db8::1"
    running = "\n".join([
        "route-map RM permit 10", f" {match}", f" {old}", "exit", "!",
        "route-map RM permit 20", "exit", "!",                  # a catch-all of an older server
        "route-map RM-2 permit 20", "exit", "!", "end"])
    new = old.replace("::1", "::2")
    assert bgp_route_map_lines(running, "RM", [match, new]) == [
        "no route-map RM permit 20", "route-map RM permit 10", f"no {old}", match, new, "exit"]
    assert bgp_route_map_lines("", "RM", [match]) == ["route-map RM permit 10", match, "exit"]


def test_start_repairs_a_redistribute_line_of_one_neighbor(rig):
    """What an older server left behind: only one neighbor's pools in BGP."""
    cfg = config(v4=f"{A4},{B4}", v6="", pools={A4: ["p4"], B4: ["p5"]})
    assert rig.configure(cfg) == 200
    rig.frr.session(["configure terminal", CLAUSE, "address-family ipv4 unicast",
                     "redistribute static route-map RM-EXPORT-10_77_0_3", "end"])
    assert rig.pools_sent_to(A4) == []
    assert rig.stop(cfg, B4) == 200 and rig.start(cfg, B4) == 200
    assert rig.pools_sent_to(A4) == P4 and rig.pools_sent_to(B4) == P5


def test_deleting_the_neighbor_the_redistribute_line_names_keeps_the_others_pools(rig):
    cfg = config(pools={A4: ["p4"], A6: ["p5", "p6"]})
    assert rig.configure(cfg) == 200, rig.last
    rig.frr.session(["configure terminal", CLAUSE, "address-family ipv4 unicast",
                     "redistribute static route-map RM-EXPORT-2001_db8_77__2", "end"])
    # IPv4 is not in scope, so no job puts its pools back.
    assert rig.configure(config(v6="", pools={A4: ["p4"]}, _removed_address_families=["ipv6"],
                                _apply_address_families=["ipv6"])) == 200, rig.last
    assert rig.neighbors() == {A4: False} and rig.pools_sent_to(A4) == P4


# ─── a neighbor that was replaced or taken off the list ──────────────


def leftovers_of(rig, neighbor):
    slug = re.sub("[.:]", "_", neighbor)
    return [l for h, ls in rig.blocks().items() for l in [h, *ls]
            if re.search(rf"-{slug}\b", l) or f"neighbor {neighbor} " in f"{l} "]


@pytest.mark.parametrize("pools", [{}, {A4: ["p4"]}], ids=["pools-dropped", "pools-still-sent"])
def test_a_replaced_neighbor_takes_its_pools_along(rig, pools):
    """`no neighbor X` left its prefix-list, static routes and
    `redistribute static` in FRR: the new neighbor got all its routes. The
    client keeps route_pools under the old address."""
    others = rig.others()
    assert rig.configure(config(v6="", pools={A4: ["p4"]}, **IBGP)) == 200, rig.last
    assert rig.pools_sent_to(A4) == P4
    for _ in range(2):
        assert rig.configure(config(v4=B4, v6="", pools=pools, **IBGP)) == 200, rig.last
        assert rig.neighbors() == {B4: False}
        assert rig.pools_sent_to(B4) == []
        assert leftovers_of(rig, A4) == []
        assert not [l for l in rig.bgp() if l.startswith("redistribute")]
        assert rig.statics() == sorted(OSPF_ROUTES)
        assert rig.others() == others
        assert set(rig.db.get_device_route_pools(DEVICE_ID)) == {"0.0.0.0"}
        assert rig.row()["bgp_config"]["route_pools"] == {}


def test_a_neighbor_taken_off_the_list_takes_its_pools_along(rig):
    others = rig.others()
    pools = {A4: ["p4"], B4: ["p5"], A6: ["p6"]}
    assert rig.configure(config(v4=f"{A4},{B4}", pools=pools, **IBGP)) == 200, rig.last
    assert rig.configure(config(v4=B4, pools=pools, **IBGP)) == 200, rig.last
    assert rig.neighbors() == {B4: False, A6: False}
    assert leftovers_of(rig, A4) == [] and rig.others() == others
    assert rig.pools_sent_to(B4) == P5
    assert set(P6) <= set(rig.pools_sent_to(A6))
    assert not {"172.16.0.1/32", "172.16.0.2/32"} & set(rig.statics())
    assert set(rig.db.get_device_route_pools(DEVICE_ID)) == {"0.0.0.0", B4, A6}

    # An IPv6 neighbor the same way, by a client that only blanks it.
    assert rig.configure(config(v4=B4, v6="", pools=pools, **IBGP)) == 200, rig.last
    assert rig.neighbors() == {B4: False}
    assert leftovers_of(rig, A6) == [] and rig.others() == others
    assert not set(P6) & set(rig.statics())
    assert rig.pools_sent_to(B4) == P5
    assert rig.status()["bgp_ipv6_state"] == "Idle"


@pytest.mark.parametrize("left", [A4, "10.77.0.9"], ids=["taken-off", "replaced"])
def test_device_apply_drops_a_neighbor_too(rig, left):
    """It wrote the row and left the neighbor in FRR, where no later Apply
    found it: they compare with the row."""
    both = f"{A4}, {B4}" if left == A4 else B4
    assert rig.configure(config(v4=both, pools={B4: ["p5"], A6: ["p6"]})) == 200, rig.last
    others, cfg = rig.others(), config(v4=left, pools={A6: ["p6"]})

    rig.frr.reject[f"no neighbor {B4}"] = "% Failed: something in FRR"
    assert rig.device_apply(cfg) == 500
    assert B4 in rig.last["error"] and "something in FRR" in rig.last["error"]
    assert rig.row()["bgp_config"]["bgp_neighbor_ipv4"] == both
    rig.frr.reject.clear()

    for apply in (rig.device_apply, rig.configure):
        assert apply(cfg) == 200, rig.last
        assert rig.neighbors() == {left: False, A6: False}
        assert leftovers_of(rig, B4) == [] and rig.others() == others
        assert set(rig.db.get_device_route_pools(DEVICE_ID)) == {"0.0.0.0", A6}
        assert rig.row()["bgp_config"]["bgp_neighbor_ipv4"] == left


@pytest.mark.parametrize("gone", ["stopped", "missing"])
def test_device_apply_drops_a_neighbor_without_a_running_container(rig, gone):
    """The container is built anew from the row."""
    assert rig.configure(config(v4=f"{A4}, {B4}", pools={B4: ["p5"]})) == 200, rig.last
    if gone == "stopped":
        rig.frr.status = "exited"
    else:
        del rig.containers[rig.frr.name]
    rig.device_apply(config(v4=A4))
    assert "Failed to remove" not in str(rig.last)
    assert B4 not in rig.db.get_device_route_pools(DEVICE_ID)
    assert rig.row()["bgp_config"]["bgp_neighbor_ipv4"] == A4


@pytest.mark.parametrize("before", ["static", "client"])
def test_device_apply_of_a_dhcp_client_leaves_its_bgp_to_the_bgp_apply(rig, monkeypatch, before):
    """It runs no BGP itself, there is no lease yet, and wrote {} over the
    config. BGP Apply, which follows, did not find the deleted neighbor."""
    monkeypatch.setattr(rig.srv, "ensure_dhcp_services", lambda *_a, **_k: {"success": True})
    rig.db.update_device(DEVICE_ID, {"dhcp_mode": "client" if before == "client" else ""})
    assert rig.configure(config(v4=f"{A4},{B4}", v6="", pools={A4: ["p4"], B4: ["p5"]})) == 200, rig.last
    others, cfg = rig.others(), config(v4=B4, v6="", pools={B4: ["p5"]})
    dhcp = {"dhcp_config": {"mode": "client"}, "protocols": ["BGP", "DHCP"], "ipv4": "", "ipv6": ""}
    for _ in range(2):
        assert rig.device_apply(cfg, **dhcp) == 200, rig.last
        assert "BGP" in rig.row()["protocols"] and rig.row()["bgp_config"]
        assert B4 in rig.neighbors()
    assert rig.configure(cfg) == 200, rig.last
    assert rig.neighbors() == {B4: False} and leftovers_of(rig, A4) == [] and rig.others() == others
    assert rig.pools_sent_to(B4) == P5
    assert set(rig.db.get_device_route_pools(DEVICE_ID)) == {"0.0.0.0", B4}
    assert rig.row()["bgp_config"]["bgp_neighbor_ipv4"] == B4
    # Unticked in Edit Device: as with any other device.
    assert rig.device_apply({}, **dict(dhcp, protocols=["DHCP"])) == 200, rig.last
    assert rig.row()["bgp_config"] == {} and "BGP" not in rig.row()["protocols"]


def test_a_neighbor_in_another_spelling_is_not_dropped(rig):
    others, other = rig.others(), "2001:DB8:77:0::2"
    assert rig.configure(config(v4="", v6=other, pools={other: ["p6"]})) == 200, rig.last
    assert rig.pools_sent_to(A6) == P6
    assert rig.configure(config(v4="", pools={A6: ["p6"]})) == 200, rig.last
    assert rig.neighbors() == {A6: False} and rig.pools_sent_to(A6) == P6
    assert not [h for h in rig.blocks() if "2001_DB8" in h] and rig.others() == others
    assert set(rig.db.get_device_route_pools(DEVICE_ID)) == {"0.0.0.0", A6}


def test_what_an_older_server_left_of_a_dropped_neighbor_is_not_advertised(rig):
    """It removed the neighbor and nothing else."""
    assert rig.configure(config(v6="", pools={A4: ["p4"]}, **IBGP)) == 200
    rig.frr.session(["configure terminal", CLAUSE, f"no neighbor {A4}", "end"])
    rig.db.update_device(DEVICE_ID, {"bgp_config": config(v4=B4, v6="", **IBGP)})
    assert rig.configure(config(v4=B4, v6="", **IBGP)) == 200, rig.last
    assert rig.pools_sent_to(B4) == [] and rig.statics() == sorted(OSPF_ROUTES)
    assert not [l for l in rig.bgp() if l.startswith("redistribute")]


def test_a_replaced_neighbor_in_a_container_that_was_created_anew(rig, monkeypatch):
    """There is nothing to remove from it, and its bgpd may still start."""
    import time
    import utils.frr_docker as fd
    assert rig.configure(config(v6="", pools={A4: ["p4"]})) == 200
    del rig.containers[rig.frr.name]
    rig.frr = FakeFrr()
    rig.frr.bgpd_up = False

    def start(_manager, _device_id, _config):
        rig.containers[rig.frr.name] = rig.frr
        return rig.frr.name

    monkeypatch.setattr(fd.FRRDockerManager, "start_frr_container", start, raising=False)
    monkeypatch.setattr(time, "sleep", lambda *_a: setattr(rig.frr, "bgpd_up", True))
    assert rig.configure(config(v4=B4, v6="")) == 200, rig.last
    assert rig.neighbors() == {B4: False}
    assert set(rig.db.get_device_route_pools(DEVICE_ID)) == {"0.0.0.0"}


def test_start_after_an_apply_that_created_the_container_restores_the_others(rig, monkeypatch):
    """BGP Apply on a stopped device: it runs, with BGP alone in it. The
    Device Start that follows names BGP, but OSPF and IS-IS are to run too."""
    import utils.frr_docker as fd
    import utils.isis
    import utils.ospf
    calls = []
    monkeypatch.setattr(utils.ospf, "configure_ospf_neighbor", lambda *_a, **_k: calls.append("OSPF") or True)
    monkeypatch.setattr(utils.isis, "configure_isis_neighbor", lambda *_a, **_k: calls.append("IS-IS") or True)
    del rig.containers[rig.frr.name]
    monkeypatch.setattr(fd.FRRDockerManager, "start_frr_container", lambda *_a: rig.containers.setdefault(
        rig.frr.name, rig.frr) and rig.frr.name, raising=False)
    assert rig.configure(config()) == 200, rig.last
    assert calls == []
    for restored in (["OSPF", "IS-IS"], []):
        del calls[:]
        assert rig.post("/api/device/start", interface="ngt0", vlan="0", protocols=["BGP"]) == 200, rig.last
        assert calls == restored


def test_device_start_does_not_take_the_ipv4_address_away(rig, monkeypatch):
    """Not even for a moment: BGP Apply ends with a Device Start, and OSPF
    lost its neighbors, and the routes of its pools, for 10 s."""
    on_link, gone = {"10.77.0.1/24"}, []

    def ip(cmd, *_a, **_k):
        code = 0
        if cmd[:2] == ["ip", "addr"]:
            action, address = cmd[2:4]
            if action == "del":
                gone.append(address)
                code = 0 if address in on_link else 2
                on_link.discard(address)
            else:
                code = 2 if action == "add" and address in on_link else 0
                on_link.add(address)
        return SimpleNamespace(returncode=code, stdout=f"7: {VRF}: <NOARP,MASTER,UP>\n", stderr="")

    monkeypatch.setattr(rig.srv.subprocess, "run", ip)
    for address in ("10.77.0.1", "10.77.0.9"):   # there already, and not yet
        assert rig.post("/api/device/start", interface="ngt0", vlan="0", ipv4=address,
                        ipv4_mask="24", protocols=["BGP"]) == 200, rig.last
        assert rig.last["details"]["ipv4_configured"] is True and f"{address}/24" in on_link
    assert gone == []


@pytest.mark.parametrize("how", ["rejected", "ignored"])
def test_a_neighbor_frr_does_not_drop_is_a_500_and_stays_in_the_database(rig, how):
    assert rig.configure(config(v6="", pools={A4: ["p4"]})) == 200
    before, line = rig.row()["bgp_config"], f"no neighbor {A4}"
    if how == "rejected":
        rig.frr.reject[line] = "% Failed: something in FRR"
    else:
        rig.frr.ignore.add(line)
    assert rig.configure(config(v4=B4, v6="")) == 500
    assert rig.last["error"].startswith(f"Failed to remove BGP neighbor {A4}: ")
    assert rig.row()["bgp_config"] == before
    assert A4 in rig.db.get_device_route_pools(DEVICE_ID)

    rig.frr.reject.clear(), rig.frr.ignore.clear()
    assert rig.configure(config(v4=B4, v6="")) == 200, rig.last
    assert rig.neighbors() == {B4: False} and leftovers_of(rig, A4) == []


def test_a_waiting_route_pool_job_does_not_bring_a_dropped_neighbors_pools_back(rig, monkeypatch):
    """The Apply that drops the neighbor overtakes the pool jobs of the one before."""
    request, go, lock = threading.current_thread(), threading.Event(), rig.srv._bgp_device_config_lock

    def jobs_come_late(device_id):
        if threading.current_thread() is not request:
            go.wait(10)
        return lock(device_id)

    monkeypatch.setattr(rig.srv, "_bgp_device_config_lock", jobs_come_late)
    pools = {A4: ["p4"], B4: ["p5"]}
    assert rig.configure(config(v4=f"{A4},{B4}", v6="", pools=pools), settle=False) == 200
    assert rig.configure(config(v6="", pools=pools), settle=False) == 200, rig.last
    go.set()
    rig.settle()
    assert leftovers_of(rig, B4) == [] and rig.pools_sent_to(A4) == P4


# ─── more routes than one command can hold ───────────────────────────


def big_config(rig, *counts):
    neighbors = [f"10.77.0.{i}" for i in range(2, 2 + len(counts))]
    for i, count in enumerate(counts):
        rig.db.add_route_pool({"name": f"big{i}", "subnet": f"172.{21 + i}.0.0/16", "route_count": count,
                               "increment_type": "host"})
    return neighbors, config(v4=",".join(neighbors), v6="", pools={n: [f"big{i}"] for i, n in enumerate(neighbors)})


def test_delete_with_thousands_of_pool_routes(rig):
    """Linux limits one argument to 128 KiB, about 2,400 `no ip route`
    lines. With more on the device, Delete was a 500 on every try."""
    before = rig.frr.running_config()
    assert rig.configure(big_config(rig, 1000, 1000, 1000)[1]) == 200, rig.last
    assert len(rig.statics()) == 3000 + len(OSPF_ROUTES)
    assert rig.delete() == 200, rig.last
    assert_bgp_deleted(rig)
    assert rig.frr.running_config() == before


def test_pools_of_thousands_of_routes(rig):
    """The same limit for the pool jobs, which only logged that it failed."""
    neighbors, cfg = big_config(rig, 100, 3000)
    assert rig.configure(cfg) == 200, rig.last
    assert [len(rig.pools_sent_to(n)) for n in neighbors] == [100, 3000]
    assert rig.configure(dict(cfg, route_pools={neighbors[0]: ["big1"], neighbors[1]: ["big0"]})) == 200
    assert [len(rig.pools_sent_to(n)) for n in neighbors] == [3000, 100]
    assert rig.configure(dict(cfg, route_pools={})) == 200
    assert rig.statics() == sorted(OSPF_ROUTES) and not [h for h in rig.blocks() if " PL-EXPORT-" in h]


def test_long_command_lists_are_split_between_config_commands():
    from utils.bgp import vtysh_scripts
    block = ["route-map X permit 10", " match ip address prefix-list Y", "router bgp 65001",
             *(f"neighbor 10.0.{i}.1 shutdown" for i in range(120)), "exit"]
    routes = [f"no ip route 10.1.{i >> 8}.{i & 255}/32 null0" for i in range(2990)]
    commands = ["configure terminal", *routes[:150], *block, *routes[150:], "no router bgp 65001", "end", "write"]
    parts = [s.removeprefix("vtysh << 'EOF'\n").removesuffix("\nEOF").split("\n") for s in vtysh_scripts(commands)]
    assert len(parts) > 5 and max(len("\n".join(p)) for p in parts) < 64 * 1024
    assert all(p[0] == "configure terminal" for p in parts)
    assert ["configure terminal"] + [line for p in parts for line in p[1:]] == commands
    assert [p for p in parts if block[0] in p] == [p for p in parts if block[-1] in p]
    assert len(vtysh_scripts(commands[:200])) == 1


# ─── Stop / Start: every configured neighbor, whatever its state ─────


@pytest.mark.parametrize("state", ["Active", "Connect", "Idle", "Unknown", "Established"])
def test_stop_shuts_a_neighbor_down_in_any_session_state(rig, state):
    cfg = config(v6="")
    assert rig.configure(cfg) == 200, rig.last
    rig.db.update_device(DEVICE_ID, {"bgp_ipv4_state": state, "bgp_ipv4_established": state == "Established"})

    assert rig.stop(cfg, A4) == 200, rig.last
    assert rig.neighbors() == {A4: True}
    assert rig.last["status"] == "stopped" and rig.last["neighbor_ips"] == [A4]
    assert rig.status()["bgp_ipv4_state"] == "Idle"

    # Only now it is "already stopped".
    assert rig.stop(cfg, A4) == 200
    assert rig.last["status"] == "already_stopped"

    assert rig.start(cfg, A4) == 200, rig.last
    assert rig.neighbors() == {A4: False}
    assert rig.last["status"] == "started" and rig.last["neighbor_ips"] == [A4]


def test_stop_ignores_a_database_that_says_down_while_frr_is_up(rig):
    """The other way round too: Start must not believe "established"."""
    cfg = config()
    assert rig.configure(cfg) == 200
    rig.frr.session(["configure terminal", CLAUSE, f"neighbor {A4} shutdown", "end"])
    rig.established("ipv4", "ipv6")

    assert rig.start(cfg, A4, A6) == 200, rig.last
    assert rig.neighbors() == {A4: False, A6: False}
    assert rig.last["neighbor_ips"] == [A4]


def test_stop_without_a_selection_stops_all_neighbors(rig):
    cfg = config(v4=f"{A4}, {B4}")
    assert rig.configure(cfg) == 200, rig.last
    assert rig.stop(cfg) == 200
    assert rig.neighbors() == {A4: True, B4: True, A6: True}
    assert rig.start(cfg) == 200
    assert rig.neighbors() == {A4: False, B4: False, A6: False}


def test_apply_says_that_a_stopped_neighbor_stays_stopped(rig):
    cfg = config(v4=f"{A4}, {B4}")
    assert rig.configure(cfg) == 200 and rig.last["warnings"] == []
    assert rig.stop(cfg, B4) == 200
    assert rig.configure(cfg) == 200, rig.last
    assert rig.neighbors() == {A4: False, B4: True, A6: False}
    warning, = rig.last["warnings"]
    assert (warning["code"], warning["neighbor"]) == ("neighbor_stopped", B4) and B4 in warning["message"]
    # Only what was applied.
    assert rig.configure(dict(cfg, _apply_address_families=["ipv6"])) == 200 and rig.last["warnings"] == []
    assert rig.start(cfg) == 200
    assert rig.configure(cfg) == 200 and rig.last["warnings"] == []


def test_stop_of_a_bgp_that_waits_for_its_removal(rig):
    """The client has no config for it. That was a 400."""
    assert rig.configure(config()) == 200
    assert rig.stop({}) == 200, rig.last
    assert rig.neighbors() == {A4: True, A6: True}
    assert rig.post("/api/device/bgp/stop", device_id="") == 400


def test_stop_one_of_several_neighbors(rig):
    cfg = config(v4=f"{A4},{B4}")
    assert rig.configure(cfg) == 200, rig.last
    rig.established("ipv4", "ipv6")

    assert rig.stop(cfg, B4) == 200
    assert rig.neighbors() == {A4: False, B4: True, A6: False}
    # The other IPv4 session is still up, so IPv4 is not Idle.
    assert rig.status()["bgp_ipv4_state"] == "Established"

    assert rig.stop(cfg, A4, B4) == 200
    assert rig.last["neighbor_ips"] == [A4]
    assert rig.neighbors() == {A4: True, B4: True, A6: False}
    assert rig.status()["bgp_ipv4_state"] == "Idle"
    assert rig.status()["bgp_ipv6_state"] == "Established"


def test_ipv6_neighbor_in_another_spelling_is_the_same_neighbor(rig):
    cfg = config(v4="")
    assert rig.configure(cfg) == 200
    assert rig.stop(cfg, "2001:DB8:77:0::2") == 200, rig.last
    assert rig.neighbors() == {A6: True}


def test_stop_and_start_leave_everything_else_alone(rig):
    cfg = config(pools={A4: ["p4"]})
    assert rig.configure(cfg) == 200
    before, others = rig.blocks(), rig.others()
    assert rig.stop(cfg, A4) == 200
    changed = {h: ls for h, ls in rig.blocks().items() if before.get(h) != ls}
    assert set(changed) == {CLAUSE}
    assert [l for l in changed[CLAUSE] if l not in before[CLAUSE]] == [f"neighbor {A4} shutdown"]
    assert rig.start(cfg, A4) == 200
    assert {h: sorted(ls) for h, ls in rig.blocks().items()} == {h: sorted(ls) for h, ls in before.items()}
    assert rig.others() == others


# ─── Stop / Start: only what FRR accepted ────────────────────────────


def test_stop_and_start_use_the_as_number_frr_runs(rig):
    assert rig.configure(config()) == 200
    rig.established("ipv4", "ipv6")
    edited = config(bgp_asn="65010")   # changed in the client, not applied
    assert rig.stop(edited, A4, A6) == 200, rig.last
    assert rig.neighbors() == {A4: True, A6: True}
    assert rig.start(edited, A4, A6) == 200, rig.last
    assert rig.neighbors() == {A4: False, A6: False}
    assert not [h for h in rig.blocks() if "65010" in h]


@pytest.mark.parametrize("action,line,state", [
    ("stop", f"neighbor {A4} shutdown", "Established"),
    ("start", f"no neighbor {A4} shutdown", "Idle"),
])
@pytest.mark.parametrize("how", ["rejected", "ignored"])
def test_what_frr_did_not_do_is_a_500_and_not_in_the_database(rig, action, line, state, how):
    cfg = config(v6="")
    assert rig.configure(cfg) == 200
    if action == "start":
        assert rig.stop(cfg, A4) == 200
    rig.db.update_device(DEVICE_ID, {"bgp_ipv4_state": state, "bgp_ipv4_established": state == "Established"})
    before = rig.row()
    if how == "rejected":
        rig.frr.reject[line] = "% Failed: something in FRR"
    else:
        rig.frr.ignore.add(line)

    assert rig._toggle(action, cfg, [A4]) == 500
    assert rig.last["error"].startswith(f"Failed to {action} BGP: ")
    if how == "rejected":
        assert "% Failed: something in FRR" in rig.last["error"]
    after = rig.row()
    assert {k: after[k] for k in after if k != "updated_at"} == {k: before[k] for k in before if k != "updated_at"}


def test_an_as_number_mismatch_is_an_error_line():
    """It has no `%`. Usually rejected lines follow, but not after a lone
    `router bgp` line."""
    from utils.bgp import _vtysh_first_error
    line = "BGP is already running; AS is 65001"
    assert _vtysh_first_error(f"frr# router bgp 65010\n{line}\nfrr# end\n") == line
    assert _vtysh_first_error("frr# router bgp 65001\nfrr# end\n") == ""


@pytest.mark.parametrize("action,selected", [("stop", [B4]), ("start", [B4]), ("start", [A4, B4])])
def test_a_neighbor_that_was_never_applied_is_an_error(rig, action, selected):
    assert rig.configure(config(v6="")) == 200
    before = rig.frr.running_config()
    assert rig._toggle(action, config(v4=f"{A4},{B4}", v6=""), selected) == 500
    assert B4 in rig.last["error"]
    assert rig.frr.running_config() == before


def test_stop_shuts_down_the_running_ones_of_a_selection(rig):
    """A row that was added but not applied has nothing to stop; the
    neighbor next to it stayed up because of it."""
    assert rig.configure(config(v6="")) == 200
    rig.established("ipv4")
    edited = config()   # with an IPv6 neighbor that is not applied yet
    assert rig.stop(edited, A4, A6) == 200, rig.last
    assert rig.neighbors() == {A4: True}
    assert rig.last["status"] == "stopped" and rig.last["neighbor_ips"] == [A4]
    assert rig.last["not_configured"] == [A6] and f"{A6} is not configured" in rig.last["message"]
    assert rig.status()["bgp_ipv4_state"] == "Idle"

    assert rig.stop(edited, A4, A6) == 200
    assert rig.last["status"] == "already_stopped" and rig.last["not_configured"] == [A6]
    assert rig.stop(config(v6=""), A4) == 200
    assert rig.last["not_configured"] == [] and rig.last["message"] == "All BGP neighbors are already stopped"


@pytest.mark.parametrize("action", ["stop", "start"])
def test_bgpd_down_is_an_error(rig, action):
    cfg = config()
    assert rig.configure(cfg) == 200
    rig.frr.bgpd_up = False
    status = rig.status()
    assert rig._toggle(action, cfg, [A4]) == 500
    assert "bgpd is not running" in rig.last["error"]
    assert rig.status() == status

    rig.frr.status = "exited"
    assert rig._toggle(action, cfg, [A4]) == 500
    assert rig.last["error"] == f"Failed to {action} BGP: the device is stopped"
    assert rig.status() == status


@pytest.mark.parametrize("path", ["/api/device/bgp/stop", "/api/device/bgp/start", "/api/bgp/cleanup"])
def test_missing_container_is_404_and_a_docker_outage_is_500(rig, path):
    cfg = config()
    assert rig.configure(cfg) == 200
    rig.containers[rig.frr.name] = RuntimeError("Error while fetching server API version")
    assert rig.post(path, bgp=cfg) == 500
    assert "BGP" in rig.row()["protocols"]
    del rig.containers[rig.frr.name]
    assert rig.post(path, bgp=cfg) == 404


def test_the_template_instance_in_the_default_vrf_is_not_the_devices_bgp(rig):
    """The FRR image starts with `router bgp N` in the default VRF."""
    rig.frr.session(["configure terminal", "router bgp 64999", "bgp router-id 1.1.1.1", "end"])
    assert rig.stop(config(), A4) == 500
    assert "not configured" in rig.last["error"]
    rig.frr.session(["configure terminal", "no router bgp 64999", "router bgp 65001", "end"])
    assert rig.configure(config()) == 200
    assert rig.stop(config(), A4, A6) == 200, rig.last
    assert rig.neighbors() == {A4: True, A6: True}


def test_start_puts_back_bgp_that_frr_lost(rig):
    """A recreated container has none; Start re-applies the stored config
    with all its neighbors and pools, as it did before."""
    cfg = config(v4=f"{A4},{B4}", pools={A4: ["p4"]})
    assert rig.configure(cfg) == 200, rig.last
    before = {h: sorted(ls) for h, ls in rig.blocks().items()}
    rig.frr.bgp.clear()
    assert rig.start(cfg, A4) == 200, rig.last
    assert {h: sorted(ls) for h, ls in rig.blocks().items()} == before


@pytest.mark.parametrize("selected", [(), (A4,)])
def test_start_does_not_bring_a_deleted_bgp_back(rig, selected):
    """Of a client that did not see the Delete. It ran in FRR, and the
    database had no BGP: no Stop at the next Device Stop, no monitoring."""
    cfg = config(pools={A4: ["p4"]})
    assert rig.configure(cfg) == 200 and rig.delete() == 200, rig.last
    assert rig.start(cfg, *selected) == 500
    assert "apply BGP first" in rig.last["error"]
    assert_bgp_deleted(rig)


def test_stop_start_and_delete_on_a_dhcp_client(rig):
    """Its container is dhcp-frr-<id>. Start cut only "ostg-frr-" off that
    name and took the rest for the device id."""
    del rig.containers[rig.frr.name]
    rig.frr.name = f"dhcp-frr-{DEVICE_ID}"
    rig.containers[rig.frr.name] = rig.frr
    cfg = config(pools={A4: ["p4"], A6: ["p6"]})
    assert rig.configure(cfg) == 200, rig.last
    # The lease: address and mask in one.
    rig.db.update_device(DEVICE_ID, {"dhcp_mode": "client", "ipv4_address": "10.77.0.1/24"})
    before = {h: sorted(ls) for h, ls in rig.blocks().items()}
    assert rig.stop(cfg) == 200 and rig.neighbors() == {A4: True, A6: True}
    assert rig.start(cfg) == 200 and rig.neighbors() == {A4: False, A6: False}
    rig.frr.bgp.clear()
    assert rig.start(cfg) == 200, rig.last
    assert {h: sorted(ls) for h, ls in rig.blocks().items()} == before
    assert rig.delete() == 200, rig.last
    assert_bgp_deleted(rig)


def test_a_dhcp_client_peers_from_its_lease(rig):
    """It has no address in the request and no source in the config."""
    rig.db.update_device(DEVICE_ID, {"dhcp_mode": "client", "ipv4_address": "10.77.0.1/24"})
    cfg = dict(config(v4=f"{A4},{B4}", v6=""), bgp_update_source_ipv4="")
    assert rig.post("/api/device/bgp/configure", bgp_config=cfg, ipv4="", ipv6="") == 200, rig.last
    sources = [line for lines in rig.blocks().values() for line in lines if "update-source" in line]
    assert sorted(line.split()[1:] for line in sources) == [
        [A4, "update-source", "10.77.0.1"], [B4, "update-source", "10.77.0.1"]]


@pytest.mark.parametrize("family", [None, "IPv4", "IPv6"])
def test_isis_without_pools_keeps_the_routes_of_the_others(rig, family):
    """Every Apply of IS-IS without route pools removed the null0 routes
    of all known pools, so BGP and OSPF advertised theirs no longer."""
    assert rig.configure(config(pools={A4: ["p4"], A6: ["p6"]})) == 200
    bgp, others, statics = rig.bgp(), rig.others(), rig.statics()
    rig.db.add_route_pool({"name": "p-isis", "subnet": "172.21.0.0/24", "route_count": 1})
    rig.frr.session([
        "configure terminal", f"ip route 172.21.0.1/32 null0 vrf {VRF}",
        "ip prefix-list PL-ISIS-EXPORT seq 5 permit 172.21.0.1/32",
        "ip prefix-list PL-ISIS-EXPORT seq 10 permit 172.16.0.1/32"])   # BGP's too
    assert rig.srv.cleanup_isis_route_advertisement(DEVICE_ID, "bgpA", "49.0001", af_type=family)
    assert rig.statics() == sorted(statics + (["172.21.0.1/32"] if family == "IPv6" else []))
    assert rig.bgp() == bgp and rig.others() == others
    assert rig.pools_sent_to(A4) == P4 and rig.pools_sent_to(A6) == P6
    assert any("PL-ISIS-EXPORT" in h for h in rig.blocks()) == (family == "IPv6")


def test_isis_route_cleanup_without_a_running_config_removes_no_routes(rig, monkeypatch):
    assert rig.configure(config(pools={A4: ["p4"]})) == 200
    statics = rig.statics()
    with monkeypatch.context() as patched:
        patched.setattr(rig.frr, "running_config", lambda: "")
        rig.srv.cleanup_isis_route_advertisement(DEVICE_ID, "bgpA", "49.0001")
    assert rig.statics() == statics


def test_start_restores_pools_of_bgp_neighbors_only(rig, monkeypatch):
    """device_route_pools is shared: OSPF and IS-IS keep theirs under the
    area id. Start took "0.0.0.0" for a BGP neighbor."""
    cfg = config(pools={A4: ["p4"]})
    assert rig.configure(cfg) == 200
    assert rig.stop(cfg) == 200
    seen = []
    monkeypatch.setattr(rig.srv, "configure_bgp_route_advertisement",
                        lambda _d, _n, asn, neighbor, pools, _all: seen.append((asn, neighbor, pools)))
    assert rig.start(config(bgp_asn="65010", pools={A4: ["p4"]})) == 200
    assert seen == [("65001", A4, ["p4"])]


# ─── Delete: gone from FRR and from the database ─────────────────────

DELETED_STATUS = {"bgp_established": 0, "bgp_ipv4_established": 0, "bgp_ipv6_established": 0,
                  "bgp_ipv4_state": "Unknown", "bgp_ipv6_state": "Unknown"}


def assert_bgp_deleted(rig):
    row = rig.row()
    assert rig.bgp_leftovers() == []
    assert row["bgp_config"] == {} and "BGP" not in row["protocols"]
    assert {k: v or 0 for k, v in rig.status().items()} == DELETED_STATUS
    assert list(rig.db.get_device_route_pools(DEVICE_ID)) == ["0.0.0.0"]


@pytest.mark.parametrize("cfg", [
    config(), config(v6=""), config(v4=""),
    config(v4=f"{A4}, {B4}", pools={A4: ["p4"], A6: ["p6"]}),
], ids=["dual", "ipv4", "ipv6", "several-with-pools"])
def test_delete_removes_bgp_from_frr_and_the_database(rig, cfg):
    before, statics = rig.others(), rig.statics()
    assert rig.configure(cfg) == 200, rig.last
    assert "BGP" in rig.row()["protocols"]
    rig.established("ipv4", "ipv6")

    assert rig.delete() == 200, rig.last
    assert rig.last["device_id"] == DEVICE_ID and rig.last["docker_cleanup"] is True and rig.last["message"]
    assert_bgp_deleted(rig)
    # OSPF and IS-IS keep running, with the pool route OSPF shares.
    assert rig.others() == before and rig.statics() == statics
    row = rig.row()
    assert row["protocols"] == ["OSPF", "IS-IS"] and row["ospf_config"] and row["isis_config"]

    # Again: still 200, nothing sent to FRR.
    sent = len(rig.frr.commands)
    assert rig.delete() == 200, rig.last
    assert len(rig.frr.commands) == sent
    assert_bgp_deleted(rig)


def test_delete_says_goodbye_to_the_neighbors_first(rig):
    """`no router bgp` closes the sessions without a word. With graceful
    restart, which the image's template turns on, the peer takes that for a
    restart: measured on FRR 8.5.2 it kept the deleted device's routes for
    six minutes. After a shutdown it dropped them within 2 s."""
    assert rig.configure(config(v4=f"{A4}, {B4}", pools={A4: ["p4"]})) == 200, rig.last
    rig.frr.session(["configure terminal", CLAUSE, f"neighbor {B4} shutdown", "end"])   # stopped by the user
    sent = len(rig.frr.commands)
    assert rig.delete() == 200, rig.last
    lines = rig.frr.commands[sent:]
    end = lines.index(f"no {CLAUSE}")
    assert [l for l in lines if l.endswith(" shutdown")] == [f"neighbor {A4} shutdown", f"neighbor {A6} shutdown"]
    assert max(i for i, l in enumerate(lines) if l.endswith(" shutdown")) < end
    assert_bgp_deleted(rig)


def test_delete_right_after_pools_were_applied_again_keeps_bgpd_alive(rig):
    cfg = config(pools={A4: ["p4"], A6: ["p6"]})
    assert rig.configure(cfg) == 200
    assert rig.configure(cfg) == 200
    assert rig.delete() == 200, rig.last
    assert rig.frr.bgpd_up
    assert_bgp_deleted(rig)


def test_delete_finds_the_as_number_in_frr(rig):
    """The stored Local AS can differ from the one that runs: an Apply
    that FRR refused was stored all the same."""
    assert rig.configure(config()) == 200
    rig.db.update_device(DEVICE_ID, {"bgp_config": config(bgp_asn="65010")})
    assert rig.delete() == 200, rig.last
    assert_bgp_deleted(rig)


def test_delete_also_removes_the_instance_in_the_default_vrf(rig):
    rig.frr.session(["configure terminal", "router bgp 65001", "bgp router-id 1.1.1.1", "end"])
    assert rig.configure(config()) == 200
    assert rig.delete() == 200, rig.last
    assert_bgp_deleted(rig)


def test_delete_keeps_a_bgp_route_map_another_protocol_uses(rig):
    rig.frr.preload_others()
    assert rig.configure(config(pools={A4: ["p4"]})) == 200
    rig.frr.others = rig.frr.others.replace("route-map RM-OSPF-EXPORT", "route-map RM-EXPORT-10_77_0_2")
    assert rig.delete() == 200, rig.last
    assert rig.bgp_leftovers() == ["ip prefix-list PL-EXPORT-10_77_0_2 seq 5 permit 172.16.0.1/32",
                                   "ip prefix-list PL-EXPORT-10_77_0_2 seq 10 permit 172.16.0.2/32",
                                   "ip prefix-list PL-EXPORT-10_77_0_2 seq 15 permit 172.16.0.3/32",
                                   "route-map RM-EXPORT-10_77_0_2 permit 10"]
    assert "172.16.0.1/32" in rig.statics()


@pytest.mark.parametrize("how", ["rejected", "ignored", "bgpd-down"])
def test_failed_delete_is_a_500_and_the_database_keeps_bgp(rig, how):
    cfg = config(pools={A4: ["p4"]})
    assert rig.configure(cfg) == 200
    rig.established("ipv4", "ipv6")
    before = rig.row()
    if how == "rejected":
        rig.frr.reject[f"no {CLAUSE}"] = "% Failed: something in FRR"
    elif how == "ignored":
        rig.frr.ignore.add(f"no {CLAUSE}")
    else:
        rig.frr.bgpd_up = False

    assert rig.delete() == 500
    assert rig.last["error"].startswith("Failed to remove BGP: ")
    after = rig.row()
    assert {k: after[k] for k in after if k != "updated_at"} == {k: before[k] for k in before if k != "updated_at"}
    assert A4 in rig.db.get_device_route_pools(DEVICE_ID)

    rig.frr.reject.clear(), rig.frr.ignore.clear()
    rig.frr.bgpd_up = True
    assert rig.delete() == 200, rig.last
    assert_bgp_deleted(rig)


@pytest.mark.parametrize("extra", [{"pending_removals": ["BGP"]}, {}], ids=["pending", "unticked"])
def test_device_apply_after_a_failed_delete_does_not_block_the_next_one(rig, extra):
    """Unticked, Apply tries the removal itself; FRR refuses, so the row
    keeps BGP and the answer says so."""
    others = rig.others()
    assert rig.configure(config(v4=f"{A4}, {B4}", pools={A4: ["p4"], A6: ["p6"]})) == 200
    rig.frr.ignore.add(f"no {CLAUSE}")
    rig.frr.ignore.update(f"no neighbor {n}" for n in (A4, B4, A6))
    assert rig.delete() == 500
    assert rig.device_apply({}, protocols=["OSPF"], **extra) == 200, rig.last
    assert rig.neighbors()                       # still running,
    assert rig.row()["bgp_config"] and "BGP" in rig.row()["protocols"]
    assert [w["code"] for w in rig.last.get("warnings", [])] == ([] if extra else ["bgp_not_removed"])
    assert rig.delete() == 500                   # and Delete still says so

    rig.frr.ignore.clear()
    assert rig.delete() == 200, rig.last
    assert_bgp_deleted(rig)
    assert rig.others() == others


def test_delete_when_the_database_cannot_be_updated_is_a_500(rig, monkeypatch):
    assert rig.configure(config()) == 200
    with monkeypatch.context() as patch:
        patch.setattr(rig.db, "update_device", lambda *_a, **_k: False)
        assert rig.delete() == 500
    assert "database" in rig.last["error"]
    assert rig.delete() == 200
    assert_bgp_deleted(rig)


def test_delete_on_an_unknown_device_is_404(rig):
    assert rig.post("/api/bgp/cleanup") == 200
    rig.db.remove_device(DEVICE_ID)
    assert rig.delete() == 404


@pytest.mark.parametrize("gone", ["container-stopped", "container-missing"])
def test_delete_without_a_running_container_forgets_bgp(rig, gone):
    """A stopped container is recreated from the database at Device Start
    (and a missing one too), so BGP is gone once the database forgets it."""
    assert rig.configure(config()) == 200
    if gone == "container-stopped":
        rig.frr.status = "exited"
        assert rig.delete() == 200, rig.last
    else:
        del rig.containers[rig.frr.name]
        assert rig.delete() == 404
    row = rig.row()
    assert row["bgp_config"] == {} and "BGP" not in row["protocols"]


@pytest.mark.parametrize("request_, before", [
    ("apply", "utils.isis.drop_unticked_isis"),                 # the row is not written yet
    ("apply", "run_tgen_server.device_db.update_device_status"),    # written once
    ("apply", "run_tgen_server._configure_routing_protocols"),  # 1 to 10 s after the 200
    ("start", "run_tgen_server._configure_routing_protocols")])
@pytest.mark.parametrize("what", ["bgp", "neighbor", "family"])
def test_a_delete_in_the_middle_of_a_device_apply_or_start(rig, monkeypatch, request_, before, what):
    """Both held a copy of the config, and set up again what was deleted."""
    cfg = config(v4=f"{A4}, {B4}", pools={A4: ["p4"]})
    assert rig.configure(cfg) == 200, rig.last
    others = rig.others()
    owner, name = before.rsplit(".", 1)
    owner = rig.db if owner.endswith("device_db") else sys.modules[owner]
    real, answers = getattr(owner, name), []

    def deleted_first(*args, **kwargs):
        if not answers and (name != "update_device_status" or args[1] == "Running"):
            with rig.srv.app.test_client() as client:
                left = dict(cfg, bgp_neighbor_ipv4=A4) if what == "neighbor" else dict(
                    cfg, bgp_neighbor_ipv6="", ipv6_enabled=False, _removed_address_families=["ipv6"])
                answers.append(client.post(
                    "/api/bgp/cleanup" if what == "bgp" else "/api/device/bgp/configure",
                    json={"device_id": DEVICE_ID, "device_name": "bgpA", "interface": "ngt0", "vlan": "0",
                          "ipv4": "10.77.0.1", "ipv6": "2001:db8:77::1", "bgp_config": left}).status_code)
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, deleted_first)
    if request_ == "apply":
        assert rig.device_apply(cfg, protocols=["BGP", "OSPF"]) == 200, rig.last
    else:
        assert rig.post("/api/device/start", interface="ngt0", vlan="0") == 200, rig.last
        assert "BGP" not in rig.last["details"].get("protocol_errors", {})
    assert answers == [200]
    row = rig.row()
    if what == "bgp":
        assert rig.bgp_leftovers() == [] and row["bgp_config"] == {} and "BGP" not in row["protocols"]
    else:
        gone, left = (B4, {A4, A6}) if what == "neighbor" else (A6, {A4, B4})
        assert set(rig.neighbors()) == left and leftovers_of(rig, gone) == []
        assert gone not in (row["bgp_config"]["bgp_neighbor_ipv4"] + row["bgp_config"]["bgp_neighbor_ipv6"])
        assert "BGP" in row["protocols"]
    if request_ == "start":
        assert rig.others() == others


@pytest.mark.parametrize("request_, before", [
    ("apply", "run_tgen_server._configure_routing_protocols"),
    ("apply", "utils.bgp.configure_bgp_for_device"),
    ("start", "utils.bgp.configure_bgp_for_device")])
def test_stop_while_bgp_is_still_being_applied_says_so(rig, monkeypatch, request_, before):
    """Device Apply answers before BGP is in FRR. Stop said that it is not
    configured on the device, and it ran a second later."""
    cfg, errors = config(), []
    owner, name = before.rsplit(".", 1)
    real = getattr(sys.modules[owner], name)
    if request_ == "start":
        assert rig.configure(cfg) == 200, rig.last
        rig.frr.bgp.clear()

    def stop(*selected):
        with rig.srv.app.test_client() as client:
            resp = client.post("/api/device/bgp/stop", json={
                "device_id": DEVICE_ID, "device_name": "bgpA", "selected_neighbors": list(selected)})
            errors.append((resp.status_code, resp.get_json()["error"]))

    def stopped_first(*args, **kwargs):
        stop(), stop(A4)
        return real(*args, **kwargs)

    monkeypatch.setattr(sys.modules[owner], name, stopped_first)
    if request_ == "apply":
        assert rig.device_apply(cfg) == 200, rig.last
    else:
        assert rig.post("/api/device/start", interface="ngt0", vlan="0") == 200, rig.last
    assert [status for status, _ in errors] == [500, 500]
    assert all("still being applied" in e and "try again" in e for _, e in errors), errors
    assert rig.neighbors() == {A4: False, A6: False}
    # It is there now.
    assert rig.stop(cfg) == 200, rig.last
    assert rig.neighbors() == {A4: True, A6: True}
    assert rig.stop(cfg, B4) == 500 and "is not configured on the device" in rig.last["error"]


def test_stop_does_not_blame_an_apply_that_failed(rig, monkeypatch):
    monkeypatch.setattr(rig.srv, "_configure_routing_protocols", lambda **_k: 1 / 0)
    assert rig.device_apply(config()) == 200, rig.last
    assert rig.stop(config()) == 500 and "is not configured on the device" in rig.last["error"]


def test_device_start_brings_the_route_pools_back(rig, monkeypatch):
    """The container starts from its template. FRR peered again after Device
    Stop and Start, but no longer announced the routes of the pools."""
    cfg = config(v4=f"{A4},{B4}", pools={A4: ["p4"], A6: ["p6"]})
    assert rig.configure(cfg) == 200, rig.last
    before = {n: rig.pools_sent_to(n) for n in (A4, B4, A6)}
    assert before[A4] == P4 and set(P6) <= set(before[A6])
    rig.frr.bgp.clear(), rig.frr.route_maps.clear(), rig.frr.prefix_lists.clear(), rig.frr.statics.clear()
    assert rig.post("/api/device/start", interface="ngt0", vlan="0") == 200, rig.last
    assert {n: rig.pools_sent_to(n) for n in before} == before

    # Apply of BGP starts the device first: what FRR still has is left alone.
    calls = []
    monkeypatch.setattr(rig.srv, "configure_bgp_route_advertisement", lambda *a, **k: calls.append(a))
    assert rig.post("/api/device/start", interface="ngt0", vlan="0") == 200, rig.last
    assert calls == []


def sent_pool(name, subnet, count):
    """As the client sends the ones of its Manage Route Pools dialog."""
    net = ipaddress.ip_network(subnet)
    return {"name": name, "subnet": subnet, "count": count, "increment_type": "host",
            "first_host": str(net[1]), "last_host": str(net[count])}


def test_route_pools_that_come_with_the_apply_are_attached(rig):
    """A server that did not know them: BGP announced their routes, but the
    attachment came first and was refused, so Device Start lost them."""
    cfg = config(pools={A4: ["n4", "gone"], A6: ["n6"]})
    pools = [sent_pool("n4", "172.31.0.0/24", 2), sent_pool("n6", "2001:db8:200::/64", 1)]
    assert rig.post("/api/device/bgp/configure", interface="ngt0", vlan="0", ipv4="10.77.0.1",
                    ipv6="2001:db8:77::1", bgp_config=cfg, all_route_pools=pools) == 200, rig.last
    warning, = rig.last["warnings"]
    assert (warning["code"], warning["neighbor"], warning["unknown_pools"]) == ("unknown_pools", A4, ["gone"])
    before = {n: rig.pools_sent_to(n) for n in (A4, A6)}
    assert before[A4] == ["172.31.0.1/32", "172.31.0.2/32"] and "2001:db8:200::1/128" in before[A6]
    attached = rig.db.get_device_route_pools(DEVICE_ID)
    assert (attached[A4], attached[A6]) == (["n4"], ["n6"])
    rig.frr.bgp.clear(), rig.frr.route_maps.clear(), rig.frr.prefix_lists.clear(), rig.frr.statics.clear()
    assert rig.post("/api/device/start", interface="ngt0", vlan="0") == 200, rig.last
    assert {n: rig.pools_sent_to(n) for n in before} == before


def test_apply_says_when_the_attachment_was_not_saved(rig, monkeypatch):
    monkeypatch.setattr(rig.db, "attach_route_pools_to_device", lambda *_a: False)
    assert rig.configure(config(pools={A4: ["p4"]})) == 200, rig.last
    warning, = rig.last["warnings"]
    assert warning["code"] == "route_pools_not_saved" and A4 in warning["message"]


@pytest.mark.parametrize("now", [["p5"], []])
def test_route_pools_changed_while_device_start_restores_them(rig, now):
    assert rig.configure(config(pools={A4: ["p4"]})) == 200, rig.last
    rig.frr.route_maps.clear(), rig.frr.prefix_lists.clear(), rig.frr.statics.clear()
    with rig.srv._bgp_device_config_lock(DEVICE_ID):
        rig.srv._restore_lost_bgp_route_pools(DEVICE_ID, "bgpA", next(rig.srv._BGP_JOB_SEQ))
        if now:
            rig.db.attach_route_pools_to_device(DEVICE_ID, A4, now)
        else:
            rig.db.remove_device_route_pools(DEVICE_ID, A4)
    rig.settle()
    assert rig.pools_sent_to(A4) == (P5 if now else [])


def test_a_waiting_route_pool_job_does_not_bring_bgp_back(rig):
    """Pools go into FRR from a background thread; Delete can overtake it."""
    lock = rig.srv._bgp_device_config_lock(DEVICE_ID)
    with lock:
        assert rig.configure(config(pools={A4: ["p4"]}), settle=False) == 200
        jobs = [t for t in rig.threads if t.is_alive()]
        assert jobs, "no pool job is waiting"
        rig.srv._bgp_note_removed(DEVICE_ID)
        rig.frr.bgp.clear()
    rig.settle()
    assert rig.bgp() is None


def test_delete_overtakes_waiting_route_pool_jobs(rig, monkeypatch):
    """The same through the endpoint: the job starts after the delete."""
    started, go = threading.Event(), threading.Event()
    real = rig.srv.cleanup_bgp_route_advertisement

    def slow(*args, **kwargs):
        started.set()
        go.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(rig.srv, "cleanup_bgp_route_advertisement", slow)
    assert rig.configure(config(pools={A4: ["p4"], A6: ["p6"]}), settle=False) == 200
    assert started.wait(10)   # the first job is running, the second waits
    threading.Timer(0.2, go.set).start()
    assert rig.delete() == 200, rig.last
    assert_bgp_deleted(rig)


# ─── one address family deleted ──────────────────────────────────────


@pytest.mark.parametrize("family,gone,kept", [("ipv6", A6, A4), ("ipv4", A4, A6)])
@pytest.mark.parametrize("scope", ["other", "both", "same", None])
def test_a_deleted_family_leaves_frr_and_the_database(rig, family, gone, kept, scope):
    pools = {A4: ["p4"], A6: ["p6"]}
    assert rig.configure(config(pools=pools)) == 200, rig.last
    rig.established("ipv4", "ipv6")
    others, before = rig.others(), rig.bgp()
    other = {"ipv4": "ipv6", "ipv6": "ipv4"}[family]

    cfg = config(v4="" if family == "ipv4" else A4, v6="" if family == "ipv6" else A6,
                 pools={kept: pools[kept]}, _removed_address_families=[family.upper()])
    if scope:
        cfg["_apply_address_families"] = {"other": [other], "both": ["ipv4", "ipv6"], "same": [family]}[scope]
    assert rig.configure(cfg) == 200, rig.last

    assert rig.neighbors() == {kept: False}
    after = rig.bgp()
    assert not [l for l in after if gone in l]
    kept_slug = re.sub("[.:]", "_", kept)
    assert not [h for h in rig.bgp_leftovers() if re.sub("[.:]", "_", gone) in h]
    assert [h for h in rig.bgp_leftovers() if kept_slug in h]
    assert sorted(l for l in after if kept in l) == sorted(l for l in before if kept in l)
    # Only the kept family's network and pool routes are left.
    assert [l for l in after if l.startswith("network ")] == [
        "network 10.77.0.0/24" if other == "ipv4" else "network 2001:db8:77::/64"]
    assert rig.others() == others
    assert ("2001:db8:100::1/128" in rig.statics()) == (kept == A6)
    assert ("172.16.0.1/32" in rig.statics()) == (kept == A4)

    stored = rig.row()["bgp_config"]
    assert stored[f"{family}_enabled"] is False and stored[f"{other}_enabled"] is True
    assert stored[f"bgp_neighbor_{family}"] == "" and stored[f"bgp_neighbor_{other}"] == kept
    assert stored["route_pools"] == {kept: pools[kept]}
    assert not [k for k in stored if k.startswith("_")]
    assert set(rig.db.get_device_route_pools(DEVICE_ID)) == {"0.0.0.0", kept}
    assert "BGP" in rig.row()["protocols"]
    status = rig.status()
    assert (status[f"bgp_{family}_established"], status[f"bgp_{family}_state"]) == (0, "Unknown")
    assert (status[f"bgp_{other}_established"], status[f"bgp_{other}_state"]) == (1, "Established")

    assert rig.frr.bgpd_up

    # The client repeats it until it saw a 200.
    running, row = rig.frr.running_config(), rig.row()["bgp_config"]
    assert rig.configure(cfg) == 200, rig.last
    assert rig.frr.running_config() == running and rig.row()["bgp_config"] == row


@pytest.mark.parametrize("family,gone,kept", [("ipv6", A6, A4), ("ipv4", A4, A6)])
def test_the_next_apply_does_not_bring_the_deleted_familys_pools_back(rig, family, gone, kept):
    """The client keeps route_pools of the deleted neighbor, and drops the
    `_removed_address_families` marker after the 200."""
    others, pools = rig.others(), {A4: ["p4"], A6: ["p6"]}
    assert rig.configure(config(pools=pools)) == 200, rig.last
    cfg = config(**{f"v{family[-1]}": ""}, pools=pools)
    assert rig.configure({**cfg, "_removed_address_families": [family]}) == 200, rig.last
    before = rig.frr.running_config()
    for extra in ({}, {}, {"_apply_address_families": ["ipv4", "ipv6"]}):
        assert rig.configure({**cfg, **extra}) == 200, rig.last
        assert leftovers_of(rig, gone) == [] and rig.others() == others
        assert sorted(rig.frr.running_config().splitlines()) == sorted(before.splitlines())
        assert rig.row()["bgp_config"]["route_pools"] == {kept: pools[kept]}
        assert set(rig.db.get_device_route_pools(DEVICE_ID)) == {"0.0.0.0", kept}


def test_a_partial_apply_leaves_the_pools_of_the_other_family_alone(rig, monkeypatch):
    """Applying them again would withdraw the routes for a moment."""
    pools = {A4: ["p4"], A6: ["p6"]}
    assert rig.configure(config(pools=pools)) == 200
    touched = []
    for name in ("cleanup_bgp_route_advertisement", "configure_bgp_route_advertisement"):
        monkeypatch.setattr(rig.srv, name, lambda _d, _n, _asn, neighbor, *_a: touched.append(neighbor))
    assert rig.configure(config(pools=pools, _apply_address_families=["ipv4"])) == 200, rig.last
    assert set(touched) == {A4}
    assert rig.row()["bgp_config"]["route_pools"] == pools


@pytest.mark.parametrize("family, other", [("ipv4", A6), ("ipv6", A4)])
@pytest.mark.parametrize("change", ["as", "lost"])
def test_another_as_for_one_family_takes_the_other_one_along(rig, family, other, change):
    """FRR has one AS for both: the instance is made anew. The pools of the
    other family were no longer announced, and a neighbor that was stopped
    there came up."""
    pools = {A4: ["p4"], A6: ["p6"]}
    assert rig.configure(config(pools=pools)) == 200, rig.last
    assert rig.stop({}, other) == 200, rig.last
    before = rig.bgp()
    asn = "65010" if change == "as" else "65001"
    if change == "lost":
        rig.frr.exec_run(["bash", "-c", f"vtysh << 'EOF'\nconfigure terminal\nno {CLAUSE}\nend\nEOF"])
        assert rig.bgp() is None
    # the client leaves the other family out of what it sends
    sent = config(pools=pools, bgp_asn=asn, _apply_address_families=[family])
    for key in (f"bgp_neighbor_{'ipv6' if family == 'ipv4' else 'ipv4'}", "bgp_keepalive"):
        del sent[key]
    assert rig.configure(sent) == 200, rig.last
    after = rig.bgp(CLAUSE.replace("65001", asn))
    if change == "lost":        # FRR lost the shutdown too
        before.remove(f"neighbor {other} shutdown")
    assert sorted(after) == sorted(before)
    assert rig.bgp() is None or change == "lost"
    stored = rig.row()["bgp_config"]
    assert (stored["bgp_asn"], stored["route_pools"], stored["bgp_keepalive"]) == (asn, pools, "30")
    assert stored["bgp_neighbor_ipv4"] == A4 and stored["bgp_neighbor_ipv6"] == A6


@pytest.mark.parametrize("family, on, off", [("ipv4", A4, A6), ("ipv6", A6, A4)])
@pytest.mark.parametrize("deleted", [False, True])
def test_the_first_apply_of_one_family_is_for_that_one_only(rig, family, on, off, deleted):
    """The client sends all of its settings and which family was selected. The
    other one was configured too, and announced its pools."""
    pools = {A4: ["p4"], A6: ["p6"]}
    if deleted:
        assert rig.configure(config(pools=pools)) == 200 and rig.delete() == 200
    assert rig.configure(config(pools=pools, _apply_address_families=[family])) == 200, rig.last
    lines = rig.bgp()
    assert any(f"neighbor {on} remote-as" in line for line in lines)
    assert not any(off in line for line in lines)


@pytest.mark.parametrize("change", ["as", "lost"])
def test_pools_attached_without_the_settings_come_along(rig, change):
    """By POST /api/device/<id>/route-pools: in the table of the pools only."""
    assert rig.configure(config(pools={A4: ["p4"]})) == 200, rig.last
    assert rig.db.attach_route_pools_to_device(DEVICE_ID, A6, ["p6"])
    if change == "lost":
        rig.frr.exec_run(["bash", "-c", f"vtysh << 'EOF'\nconfigure terminal\nno {CLAUSE}\nend\nEOF"])
    asn = "65010" if change == "as" else "65001"
    assert rig.configure(config(pools={A4: ["p4"]}, bgp_asn=asn, _apply_address_families=["ipv4"])) == 200
    attached = rig.db.get_device_route_pools(DEVICE_ID)
    assert (attached.get(A4), attached.get(A6)) == (["p4"], ["p6"])


@pytest.mark.parametrize("now", [["p5"], []])
def test_pools_changed_without_the_settings_stay_so(rig, now):
    """Also when the other family makes BGP anew, with another AS."""
    pools = {A4: ["p4"], A6: ["p6"]}
    assert rig.configure(config(pools=pools)) == 200, rig.last
    if now:
        assert rig.db.attach_route_pools_to_device(DEVICE_ID, A4, now)
    else:
        rig.db.remove_device_route_pools(DEVICE_ID, A4)
    assert rig.configure(config(pools=pools, bgp_asn="65010", _apply_address_families=["ipv6"])) == 200
    attached = rig.db.get_device_route_pools(DEVICE_ID)
    assert (attached.get(A4) or [], attached.get(A6)) == (now, ["p6"])


@pytest.mark.parametrize("how", ["apply", "start"])
def test_another_as_by_device_apply_or_start_keeps_policies_and_pools(rig, how):
    """BGP was made anew without the inbound route-maps, for which FRR drops
    every route of an eBGP neighbor, and without the routes of the pools."""
    pools = {A4: ["p4"]}
    assert rig.configure(config(pools=pools)) == 200, rig.last
    before = rig.bgp()
    assert any(f"neighbor {A6} route-map NETGEN-IMPORT-ALL in" in line for line in before)
    sent = config(pools=pools, bgp_asn="65010")
    if how == "apply":
        assert rig.device_apply(sent) == 200, rig.last
    else:
        assert rig.post("/api/device/start", interface="ngt0", vlan="0", bgp_config=sent) == 200, rig.last
    rig.settle()
    after = rig.bgp(CLAUSE.replace("65001", "65010"))
    assert rig.bgp() is None and sorted(after) == sorted(before)


@pytest.mark.parametrize("sent, mask, gateway", [
    ({}, ("28", "56"), ("10.77.0.14", "2001:db8:77::fe")),       # by the BGP tab
    ({"ipv4_mask": "25", "ipv6_mask": "60", "ipv4_gateway": "10.77.0.126", "ipv6_gateway": ""},
     ("25", "60"), ("10.77.0.126", ""))])
def test_bgp_apply_keeps_the_mask_and_the_gateway_of_the_device(rig, sent, mask, gateway):
    """They became 24, 64 and nothing."""
    rig.db.update_device(DEVICE_ID, {"ipv4_mask": "28", "ipv6_mask": "56", "ipv4_gateway": "10.77.0.14",
                                     "ipv6_gateway": "2001:db8:77::fe"})
    assert rig.post("/api/device/bgp/configure", interface="ngt0", vlan="0", ipv4="10.77.0.1",
                    ipv6="2001:db8:77::1", bgp_config=config(), **sent) == 200, rig.last
    rig.settle()
    row = rig.db.get_device(DEVICE_ID)
    assert (row["ipv4_mask"], row["ipv6_mask"]) == mask and (row["ipv4_gateway"], row["ipv6_gateway"]) == gateway


def test_a_deleted_family_goes_under_the_as_number_frr_runs(rig):
    assert rig.configure(config()) == 200
    rig.db.update_device(DEVICE_ID, {"bgp_config": config(bgp_asn="65010")})
    from utils.bgp import configure_bgp_for_device
    # Applied through /api/device/apply and /api/device/start as well,
    # which hand the config straight to this function.
    cfg = config(v6="", _removed_address_families=["ipv6"])
    assert configure_bgp_for_device(DEVICE_ID, cfg, "10.77.0.1/24", "2001:db8:77::1/64", "bgpA") is True
    assert rig.neighbors() == {A4: False}
    assert cfg["_removed_address_families"] == ["ipv6"]   # the caller's dict is its own

    # Nothing to configure, but IPv4 was not deleted: it stays.
    v6_only = config(v4="", v6="", _removed_address_families=["ipv6"])
    assert configure_bgp_for_device(DEVICE_ID, v6_only, None, None, "bgpA") is True
    assert rig.neighbors() == {A4: False}
    both = config(v4="", v6="", _removed_address_families=["ipv4", "ipv6"])
    assert configure_bgp_for_device(DEVICE_ID, both, None, None, "bgpA") is True
    assert rig.bgp_leftovers() == []


@pytest.mark.parametrize("how", ["rejected", "ignored"])
def test_failed_family_delete_is_a_500_and_the_database_keeps_it(rig, how):
    assert rig.configure(config(pools={A6: ["p6"]})) == 200
    before = rig.row()["bgp_config"]
    if how == "rejected":
        rig.frr.reject[f"no neighbor {A6}"] = "% Failed: something in FRR"
    else:
        rig.frr.ignore.add(f"no neighbor {A6}")
    cfg = config(v6="", _removed_address_families=["ipv6"], _apply_address_families=["ipv4"])
    assert rig.configure(cfg) == 500
    assert A6 in rig.last["error"] or "something in FRR" in rig.last["error"]
    assert rig.row()["bgp_config"] == before
    assert A6 in rig.db.get_device_route_pools(DEVICE_ID)


@pytest.mark.parametrize("how", ["rejected", "ignored"])
def test_device_apply_says_why_frr_kept_the_family(rig, how):
    """Its 500 said "see the server log"."""
    assert rig.configure(config(pools={A4: ["p4"], A6: ["p6"]})) == 200
    before = rig.row()["bgp_config"]
    if how == "rejected":
        rig.frr.reject[f"no neighbor {A6}"] = "% Failed: something in FRR"
    else:
        rig.frr.ignore.add(f"no neighbor {A6}")
    cfg = config(v6="", pools={A4: ["p4"]}, _removed_address_families=["ipv6"])
    assert rig.device_apply(cfg) == 500
    assert rig.last["error"].startswith("Failed to remove IPv6 BGP: ")
    assert A6 in rig.last["error"] or "something in FRR" in rig.last["error"]
    assert rig.row()["bgp_config"] == before and A6 in rig.db.get_device_route_pools(DEVICE_ID)

    rig.frr.reject.clear()
    rig.frr.ignore.clear()
    assert rig.device_apply(cfg) == 200, rig.last
    assert rig.neighbors() == {A4: False} and leftovers_of(rig, A6) == []
    assert rig.row()["bgp_config"]["ipv6_enabled"] is False
    assert set(rig.db.get_device_route_pools(DEVICE_ID)) == {"0.0.0.0", A4}


def test_device_apply_without_a_family_left_removes_bgp(rig):
    others = rig.others()
    assert rig.configure(config(pools={A4: ["p4"], A6: ["p6"]})) == 200
    cfg = config(v4="", v6="", _removed_address_families=["ipv4", "ipv6"])
    assert rig.device_apply(cfg) == 200, rig.last
    assert_bgp_deleted(rig)
    assert rig.others() == others


def test_deleting_the_last_family_removes_bgp(rig):
    others = rig.others()
    assert rig.configure(config(pools={A4: ["p4"], A6: ["p6"]})) == 200
    cfg = config(v4="", v6="", _removed_address_families=["ipv4", "ipv6"])
    assert rig.configure(cfg) == 200, rig.last
    assert_bgp_deleted(rig)
    assert rig.others() == others
    assert rig.configure(cfg) == 200, rig.last
    assert_bgp_deleted(rig)


def test_a_client_that_does_not_send_the_key_gets_the_partial_apply(rig):
    """Out of scope and not listed as removed: stays exactly as it is, in
    FRR and in the database."""
    assert rig.configure(config(pools={A6: ["p6"]})) == 200
    before = rig.bgp()
    cfg = config(v4=B4, v6="", _apply_address_families=["IPv4"])
    assert rig.configure(cfg) == 200, rig.last
    assert rig.neighbors() == {A6: False, B4: False}
    assert sorted(l for l in rig.bgp() if A6 in l) == sorted(l for l in before if A6 in l)
    stored = rig.row()["bgp_config"]
    assert stored["bgp_neighbor_ipv4"] == B4 and stored["bgp_neighbor_ipv6"] == A6
    assert stored["ipv6_enabled"] is True and stored["route_pools"] == {A6: ["p6"]}
    assert not [k for k in stored if k.startswith("_")]


def test_detached_pools_leave_the_inbound_permit_all(rig):
    """A neighbor keeps the inbound route-map it has when BGP is applied
    again, but not one that is about to be deleted."""
    assert rig.configure(config(pools={A4: ["p4"], A6: ["p6"]})) == 200
    assert f"neighbor {A4} route-map RM-IMPORT-10_77_0_2 in" in rig.bgp()
    assert rig.configure(config()) == 200
    assert [l for l in rig.bgp() if "route-map" in l and not l.endswith("NETGEN-IMPORT-ALL in")] == []
    assert len([l for l in rig.bgp() if l.endswith("NETGEN-IMPORT-ALL in")]) == 3   # A6 in both families


@pytest.mark.parametrize("cfg", [{"_marked_for_removal": True}, {"_marked_for_removal": True, "bgp_asn": ""}])
def test_a_config_of_internal_markers_only_is_not_a_config(rig, cfg):
    assert rig.configure(config()) == 200
    before = rig.row()["bgp_config"]
    assert rig.configure(cfg) == 400
    assert rig.row()["bgp_config"] == before
    assert rig.neighbors() == {A4: False, A6: False}
    # Nothing of the kind is stored for a new device either.
    rig.db.remove_device(DEVICE_ID)
    assert rig.configure(cfg) == 400
    assert rig.row() is None


def test_internal_keys_are_not_stored_for_a_new_device(rig):
    rig.db.remove_device(DEVICE_ID)
    assert rig.configure(config(v6="", _apply_address_families=["ipv4"])) == 200, rig.last
    assert not [k for k in rig.row()["bgp_config"] if k.startswith("_")]


# ─── round trip ──────────────────────────────────────────────────────


@pytest.mark.parametrize("v4,v6", [(A4, ""), ("", A6), (A4, A6), (f"{A4}, {B4}", A6)],
                         ids=["ipv4", "ipv6", "dual", "several"])
@pytest.mark.parametrize("with_pools", [False, True], ids=["plain", "pools"])
def test_configure_stop_start_stop_delete(rig, v4, v6, with_pools):
    pools = {n: p for n, p in ((A4, ["p4"]), (A6, ["p6"])) if n in v4 + v6} if with_pools else {}
    cfg = config(v4=v4, v6=v6, pools=pools)
    edited = dict(cfg, bgp_asn="65010")          # changed in the client, never applied
    others, neighbors = rig.others(), [ip.strip() for ip in f"{v4},{v6}".split(",") if ip.strip()]
    assert rig.configure(cfg) == 200, rig.last
    applied = {h: sorted(ls) for h, ls in rig.blocks().items()}

    for sent in (cfg, edited):
        for _ in range(2):
            assert rig.stop(sent, *neighbors) == 200, rig.last
            assert rig.neighbors() == {ip: True for ip in neighbors}
        for _ in range(2):
            assert rig.start(sent, *neighbors) == 200, rig.last
            assert rig.neighbors() == {ip: False for ip in neighbors}
        assert {h: sorted(ls) for h, ls in rig.blocks().items()} == applied

    assert rig.stop(cfg) == 200
    assert rig.others() == others
    for _ in range(2):
        assert rig.delete() == 200, rig.last
        assert_bgp_deleted(rig)
        assert rig.others() == others
    # And it can be configured again.
    assert rig.configure(cfg) == 200, rig.last
    assert {h: sorted(ls) for h, ls in rig.blocks().items()} == applied


# ─── found by the review of the fixes above ──────────────────────────


def test_an_apply_of_unknown_pools_only_detaches_the_former_ones(rig):
    """Their routes are withdrawn; the Device Start that ends each BGP Apply
    brought them back."""
    assert rig.configure(config(pools={A4: ["p4"]})) == 200, rig.last
    assert rig.pools_sent_to(A4) == P4
    assert rig.configure(config(pools={A4: ["gone"]})) == 200, rig.last
    assert [w["code"] for w in rig.last["warnings"]] == ["unknown_pools"]
    assert A4 not in rig.db.get_device_route_pools(DEVICE_ID)
    assert rig.post("/api/device/start", interface="ngt0", vlan="0", protocols=["BGP"]) == 200, rig.last
    assert rig.pools_sent_to(A4) == []
    assert "0.0.0.0" in rig.db.get_device_route_pools(DEVICE_ID)    # OSPF's


def test_an_apply_without_pools_detaches_those_of_every_neighbor(rig):
    both = f"{A4}, {B4}"
    assert rig.configure(config(v4=both, pools={A4: ["p4"], B4: ["p5"], A6: ["p6"]})) == 200, rig.last
    assert set(rig.db.get_device_route_pools(DEVICE_ID)) == {A4, B4, A6, "0.0.0.0"}
    assert rig.configure(config(v4=both)) == 200, rig.last
    assert set(rig.db.get_device_route_pools(DEVICE_ID)) == {"0.0.0.0"}     # OSPF's
    assert [rig.pools_sent_to(n) for n in (A4, B4, A6)] == [[], [], []]


def test_a_neighbor_that_route_pools_does_not_name_has_none(rig):
    both = f"{A4}, {B4}"
    assert rig.configure(config(v4=both, pools={A4: ["p4"], B4: ["p5"]})) == 200, rig.last
    assert rig.configure(config(v4=both, pools={A4: ["p4"]})) == 200, rig.last
    assert set(rig.db.get_device_route_pools(DEVICE_ID)) == {A4, "0.0.0.0"}
    assert rig.post("/api/device/start", interface="ngt0", vlan="0", protocols=["BGP"]) == 200, rig.last
    assert rig.pools_sent_to(A4) == P4 and rig.pools_sent_to(B4) == []


def test_an_apply_stores_only_the_pools_it_attaches(rig):
    """The client sends every pool it knows. Its older copy of one it does not
    attach changed what other devices advertise."""
    sent = [{"name": "p4", "subnet": "172.16.0.0/24", "count": 1},
            {"name": "p5", "subnet": "172.30.0.0/24", "count": 9}]
    assert rig.post("/api/device/bgp/configure", interface="ngt0", vlan="0", ipv4="10.77.0.1",
                    ipv6="2001:db8:77::1", bgp_config=config(pools={A4: ["p4"]}), all_route_pools=sent) == 200
    count = {p["pool_name"]: p["route_count"] for p in rig.db.get_all_route_pools()}
    assert (count["p4"], count["p5"]) == (1, 2)
    assert rig.pools_sent_to(A4) == P4[:1]
