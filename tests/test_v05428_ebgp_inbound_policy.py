"""v0.5.428 — eBGP neighbors without route pools must not drop every
received route.

The netgen-frr image runs FRR 8.5 with ``frr defaults traditional``,
where ``bgp ebgp-requires-policy`` is ON: an eBGP neighbor/AF with no
inbound policy discards every UPDATE it receives, and one with no
outbound policy advertises nothing. srv01 showed exactly that — an
Established eBGP session with ``(Policy)`` in both State/PfxRcd and
PfxSnt. Route pools attach ``RM-EXPORT-<slug> out`` + ``RM-IMPORT-<slug>
in`` per AF (configure_bgp_route_advertisement), so a neighbor WITH
pools works, but a neighbor/AF with no pools had no inbound policy at
all and silently threw away everything the DUT sent.

Fix: every generator that emits neighbor config also attaches a
match-less permit-all inbound route-map; the pool-detach cleanup puts
it back after removing RM-IMPORT. Outbound policy is untouched
(``no bgp ebgp-requires-policy`` is NOT used: configure_bgp_for_device
emits ``network <connected-subnet>`` in both AFs, so disabling the
knob would start advertising those to eBGP peers that see nothing
today).

The tests feed every generated vtysh batch through a tiny FRR config
simulator and assert on the resulting per-(neighbor, AF) policy
state, so they check semantics rather than exact strings.
"""
from __future__ import annotations

import os
import re
import shlex
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

os.environ.setdefault(
    "NETGEN_DB_PATH",
    str(Path(tempfile.gettempdir()) / f"netgen_v05428_test_{os.getpid()}.db"),
)

V4_NBR = "10.0.0.1"
V6_NBR = "2001:db8::1"


# ─── minimal FRR config simulator ────────────────────────────────────


class FrrSim:
    """Tracks the bits of FRR config that decide ebgp-requires-policy:
    route-maps (+ their match clauses), prefix-lists, neighbor
    activation and per-(neighbor, AF) in/out route-maps. Semantics
    mirror FRR: `neighbor X route-map Y in` replaces any existing
    inbound map; `no neighbor X route-map <any> in` removes it
    whatever its name; neighbor commands at `router bgp` level apply
    to ipv4 unicast; and, as with FRR's default `bgp default
    ipv4-unicast` (on under `frr defaults traditional`), `neighbor X
    remote-as Y` also activates X in ipv4 unicast, whatever X's
    family."""

    def __init__(self):
        self.route_maps = {}        # name -> list of entries {"action", "matches"}
        self.prefix_lists = {}      # (family, name) -> list of (action, prefix)
        self.activated = set()      # (nbr, af)
        self.inbound = {}           # (nbr, af) -> route-map name
        self.outbound = {}          # (nbr, af) -> route-map name
        self.neighbors = {}         # nbr -> remote-as
        self.router_line = None     # last `router bgp ...` line entered
        self.default_ipv4_unicast = True
        self.global_lines = []      # every config line seen (for grep-style checks)

    def apply(self, lines, file_mode=False):
        """Feed vtysh lines. file_mode=True models an frr.conf file,
        where a top-level `exit` (e.g. after an access-list or
        interface block the simulator doesn't model) stays in config."""
        node = "config" if file_mode else "enable"
        af = None
        cur_rm = None
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("!"):
                continue
            self.global_lines.append(line)
            if line == "configure terminal":
                node = "config"
                continue
            if line in ("end",):
                node, af = "enable", None
                continue
            if line == "exit":
                if node == "route-map":
                    node = "config"
                elif node == "af":
                    node, af = "router", "ipv4"
                elif node == "router":
                    node = "config"
                elif node == "config" and not file_mode:
                    node = "enable"
                continue
            if line == "exit-address-family":
                node, af = "router", "ipv4"
                continue
            if node in ("config", "route-map", "af", "router") and line.startswith("router bgp"):
                node, af = "router", "ipv4"
                self.router_line = line
                continue
            m = re.match(r"address-family (ipv4|ipv6) unicast$", line)
            if m and node in ("router", "af"):
                node, af = "af", m.group(1)
                continue
            m = re.match(r"no route-map (\S+)(?: (permit|deny) (\d+))?$", line)
            if m and node in ("config", "route-map"):
                self.route_maps.pop(m.group(1), None)
                node = "config"
                continue
            m = re.match(r"route-map (\S+) (permit|deny) (\d+)$", line)
            if m and node in ("config", "route-map"):
                entries = self.route_maps.setdefault(m.group(1), {})
                cur_rm = entries.setdefault(int(m.group(3)), {"action": m.group(2), "matches": []})
                node = "route-map"
                continue
            if node == "route-map" and line.startswith("match "):
                cur_rm["matches"].append(line)
                continue
            if node == "route-map" and line.startswith("set "):
                continue
            m = re.match(r"no (ip|ipv6) prefix-list (\S+)$", line)
            if m and node in ("config", "route-map"):
                self.prefix_lists.pop((m.group(1), m.group(2)), None)
                node = "config"
                continue
            m = re.match(r"(ip|ipv6) prefix-list (\S+) seq \d+ (permit|deny) (.+)$", line)
            if m and node in ("config", "route-map"):
                self.prefix_lists.setdefault((m.group(1), m.group(2)), []).append(
                    (m.group(3), m.group(4).strip()))
                node = "config"
                continue
            if node == "router" and line == "no bgp default ipv4-unicast":
                self.default_ipv4_unicast = False
                continue
            if node in ("router", "af"):
                key_af = af or "ipv4"
                m = re.match(r"neighbor (\S+) remote-as (\S+)$", line)
                if m and node == "router":
                    if m.group(1) not in self.neighbors and self.default_ipv4_unicast:
                        self.activated.add((m.group(1), "ipv4"))
                    self.neighbors[m.group(1)] = m.group(2)
                    continue
                m = re.match(r"(no )?neighbor (\S+) route-map (\S+) (in|out)$", line)
                if m:
                    table = self.inbound if m.group(4) == "in" else self.outbound
                    if m.group(1):
                        table.pop((m.group(2), key_af), None)
                    else:
                        table[(m.group(2), key_af)] = m.group(3)
                    continue
                m = re.match(r"(no )?neighbor (\S+) activate$", line)
                if m:
                    if m.group(1):
                        self.activated.discard((m.group(2), key_af))
                    else:
                        self.activated.add((m.group(2), key_af))
                    continue

    # -- queries --

    def _pl_permits_all(self, family, name):
        want = "0.0.0.0/0 le 32" if family == "ip" else "::/0 le 128"
        return any(a == "permit" and p == want for a, p in self.prefix_lists.get((family, name), []))

    def rm_permits_all(self, name, af):
        """True if route-map `name` accepts every unicast prefix of `af`."""
        entries = self.route_maps.get(name)
        if not entries:
            return False  # undefined route-map == deny in FRR
        first = entries[min(entries)]
        if first["action"] != "permit":
            return False
        if not first["matches"]:
            return True
        for mt in first["matches"]:
            m = re.match(r"match (ip|ipv6) address prefix-list (\S+)$", mt)
            if not m:
                return False
            fam = m.group(1)
            if (af == "ipv4" and fam != "ip") or (af == "ipv6" and fam != "ipv6"):
                return False
            if not self._pl_permits_all(fam, m.group(2)):
                return False
        return True

    def inbound_ok(self, nbr, af):
        name = self.inbound.get((nbr, af))
        return bool(name) and self.rm_permits_all(name, af)

    def render_running_config(self):
        """`show running-config` for the BGP bits the simulator tracks,
        in FRR's layout (AF-specific neighbor lines inside the
        address-family blocks, both unicast blocks always printed)."""
        out = []
        for name, entries in self.route_maps.items():
            for seq, e in sorted(entries.items()):
                out.append(f"route-map {name} {e['action']} {seq}")
                out.extend(f" {m}" for m in e["matches"])
                out.append("exit")
                out.append("!")
        if self.router_line:
            out.append(self.router_line)
            for nbr, ras in self.neighbors.items():
                out.append(f" neighbor {nbr} remote-as {ras}")
            out.append(" !")
            for af in ("ipv4", "ipv6"):
                out.append(f" address-family {af} unicast")
                for (nbr, a) in sorted(self.activated):
                    if a == af and not (af == "ipv4" and self.default_ipv4_unicast):
                        out.append(f"  neighbor {nbr} activate")
                for (nbr, a), rm in sorted(self.inbound.items()):
                    if a == af:
                        out.append(f"  neighbor {nbr} route-map {rm} in")
                for (nbr, a), rm in sorted(self.outbound.items()):
                    if a == af:
                        out.append(f"  neighbor {nbr} route-map {rm} out")
                out.append(" exit-address-family")
            out.append("exit")
            out.append("!")
        return "\n".join(out) + "\n"


def _lines_from_exec(cmd):
    """Turn whatever a generator handed to exec_run into vtysh lines."""
    if isinstance(cmd, (list, tuple)):
        if len(cmd) >= 3 and cmd[0] == "bash" and cmd[1] == "-c":
            cmd = cmd[2]
        elif cmd and cmd[0] == "vtysh":
            return [cmd[i + 1] for i, a in enumerate(cmd[:-1]) if a == "-c"]
        else:
            return []
    if not isinstance(cmd, str):
        return []
    if "<< 'EOF'" in cmd:
        body = cmd.split("<< 'EOF'\n", 1)[1].rsplit("\nEOF", 1)[0]
        return body.splitlines()
    if cmd.startswith("vtysh"):
        toks = shlex.split(cmd)
        return [toks[i + 1] for i, a in enumerate(toks[:-1]) if a == "-c"]
    return []


class FakeContainer:
    def __init__(self, sim, running_config=""):
        self.sim = sim
        self.calls = []
        self.running_config = running_config

    def exec_run(self, cmd, *a, **k):
        self.calls.append(cmd)
        flat = cmd if isinstance(cmd, str) else " ".join(map(str, cmd))
        if "show running-config" in flat:
            rc = self.running_config() if callable(self.running_config) else self.running_config
            return SimpleNamespace(exit_code=0, output=rc.encode())
        if "show bgp summary" in flat:
            return SimpleNamespace(exit_code=0, output=b"")
        self.sim.apply(_lines_from_exec(cmd))
        return SimpleNamespace(exit_code=0, output=b"")


class FakeDB:
    def __init__(self, device=None, pools=None, attachments=None):
        self.device = device or {}
        self.pools = pools or []
        self.attachments = attachments or {}
        self.updates = []

    def get_device(self, device_id):
        return dict(self.device)

    def get_all_route_pools(self):
        return list(self.pools)

    def get_device_route_pools(self, device_id, neighbor_ip=None):
        return dict(self.attachments)

    def update_device(self, device_id, data):
        self.updates.append(data)
        return True


POOLS = [
    {"pool_name": "p4", "subnet": "172.16.0.0/24", "route_count": 3,
     "first_host_ip": "", "last_host_ip": "", "increment_type": "host"},
    {"pool_name": "p6", "subnet": "2001:db8:100::/64", "route_count": 2,
     "first_host_ip": "", "last_host_ip": "", "increment_type": "host"},
]
ALL_POOLS = [{"name": p["pool_name"], "subnet": p["subnet"], "count": p["route_count"],
              "first_host": "", "last_host": "", "increment_type": "host"} for p in POOLS]

BGP_CFG = {
    "bgp_asn": 65001, "bgp_remote_asn": 65000, "mode": "eBGP",
    "bgp_neighbor_ipv4": V4_NBR, "bgp_neighbor_ipv6": V6_NBR,
    "bgp_update_source_ipv4": "10.0.0.2", "bgp_update_source_ipv6": "2001:db8::2",
}


@pytest.fixture
def env(monkeypatch):
    """Wire every config generator to one FakeContainer + FrrSim."""
    import time as _time
    import utils.frr_docker as fd
    import utils.device_database as ddb
    import utils.bgp as ubgp
    import run_tgen_server as srv

    sim = FrrSim()
    container = FakeContainer(sim)
    db = FakeDB(device={"device_id": "dev1", "device_name": "d1",
                        "ipv6": "2001:db8::2", "loopback_ipv4": "1.1.1.1"},
                pools=POOLS)

    class FakeMgr:
        container_prefix = "ostg-frr"

        def __init__(self, *a, **k):
            self.client = SimpleNamespace(containers=SimpleNamespace(get=lambda *_a, **_k: container))

        def _get_container_name(self, device_id, device_name=None, dhcp_mode=None):
            return f"ostg-frr-{device_id}"

        def vrf_name_for_device(self, device_id):
            return ""

    monkeypatch.setattr(fd, "FRRDockerManager", FakeMgr)
    monkeypatch.setattr(ddb, "DeviceDatabase", lambda *a, **k: db)
    monkeypatch.setattr(srv, "device_db", db)
    monkeypatch.setattr(_time, "sleep", lambda *_a, **_k: None)
    monkeypatch.setattr(srv.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))

    batches = []

    def _fake_exec_vtysh(device_id, cmds, timeout=10, device_name=None):
        batches.append(list(cmds))
        sim.apply(cmds)
        return SimpleNamespace(exit_code=0, output=b"")

    monkeypatch.setattr(ubgp, "execute_vtysh_command", _fake_exec_vtysh)

    # Lazy proxy used by configure_bgp_neighbor / status helpers:
    # shadow attributes directly (patch.object would hit docker).
    shadowed = {
        "client": SimpleNamespace(containers=SimpleNamespace(get=lambda *_a, **_k: container)),
        "_get_container_name": lambda *_a, **_k: "ostg-frr-dev1",
        "_ensure_client": lambda *_a, **_k: None,
        "vrf_name_for_device": lambda *_a, **_k: "",
    }
    for k, v in shadowed.items():
        setattr(fd.frr_manager, k, v)

    yield SimpleNamespace(sim=sim, container=container, db=db, batches=batches,
                          srv=srv, ubgp=ubgp, fd=fd)

    for k in shadowed:
        try:
            delattr(fd.frr_manager, k)
        except AttributeError:
            pass


def _assert_inbound_policy(sim, pairs):
    for nbr, af in pairs:
        assert sim.inbound_ok(nbr, af), (
            f"{nbr} / {af} unicast has no permit-all inbound policy "
            f"(inbound={sim.inbound.get((nbr, af))!r}, "
            f"route-maps={sorted(sim.route_maps)}) — with ebgp-requires-policy "
            f"FRR discards every route this neighbor sends"
        )


def _assert_every_activated_af_has_inbound_policy(sim):
    """Every (neighbor, AF) FRR has enabled — including ipv4 unicast
    for an IPv6 neighbor, which `bgp default ipv4-unicast` activates
    implicitly — must carry a permit-all inbound policy."""
    assert sim.activated, "no neighbor was activated at all"
    _assert_inbound_policy(sim, sorted(sim.activated))


# ─── neighbor-config generators ──────────────────────────────────────


def test_configure_bgp_for_device_attaches_inbound_policy_per_af(env):
    """/api/device/apply, /api/device/bgp/configure and the start
    re-apply all go through utils.bgp.configure_bgp_for_device."""
    ok = env.ubgp.configure_bgp_for_device("dev1", dict(BGP_CFG), "10.0.0.2/24",
                                           "2001:db8::2/64", "d1")
    assert ok is True
    assert (V4_NBR, "ipv4") in env.sim.activated
    assert (V6_NBR, "ipv6") in env.sim.activated
    _assert_inbound_policy(env.sim, [(V4_NBR, "ipv4"), (V6_NBR, "ipv6")])
    # Outbound left exactly as before: no export policy without pools.
    assert env.sim.outbound == {}


def _inbound_binds_per_af(batch):
    """{(neighbor, af): count} of `neighbor X route-map Y in` lines in a
    vtysh batch, tracking the address-family each one lands in."""
    counts = {}
    af = "ipv4"
    for raw in batch:
        line = raw.strip()
        m = re.match(r"address-family (ipv4|ipv6) unicast$", line)
        if m:
            af = m.group(1)
            continue
        if line in ("exit-address-family",) or line.startswith("router bgp"):
            af = "ipv4"
            continue
        m = re.match(r"neighbor (\S+) route-map \S+ in$", line)
        if m:
            counts[(m.group(1), af)] = counts.get((m.group(1), af), 0) + 1
    return counts


def test_configure_bgp_for_device_reapply_is_idempotent(env):
    for _ in range(2):
        env.ubgp.configure_bgp_for_device("dev1", dict(BGP_CFG), "10.0.0.2/24",
                                          "2001:db8::2/64", "d1")
    assert len(env.batches) == 2
    for batch in env.batches:
        rm_defs = [c for c in batch if re.match(r"\s*route-map \S+ permit 10$", c)
                   and "EVPN" not in c]
        assert len(rm_defs) == 1, f"permit-all route-map defined {len(rm_defs)}x: {rm_defs}"
        # One inbound bind per (neighbor, AF) — never a duplicate line
        # in the same AF. (An IPv6 neighbor is bound in ipv4 unicast
        # too, where `bgp default ipv4-unicast` activates it.)
        counts = _inbound_binds_per_af(batch)
        assert counts.get((V4_NBR, "ipv4")) == 1, counts
        assert counts.get((V6_NBR, "ipv6")) == 1, counts
        assert all(n == 1 for n in counts.values()), counts
    _assert_inbound_policy(env.sim, [(V4_NBR, "ipv4"), (V6_NBR, "ipv6")])


def test_configure_bgp_neighbor_attaches_inbound_policy(env):
    """utils.frr_docker.configure_bgp_neighbor (the per-neighbor loop in
    /api/device/bgp/configure for comma-separated neighbor lists)."""
    for nbr, proto, src in ((V4_NBR, "ipv4", "10.0.0.2"), (V6_NBR, "ipv6", "2001:db8::2")):
        ok = env.fd.configure_bgp_neighbor("dev1", {
            "neighbor_ip": nbr, "neighbor_as": 65000, "local_as": 65001,
            "update_source": src, "protocol": proto,
        }, "d1")
        assert ok is True
    _assert_inbound_policy(env.sim, [(V4_NBR, "ipv4"), (V6_NBR, "ipv6")])
    assert env.sim.outbound == {}


# ─── route-pool attach / detach lifecycle ────────────────────────────


def test_pool_attach_then_detach_keeps_an_inbound_policy(env):
    srv = env.srv
    env.ubgp.configure_bgp_for_device("dev1", dict(BGP_CFG), "10.0.0.2/24",
                                      "2001:db8::2/64", "d1")
    # /api/device/bgp/configure with no pools → cleanup per neighbor.
    for nbr in (V4_NBR, V6_NBR):
        srv.cleanup_bgp_route_advertisement("dev1", "d1", 65001, nbr)
    _assert_inbound_policy(env.sim, [(V4_NBR, "ipv4"), (V6_NBR, "ipv6")])
    assert env.sim.outbound == {}

    # Attach pools → cleanup-then-configure (the configure endpoint's
    # _cleanup_then_configure thread body).
    for nbr, pools in ((V4_NBR, ["p4"]), (V6_NBR, ["p6"])):
        srv.cleanup_bgp_route_advertisement("dev1", "d1", 65001, nbr)
        assert srv.configure_bgp_route_advertisement("dev1", "d1", 65001, nbr, pools, ALL_POOLS)
    _assert_inbound_policy(env.sim, [(V4_NBR, "ipv4"), (V6_NBR, "ipv6")])
    # RM-IMPORT replaces the permit-all while pools are attached …
    assert env.sim.inbound[(V4_NBR, "ipv4")].startswith("RM-IMPORT-")
    assert env.sim.inbound[(V6_NBR, "ipv6")].startswith("RM-IMPORT-IPV6-")
    # … and the export side is the pool route-map, as before.
    assert env.sim.outbound[(V4_NBR, "ipv4")].startswith("RM-EXPORT-")
    assert env.sim.outbound[(V6_NBR, "ipv6")].startswith("RM-EXPORT-IPV6-")

    # Detach pools → cleanup only. Inbound policy must survive.
    for nbr in (V4_NBR, V6_NBR):
        srv.cleanup_bgp_route_advertisement("dev1", "d1", 65001, nbr)
    _assert_inbound_policy(env.sim, [(V4_NBR, "ipv4"), (V6_NBR, "ipv6")])
    assert not env.sim.inbound[(V4_NBR, "ipv4")].startswith("RM-IMPORT-")
    assert env.sim.outbound == {}, "pool detach must leave no export policy (as before)"


def test_cleanup_reapply_is_idempotent(env):
    srv = env.srv
    for _ in range(3):
        srv.cleanup_bgp_route_advertisement("dev1", "d1", 65001, V4_NBR)
    heredocs = [c for c in env.container.calls
                if isinstance(c, list) and c[:2] == ["bash", "-c"]]
    assert len(heredocs) == 3
    for hd in heredocs:
        lines = [l.strip() for l in _lines_from_exec(hd)]
        sets = [l for l in lines if re.match(rf"neighbor {re.escape(V4_NBR)} route-map \S+ in$", l)]
        assert len(sets) == 1, sets
    _assert_inbound_policy(env.sim, [(V4_NBR, "ipv4")])


# ─── start path ──────────────────────────────────────────────────────


def test_bgp_start_heals_neighbor_without_inbound_policy(env):
    """Devices configured before this fix have neighbors with no
    inbound policy; /api/device/bgp/start must attach one so they
    recover without a full re-apply."""
    srv = env.srv
    # Start goes by the neighbors in FRR's running config, so it has to
    # show them (it used to be a `router bgp` without any neighbor).
    env.container.running_config = env.sim.render_running_config
    # Pre-fix state: neighbors activated, no inbound policy.
    env.sim.apply(["configure terminal", "router bgp 65001",
                   f"neighbor {V4_NBR} remote-as 65000", f"neighbor {V6_NBR} remote-as 65000",
                   "address-family ipv4 unicast", f"neighbor {V4_NBR} activate", "exit-address-family",
                   "address-family ipv6 unicast", f"neighbor {V6_NBR} activate", "exit-address-family",
                   "end"])
    assert not env.sim.inbound_ok(V4_NBR, "ipv4")

    with srv.app.test_client() as client:
        resp = client.post("/api/device/bgp/start", json={
            "device_id": "dev1", "device_name": "d1", "bgp_config": dict(BGP_CFG),
        })
    assert resp.status_code == 200, resp.get_data(as_text=True)
    _assert_inbound_policy(env.sim, [(V4_NBR, "ipv4"), (V6_NBR, "ipv6")])
    assert env.sim.outbound == {}


# Review follow-up: the bind above only ran for neighbors in
# `neighbors_to_start`, which leaves out every neighbor the DB already
# marks established. srv01 was exactly that: an Established eBGP
# session with (Policy) in PfxRcd, so Start returned `already_started`
# without touching the container and kept discarding every route.


def _pre_fix_neighbors(sim):
    """Neighbors as an older release left them: activated, no inbound
    policy at all."""
    sim.apply(["configure terminal", "router bgp 65001",
               f"neighbor {V4_NBR} remote-as 65000", f"neighbor {V6_NBR} remote-as 65000",
               "address-family ipv4 unicast", f"neighbor {V4_NBR} activate", "exit-address-family",
               "address-family ipv6 unicast", f"neighbor {V6_NBR} activate", "exit-address-family",
               "end"])


def _heredoc_batches(container):
    return [_lines_from_exec(c) for c in container.calls
            if isinstance(c, list) and c[:2] == ["bash", "-c"]]


def _start(srv, **extra):
    with srv.app.test_client() as client:
        return client.post("/api/device/bgp/start", json={
            "device_id": "dev1", "device_name": "d1", "bgp_config": dict(BGP_CFG), **extra,
        })


def test_bgp_start_heals_established_neighbor_showing_policy(env):
    srv = env.srv
    env.db.device.update({"bgp_ipv4_established": True, "bgp_ipv6_established": True})
    env.container.running_config = env.sim.render_running_config
    _pre_fix_neighbors(env.sim)
    assert not env.sim.inbound_ok(V4_NBR, "ipv4")

    resp = _start(srv)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()["status"] == "already_started"   # contract unchanged
    _assert_every_activated_af_has_inbound_policy(env.sim)
    assert env.sim.outbound == {}
    # Established sessions are not disturbed: no shutdown toggle, no
    # clear, no DB status rewrite.
    flat = [c if isinstance(c, str) else " ".join(map(str, c)) for c in env.container.calls]
    assert not any("shutdown" in f or "clear " in f for f in flat), flat
    assert env.db.updates == []


def test_bgp_start_heal_keeps_pool_import_map_and_is_idempotent(env):
    """An established neighbor that already has an inbound map (route
    pools → RM-IMPORT-<slug>) is left alone; a second Start sends no
    config at all."""
    srv = env.srv
    env.db.device.update({"bgp_ipv4_established": True, "bgp_ipv6_established": True})
    env.container.running_config = env.sim.render_running_config
    _pre_fix_neighbors(env.sim)
    env.sim.apply(["configure terminal",
                   "ip prefix-list PL-IMPORT-x seq 5 permit 0.0.0.0/0 le 32",
                   "route-map RM-IMPORT-x permit 10", " match ip address prefix-list PL-IMPORT-x",
                   "exit", "router bgp 65001", "address-family ipv4 unicast",
                   f"neighbor {V4_NBR} route-map RM-IMPORT-x in", "exit-address-family", "end"])

    assert _start(srv).status_code == 200
    assert env.sim.inbound[(V4_NBR, "ipv4")] == "RM-IMPORT-x"
    _assert_every_activated_af_has_inbound_policy(env.sim)
    first = _heredoc_batches(env.container)
    assert len(first) == 1
    assert not any(V4_NBR in l for l in first[0]), first[0]

    assert _start(srv).status_code == 200
    assert len(_heredoc_batches(env.container)) == 1, "re-Start re-sent config"


def test_bgp_start_heals_established_neighbor_alongside_started_one(env):
    srv = env.srv
    env.db.device.update({"bgp_ipv4_established": True, "bgp_ipv6_established": False})
    env.container.running_config = env.sim.render_running_config
    _pre_fix_neighbors(env.sim)

    resp = _start(srv)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["status"] == "started"
    assert body["neighbor_ips"] == [V6_NBR]        # V4 is not restarted …
    _assert_every_activated_af_has_inbound_policy(env.sim)   # … but is healed
    assert not any(f"no neighbor {V4_NBR} shutdown" in l
                   for b in _heredoc_batches(env.container) for l in b)


FRR_RUNNING_CONFIG = """\
frr version 8.5
frr defaults traditional
!
route-map RM-IMPORT-10_0_0_1 permit 10
 match ip address prefix-list PL-IMPORT-10_0_0_1
exit
!
router bgp 65001
 bgp router-id 1.1.1.1
 neighbor 10.0.0.1 remote-as 65000
exit
!
router bgp 65001 vrf vrf-dev1
 bgp router-id 1.1.1.1
 neighbor 10.0.0.1 remote-as 65000
 neighbor 2001:db8::1 remote-as 65000
 neighbor 10.0.0.7 remote-as 65000
 !
 address-family ipv4 unicast
  network 10.0.0.0/24
  neighbor 10.0.0.7 route-map RM-IMPORT-10_0_0_7 in
 exit-address-family
 !
 address-family ipv6 unicast
  neighbor 2001:db8::1 activate
  neighbor 2001:db8::1 route-map NETGEN-IMPORT-ALL in
 exit-address-family
 !
 address-family l2vpn evpn
  neighbor 10.0.0.1 activate
  neighbor 10.0.0.1 route-map PERMIT_ALL_EVPN in
 exit-address-family
exit
!
"""


def test_inbound_policy_gaps_reads_only_the_device_vrf_block():
    import run_tgen_server as srv
    gaps = srv._bgp_inbound_policy_gaps(
        FRR_RUNNING_CONFIG, "router bgp 65001 vrf vrf-dev1",
        ["10.0.0.1", "2001:db8::1", "10.0.0.7", "10.0.0.99"])
    # 10.0.0.1: only an EVPN inbound map → ipv4 unicast still missing.
    # 2001:db8::1: ipv6 bound, implicit ipv4 activation not.
    # 10.0.0.7: has a pool import map → left alone.
    # 10.0.0.99: not defined in this block → nothing to heal.
    assert gaps == [("10.0.0.1", "ipv4"), ("2001:db8::1", "ipv4")]
    # The default-VRF phantom block is a different instance.
    assert srv._bgp_inbound_policy_gaps(
        FRR_RUNNING_CONFIG, "router bgp 65001", ["10.0.0.1", "2001:db8::1"]
    ) == [("10.0.0.1", "ipv4")]


def test_bgp_start_heal_respects_selected_neighbors(env):
    srv = env.srv
    env.db.device.update({"bgp_ipv4_established": True, "bgp_ipv6_established": True})
    env.container.running_config = env.sim.render_running_config
    _pre_fix_neighbors(env.sim)

    assert _start(srv, selected_neighbors=[V4_NBR]).status_code == 200
    assert env.sim.inbound_ok(V4_NBR, "ipv4")
    assert (V6_NBR, "ipv6") not in env.sim.inbound


# ─── IPv6 neighbor auto-activated in ipv4 unicast ────────────────────
#
# Review follow-up: with FRR's default `bgp default ipv4-unicast`,
# `neighbor <v6> remote-as X` at router level ALSO activates the IPv6
# neighbor in ipv4 unicast. Binding the permit-all only in the
# neighbor's own family left that AF with no inbound policy, so a DUT
# that negotiates IPv4 unicast on the IPv6 session had every IPv4
# route it sent discarded. Fix: bind it in ipv4 unicast too (inbound
# only — activation, and so outbound, is left exactly as before).

BGP_CFG_V6_ONLY = {k: v for k, v in BGP_CFG.items()
                   if k not in ("bgp_neighbor_ipv4", "bgp_update_source_ipv4")}


def test_configure_bgp_for_device_v6_only_binds_inbound_in_auto_activated_ipv4(env):
    ok = env.ubgp.configure_bgp_for_device("dev1", dict(BGP_CFG_V6_ONLY), None,
                                           "2001:db8::2/64", "d1")
    assert ok is True
    assert (V6_NBR, "ipv4") in env.sim.activated   # FRR's implicit activation
    _assert_every_activated_af_has_inbound_policy(env.sim)
    assert env.sim.outbound == {}
    # Activation itself is unchanged: no `no neighbor X activate`.
    assert not any(l.startswith("no neighbor") and l.endswith("activate")
                   for l in env.sim.global_lines)


def test_configure_bgp_for_device_dual_stack_covers_every_activated_af(env):
    env.ubgp.configure_bgp_for_device("dev1", dict(BGP_CFG), "10.0.0.2/24",
                                      "2001:db8::2/64", "d1")
    assert (V6_NBR, "ipv4") in env.sim.activated
    _assert_every_activated_af_has_inbound_policy(env.sim)
    assert env.sim.outbound == {}


def test_configure_bgp_neighbor_v6_binds_inbound_in_auto_activated_ipv4(env):
    ok = env.fd.configure_bgp_neighbor("dev1", {
        "neighbor_ip": V6_NBR, "neighbor_as": 65000, "local_as": 65001,
        "update_source": "2001:db8::2", "protocol": "ipv6",
    }, "d1")
    assert ok is True
    assert (V6_NBR, "ipv4") in env.sim.activated
    _assert_every_activated_af_has_inbound_policy(env.sim)
    assert env.sim.outbound == {}


def test_pool_detach_on_v6_neighbor_keeps_every_activated_af_covered(env):
    srv = env.srv
    env.ubgp.configure_bgp_for_device("dev1", dict(BGP_CFG), "10.0.0.2/24",
                                      "2001:db8::2/64", "d1")
    srv.cleanup_bgp_route_advertisement("dev1", "d1", 65001, V6_NBR)
    assert srv.configure_bgp_route_advertisement("dev1", "d1", 65001, V6_NBR, ["p6"], ALL_POOLS)
    srv.cleanup_bgp_route_advertisement("dev1", "d1", 65001, V6_NBR)
    _assert_every_activated_af_has_inbound_policy(env.sim)
    # An explicit IPv4 cleanup on the IPv6 neighbor (af_type is a
    # public parameter) must also leave ipv4 unicast covered.
    srv.cleanup_bgp_route_advertisement("dev1", "d1", 65001, V6_NBR, af_type="both")
    _assert_every_activated_af_has_inbound_policy(env.sim)
    assert env.sim.outbound == {}


def test_bgp_start_binds_inbound_in_auto_activated_ipv4_for_v6_neighbor(env):
    srv = env.srv
    # Start goes by the neighbors in FRR's running config, so it has to
    # show them (it used to be a `router bgp` without any neighbor).
    env.container.running_config = env.sim.render_running_config
    env.sim.apply(["configure terminal", "router bgp 65001",
                   f"neighbor {V6_NBR} remote-as 65000",
                   "address-family ipv6 unicast", f"neighbor {V6_NBR} activate", "exit-address-family",
                   "end"])
    assert (V6_NBR, "ipv4") in env.sim.activated

    with srv.app.test_client() as client:
        resp = client.post("/api/device/bgp/start", json={
            "device_id": "dev1", "device_name": "d1", "bgp_config": dict(BGP_CFG_V6_ONLY),
        })
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert resp.get_json()["status"] == "started"
    _assert_every_activated_af_has_inbound_policy(env.sim)
    assert env.sim.outbound == {}


# ─── template + guard rails ──────────────────────────────────────────


def test_frr_template_defines_a_matchless_inbound_permit_all():
    """The image template must define the inbound permit-all route-map
    the runtime generators reference, with NO match clause (the
    template's old PERMIT_ALL matches an IPv4 access-list, so it can
    never permit IPv6 routes and depends on an ACL the template
    declares in non-FRR syntax)."""
    from utils.frr_docker import BGP_INBOUND_PERMIT_ALL_RM as name

    sim = FrrSim()
    text = (REPO / "ostg_docker" / "frr.conf.template").read_text()
    # Only the route-map section: the simulator doesn't model
    # interface / ospf / isis blocks.
    section = text.split("# Route Maps & Access Lists", 1)[1].split("# Static Routes", 1)[0]
    sim.apply([l for l in section.splitlines() if not l.startswith("#")], file_mode=True)
    assert name in sim.route_maps, f"{name} not defined in ostg_docker/frr.conf.template"
    assert sim.rm_permits_all(name, "ipv4") and sim.rm_permits_all(name, "ipv6")


def test_no_generator_disables_ebgp_requires_policy():
    """Disabling the knob would start advertising the connected-subnet
    `network` statements to eBGP peers that receive nothing today."""
    for rel in ("run_tgen_server.py", "utils/bgp.py", "utils/frr_docker.py",
                "ostg_docker/frr.conf.template"):
        src = (REPO / rel).read_text()
        code = "\n".join(l for l in src.splitlines() if not l.lstrip().startswith("#"))
        assert '"no bgp ebgp-requires-policy' not in code and \
               "'no bgp ebgp-requires-policy" not in code and \
               "\nno bgp ebgp-requires-policy" not in code, rel
