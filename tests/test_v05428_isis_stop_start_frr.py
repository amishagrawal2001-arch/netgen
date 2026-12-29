"""v0.5.428: IS-IS Stop / Delete / Start against real FRR 8.5 rules.

Seen live (FRR 8.5.2, client driven by hand):

  S1  Stop sent ``no isis network point-to-point`` after ``no ip router
      isis`` / ``no ipv6 router isis``. FRR drops the interface's whole
      isis container once both families are off, so that leaf command
      failed validation ("% Configuration failed") and every stop of a
      healthy device answered HTTP 500 although FRR was torn down.
  S2  Stop and Start used ``isis_config["interface"]`` verbatim. The
      client sends its UI label ("TG 0 - ngt0"); ``interface TG 0 -
      ngt0`` is an unknown command, every following line ran in the
      wrong context and nothing was removed / started.
  S3  Configure puts IS-IS on ``interface lo``; Stop never removed it.
      Once Stop does, Start has to put it back.
  S4  A removal request with only ``{"_marked_for_removal": true}`` is
      truthy, so the DB config was never consulted.
  S5  Configure still took ``vlan0`` literally (the client's Add IS-IS
      sends it for an untagged device with VLAN "0"): IS-IS ran on an
      interface that does not exist and never on the port.

The fake container below models the FRR rules those bugs depend on, so
the tests assert the resulting FRR state, not the command strings.
"""
from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

os.environ.setdefault(
    "NETGEN_DB_PATH",
    str(Path(tempfile.gettempdir()) / f"netgen_v05428_isis_stop_{os.getpid()}.db"),
)

DEVICE_ID = "49ee7342-fd01-4a51-9d3f-000000000001"
DEVICE_NAME = "isisA"
VRF = "vrf-49ee7342fd0"
VRF_SUFFIX = f" vrf {VRF}"
ROUTER = f"router isis CORE{VRF_SUFFIX}"
NET = "49.0001.1922.5500.0011.00"

YANG_FAILURE = (
    "% Configuration failed.\n\n"
    "Error type: validation\n"
    "Error description: YANG error(s):\n"
    ' Mandatory node "area-tag" instance does not exist.'
)


# ─── FRR model ───────────────────────────────────────────────────────


class _ExecResult:
    def __init__(self, exit_code=0, output=b""):
        self.exit_code = exit_code
        self.output = output


class FakeFrr:
    """The part of FRR 8.5's vtysh that IS-IS stop/start relies on.

    * ``interface`` takes one name, optionally ``vrf X``; anything else
      is an unknown command and leaves the node unchanged.
    * a command unknown in the current node is tried in the parent
      node (like vtysh); ``exit`` leaves one level, so one bogus
      ``interface`` line makes the next ``exit`` leave config mode.
    * ``ip router isis T`` creates the interface's isis container; it
      is destroyed when the last address family goes. The ``no`` forms
      are silent when nothing is configured.
    * any ``[no] isis <leaf>`` on an interface without that container
      fails YANG validation (area-tag is mandatory).
    * with the netns VRF backend ``interface X`` and ``interface X vrf
      Y`` are two interfaces; with vrf-lite the name alone finds it.
    """

    def __init__(self):
        self.interfaces = {}   # header -> {"addr": [...], "extra": [...], "isis": None | {...}}
        self.routers = {}      # "router isis CORE vrf X" -> {"is-type": .., "net": [..]}
        self.static_blocks = []  # BGP / OSPF blocks that must survive
        self.saved = None
        self.sessions = []
        self.reject = {}       # command -> output (FRR refusing a line)
        self.running_config_result = None  # override: _ExecResult or Exception
        self.on_session = None
        self.on_isis_dropped = lambda header: None  # its adjacency resets
        self.netns_backend = False
        self._lock = threading.Lock()

    # -- container API -------------------------------------------------

    def exec_run(self, cmd, *_a, **_kw):
        text = cmd if isinstance(cmd, str) else " ".join(cmd)
        heredoc = re.search(r"<< 'EOF'\n(.*?)\nEOF", text, re.S)
        if heredoc:
            return _ExecResult(0, self.session(heredoc.group(1)).encode())
        if "show running-config" in text:
            override = self.running_config_result
            if isinstance(override, Exception):
                raise override
            if override is not None:
                return override
            return _ExecResult(0, self.running_config().encode())
        if text.endswith("show isis'"):
            return _ExecResult(1, b"% Command incomplete: show isis")
        return _ExecResult(0, b"")

    # -- vtysh ---------------------------------------------------------

    def session(self, script):
        with self._lock:
            if self.on_session:
                self.on_session()
            lines = [l.strip() for l in script.splitlines() if l.strip()]
            self.sessions.append(lines)
            self._node, self._cur = "exec", None
            out = []
            for line in lines:
                if line in self.reject:
                    out.append(self.reject[line])
                    continue
                res = self._run(line)
                if res:
                    out.append(res)
            return "\n".join(out)

    _PARENT = {"interface": "config", "router": "config"}

    def _run(self, line):
        node = self._node
        while node:
            handled, res = getattr(self, f"_in_{node}")(line)
            if handled:
                return res
            node = self._PARENT.get(node)
        return f"% Unknown command: {line}"

    def _in_exec(self, line):
        if line == "configure terminal":
            self._node = "config"
            return True, ""
        if line in ("write", "write memory"):
            self.saved = self.running_config()
            return True, ""
        if line in ("end", "exit"):
            return True, ""
        return False, ""

    def _in_config(self, line):
        w = line.split()
        if line in ("end", "exit"):
            self._node = "exec"
            return True, ""
        if line in ("write", "write memory"):
            self.saved = self.running_config()
            return True, ""
        if w[0] == "interface" and (len(w) == 2 or (len(w) == 4 and w[2] == "vrf")):
            self._cur = line if self.netns_backend else next(
                (h for h in self.interfaces if h.split()[1] == w[1]), line)
            self.interfaces.setdefault(
                self._cur, {"addr": [], "extra": [], "isis": None})
            self._node = "interface"
            return True, ""
        if line == "interface":
            return True, "% Command incomplete: interface"
        if w[:2] == ["router", "isis"] and len(w) in (3, 5):
            self._cur = line
            self.routers.setdefault(line, {"is-type": None, "net": []})
            self._node = "router"
            return True, ""
        if w[:3] == ["no", "router", "isis"] and len(w) in (4, 6):
            self.routers.pop(line[3:], None)
            return True, ""
        return False, ""

    def _in_router(self, line):
        w = line.split()
        if line == "exit":
            self._node = "config"
            return True, ""
        if w[0] == "lsp-gen-interval" and len(w) == 2 and w[1].isdigit():
            return True, ""
        if w[0] == "is-type":
            self.routers[self._cur]["is-type"] = w[1]
            return True, ""
        if w[0] == "net":
            if w[1] not in self.routers[self._cur]["net"]:
                self.routers[self._cur]["net"].append(w[1])
            return True, ""
        if w[:2] == ["no", "net"] and w[2:] and w[2] in self.routers[self._cur]["net"]:
            self.routers[self._cur]["net"].remove(w[2])
            return True, ""
        if w[0] == "redistribute":
            self.routers[self._cur].setdefault("redistribute", {})[w[1]] = line
            return True, ""
        if w[:2] == ["no", "redistribute"]:  # silent when there is none
            self.routers[self._cur].get("redistribute", {}).pop(w[2], None)
            return True, ""
        return False, ""

    def _in_interface(self, line):
        w = line.split()
        iface = self.interfaces[self._cur]
        if line == "exit":
            self._node = "config"
            return True, ""
        if w[0] in ("ip", "ipv6") and w[1:2] == ["address"]:
            if line not in iface["addr"]:
                iface["addr"].append(line)
            return True, ""
        if w[0] in ("ip", "ipv6") and w[1:3] == ["router", "isis"]:
            if iface["isis"] is None:
                iface["isis"] = {"tag": w[3], "af": set(), "leaves": {}}
            iface["isis"]["af"].add(w[0])
            return True, ""
        if w[0] == "no" and w[2:4] == ["router", "isis"]:
            if iface["isis"] is not None:
                iface["isis"]["af"].discard(w[1])
                if not iface["isis"]["af"]:
                    iface["isis"] = None
                    self.on_isis_dropped(self._cur)
            return True, ""
        if w[0] == "isis" or w[:2] == ["no", "isis"]:
            if iface["isis"] is None:
                return True, YANG_FAILURE
            if w[0] == "isis":
                iface["isis"]["leaves"][w[1]] = " ".join(w[2:])
            else:
                iface["isis"]["leaves"].pop(w[2], None)
            return True, ""
        return False, ""

    # -- state ---------------------------------------------------------

    def running_config(self):
        out = ["Building configuration...", "", "Current configuration:", "!",
               "frr version 8.5.2", "frr defaults traditional", "hostname x", "!"]
        for header, iface in self.interfaces.items():
            out.append(header)
            out += [f" {a}" for a in iface["addr"] + iface["extra"]]
            if iface["isis"]:
                for af in sorted(iface["isis"]["af"]):
                    out.append(f" {af} router isis {iface['isis']['tag']}")
                for k, v in sorted(iface["isis"]["leaves"].items()):
                    out.append(f" isis {k} {v}")
            out += ["exit", "!"]
        for block in self.static_blocks:
            out += block + ["exit", "!"]
        for header, r in self.routers.items():
            out.append(header)
            if r["is-type"]:
                out.append(f" is-type {r['is-type']}")
            out += [f" net {n}" for n in r["net"]]
            out += [f" {line}" for line in r.get("redistribute", {}).values()]
            out += ["exit", "!"]
        out.append("end")
        return "\n".join(out) + "\n"

    def isis_ifaces(self):
        return {h.split()[1] for h, i in self.interfaces.items() if i["isis"]}

    def isis_state(self):
        return copy.deepcopy((
            {h: i["isis"] for h, i in self.interfaces.items() if i["isis"]},
            self.routers,
        ))

    def assert_no_isis(self):
        assert "isis" not in self.running_config(), self.running_config()


# ─── Harness: real DeviceDatabase + Flask routes + fake FRR ──────────


class Rig:
    def __init__(self, frr, db, srv, mgr):
        self.frr, self.db, self.srv, self.mgr = frr, db, srv, mgr

    def row(self):
        return self.db.get_device(DEVICE_ID)

    def add_device(self, **over):
        row = {
            "device_id": DEVICE_ID, "device_name": DEVICE_NAME,
            "interface": "ngt0", "vlan": "0",
            "ipv4_address": "10.77.0.1", "ipv4_mask": "30",
            "ipv6_address": "", "loopback_ipv4": "192.255.0.11",
            "loopback_ipv6": "", "protocols": ["IS-IS"],
        }
        row.update(over)
        assert self.db.add_device(row)

    def families(self):
        """The flags Add Device sets, from the device's addresses."""
        row = self.row() or {}
        return {"ipv4_enabled": bool(row.get("ipv4_address")),
                "ipv6_enabled": bool(row.get("ipv6_address"))}

    def configure(self, **cfg):
        from utils import isis
        row = self.row()
        config = _server_config(**{**self.families(), **cfg})
        assert isis.configure_isis_neighbor(
            DEVICE_ID, config, DEVICE_NAME,
            ipv4=row["ipv4_address"], ipv6=row["ipv6_address"]) is True
        # Lines other features own; IS-IS stop must keep them.
        for name, iface in self.frr.interfaces.items():
            if name != "interface lo":
                iface["extra"] = ["description Uplink-interface", "ip ospf area 0.0.0.0"]
        self.frr.static_blocks = [
            [f"router bgp 65001 vrf {VRF}", " neighbor 10.77.0.2 remote-as 65002"],
            [f"router ospf vrf {VRF}", " ospf router-id 192.255.0.11"],
        ]

    def post(self, path, body):
        with self.srv.app.test_client() as client:
            return client.post(path, json=body)

    # The four requests the client really sends.

    def apply(self, isis_config, **over):
        """Apply IS-IS: devices_tab_isis._apply_isis_network. The
        top-level ``interface`` is the UI label here."""
        body = {
            "device_id": DEVICE_ID, "device_name": DEVICE_NAME,
            "interface": "TG 0 - ngt0", "vlan": "0",
            "ipv4": "10.77.0.1", "ipv6": "",
            "ipv4_gateway": "", "ipv6_gateway": "",
            "isis_config": isis_config,
            "route_pools_per_area": {}, "all_route_pools": [],
        }
        body.update(over)
        return self.post("/api/device/isis/configure", body)

    def toggle(self, action, isis_config=None, **over):
        """Start/Stop button: widgets/devices_tab.py builds this dict;
        top-level ``interface`` is normalised, isis_config is not."""
        body = {
            "device_id": DEVICE_ID, "device_name": DEVICE_NAME,
            "interface": "ngt0", "mac": "00:11:22:33:44:55", "vlan": "0",
            "ipv4": "10.77.0.1", "ipv6": "", "protocols": ["IS-IS"],
            "ipv4_mask": "30", "ipv6_mask": "64",
            "isis_config": _client_config(**self.families()) if isis_config is None else isis_config,
        }
        body.update(over)
        return self.post(f"/api/device/isis/{action}", body)

    def remove_marked(self):
        """Apply after Delete: devices_tab_isis._remove_isis_network."""
        return self.post("/api/device/isis/stop", {
            "device_id": DEVICE_ID, "device_name": DEVICE_NAME,
            "isis_config": {"_marked_for_removal": True},
        })

    def cleanup(self):
        """Delete of the last address family: prompt_delete_isis."""
        return self.post("/api/isis/cleanup", {"device_id": DEVICE_ID})


def _client_config(interface="TG 0 - ngt0", **over):
    cfg = {
        "area_id": NET, "system_id": "1922.5500.0011", "level": "Level-2",
        "hello_interval": "10", "hello_multiplier": "3", "metric": "10",
        "interface": interface, "ipv4_enabled": True, "ipv6_enabled": False,
    }
    cfg.update(over)
    return cfg


def _server_config(interface="ngt0", **over):
    return _client_config(interface, **over)


REAL_ROUTE_FUNCTIONS = {}  # the rig replaces these


def _about_the_management_card(cmd):
    """What `ip` says when the server asks which card it is reached over:
    eno1, so a device may use any other. None for other commands."""
    text = " ".join(cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
    if text.startswith("ip -o link show dev "):
        return subprocess.CompletedProcess(
            cmd, 0, f"7: {cmd[-1]}: <BROADCAST,UP> mtu 1500", "")
    if "route show default" in text or "route get" in text:
        return subprocess.CompletedProcess(
            cmd, 0, "default via 10.0.0.1 dev eno1 proto static", "")
    return None


@pytest.fixture
def rig(tmp_path, monkeypatch):
    import run_tgen_server as srv
    from utils.device_database import DeviceDatabase

    for name in ("configure_isis_route_advertisement", "cleanup_isis_route_advertisement"):
        REAL_ROUTE_FUNCTIONS.setdefault(name, getattr(srv, name))
    frr = FakeFrr()
    db = DeviceDatabase(str(tmp_path / "devices.db"))
    container = MagicMock()
    container.status = "running"
    container.name = f"ostg-frr-{DEVICE_ID}"
    container.exec_run.side_effect = frr.exec_run
    mgr = MagicMock()
    mgr._get_container_name.side_effect = (
        lambda device_id, device_name=None, dhcp_mode=None: f"ostg-frr-{device_id}")
    mgr.client.containers.get.return_value = container

    def _host_run(cmd, *_a, **_kw):
        # The start route's enforcement step used to go through a host
        # shell: `docker exec <container> ... vtysh << EOF`.
        text = " ".join(cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
        if _about_the_management_card(cmd):
            return _about_the_management_card(cmd)
        assert "docker exec" in text, f"unexpected host command: {cmd!r}"
        res = frr.exec_run(text)
        return subprocess.CompletedProcess(cmd, 0, res.output.decode(), "")

    monkeypatch.setattr(subprocess, "run", _host_run)
    with patch.object(srv, "device_db", db), \
         patch.object(srv, "isis_monitor"), \
         patch.object(srv, "cleanup_isis_route_advertisement"), \
         patch.object(srv, "configure_isis_route_advertisement"), \
         patch("utils.frr_docker.FRRDockerManager", return_value=mgr), \
         patch("utils.device_database.DeviceDatabase", return_value=db), \
         patch("utils.isis._isis_vrf_suffix", return_value=VRF_SUFFIX):
        yield Rig(frr, db, srv, mgr)


def _assert_db_stopped(rig):
    row = rig.row()
    assert not row["isis_running"]
    assert row["isis_state"] == "Down"


def _all_lines(frr):
    return [line for session in frr.sessions for line in session]


# ─── The model itself reproduces the live transcripts ────────────────


def test_model_matches_live_transcripts():
    frr = FakeFrr()
    frr.session("configure terminal\ninterface ngt1\nip router isis CORE\n"
                "isis network point-to-point\nexit\nrouter isis CORE\nexit\nend")
    # Evidence A: leaf removal after the container is gone.
    out = frr.session("configure terminal\ninterface ngt1\nno ip router isis CORE\n"
                      "no ipv6 router isis CORE\nno isis network point-to-point\n"
                      "exit\nno router isis CORE\nend")
    assert out == YANG_FAILURE
    assert not frr.isis_ifaces() and not frr.routers
    # Evidence C: a UI label breaks the rest of the session.
    out = frr.session("configure terminal\ninterface TG 0 - ngt0\n"
                      "no ip router isis CORE\nexit\nno router isis CORE\nend")
    assert out.count("% Unknown command") == 3


# ─── S1: a healthy stop reports success ──────────────────────────────


def test_cleanup_of_healthy_device_succeeds(rig):
    """Live A: GUI Delete of the last address family."""
    rig.add_device(loopback_ipv4="")
    rig.configure()
    resp = rig.cleanup()
    assert resp.status_code == 200, resp.get_json()
    rig.frr.assert_no_isis()
    assert rig.frr.saved is not None and "isis" not in rig.frr.saved
    _assert_db_stopped(rig)


def test_stop_of_v4_v6_device_succeeds(rig):
    rig.add_device(ipv6_address="2001:db8::1", loopback_ipv4="")
    rig.configure()
    assert rig.frr.isis_state()[0]["interface ngt0"]["af"] == {"ip", "ipv6"}
    resp = rig.toggle("stop", _client_config("ngt0"))
    assert resp.status_code == 200, resp.get_json()
    rig.frr.assert_no_isis()
    _assert_db_stopped(rig)


def test_stop_is_idempotent(rig):
    rig.add_device()
    rig.configure()
    assert rig.toggle("stop").status_code == 200
    before = rig.frr.running_config()
    assert rig.toggle("stop").status_code == 200
    assert rig.cleanup().status_code == 200
    assert rig.frr.running_config() == before


# ─── S2: UI labels never reach vtysh ─────────────────────────────────

LABELS = ["ngt0", "TG 0 - ngt0", "TG 0 - Port: ngt0", "Port: ngt0", "- ngt0",
          '"TG 0 - ngt0",']


@pytest.mark.parametrize("label", LABELS)
def test_stop_button_with_ui_label(rig, label):
    """Live C: Stop answered 500 and removed nothing."""
    rig.add_device(loopback_ipv4="")
    rig.configure()
    resp = rig.toggle("stop", _client_config(label))
    assert resp.status_code == 200, resp.get_json()
    rig.frr.assert_no_isis()
    _assert_db_stopped(rig)


@pytest.mark.parametrize("label", LABELS)
def test_start_button_with_ui_label(rig, label):
    rig.add_device(loopback_ipv4="")
    rig.configure()
    configured = rig.frr.isis_state()
    rig.frr.session("configure terminal\ninterface ngt0\nno ip router isis CORE\nexit\n"
                    f"no {ROUTER}\nend")
    rig.frr.assert_no_isis()
    resp = rig.toggle("start", _client_config(label))
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.isis_state() == configured
    assert rig.row()["isis_running"]


BAD_NAMES = ["", "   ", "TG 0", "TG 0 - ", "Port:", "eth0;reboot", "$(id)", "a`b`",
             "waytoolonginterface0", "eth/0", "vlan0", None, 7]


@pytest.mark.parametrize("bad", BAD_NAMES)
def test_unusable_interface_falls_back_and_is_never_sent(rig, bad):
    """Request config unusable -> interface from the DB config."""
    rig.add_device(loopback_ipv4="")
    rig.configure()
    configured = rig.frr.isis_state()
    del rig.frr.sessions[:]
    # Fallback path of stop as well: running-config not readable.
    rig.frr.running_config_result = _ExecResult(1, b"")
    assert rig.toggle("stop", _client_config(bad), interface="").status_code == 200
    rig.frr.assert_no_isis()
    assert rig.toggle("start", _client_config(bad), interface="").status_code == 200
    assert rig.frr.isis_state() == configured
    heads = {l for l in _all_lines(rig.frr) if l.startswith("interface")}
    assert heads - {"interface lo"} == {"interface ngt0"}


def test_start_falls_back_to_request_interface(rig):
    """No interface in either config: the client's top-level one."""
    rig.add_device(interface="TG 0", isis_config={}, loopback_ipv4="")
    resp = rig.toggle("start", _client_config(""), interface="TG 0 - ngt7")
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.isis_ifaces() == {"ngt7"}


def test_stop_falls_back_to_request_interface(rig):
    """Same when the running-config is not readable."""
    rig.add_device(interface="TG 0", loopback_ipv4="")
    rig.configure(interface="ngt7")
    rig.db.update_device(DEVICE_ID, {"isis_config": {}})
    rig.frr.running_config_result = _ExecResult(1, b"")
    resp = rig.toggle("stop", _client_config(""), interface="TG 0 - ngt7")
    assert resp.status_code == 200, resp.get_json()
    rig.frr.assert_no_isis()


def test_start_falls_back_to_device_interface(rig):
    rig.add_device(interface="TG 0 - Port: ngt5", loopback_ipv4="")
    from utils import isis
    assert isis.start_isis_neighbor(DEVICE_ID, DEVICE_NAME, None, _client_config("")) is True
    assert rig.frr.isis_ifaces() == {"ngt5"}


def test_start_without_any_usable_interface_fails_loudly(rig):
    rig.add_device(interface="TG 0")
    resp = rig.toggle("start", _client_config("TG 0"), interface="")
    assert resp.status_code == 500
    assert "interface" in resp.get_json()["error"]
    rig.frr.assert_no_isis()
    assert not rig.row()["isis_running"]


@pytest.mark.parametrize("vlan", ["0", 0, "", None])
def test_untagged_device_never_gets_vlan0(rig, vlan):
    rig.add_device(vlan=vlan)
    rig.configure()
    rig.frr.running_config_result = _ExecResult(1, b"")
    assert rig.toggle("stop").status_code == 200
    assert rig.toggle("start").status_code == 200
    assert not [l for l in _all_lines(rig.frr) if "vlan0" in l]


def test_untagged_vlan_as_string_from_db_layer(rig):
    """The column is INTEGER, but guard against a "0" string row too."""
    from utils import isis
    rig.add_device(loopback_ipv4="")
    rig.configure()
    row = dict(rig.row(), vlan="0")
    with patch.object(rig.db, "get_device", return_value=row):
        assert rig.toggle("start", _client_config("")).status_code == 200
        rig.frr.running_config_result = _ExecResult(1, b"")
        assert isis.stop_isis_neighbor(DEVICE_ID, DEVICE_NAME) is True
    assert not [l for l in _all_lines(rig.frr) if "vlan0" in l]
    rig.frr.assert_no_isis()


def test_tagged_device_start_uses_vlan_interface_only(rig):
    """Same rule as configure: with a VLAN, IS-IS runs on vlan<N>. The
    port in the UI label is the parent and may carry other devices."""
    rig.add_device(vlan="20", loopback_ipv4="")
    rig.configure(interface="vlan20")
    configured = rig.frr.isis_state()
    assert rig.frr.isis_ifaces() == {"vlan20"}
    assert rig.toggle("stop", vlan="20").status_code == 200
    rig.frr.assert_no_isis()
    assert rig.toggle("start", vlan="20").status_code == 200
    assert rig.frr.isis_state() == configured


# ─── S3: nothing is left behind, nothing else is touched ─────────────


def test_stop_removes_isis_from_loopback_and_keeps_the_rest(rig):
    rig.add_device()
    rig.configure()
    assert rig.frr.isis_ifaces() == {"ngt0", "lo"}
    without_isis = "\n".join(
        l for l in rig.frr.running_config().splitlines() if "isis" not in l
        and "is-type" not in l and " net " not in l)
    assert rig.toggle("stop").status_code == 200
    rig.frr.assert_no_isis()
    lo = rig.frr.interfaces["interface lo"]
    assert lo["addr"] == ["ip address 192.255.0.11/32"]
    after = rig.frr.running_config()
    assert "ip ospf area 0.0.0.0" in after
    assert f"router bgp 65001 vrf {VRF}" in after
    assert f"router ospf vrf {VRF}" in after
    # Only IS-IS lines went (the router block's own `exit` / `!` aside).
    assert after.splitlines()[:-1] == without_isis.splitlines()[:len(after.splitlines()) - 1]


def test_stop_cleans_renamed_port_and_old_vlan_without_stubs(rig):
    """Interfaces the current config no longer names."""
    rig.add_device()
    rig.configure()
    for name in ("ngt9", "vlan33"):
        rig.frr.session(f"configure terminal\ninterface {name}\n"
                        "ip router isis CORE\nisis hello-interval 10\nexit\nend")
    known = set(rig.frr.interfaces)
    assert rig.toggle("stop", _client_config("renamed0")).status_code == 200
    rig.frr.assert_no_isis()
    assert set(rig.frr.interfaces) == known  # no `interface renamed0` stub


def test_stop_ignores_interfaces_of_other_instances(rig):
    rig.add_device()
    rig.configure()
    rig.frr.session("configure terminal\ninterface ngt9\nip router isis OTHER\nexit\nend")
    assert rig.toggle("stop").status_code == 200
    assert rig.frr.isis_ifaces() == {"ngt9"}


@pytest.mark.parametrize("netns", [False, True], ids=["vrf-lite", "netns"])
def test_stop_handles_interface_header_with_vrf(rig, netns):
    """The header goes back exactly as FRR printed it: with the netns
    backend `interface ngt0` alone would be another interface."""
    rig.add_device()
    rig.configure()
    rig.frr.interfaces[f"interface ngt0 vrf {VRF}"] = rig.frr.interfaces.pop("interface ngt0")
    rig.frr.netns_backend = netns
    known = set(rig.frr.interfaces)
    assert rig.toggle("stop").status_code == 200
    rig.frr.assert_no_isis()
    assert set(rig.frr.interfaces) == known


@pytest.mark.parametrize("unreadable", [
    _ExecResult(1, b"error"), _ExecResult(0, b""), RuntimeError("docker gone"),
    # Cut short: looks like a running config, but names no interface.
    _ExecResult(1, b"Building configuration...\n\nCurrent configuration:\n!\nfrr version 8.5.2\n"),
], ids=["rc1", "empty", "raises", "rc1-truncated"])
def test_stop_falls_back_when_running_config_unreadable(rig, unreadable):
    rig.add_device(vlan="20")
    rig.configure(interface="vlan20")
    rig.frr.running_config_result = unreadable
    assert rig.toggle("stop", _client_config("vlan20")).status_code == 200
    rig.frr.running_config_result = None
    rig.frr.assert_no_isis()


def test_start_does_not_touch_lo_without_loopback_ip(rig):
    rig.add_device(loopback_ipv4="")
    assert rig.toggle("start").status_code == 200
    assert rig.frr.isis_ifaces() == {"ngt0"}
    assert not rig.frr.interfaces.get("interface lo", {}).get("addr")


# start_isis_neighbor and the start route's enforcement step both write
# the interface lines. Each has to be right without the other.


def test_start_alone_configures_the_interface(rig):
    from utils import isis
    rig.add_device(ipv6_address="2001:db8::1")
    rig.configure()
    configured = rig.frr.isis_state()
    assert isis.stop_isis_neighbor(DEVICE_ID, DEVICE_NAME) is True
    assert isis.start_isis_neighbor(
        DEVICE_ID, DEVICE_NAME, None, _client_config(**rig.families())) is True
    assert rig.frr.isis_state() == configured


def test_enforcement_step_alone_configures_the_interface(rig):
    rig.add_device(ipv6_address="2001:db8::1", loopback_ipv4="")
    with patch("utils.isis.start_isis_neighbor", return_value=True):
        assert rig.toggle("start").status_code == 200
    assert rig.frr.isis_state()[0] == {"interface ngt0": {
        "tag": "CORE", "af": {"ip", "ipv6"}, "leaves": {"network": "point-to-point"}}}


@pytest.mark.parametrize("device", [
    {},
    {"ipv6_address": "2001:db8::1", "loopback_ipv6": "2001:db8:ff::11"},
    {"loopback_ipv4": ""},
    {"ipv4_address": "", "loopback_ipv4": "", "ipv6_address": "2001:db8::1",
     "loopback_ipv6": "2001:db8:ff::11/128"},
], ids=["v4", "v4+v6", "no-loopback", "v6-only"])
def test_round_trip_configure_stop_start_stop(rig, device):
    rig.add_device(**device)
    rig.configure()
    configured = rig.frr.isis_state()
    config = rig.frr.running_config()

    assert rig.toggle("stop").status_code == 200
    rig.frr.assert_no_isis()
    _assert_db_stopped(rig)

    assert rig.toggle("start").status_code == 200
    assert rig.frr.isis_state() == configured
    assert rig.frr.running_config() == config
    row = rig.row()
    assert row["isis_running"] and row["isis_state"] == "Starting"

    assert rig.toggle("stop").status_code == 200
    rig.frr.assert_no_isis()
    _assert_db_stopped(rig)


# ─── One address family switched off ─────────────────────────────────
#
# Delete on one of the two rows of a dual-stack device sets its flag to
# False in the client; the next Apply, Start or Device Start sends or
# reads that.

DUAL = {"ipv6_address": "2001:db8::1", "loopback_ipv6": "2001:db8:ff::11"}
OFF = {"ip": "ipv4_enabled", "ipv6": "ipv6_enabled"}


def _families(rig):
    return {h.split()[1]: i["isis"]["af"] for h, i in rig.frr.interfaces.items() if i["isis"]}


def _use_by(rig, how, config):
    """Bring `config` to the server by one of the four ways."""
    if how == "apply":
        return rig.apply(config, ipv6="2001:db8::1")
    if how == "start":
        return rig.toggle("start", config, ipv6="2001:db8::1")
    assert rig.db.update_device(DEVICE_ID, {"isis_config": config})
    return rig.toggle("start", {}) if how == "start-from-row" else _device_start(rig)


@pytest.mark.parametrize("off", ["ip", "ipv6"])
@pytest.mark.parametrize("how", ["apply", "start", "start-from-row", "device-start"])
def test_family_switched_off_leaves_interface_and_lo(rig, quiet_host, how, off):
    rig.add_device(**DUAL)
    rig.configure()
    assert _families(rig) == {"ngt0": {"ip", "ipv6"}, "lo": {"ip", "ipv6"}}
    dropped = []
    rig.frr.on_isis_dropped = dropped.append
    resp = _use_by(rig, how, _client_config("ngt0", ipv4_enabled=True, ipv6_enabled=True) | {OFF[off]: False})
    assert resp.status_code == 200, resp.get_json()
    left = {"ip", "ipv6"} - {off}
    assert _families(rig) == {"ngt0": left, "lo": left}
    assert rig.frr.interfaces["interface ngt0"]["isis"]["leaves"]["network"] == "point-to-point"
    # The loopback addresses are the device's, not IS-IS's.
    assert len(rig.frr.interfaces["interface lo"]["addr"]) == 2
    assert not dropped, "the adjacency of the other family was reset"
    if how != "start":  # Start does not replace a stored config
        assert rig.row()["isis_config"][OFF[off]] is False


@pytest.mark.parametrize("how", ["apply", "start", "start-from-row", "device-start"])
def test_family_change_never_empties_the_interface(rig, quiet_host, how):
    """From IPv4 only to IPv6 only: the new one has to come first."""
    rig.add_device(**DUAL)
    rig.configure(ipv6_enabled=False)
    dropped = []
    rig.frr.on_isis_dropped = dropped.append
    resp = _use_by(rig, how, _client_config("ngt0", ipv4_enabled=False, ipv6_enabled=True))
    assert resp.status_code == 200, resp.get_json()
    assert _families(rig) == {"ngt0": {"ipv6"}, "lo": {"ipv6"}}
    assert not dropped


@pytest.mark.parametrize("off", ["ip", "ipv6"])
def test_family_off_survives_stop_and_start(rig, quiet_host, off):
    rig.add_device(**DUAL)
    config = _client_config("ngt0", ipv4_enabled=True, ipv6_enabled=True) | {OFF[off]: False}
    assert rig.apply(config, ipv6="2001:db8::1").status_code == 200
    applied = rig.frr.isis_state()
    assert rig.toggle("stop", config).status_code == 200
    assert _device_start(rig).status_code == 200
    assert rig.frr.isis_state() == applied


@pytest.mark.parametrize("how", ["apply", "start", "start-from-row", "device-start"])
def test_absent_family_flags_mean_enabled(rig, quiet_host, how):
    rig.add_device(**DUAL)
    config = _client_config("ngt0")
    del config["ipv4_enabled"], config["ipv6_enabled"]
    assert _use_by(rig, how, config).status_code == 200
    assert _families(rig) == {"ngt0": {"ip", "ipv6"}, "lo": {"ip", "ipv6"}}


@pytest.mark.parametrize("flags, device, reason", [
    ({"ipv4_enabled": False, "ipv6_enabled": False}, DUAL, "IPv6 is switched off"),
    # Add IS-IS ticks both; the operator then deleted the only family
    # that has an address.
    ({"ipv4_enabled": False, "ipv6_enabled": True}, {}, "IPv6 has no address"),
])
@pytest.mark.parametrize("how", ["apply", "start"])
def test_no_family_left_takes_isis_out(rig, how, flags, device, reason):
    """FRR would keep the router and reject the interface lines."""
    rig.add_device(**device)
    rig.configure()
    config = _client_config("ngt0", **flags)
    resp = rig.apply(config) if how == "apply" else rig.toggle("start", config)
    assert resp.status_code == 500
    assert "IPv4 is switched off" in resp.get_json()["error"]
    assert reason in resp.get_json()["error"]
    rig.frr.assert_no_isis()
    _assert_db_stopped(rig)


def test_no_family_left_stays_out_after_device_start(rig, quiet_host):
    rig.add_device(**DUAL)
    rig.configure()
    assert rig.apply(_client_config("ngt0", ipv4_enabled=False, ipv6_enabled=False)).status_code == 500
    assert _device_start(rig).status_code == 200
    rig.frr.assert_no_isis()


@pytest.mark.parametrize("how", ["apply", "start"])
def test_dhcp_client_flags_are_no_choice(rig, how):
    """Add Device sets the flags from the static addresses; a DHCP
    client has none, and both are False."""
    rig.add_device(ipv4_address="", loopback_ipv4="", dhcp_mode="client")
    config = _client_config("ngt0", ipv4_enabled=False, ipv6_enabled=False)
    resp = rig.apply(config, ipv4="") if how == "apply" else rig.toggle("start", config, ipv4="")
    assert resp.status_code == 200, resp.get_json()
    assert _families(rig) == {"ngt0": {"ip"}}


@pytest.mark.parametrize("how", ["device-apply", "apply", "start"])
def test_ipv6_isis_of_a_dhcpv6_client(rig, quiet_host, how):
    """Device Apply empties ipv6_address; the lease comes later. IPv4 was
    deleted in the IS-IS tab: IS-IS went down for want of a family."""
    dhcp = {"mode": "client", "ipv4_enabled": True, "ipv6_enabled": True}
    rig.add_device(ipv4_address="", loopback_ipv4="", dhcp_mode="client", dhcp_config=dhcp)
    config = _client_config("ngt0", ipv4_enabled=False, ipv6_enabled=True)
    if how == "device-apply":
        rig.srv.ensure_dhcp_services, real = lambda *a, **k: {"success": True}, rig.srv.ensure_dhcp_services
        pending = []
        try:
            with _hold_apply_thread(pending):
                assert _device_apply(rig, protocols=["DHCP", "IS-IS"], ipv4="", dhcp_config=dhcp,
                                     bgp_config={}, isis_config=config).status_code == 200
        finally:
            rig.srv.ensure_dhcp_services = real
        with patch("time.sleep"):
            pending[0]()
    else:
        resp = rig.apply(config, ipv4="") if how == "apply" else rig.toggle("start", config, ipv4="")
        assert resp.status_code == 200, resp.get_json()
    assert _families(rig) == {"ngt0": {"ipv6"}}


@pytest.fixture
def real_pools(rig, quiet_host, monkeypatch):
    """Route pools reach the fake FRR. FRR 8.5.2 advertises them also for
    a family that no interface runs. Returns the families it does."""
    monkeypatch.setattr(rig.srv, "_router_vrf_suffix", lambda _d: VRF_SUFFIX)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    for name, subnet in (("P1", "198.51.100.0/24"), ("P6", "2001:db8:6::/64")):
        assert rig.db.add_route_pool({"name": name, "subnet": subnet, "route_count": 2})
    before = set(threading.enumerate())

    def _advertised():
        for thread in set(threading.enumerate()) - before:
            thread.join(10)
        return set(rig.frr.routers[ROUTER].get("redistribute", {}))
    # Not monkeypatch: it is undone after the rig and would leave the mocks.
    with patch.multiple(rig.srv, **REAL_ROUTE_FUNCTIONS):
        yield _advertised


POOLS = {"IPv4": ["P1"], "IPv6": ["P6"]}


@pytest.mark.parametrize("off", ["ip", "ipv6"])
@pytest.mark.parametrize("how", ["apply", "start", "start-from-row", "device-start"])
def test_route_pools_of_a_family_switched_off_go_with_it(rig, real_pools, how, off):
    rig.add_device(**DUAL)
    config = _client_config("ngt0", ipv4_enabled=True, ipv6_enabled=True, route_pools=POOLS)
    assert rig.apply(config, ipv6="2001:db8::1").status_code == 200
    assert real_pools() == {"ipv4", "ipv6"}
    one_off = config | {OFF[off]: False}
    left = {"ipv6"} if off == "ip" else {"ipv4"}
    assert _use_by(rig, how, one_off).status_code == 200
    assert real_pools() == left

    # Start advertises what is attached.
    assert rig.toggle("stop", one_off).status_code == 200
    assert rig.toggle("start", one_off, ipv6="2001:db8::1").status_code == 200
    assert real_pools() == left

    if how == "apply":
        assert rig.row()["isis_config"]["route_pools"] == POOLS
        assert list(rig.db.get_device_route_pools(DEVICE_ID)) == [f"{NET}:IPv6" if off == "ip" else f"{NET}:IPv4"]
    # Switched on again, they are back.
    assert rig.apply(config, ipv6="2001:db8::1").status_code == 200
    assert real_pools() == {"ipv4", "ipv6"}


@pytest.mark.parametrize("how", ["device-start", "device-apply"])
def test_device_start_and_apply_advertise_the_route_pools(rig, real_pools, how):
    """A new container starts without them; only IS-IS Start did it."""
    rig.add_device(protocols=["BGP", "IS-IS"], **DUAL)
    config = _client_config("ngt0", ipv6_enabled=True, route_pools=POOLS)
    assert rig.apply(config, ipv6="2001:db8::1").status_code == 200
    assert real_pools() == {"ipv4", "ipv6"}
    rig.frr.routers.clear()
    rig.frr.interfaces.clear()
    if how == "device-start":
        assert _protocol_errors(_device_start(rig)) is None
    else:
        _device_apply_held(rig, ipv6="2001:db8::1", isis_config=config)()
    assert real_pools() == {"ipv4", "ipv6"}


def test_route_pools_that_come_with_the_apply(rig, real_pools):
    """The server only knew those of an earlier Apply of BGP: IS-IS did not
    advertise them, and Apply said it worked."""
    rig.add_device()
    pool = {"name": "new", "subnet": "192.0.2.0/24", "count": 2, "first_host": "192.0.2.1",
            "last_host": "192.0.2.2", "increment_type": "host"}
    resp = rig.apply(_client_config("ngt0", route_pools={"IPv4": ["new", "gone"]}), all_route_pools=[pool])
    assert resp.status_code == 200
    assert real_pools() == {"ipv4"}
    assert rig.db.get_device_route_pools(DEVICE_ID) == {f"{NET}:IPv4": ["new"]}
    assert rig.db.get_route_pool("new")["route_count"] == 2
    warning, = resp.get_json()["warnings"]
    assert warning["unknown_pools"] == ["gone"] and "IPv4 IS-IS" in warning["message"]


def test_route_pools_survive_what_the_client_reads_back(rig, real_pools):
    """The row lost them at Device Start; the next Apply sent the config
    without any and detached them for good."""
    rig.add_device()
    assert rig.apply(_client_config(route_pools={"IPv4": ["P1"]})).status_code == 200
    assert _device_start(rig).status_code == 200
    read_back = rig.row()["isis_config"]
    assert read_back["route_pools"] == {"IPv4": ["P1"]}
    # An older server stored it without; the client never sends "none" then.
    for config in (read_back, {k: v for k, v in read_back.items() if k != "route_pools"}):
        assert rig.apply(config).status_code == 200
        assert real_pools() == {"ipv4"}
        assert rig.db.get_device_route_pools(DEVICE_ID) == {f"{NET}:IPv4": ["P1"]}
        assert rig.row()["isis_config"]["route_pools"] == {"IPv4": ["P1"]}
    assert rig.apply({**read_back, "route_pools": {"IPv4": [], "IPv6": []}}).status_code == 200
    assert real_pools() == set()
    assert rig.db.get_device_route_pools(DEVICE_ID) == {}


@pytest.mark.parametrize("how", ["apply", "start", "device-start"])
@pytest.mark.parametrize("later", ["stop", "apply"])
def test_route_pools_after_a_later_request(rig, real_pools, monkeypatch, how, later):
    """They follow 2 s later. A Stop by then: `router isis CORE` made a new
    instance. An Apply that detached them: they were back."""
    rig.add_device()
    config = _client_config("ngt0", route_pools={"IPv4": ["P1"]})
    assert rig.apply(config).status_code == 200
    assert real_pools() == {"ipv4"}
    late = []
    monkeypatch.setattr(rig.srv, "configure_isis_route_advertisement",
                        lambda *a, **k: late.append((a, k)))
    assert _use_by(rig, how, config).status_code == 200
    for _ in range(100):
        if late:
            break
        threading.Event().wait(0.02)
    if later == "stop":
        assert rig.toggle("stop", config).status_code == 200
    else:
        assert rig.apply(_client_config("ngt0", route_pools={"IPv4": []})).status_code == 200
        assert real_pools() == set()
    (args, kwargs), = late
    REAL_ROUTE_FUNCTIONS["configure_isis_route_advertisement"](*args, **kwargs)
    if later == "stop":
        rig.frr.assert_no_isis()
    else:
        assert real_pools() == set()


def test_old_route_pool_list_is_ipv4(rig, real_pools):
    rig.add_device(**DUAL)
    config = _client_config("ngt0", ipv4_enabled=False, ipv6_enabled=True, route_pools=["P1"])
    assert rig.apply(config, ipv6="2001:db8::1").status_code == 200
    assert real_pools() == set()
    assert rig.db.get_device_route_pools(DEVICE_ID) == {}
    assert rig.apply(config | {"ipv4_enabled": True, "ipv6_enabled": False}, ipv6="2001:db8::1").status_code == 200
    assert real_pools() == {"ipv4"}


def test_route_pools_of_a_dhcp_client_stay(rig, real_pools):
    """Both flags are False there without anyone switching IS-IS off."""
    rig.add_device(ipv4_address="", loopback_ipv4="", dhcp_mode="client")
    config = _client_config("ngt0", ipv4_enabled=False, ipv6_enabled=False, route_pools={"IPv4": ["P1"]})
    assert rig.apply(config, ipv4="").status_code == 200
    assert real_pools() == {"ipv4"}


# ─── S4: a marker-only config is a missing config ────────────────────


def test_marked_for_removal_apply_removes_everything(rig):
    """Live B: HTTP 200 while lo still ran IS-IS."""
    rig.add_device()
    rig.configure()
    assert rig.remove_marked().status_code == 200
    rig.frr.assert_no_isis()
    _assert_db_stopped(rig)


@pytest.mark.parametrize("marker", [
    {"_marked_for_removal": True}, '{"_marked_for_removal": true}', {}, None])
def test_marker_only_config_uses_db_config_in_fallback(rig, marker):
    """Without a running-config the interface must come from the DB."""
    from utils import isis
    # Device row's own interface differs, so only the stored IS-IS
    # config can name the right one.
    rig.add_device(interface="ngt3")
    rig.configure(interface="ngt0")
    rig.frr.running_config_result = _ExecResult(1, b"")
    assert isis.stop_isis_neighbor(DEVICE_ID, DEVICE_NAME, None, marker) is True
    rig.frr.assert_no_isis()


def test_route_marker_only_config_uses_db_config_in_fallback(rig):
    rig.add_device(interface="ngt3")
    rig.configure(interface="ngt0")
    rig.frr.running_config_result = _ExecResult(1, b"")
    assert rig.remove_marked().status_code == 200
    rig.frr.assert_no_isis()


def test_isis_config_or_stored():
    from utils.isis import isis_config_or_stored as pick
    stored = {"interface": "ngt0", "area_id": NET}
    row = {"isis_config": stored}
    for missing in (None, {}, "", "junk", [], {"_marked_for_removal": True}, {"interface": ""}):
        assert pick(missing, row) == stored
        assert pick(missing, None) == {}
    assert pick(None, row) is not stored  # callers edit the result
    given = {"interface": "ngt1", "_marked_for_removal": True}
    assert pick(given, row) == given


def test_start_without_config_uses_stored_config(rig):
    """Timers included, not just area / system id / level."""
    rig.add_device()
    rig.configure(hello_interval="5", metric="77")
    configured = rig.frr.isis_state()
    assert rig.toggle("stop").status_code == 200
    assert rig.toggle("start", {}).status_code == 200
    assert rig.frr.isis_state() == configured


def test_the_network_type_is_the_chosen_one(rig):
    """It was always point-to-point: no adjacency with a router on a LAN."""
    def types():
        return [line for line in rig.frr.interfaces["interface ngt0"]["isis"]["leaves"] if "network" in line]
    rig.add_device()
    rig.configure()
    point_to_point = types()
    assert point_to_point
    rig.configure(network_type="broadcast")
    assert not types() and rig.row()["isis_config"]["network_type"] == "broadcast"
    assert rig.toggle("stop").status_code == 200
    assert rig.toggle("start", {}).status_code == 200
    assert not types()
    rig.configure(network_type="point-to-point")
    assert types() == point_to_point


@pytest.mark.parametrize("deleted", [False, True], ids=["delete-failed", "deleted"])
def test_start_with_the_removal_marker_is_refused(rig, deleted):
    """Start IS-IS sends rows that are pending removal, too. It brought
    the stored config back, or asked for a NET when there was none."""
    rig.add_device()
    rig.configure()
    assert (rig.cleanup() if deleted else rig.toggle("stop")).status_code == 200
    resp = rig.toggle("start", {"_marked_for_removal": True})
    assert resp.status_code == 409
    assert resp.get_json()["error"] == "IS-IS is marked for removal"
    rig.frr.assert_no_isis()


# ─── Start on an IS-IS that was added but never applied ──────────────


@pytest.mark.parametrize("before", ["never-had-it", "deleted"])
def test_start_stores_a_config_the_row_lacks(rig, quiet_host, before):
    rig.add_device(protocols=["BGP"])
    if before == "deleted":
        rig.configure(metric="77")
        assert rig.cleanup().status_code == 200
    given = _client_config(area_id="49.0001", metric="20", ipv6_enabled=False)
    assert rig.toggle("start", given).status_code == 200
    row = rig.row()
    assert row["isis_config"] == {**given, "area_id": NET, "interface": "ngt0"}
    assert row["protocols"] == ["BGP", "IS-IS"]
    started = rig.frr.isis_state()
    # Device Start works from the row alone.
    assert rig.toggle("stop").status_code == 200
    assert _device_start(rig).status_code == 200
    assert rig.frr.isis_state() == started


def test_start_does_not_replace_a_stored_config(rig):
    rig.add_device(protocols=["ISIS"])
    rig.configure(metric="77")
    stored = rig.row()["isis_config"]
    assert rig.toggle("start", _client_config(metric="20")).status_code == 200
    assert rig.row()["isis_config"] == stored
    assert rig.row()["protocols"] == ["ISIS"]


def test_failed_start_stores_nothing(rig):
    rig.add_device(protocols=["BGP"])
    rig.frr.reject["is-type level-2-only"] = "% Unknown command: is-type level-2-only"
    assert rig.toggle("start").status_code == 500
    assert rig.row()["isis_config"] == {}
    assert rig.row()["protocols"] == ["BGP"]


def test_delete_during_the_start_of_an_unapplied_isis(rig):
    from utils import isis
    rig.add_device(protocols=["BGP"])
    real = isis.start_isis_neighbor

    def _start(*args, **kwargs):
        done = real(*args, **kwargs)
        assert rig.cleanup().status_code == 200
        return done

    with patch("utils.isis.start_isis_neighbor", side_effect=_start):
        assert rig.toggle("start").status_code == 409
    rig.frr.assert_no_isis()
    _assert_forgotten(rig, ["BGP"])


# ─── S5: configure picks the interface by the same rule ──────────────


@pytest.mark.parametrize("name", ["vlan0", "", "TG 0", "TG 0 - ngt0", "ngt0"])
def test_apply_on_untagged_device_uses_the_port(rig, name):
    """Add IS-IS + Apply on an untagged device whose VLAN is "0"."""
    rig.add_device()
    resp = rig.apply(_client_config(name))
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.isis_ifaces() == {"lo", "ngt0"}
    assert not [l for l in _all_lines(rig.frr) if "vlan0" in l]
    assert rig.row()["isis_config"]["interface"] == "ngt0"
    # Start keeps it where configure put it.
    configured = rig.frr.isis_state()
    assert rig.toggle("stop", _client_config(name)).status_code == 200
    rig.frr.assert_no_isis()
    assert rig.toggle("start", _client_config(name)).status_code == 200
    assert rig.frr.isis_state() == configured


def test_configure_function_resolves_the_interface_itself(rig):
    """Device Apply calls it without going through the route."""
    from utils import isis
    for name in ("vlan0", "TG 0 - ngt0"):
        rig.add_device(interface="TG 0 - ngt0", loopback_ipv4="")
        assert isis.configure_isis_neighbor(DEVICE_ID, _client_config(name), DEVICE_NAME) is True
        assert rig.frr.isis_ifaces() == {"ngt0"}
        assert rig.row()["isis_config"]["interface"] == "ngt0"


def test_apply_uses_request_interface_before_the_device_row(rig):
    """The port was just changed in the client; the stored IS-IS config
    and the device row still name the old one."""
    rig.add_device(interface="ngt3", loopback_ipv4="", isis_config=_server_config("ngt3"))
    resp = rig.apply(_client_config("vlan0"), interface="TG 0 - ngt7")
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.isis_ifaces() == {"ngt7"}


def test_configure_ignores_the_config_it_replaces(rig):
    """Device moved from ngt3 to ngt0: the old IS-IS config is no
    fallback for the new one."""
    from utils import isis
    rig.add_device(loopback_ipv4="", isis_config=_server_config("ngt3"))
    assert isis.configure_isis_neighbor(DEVICE_ID, _client_config("vlan0"), DEVICE_NAME) is True
    assert rig.frr.isis_ifaces() == {"ngt0"}


@pytest.mark.parametrize("name", ["vlan20", "vlan0", "TG 0 - ngt0"])
@pytest.mark.parametrize("known", [True, False], ids=["in-db", "not-in-db"])
def test_apply_on_tagged_device_uses_the_vlan_interface(rig, name, known):
    if known:
        rig.add_device(vlan="20", loopback_ipv4="")
    resp = rig.apply(_client_config(name), vlan="20")
    assert resp.status_code == 200, resp.get_json()
    assert rig.frr.isis_ifaces() == {"vlan20"}


def test_apply_without_any_usable_interface_fails_loudly(rig):
    rig.add_device(interface="TG 0")
    resp = rig.apply(_client_config("vlan0"), interface="TG 0")
    assert resp.status_code == 500
    assert "interface" in resp.get_json()["error"]
    assert rig.frr.sessions == []  # not even a router block
    assert not rig.row()["isis_running"]


def test_stop_fallback_cleans_vlan0_left_by_an_older_build(rig):
    """Configure used to run IS-IS on `vlan0` and store that name."""
    rig.add_device()
    rig.configure()
    rig.frr.session("configure terminal\ninterface vlan0\nip router isis CORE\nexit\nend")
    rig.db.update_device(DEVICE_ID, {"isis_config": _server_config("vlan0")})
    rig.frr.running_config_result = _ExecResult(1, b"")
    assert rig.remove_marked().status_code == 200
    rig.frr.assert_no_isis()
    _assert_db_stopped(rig)


# ─── Failure reporting and unchanged guarantees ──────────────────────


@pytest.mark.parametrize("call", ["toggle", "cleanup"])
def test_real_failure_is_reported_and_db_keeps_running(rig, call):
    rig.add_device()
    rig.configure()
    rig.frr.reject[f"no {ROUTER}"] = "% Configuration failed.\n\nError type: generic"
    resp = rig.toggle("stop") if call == "toggle" else rig.cleanup()
    assert resp.status_code == 500
    assert "% Configuration failed." in resp.get_json()["error"]
    row = rig.row()
    assert row["isis_running"] and row["isis_state"] != "Down"


def test_failure_reason_does_not_leak_into_the_next_call(rig):
    from utils import isis
    rig.add_device()
    rig.configure()
    rig.frr.reject[f"no {ROUTER}"] = "% Configuration failed."
    assert isis.stop_isis_neighbor(DEVICE_ID, DEVICE_NAME) is False
    rig.frr.reject.clear()
    assert isis.stop_isis_neighbor(DEVICE_ID, DEVICE_NAME) is True
    assert isis.pop_isis_error() == ""


def test_start_failure_names_the_reason(rig):
    rig.add_device()
    rig.frr.reject[f"net {NET}"] = "% Invalid NET"
    resp = rig.toggle("start")
    assert resp.status_code == 500
    assert resp.get_json()["error"] == "Failed to start ISIS: % Invalid NET"
    assert not rig.row()["isis_running"]


# Without a NET / System ID the start route runs configure instead.
_NO_SYSID = {"interface": "ngt0", "level": "Level-2", "area_id": NET}


def test_start_without_net_names_the_reason(rig):
    rig.add_device()
    resp = rig.toggle("start", {"interface": "ngt0", "level": "Level-2"})
    assert resp.status_code == 500
    said = resp.get_json()["error"]
    assert said.startswith("Failed to start ISIS: The IS-IS area (NET)") and "is empty" in said
    assert rig.frr.sessions == []


@pytest.mark.parametrize("output,want", [
    (_ExecResult(0, b"% Invalid NET"), "% Invalid NET"),
    (_ExecResult(0, b"isisd is not running"), "isisd is not running"),
    (_ExecResult(1, b"% Unknown command: x"), "% Unknown command: x"),
    (_ExecResult(3, b""), "vtysh exit code 3"),
    (None, "timed out"),
    (RuntimeError("docker gone"), "docker gone"),
], ids=["marker", "no-isisd", "rc+marker", "rc", "timeout", "raises"])
@pytest.mark.parametrize("call", ["start", "apply"])
def test_configure_failure_names_the_reason(rig, call, output, want):
    rig.add_device()
    container = rig.mgr.client.containers.get.return_value

    def _exec(cmd, *_a, **_kw):
        if "configure terminal" not in str(cmd):
            return rig.frr.exec_run(cmd)
        if isinstance(output, Exception):
            raise output
        return output  # None: what the timeout wrapper gives back

    container.exec_run.side_effect = _exec
    resp = rig.toggle("start", dict(_NO_SYSID)) if call == "start" else rig.apply(dict(_NO_SYSID))
    assert resp.status_code == 500
    error = resp.get_json()["error"]
    assert error.startswith("Failed to start ISIS: " if call == "start"
                            else "Failed to configure ISIS: ")
    assert want in error
    assert not rig.row()["isis_running"]


@pytest.mark.parametrize("call", ["start", "apply"])
def test_configure_vrf_probe_failure_names_the_reason(rig, call):
    from utils import isis
    rig.add_device()
    with patch("utils.isis._isis_vrf_suffix",
               side_effect=isis.IsisVrfProbeError("vrf probe timed out")):
        resp = rig.toggle("start", dict(_NO_SYSID)) if call == "start" else rig.apply(dict(_NO_SYSID))
    assert resp.status_code == 500
    assert "vrf probe timed out" in resp.get_json()["error"]
    assert rig.frr.sessions == []


def test_vrf_probe_failure_leaves_frr_and_db_alone(rig):
    from utils import isis
    rig.add_device()
    rig.configure()
    config = rig.frr.running_config()
    del rig.frr.sessions[:]
    with patch("utils.isis._isis_vrf_suffix",
               side_effect=isis.IsisVrfProbeError("vrf probe timed out")):
        for resp in (rig.toggle("stop"), rig.cleanup(), rig.toggle("start")):
            assert resp.status_code == 500
            assert "vrf probe timed out" in resp.get_json()["error"]
    assert rig.frr.sessions == []
    assert rig.frr.running_config() == config
    assert rig.row()["isis_running"]


def test_stop_and_start_hold_the_device_lock(rig):
    from utils import isis
    rig.add_device()
    rig.configure()
    held = []
    rig.frr.on_session = lambda: held.append(isis._isis_device_lock(DEVICE_ID).locked())
    assert isis.stop_isis_neighbor(DEVICE_ID, DEVICE_NAME) is True
    assert isis.start_isis_neighbor(DEVICE_ID, DEVICE_NAME, None, _client_config()) is True
    assert held and all(held)


@pytest.mark.parametrize("path", ["/api/device/isis/stop", "/api/isis/cleanup"])
def test_missing_device_and_container_stay_404(rig, path):
    body = {"device_id": DEVICE_ID, "device_name": DEVICE_NAME, "isis_config": _client_config()}
    assert rig.post(path, body).status_code == 404
    rig.add_device()
    # Looked up at call time: other modules swap sys.modules["docker"].
    import docker.errors
    rig.mgr.client.containers.get.side_effect = docker.errors.NotFound("gone")
    resp = rig.post(path, body)
    assert resp.status_code == 404
    assert "error" in resp.get_json()


# ─── A deleted IS-IS must not come back from the database ────────────
#
# Live (23 Dec): Delete cleaned FRR but the row kept isis_config, and
# /api/device/start (Start on the Devices tab) configures what the row
# holds. (Every BGP Apply calls it too, for BGP.)


def _device_start(rig, *also):
    """What the Devices tab sends: protocols, but no configs."""
    rig.srv.device_db.update_device(DEVICE_ID, {"status": "Running"})
    return rig.post("/api/device/start", {
        "device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0",
        "vlan": "0", "ipv4": "10.77.0.1", "ipv6": "", "protocols": ["BGP", "IS-IS", *also]})


def _assert_forgotten(rig, protocols):
    row = rig.row()
    assert row["isis_config"] == {}
    assert row["protocols"] == protocols
    _assert_db_stopped(rig)


@pytest.fixture
def quiet_host(monkeypatch):
    """Device Start also sets up the host interface; not under test."""
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k:
                        _about_the_management_card(cmd) or
                        subprocess.CompletedProcess(cmd, 0, "", ""))


@pytest.mark.parametrize("remove", ["cleanup", "remove_marked"])
def test_device_start_does_not_bring_deleted_isis_back(rig, quiet_host, remove):
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    assert getattr(rig, remove)().status_code == 200
    _assert_forgotten(rig, ["BGP"])
    assert _device_start(rig).status_code == 200
    rig.frr.assert_no_isis()


def test_device_start_still_restores_a_stopped_isis(rig, quiet_host):
    """Stop is not Delete. Also proves the test above can fail."""
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    assert rig.toggle("stop").status_code == 200
    rig.frr.assert_no_isis()
    assert rig.row()["isis_config"]["area_id"] == NET
    assert rig.row()["protocols"] == ["BGP", "IS-IS"]
    assert _device_start(rig).status_code == 200
    assert ROUTER in rig.frr.routers


@pytest.mark.parametrize("remove", ["cleanup", "remove_marked"])
def test_delete_without_container_forgets_the_config_too(rig, remove):
    rig.add_device(protocols=["ISIS", "OSPF"])
    rig.configure()
    import docker.errors
    rig.mgr.client.containers.get.side_effect = docker.errors.NotFound("gone")
    assert getattr(rig, remove)().status_code == 404
    _assert_forgotten(rig, ["OSPF"])


def _stop_container(rig, status="exited"):
    """`docker stop`. The next start writes frr.conf anew from the
    template, see start-frr.sh, so FRR comes up without IS-IS."""
    container = rig.mgr.client.containers.get.return_value

    def _exec(cmd, *_a, **_kw):
        if container.status != "running":
            raise RuntimeError(f"409 Conflict: container is {container.status}")
        return rig.frr.exec_run(cmd)

    def _start():
        if container.status == "paused":
            raise RuntimeError("cannot start a paused container")
        container.status = "running"
        rig.frr.interfaces.clear()
        rig.frr.routers.clear()

    container.status = status
    container.exec_run.side_effect = _exec
    container.start.side_effect = _start
    return container


@pytest.mark.parametrize("status", ["exited", "created", "restarting", "dead"])
@pytest.mark.parametrize("remove", ["cleanup", "remove_marked"])
def test_delete_on_a_stopped_device(rig, quiet_host, remove, status):
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    container = _stop_container(rig, status)
    resp = getattr(rig, remove)()
    assert resp.status_code == 200, resp.get_json()
    assert not container.start.called
    _assert_forgotten(rig, ["BGP"])
    with patch("time.sleep"):
        assert _device_start(rig).status_code == 200
    assert container.start.called
    rig.frr.assert_no_isis()


@pytest.mark.parametrize("remove", ["cleanup", "remove_marked"])
def test_delete_on_a_paused_container_fails(rig, remove):
    """Its isisd goes on where it was once the container is unpaused."""
    rig.add_device()
    rig.configure()
    _stop_container(rig, "paused")
    assert getattr(rig, remove)().status_code == 500
    assert rig.row()["isis_config"]["area_id"] == NET


def test_stop_on_a_stopped_device_keeps_the_config(rig, quiet_host):
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    _stop_container(rig)
    assert rig.toggle("stop").status_code == 200
    assert rig.row()["isis_config"]["area_id"] == NET
    assert _device_start(rig).status_code == 200
    assert ROUTER in rig.frr.routers


@pytest.mark.parametrize("remove", ["cleanup", "remove_marked"])
def test_failed_delete_keeps_the_config(rig, remove):
    """FRR refused, or Docker is down: IS-IS may still run, so the
    client must be able to try again and must not hear "gone"."""
    rig.add_device()
    rig.configure()
    rig.frr.reject[f"no {ROUTER}"] = "% Unknown command: no router isis CORE"
    assert getattr(rig, remove)().status_code == 500
    assert rig.row()["isis_config"]["area_id"] == NET
    rig.frr.reject.clear()
    rig.mgr.client.containers.get.side_effect = RuntimeError("docker is down")
    resp = getattr(rig, remove)()
    assert resp.status_code == 500
    assert "docker is down" in resp.get_json()["error"]
    assert rig.row()["isis_config"]["area_id"] == NET
    assert rig.row()["protocols"] == ["IS-IS"]


@pytest.mark.parametrize("remove", ["cleanup", "remove_marked"])
def test_delete_says_so_when_the_config_cannot_be_forgotten(rig, monkeypatch, remove):
    rig.add_device()
    rig.configure()
    real = rig.db.update_device
    monkeypatch.setattr(rig.db, "update_device", lambda d, data:
                        False if data.get("isis_config") == {} else real(d, data))
    resp = getattr(rig, remove)()
    assert resp.status_code == 500
    assert "saved configuration could not be deleted" in resp.get_json()["error"]


def test_device_apply_does_not_take_the_removal_marker_for_a_config(rig, quiet_host):
    """Device Apply between Delete and Apply ISIS sends the marker."""
    rig.add_device(protocols=["IS-IS"])
    rig.configure()
    assert rig.cleanup().status_code == 200
    with patch.object(rig.srv, "_configure_routing_protocols", return_value={}) as configure:
        resp = rig.post("/api/device/apply", {
            "device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0", "vlan": "0",
            "ipv4": "10.77.0.1", "ipv4_mask": "30", "protocols": ["IS-IS"],
            "isis_config": {"_marked_for_removal": True}})
    assert resp.status_code == 200, resp.get_json()
    assert rig.row()["isis_config"] == {}
    assert all(not call.kwargs.get("isis_config") for call in configure.call_args_list)
    rig.frr.assert_no_isis()


def test_isis_added_again_after_delete_has_only_the_new_values(rig):
    rig.add_device()
    rig.configure(metric="77")
    assert rig.cleanup().status_code == 200
    config = _client_config()
    del config["metric"]
    assert rig.apply(config).status_code == 200
    assert rig.row()["isis_config"].get("metric") != "77"
    assert {"IS-IS", "ISIS"} & set(rig.row()["protocols"])


def _monitor_pass(rig, monkeypatch, meanwhile=lambda: None):
    """One status check that finds the adjacency up; `meanwhile` runs
    between its FRR read and its database write."""
    from utils import frr_docker, isis_monitor
    monitor = isis_monitor.ISISMonitor.__new__(isis_monitor.ISISMonitor)
    monitor.device_db = rig.db
    monkeypatch.setattr(frr_docker, "frr_manager", rig.mgr)

    def _status(*_a, **_k):
        meanwhile()
        return {"isis_running": True, "isis_established": True, "isis_state": "Up",
                "neighbors": [{"state": "Up", "id": "R2"}], "areas": [], "net": NET,
                "system_id": "1922.5500.0011", "uptime": "00:01:00"}

    monkeypatch.setattr("utils.isis.get_isis_status", _status)
    monitor._check_device_isis_status(DEVICE_ID, DEVICE_NAME)
    return rig.row()


@pytest.mark.parametrize("remove", ["cleanup", "remove_marked"])
def test_monitor_check_during_a_delete_leaves_the_device_down(rig, monkeypatch, remove):
    """Nothing polls a row without IS-IS, so "Up" would stay for good."""
    rig.add_device(protocols=["BGP", "IS-IS"])
    assert rig.apply(_client_config()).status_code == 200
    row = _monitor_pass(rig, monkeypatch, lambda: getattr(rig, remove)())
    _assert_forgotten(rig, ["BGP"])
    assert not row["isis_established"] and not row["isis_running"]
    assert row["isis_state"] == "Down"
    assert not row["isis_neighbors"] and not row["isis_net"]


def test_monitor_does_not_wait_for_the_isis_lock(rig, monkeypatch):
    """A configure holds it for seconds."""
    from utils import isis
    rig.add_device()
    assert rig.apply(_client_config()).status_code == 200
    rows = []
    with isis._isis_device_lock(DEVICE_ID):
        check = threading.Thread(target=lambda: rows.append(_monitor_pass(rig, monkeypatch)), daemon=True)
        check.start()
        check.join(10)
    assert rows and rows[0]["isis_state"] == "Up"


@pytest.mark.parametrize("row", [
    {"protocols": ["IS-IS"], "isis_config": {}},
    {"protocols": [], "isis_config": {"area_id": NET}},
])
def test_monitor_status_of_a_device_with_isis_is_kept(rig, monkeypatch, row):
    rig.add_device()
    rig.db.update_device(DEVICE_ID, row)
    after = _monitor_pass(rig, monkeypatch)
    assert after["isis_state"] == "Up" and after["isis_established"]
    assert [n["id"] for n in json.loads(after["isis_neighbors"])] == ["R2"]


# One column holds the BGP neighbors, the OSPF areas and the IS-IS area.
OTHER_POOLS = {"10.77.0.2": ["P1"], "2001:db8::2": ["P1"], "0.0.0.0": ["P1"],
               "0.0.0.0:IPv4": ["P1"], "0.0.0.0:IPv6": ["P6"], "0": ["P1"]}


def _attach_pools(rig, **more):
    for name, subnet in (("P1", "198.51.100.0/24"), ("P2", "203.0.113.0/24"), ("P6", "2001:db8:6::/64")):
        assert rig.db.add_route_pool({"name": name, "subnet": subnet, "route_count": 2})
    for key, pools in {**OTHER_POOLS, **more}.items():
        assert rig.db.attach_route_pools_to_device(DEVICE_ID, key, pools)


@pytest.mark.parametrize("remove", ["cleanup", "remove_marked"])
def test_delete_drops_the_route_pools_of_isis_only(rig, remove):
    rig.add_device(protocols=["BGP", "OSPF", "IS-IS"])
    assert rig.apply(_client_config()).status_code == 200
    _attach_pools(rig, **{NET: ["P1"], f"{NET}:IPv4": ["P1", "P2"], f"{NET}:IPv6": ["P6"]})
    assert getattr(rig, remove)().status_code == 200
    assert rig.db.get_device_route_pools(DEVICE_ID) == OTHER_POOLS


@pytest.mark.parametrize("pools, attached", [
    (None, {f"{NET}:IPv4": ["P1"], f"{NET}:IPv6": ["P6"]}),     # it does not say
    ([], {}), ({}, {}), ({"IPv4": [], "IPv6": []}, {}),
    ({"IPv4": ["P2"]}, {f"{NET}:IPv4": ["P2"]}),
    ({"IPv6": ["P6"]}, {f"{NET}:IPv6": ["P6"]}),
    (["P2"], {NET: ["P2"]}),
], ids=repr)
def test_apply_replaces_the_route_pools_of_isis_only(rig, pools, attached):
    rig.add_device()
    _attach_pools(rig, **{NET: ["P1"], f"{NET}:IPv4": ["P1"], f"{NET}:IPv6": ["P6"]})
    config = _client_config(ipv6_enabled=True) if pools is None else _client_config(
        ipv6_enabled=True, route_pools=pools)
    assert rig.apply(config).status_code == 200
    assert rig.db.get_device_route_pools(DEVICE_ID) == {**OTHER_POOLS, **attached}


def test_route_pools_do_not_stay_under_a_former_net(rig):
    """Start advertises whatever is attached, whichever NET it is under."""
    rig.add_device()
    _attach_pools(rig)
    assert rig.apply(_client_config(route_pools={"IPv4": ["P1"]})).status_code == 200
    new = "49.0002.1922.5500.0011.00"
    assert rig.apply(_client_config(area_id=new)).status_code == 200
    assert rig.db.get_device_route_pools(DEVICE_ID) == {**OTHER_POOLS, f"{new}:IPv4": ["P1"]}


def test_deleted_route_pools_stay_away_after_isis_is_added_again(rig):
    rig.add_device()
    _attach_pools(rig)
    assert rig.apply(_client_config(route_pools={"IPv4": ["P2"]})).status_code == 200
    assert rig.cleanup().status_code == 200
    assert rig.apply(_client_config()).status_code == 200
    with patch.object(rig.srv, "configure_isis_route_advertisement") as advertise:
        assert rig.toggle("stop").status_code == 200
        assert rig.toggle("start").status_code == 200
    assert not advertise.called     # nor those of BGP and OSPF


def test_route_pools_that_cannot_be_dropped_fail_the_delete(rig, monkeypatch):
    rig.add_device()
    assert rig.apply(_client_config()).status_code == 200
    _attach_pools(rig, **{f"{NET}:IPv4": ["P1"]})
    monkeypatch.setattr(rig.db, "remove_device_route_pools", lambda *_a: False)
    assert rig.cleanup().status_code == 500
    assert rig.row()["isis_config"]["area_id"] == NET


@pytest.mark.parametrize("stored, left", [
    ("BGP,IS-IS", ["BGP"]), ("BGP, isis", ["BGP"]), ('["BGP", "IS-IS"]', ["BGP"]),
    ("IS-IS", []), (["ISIS", "OSPF", "IS-IS"], ["OSPF"]), ("", []), (None, []),
    ({"BGP": {"asn": 1}, "IS-IS": {}}, {"BGP": {"asn": 1}}),
], ids=repr)
def test_delete_drops_the_label_of_any_protocols_format(rig, stored, left):
    rig.add_device()
    rig.configure()
    assert rig.db.update_device(DEVICE_ID, {"protocols": stored})
    assert rig.cleanup().status_code == 200
    assert rig.row()["protocols"] == left


def test_apply_keeps_the_other_labels_of_a_protocols_string(rig):
    rig.add_device(protocols="BGP,OSPF")
    assert rig.apply(_client_config()).status_code == 200
    assert rig.row()["protocols"] == ["BGP", "OSPF", "IS-IS"]


@pytest.mark.parametrize("request_", ["cleanup", "remove_marked", "stop"])
def test_failed_database_read_is_no_404(rig, monkeypatch, request_):
    """The client takes 404 as "already gone" and drops its IS-IS."""
    rig.add_device()
    rig.configure()
    send = getattr(rig, request_, None) or (lambda: rig.toggle(request_))

    def _locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as m:
        m.setattr(sqlite3, "connect", _locked)
        resp = send()
    assert resp.status_code == 500
    assert "database is locked" in resp.get_json()["error"]
    assert rig.row()["isis_config"]["area_id"] == NET
    assert ROUTER in rig.frr.routers


@pytest.mark.parametrize("request_", ["cleanup", "remove_marked", "stop"])
def test_missing_row_is_a_404(rig, request_):
    rig.add_device()
    assert rig.db.remove_device(DEVICE_ID)
    send = getattr(rig, request_, None) or (lambda: rig.toggle(request_))
    assert send().status_code == 404


def test_row_unreadable_after_frr_was_cleaned(rig, monkeypatch):
    """Not "deleted": the config is still there for Device Start."""
    rig.add_device()
    rig.configure()
    real, reads = sqlite3.connect, []

    def _connect(*args, **kwargs):
        if not rig.frr.routers:
            reads.append(1)
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(sqlite3, "connect", _connect)
        resp = rig.cleanup()
    assert reads
    assert resp.status_code == 500
    assert "saved configuration could not be deleted" in resp.get_json()["error"]
    assert rig.row()["isis_config"]["area_id"] == NET


# ─── Delete while another request still holds the config ─────────────
#
# Device Start, Device Apply and Apply IS-IS take the config first and
# run it seconds later. "Delete" is the client's request, sent from
# inside the other one at the point where it used to slip in.


def _bgp_config():
    return {"bgp_asn": "65001", "bgp_remote_asn": "65002", "ipv4_enabled": True}


def _device_apply(rig, **over):
    body = {
        "device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0", "vlan": "0",
        "ipv4": "10.77.0.1", "ipv4_mask": "30", "protocols": ["BGP", "IS-IS"],
        "bgp_config": _bgp_config(), "isis_config": _client_config("ngt0")}
    body.update(over)
    return rig.post("/api/device/apply", body)


@contextmanager
def _hold_apply_thread(pending):
    """What Device Apply starts in the background goes to `pending`."""
    real = threading.Thread

    def _thread(*args, target=None, **kwargs):
        if getattr(target, "__name__", "") != "_configure_protocols_background":
            return real(*args, target=target, **kwargs)
        return MagicMock(start=lambda: pending.append(target))

    with patch.object(threading, "Thread", _thread):
        yield


def _device_apply_held(rig, **over):
    """Device Apply; returns what it left to its background thread."""
    pending = []
    with _hold_apply_thread(pending):
        assert _device_apply(rig, **over).status_code == 200

    def _run(sleep=None):
        with patch("utils.bgp.configure_bgp_for_device") as bgp, patch("time.sleep", side_effect=sleep):
            for target in pending:
                target()
        assert bgp.called
    return _run


@pytest.mark.parametrize("remove", ["cleanup", "remove_marked"])
def test_delete_while_device_start_configures_bgp(rig, quiet_host, remove):
    rig.add_device(protocols=["BGP", "IS-IS"], bgp_config=_bgp_config())
    rig.configure()
    answers = []
    with patch("utils.bgp.configure_bgp_for_device", side_effect=lambda *_a, **_k:
               answers.append(getattr(rig, remove)().status_code)):
        assert _device_start(rig).status_code == 200
    assert answers == [200]
    rig.frr.assert_no_isis()
    _assert_forgotten(rig, ["BGP"])
    # The next Start works from the row alone.
    with patch("utils.bgp.configure_bgp_for_device"):
        assert _device_start(rig).status_code == 200
    rig.frr.assert_no_isis()


def _no_container_yet(rig, meanwhile=lambda: None):
    """`meanwhile` runs while the request creates it, which takes seconds."""
    import docker.errors
    containers = rig.mgr.client.containers
    containers.get.side_effect = docker.errors.NotFound("no such container")

    def _create(*_a, **_k):
        meanwhile()
        containers.get.side_effect = None
        return containers.get.return_value.name

    rig.mgr.start_frr_container.side_effect = _create


@pytest.mark.parametrize("deleted", [True, False])
def test_delete_while_device_start_creates_the_container(rig, quiet_host, deleted):
    rig.add_device(protocols=["BGP", "IS-IS"], isis_config=_server_config())
    answers = []
    _no_container_yet(rig, lambda: deleted and answers.append(rig.cleanup().status_code))
    with patch("time.sleep"):
        assert _device_start(rig).status_code == 200
    assert rig.mgr.start_frr_container.called
    if not deleted:  # proves that this Start does configure IS-IS
        assert ROUTER in rig.frr.routers
        return
    assert answers == [404]
    rig.frr.assert_no_isis()
    _assert_forgotten(rig, ["BGP"])


@pytest.mark.parametrize("remove", ["cleanup", "remove_marked"])
def test_delete_right_after_device_apply(rig, quiet_host, remove):
    """The route answers at once; a thread configures IS-IS later."""
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    run_background = _device_apply_held(rig)
    assert rig.row()["isis_config"]["area_id"] == NET
    assert getattr(rig, remove)().status_code == 200
    run_background()
    rig.frr.assert_no_isis()
    _assert_forgotten(rig, ["BGP"])


@pytest.mark.parametrize("write", [1, 2])
def test_delete_before_device_apply_writes_the_row(rig, quiet_host, monkeypatch, write):
    """The apply route writes its isis_config and label twice."""
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    real, seen = rig.db.get_device, []

    def _get(device_id, *a, **k):
        row = real(device_id, *a, **k)
        if sys._getframe(1).f_code.co_name == "apply_device":
            seen.append(1)
            if len(seen) == write:
                assert rig.cleanup().status_code == 200
        return row

    monkeypatch.setattr(rig.db, "get_device", _get)
    _device_apply_held(rig)()
    assert len(seen) >= write
    rig.frr.assert_no_isis()
    _assert_forgotten(rig, ["BGP"])


def test_device_apply_without_delete_configures_isis(rig, quiet_host):
    """Proves the two tests above can fail."""
    rig.add_device(protocols=["BGP", "IS-IS"])
    _device_apply_held(rig)()
    assert ROUTER in rig.frr.routers
    assert rig.row()["isis_config"]["area_id"] == NET


def _assert_added_without_isis(rig):
    rig.frr.assert_no_isis()
    row = rig.row()
    assert row["isis_config"] == {} and not row["isis_running"]
    assert row["protocols"] == ["BGP"]
    assert row["bgp_config"]["bgp_asn"] == "65001"


def _delete_before_the_row_is_added(rig, monkeypatch, remove, write=1):
    """Sends the Delete when the apply route has just found no row and
    is about to add it. write=2: its first try to add one failed."""
    real_get, real_add, answers, adds = rig.db.get_device, rig.db.add_device, [], []

    def _get(device_id, *a, **k):
        row = real_get(device_id, *a, **k)
        if (sys._getframe(1).f_code.co_name == "apply_device" and row is None
                and len(adds) == write - 1 and not answers):
            answers.append(getattr(rig, remove)().status_code)
        return row

    def _add(data):
        adds.append(1)
        return len(adds) == write and real_add(data)

    monkeypatch.setattr(rig.db, "get_device", _get)
    monkeypatch.setattr(rig.db, "add_device", _add)
    return answers


@pytest.mark.parametrize("remove", ["cleanup", "remove_marked"])
@pytest.mark.parametrize("write", [1, 2])
def test_delete_during_the_first_device_apply(rig, quiet_host, monkeypatch, remove, write):
    """The row comes late in that request. The client takes the 404 for
    "already gone", so it has to be true."""
    answers = _delete_before_the_row_is_added(rig, monkeypatch, remove, write)
    _device_apply_held(rig)()
    assert answers == [404]
    _assert_added_without_isis(rig)


@pytest.mark.parametrize("remove", ["cleanup", "remove_marked"])
@pytest.mark.parametrize("state, answer", [
    ("no-container", 404), ("no-docker", 404), ("frr-not-up", 500)])
def test_delete_while_the_first_device_apply_makes_the_container(
        rig, quiet_host, monkeypatch, remove, state, answer):
    import docker.errors
    container = rig.mgr.client.containers.get.return_value
    send = getattr(rig, remove)

    def _delete():
        with monkeypatch.context() as m:
            if state == "frr-not-up":
                m.setattr(container.exec_run, "side_effect", lambda *_a, **_k: _ExecResult(
                    1, b"Exiting: failed to connect to any daemons."))
            else:
                m.setattr(rig.mgr.client.containers, "get", MagicMock(
                    side_effect=docker.errors.NotFound("no") if state == "no-container"
                    else RuntimeError("docker is down")))
            return send()

    monkeypatch.setattr(rig, remove, _delete)
    answers = _delete_before_the_row_is_added(rig, monkeypatch, remove)
    _device_apply_held(rig)()
    assert answers == [answer]
    _assert_added_without_isis(rig)


def test_first_device_apply_without_delete_configures_isis(rig, quiet_host):
    _device_apply_held(rig)()
    assert ROUTER in rig.frr.routers
    assert rig.row()["isis_config"]["area_id"] == NET
    assert rig.row()["protocols"] == ["BGP", "IS-IS"]


@pytest.mark.parametrize("remove", ["cleanup", "remove_marked"])
@pytest.mark.parametrize("when", ["during", "after"])
def test_delete_of_an_isis_applied_without_a_row(rig, remove, when):
    """Apply IS-IS on a device that was never applied adds no row."""
    from utils import isis
    real, answers = isis.configure_isis_neighbor, []

    def _configure(*args, **kwargs):
        if when == "during":
            answers.append(getattr(rig, remove)().status_code)
        return real(*args, **kwargs)

    with patch("utils.isis.configure_isis_neighbor", side_effect=_configure):
        resp = rig.apply(_client_config())
    if when == "during":
        assert resp.status_code == 409
    else:
        assert resp.status_code == 200 and ROUTER in rig.frr.routers
        answers.append(getattr(rig, remove)().status_code)
    assert answers == [404]
    rig.frr.assert_no_isis()


def test_plain_stop_without_a_row_is_no_removal(rig):
    from utils import isis
    before = isis.isis_removal_count(DEVICE_ID)
    assert rig.toggle("stop").status_code == 404
    assert isis.isis_removal_count(DEVICE_ID) == before


@pytest.mark.parametrize("remove", ["cleanup", "remove_marked"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_delete_while_isis_is_applied(rig, remove, when):
    """Before FRR is configured, and between FRR and the row."""
    from utils import isis
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    real = isis.configure_isis_neighbor

    def _configure(*args, **kwargs):
        if when == "before":
            assert getattr(rig, remove)().status_code == 200
        done = real(*args, **kwargs)
        if when == "after":
            assert getattr(rig, remove)().status_code == 200
        return done

    _attach_pools(rig)
    with patch("utils.isis.configure_isis_neighbor", side_effect=_configure):
        resp = rig.apply(_client_config(route_pools={"IPv4": ["P2"]}))
    assert resp.status_code == 409
    assert rig.db.get_device_route_pools(DEVICE_ID) == OTHER_POOLS
    assert "deleted" in resp.get_json()["error"]
    rig.frr.assert_no_isis()
    _assert_forgotten(rig, ["BGP"])


def test_delete_while_an_apply_creates_the_container(rig):
    """The route pools are attached after that: Start would advertise
    them once IS-IS is added again."""
    rig.add_device(protocols=["BGP", "IS-IS"], isis_config=_server_config())
    _attach_pools(rig)
    _no_container_yet(rig, lambda: rig.cleanup())
    with patch("time.sleep"):
        resp = rig.apply(_client_config(route_pools={"IPv4": ["P2"]}))
    assert resp.status_code == 409
    assert rig.db.get_device_route_pools(DEVICE_ID) == OTHER_POOLS
    rig.frr.assert_no_isis()
    _assert_forgotten(rig, ["BGP"])


@pytest.mark.parametrize("when", ["before", "after"])
def test_delete_while_isis_starts(rig, when):
    from utils import isis
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    real = isis.start_isis_neighbor

    def _start(*args, **kwargs):
        if when == "before":
            assert rig.cleanup().status_code == 200
        done = real(*args, **kwargs)
        if when == "after":
            assert rig.cleanup().status_code == 200
        return done

    with patch("utils.isis.start_isis_neighbor", side_effect=_start):
        resp = rig.toggle("start")
    assert resp.status_code == 409
    rig.frr.assert_no_isis()
    _assert_forgotten(rig, ["BGP"])


@pytest.mark.parametrize("how, pools", [
    ("apply", None), ("apply", {"IPv4": ["P1"]}), ("start", {"IPv4": ["P1"]}),
], ids=["no-pools", "pools", "start"])
def test_delete_before_the_route_pools_follow(rig, monkeypatch, how, pools):
    """They come on a thread, 2 s after Apply or Start. FRR takes `router
    isis CORE` there as a new instance."""
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k:
                        subprocess.CompletedProcess(cmd, 0, "vrf", ""))
    rig.mgr.vrf_name_for_device.return_value = VRF
    rig.add_device()
    assert rig.db.add_route_pool({
        "name": "P1", "subnet": "198.51.100.0/24", "route_count": 2})
    config = _client_config(route_pools=pools) if pools else _client_config()
    if how == "start":
        rig.configure()
        assert rig.db.attach_route_pools_to_device(DEVICE_ID, f"{NET}:IPv4", ["P1"])
    target = "configure_isis_route_advertisement" if pools else "cleanup_isis_route_advertisement"
    call = REAL_ROUTE_FUNCTIONS[target]
    done = threading.Event()

    def _deleted_first(*args, **kwargs):
        with patch("time.sleep", side_effect=lambda _s: rig.cleanup()):
            call(*args, **kwargs)
        done.set()

    with patch.object(rig.srv, target, side_effect=_deleted_first):
        assert (rig.apply(config) if how == "apply" else rig.toggle("start", config)).status_code == 200
        assert done.wait(10)
    rig.frr.assert_no_isis()


@pytest.mark.parametrize("target", ["configure_isis_route_advertisement", "cleanup_isis_route_advertisement"])
def test_route_pools_wait_for_a_delete_in_progress(rig, monkeypatch, target):
    from utils import isis
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k:
                        subprocess.CompletedProcess(cmd, 0, "vrf", ""))
    rig.mgr.vrf_name_for_device.return_value = VRF
    rig.add_device()
    pool = {"name": "P1", "subnet": "198.51.100.0/24", "count": 2,
            "first_host": "198.51.100.1", "last_host": "198.51.100.2"}
    args = (["P1"], [pool]) if target.startswith("configure") else ()
    removals = isis.isis_removal_count(DEVICE_ID)
    with patch("time.sleep"):
        with isis._isis_device_lock(DEVICE_ID):  # as remove_isis does
            routes = threading.Thread(target=REAL_ROUTE_FUNCTIONS[target], daemon=True,
                                      args=(DEVICE_ID, DEVICE_NAME, NET, *args), kwargs={"removals": removals})
            routes.start()
            routes.join(0.5)
            isis._ISIS_REMOVALS[DEVICE_ID] = removals + 1
        routes.join(10)
    assert not routes.is_alive()
    rig.frr.assert_no_isis()


def test_isis_added_again_beats_an_older_device_start(rig, quiet_host):
    """Delete, Add and Apply while Device Start is busy: the new config
    stays, the copy Device Start took is dropped."""
    rig.add_device(protocols=["BGP", "IS-IS"], bgp_config=_bgp_config())
    rig.configure(metric="77")

    def _bgp(*_a, **_k):
        assert rig.cleanup().status_code == 200
        assert rig.apply(_client_config(metric="20")).status_code == 200

    with patch("utils.bgp.configure_bgp_for_device", side_effect=_bgp):
        assert _device_start(rig).status_code == 200
    assert rig.frr.interfaces["interface ngt0"]["isis"]["leaves"]["metric"] == "20"
    assert rig.row()["isis_config"]["metric"] == "20"


def test_delete_stops_and_forgets_under_one_lock(rig, monkeypatch):
    """A configure between the two would leave IS-IS in FRR."""
    from utils import isis
    rig.add_device()
    rig.configure()
    lock = isis._isis_device_lock(DEVICE_ID)
    trace = []
    rig.frr.on_session = lambda: trace.append(("frr", lock.locked()))
    real = rig.db.update_device

    def _update(device_id, data):
        trace.append(("row" if data.get("isis_config") == {} else "status", lock.locked()))
        return real(device_id, data)

    monkeypatch.setattr(rig.db, "update_device", _update)
    released = []
    real_guard = isis._isis_device_lock
    monkeypatch.setattr(isis, "_isis_device_lock", lambda d: released.append(d) or real_guard(d))
    before = isis.isis_removal_count(DEVICE_ID)
    assert rig.cleanup().status_code == 200
    assert trace == [("frr", True), ("status", True), ("row", True)]
    assert released == [DEVICE_ID]
    assert isis.isis_removal_count(DEVICE_ID) == before + 1
    # A plain Stop is no removal.
    assert rig.toggle("stop").status_code == 200
    assert isis.isis_removal_count(DEVICE_ID) == before + 1


# ─── IS-IS unticked in Edit Device, then Device Apply ────────────────
#
# The request then has no IS-IS label and no config. Apply emptied the row
# and left IS-IS running in FRR, where no client could reach it any more.


def _untick(rig, **over):
    """That Device Apply, without its background thread."""
    with _hold_apply_thread([]):
        resp = _device_apply(rig, **{"protocols": ["BGP"], "isis_config": {}, **over})
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _assert_isis_kept(rig, protocols):
    assert ROUTER in rig.frr.routers and rig.frr.isis_ifaces() == {"ngt0", "lo"}
    assert rig.row()["isis_config"]["area_id"] == NET
    assert rig.row()["protocols"] == protocols


@pytest.mark.parametrize("over, left", [
    ({}, ["BGP"]), ({"protocols": "BGP"}, ["BGP"]), ({"protocols": []}, []),
    ({"isis_config": None}, ["BGP"]), ({"isis_config": "{}"}, ["BGP"]),
], ids=repr)
@pytest.mark.parametrize("label", ["IS-IS", "ISIS"])
def test_unticked_isis_leaves_frr_and_the_row(rig, quiet_host, label, over, left):
    from utils import isis
    rig.add_device(protocols=["BGP", label])
    rig.configure()
    _attach_pools(rig, **{NET: ["P1"]})
    before = isis.isis_removal_count(DEVICE_ID)
    answer = _untick(rig, **over)
    assert "warnings" not in answer
    rig.frr.assert_no_isis()
    assert "router bgp 65001" in rig.frr.running_config()
    _assert_forgotten(rig, left)
    assert rig.db.get_device_route_pools(DEVICE_ID) == OTHER_POOLS
    assert isis.isis_removal_count(DEVICE_ID) == before + 1
    with patch("utils.bgp.configure_bgp_for_device"):
        assert _device_start(rig).status_code == 200
    rig.frr.assert_no_isis()
    # Nothing left to remove.
    _untick(rig, **over)
    assert isis.isis_removal_count(DEVICE_ID) == before + 1


@pytest.mark.parametrize("without", [["isis_config"], ["protocols"], ["protocols", "isis_config"]],
                         ids="+".join)
def test_apply_that_does_not_mention_isis_leaves_it_alone(rig, quiet_host, without):
    """A script may send addresses only. Apply emptied the row then too."""
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    body = {"device_id": DEVICE_ID, "device_name": DEVICE_NAME, "interface": "ngt0", "vlan": "0",
            "ipv4": "10.77.0.1", "ipv4_mask": "30", "protocols": ["BGP"], "isis_config": {}}
    for key in without:
        del body[key]
    with _hold_apply_thread([]):
        assert rig.post("/api/device/apply", body).status_code == 200
    _assert_isis_kept(rig, (["BGP"] if "protocols" in body else []) + ["IS-IS"])


@pytest.mark.parametrize("over", [
    {"protocols": ["BGP", "IS-IS"]}, {"protocols": "BGP,ISIS"}, {"isis_config": "{broken"},
], ids=repr)
def test_apply_with_only_half_of_isis_leaves_it_alone(rig, quiet_host, over):
    """E.g. an old session, with the config inside its protocols dict."""
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    assert "warnings" not in _untick(rig, **over)
    _assert_isis_kept(rig, ["BGP", "IS-IS"])


def test_apply_with_the_removal_marker_does_not_remove(rig, quiet_host):
    """Apply on the ISIS table does."""
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    assert "warnings" not in _untick(rig, protocols=["BGP", "IS-IS"],
                                     isis_config={"_marked_for_removal": True})
    _assert_isis_kept(rig, ["BGP", "IS-IS"])
    assert rig.remove_marked().status_code == 200
    rig.frr.assert_no_isis()
    # Deleted by now: the label of the marked IS-IS does not go back.
    _untick(rig, protocols=["BGP", "IS-IS"], isis_config={"_marked_for_removal": True})
    _assert_forgotten(rig, ["BGP"])


@pytest.mark.parametrize("missing", [False, True], ids=["exited", "missing"])
def test_unticked_isis_without_a_running_container(rig, quiet_host, missing):
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    _stop_container(rig)
    if missing:
        _no_container_yet(rig)
    assert "warnings" not in _untick(rig)
    _assert_forgotten(rig, ["BGP"])
    rig.mgr.client.containers.get.side_effect = None
    with patch("utils.bgp.configure_bgp_for_device"), patch("time.sleep"):
        assert _device_start(rig).status_code == 200
    rig.frr.assert_no_isis()


def _unticked_dhcp_client(rig, monkeypatch):
    """Its container has another name, taken from the dhcp_mode of the row."""
    import docker
    rig.add_device(protocols=["DHCP", "ISIS"], ipv4_address="", dhcp_mode="client",
                   dhcp_config={"mode": "client"})
    rig.configure()
    container = rig.mgr.client.containers.get.return_value
    rig.mgr._get_container_name.side_effect = lambda device_id, *_a, **_k: (
        "dhcp-frr-" if (rig.row() or {}).get("dhcp_mode") == "client" else "ostg-frr-") + device_id

    def _get(name):
        if not name.startswith("dhcp-frr-"):
            raise docker.errors.NotFound(name)
        return container

    rig.mgr.client.containers.get.side_effect = _get
    monkeypatch.setattr(rig.srv, "ensure_dhcp_services", lambda *_a, **_k: {"success": True})


@pytest.mark.parametrize("over", [
    {"protocols": ["DHCP"], "dhcp_config": {"mode": "client"}},
    {"protocols": ["BGP"]},         # static addresses from now on
], ids=["stays-client", "becomes-static"])
def test_unticked_isis_of_a_dhcp_client(rig, quiet_host, monkeypatch, over):
    _unticked_dhcp_client(rig, monkeypatch)
    assert "warnings" not in _untick(rig, bgp_config={}, **over)
    rig.frr.assert_no_isis()
    _assert_forgotten(rig, over["protocols"])


def test_dhcp_client_with_isis_keeps_it(rig, quiet_host, monkeypatch):
    """Apply takes "IS-IS" off the protocols of a DHCP client."""
    _unticked_dhcp_client(rig, monkeypatch)
    _untick(rig, protocols=["DHCP", "IS-IS"], bgp_config={}, dhcp_config={"mode": "client"},
            isis_config=_client_config("ngt0"))
    assert ROUTER in rig.frr.routers
    assert rig.row()["isis_config"]["area_id"] == NET


def test_dhcp_client_applied_again_after_a_failed_removal(rig, quiet_host, monkeypatch):
    """The client then sends the marker and "IS-IS", and Apply takes that
    label off. The row lost its IS-IS, and with it the pending removal."""
    _unticked_dhcp_client(rig, monkeypatch)
    dhcp = {"protocols": ["DHCP"], "bgp_config": {}, "dhcp_config": {"mode": "client"}}
    rig.frr.reject[f"no {ROUTER}"] = "% Configuration failed."
    warning, = _untick(rig, **dhcp)["warnings"]
    assert warning["code"] == "isis_not_removed"
    rig.frr.reject.clear()
    marked = {"protocols": ["DHCP", "IS-IS"], "isis_config": {"_marked_for_removal": True}}
    assert "warnings" not in _untick(rig, **{**dhcp, **marked})
    assert ROUTER in rig.frr.routers
    assert rig.row()["isis_config"]["area_id"] == NET
    assert rig.row()["protocols"] == ["DHCP", "ISIS"]
    # A later untick can remove it.
    assert "warnings" not in _untick(rig, **dhcp)
    rig.frr.assert_no_isis()
    _assert_forgotten(rig, ["DHCP"])


def test_unticked_isis_with_a_new_vlan(rig, quiet_host):
    rig.add_device(protocols=["BGP", "IS-IS"], vlan="20")
    rig.configure(interface="vlan20")
    assert rig.frr.isis_ifaces() == {"vlan20", "lo"}
    _untick(rig, vlan="30")
    rig.frr.assert_no_isis()
    assert rig.row()["vlan"] == 30


def test_unticked_isis_with_vxlan(rig, quiet_host):
    rig.add_device(protocols=["IS-IS"])
    rig.configure()
    vxlan = {"vni": 100, "local_ip": "10.77.0.1", "remote_peers": ["10.77.0.2"]}
    with patch.object(rig.srv.vxlan_utils, "ensure_vxlan_interface",
                      return_value={"success": True, "config": vxlan, "interface": "vxlan100"}):
        _untick(rig, protocols=["VXLAN"], bgp_config={}, vxlan_config=vxlan)
    rig.frr.assert_no_isis()
    _assert_forgotten(rig, ["VXLAN"])


@pytest.mark.parametrize("failure", ["frr", "docker", "row", "forget"])
def test_unticked_isis_that_cannot_be_removed(rig, quiet_host, monkeypatch, failure):
    """The rest is applied; the row keeps its IS-IS and the answer says so."""
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    real_get, real_update = rig.db.get_device, rig.db.update_device
    if failure == "frr":
        rig.frr.reject[f"no {ROUTER}"] = reason = "% Unknown command: no router isis CORE"
    elif failure == "docker":
        reason = "docker is down"
        rig.mgr.client.containers.get.side_effect = RuntimeError(reason)
    elif failure == "row":
        reason = "database is locked"

        def _get(device_id, strict=False):
            if strict:
                raise sqlite3.OperationalError(reason)
            return real_get(device_id)
        monkeypatch.setattr(rig.db, "get_device", _get)
    else:
        reason = "saved configuration could not be deleted"
        monkeypatch.setattr(rig.db, "update_device", lambda d, data:
                            False if data.get("isis_config") == {} else real_update(d, data))
    answer = _untick(rig, ipv4="10.77.0.5")
    assert answer["status"] == "applied"
    warning, *others = answer["warnings"]
    assert warning["code"] == "isis_not_removed"
    assert "may still be running" in warning["message"] and reason in warning["message"]
    # Without Docker the former address stays in its container, and that does not start either.
    assert [w["code"] for w in others] == (
        ["former_place_left", "container_not_started"] if failure == "docker" else [])
    row = real_get(DEVICE_ID)
    assert row["isis_config"]["area_id"] == NET and row["protocols"] == ["BGP", "IS-IS"]
    assert row["ipv4_address"] == "10.77.0.5"

    # The next try, from either button.
    rig.frr.reject.clear()
    rig.mgr.client.containers.get.side_effect = None
    monkeypatch.setattr(rig.db, "get_device", real_get)
    monkeypatch.setattr(rig.db, "update_device", real_update)
    if failure == "docker":
        assert rig.remove_marked().status_code == 200
    else:
        assert "warnings" not in _untick(rig)
    rig.frr.assert_no_isis()
    _assert_forgotten(rig, ["BGP"])


def test_unticked_isis_beats_the_thread_of_an_earlier_apply(rig, quiet_host):
    """Apply, untick, Apply: the first one has yet to configure IS-IS."""
    rig.add_device(protocols=["BGP", "IS-IS"])
    first = _device_apply_held(rig)
    second = _device_apply_held(rig, protocols=["BGP"], isis_config={})
    first()
    second()
    rig.frr.assert_no_isis()
    _assert_forgotten(rig, ["BGP"])


def test_isis_applied_while_the_unticked_one_is_removed(rig, quiet_host, monkeypatch):
    """The row write that follows must not empty the new config."""
    from utils import isis
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    real = isis.remove_isis

    def _remove(*args, **kwargs):
        done = real(*args, **kwargs)
        assert rig.apply(_client_config(metric="20")).status_code == 200
        return done

    monkeypatch.setattr(isis, "remove_isis", _remove)
    _untick(rig)
    assert rig.row()["isis_config"]["metric"] == "20"
    assert rig.row()["protocols"] == ["BGP", "IS-IS"]


@pytest.mark.parametrize("refused", [False, True])
def test_import_of_a_device_without_isis(rig, quiet_host, refused):
    """Import sends each device through Device Apply."""
    import requests
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    if refused:
        rig.frr.reject[f"no {ROUTER}"] = "% Unknown command: no router isis CORE"
    device = json.loads(json.dumps(dict(rig.row(), protocols=["BGP"], isis_config={}), default=str))

    def _local_post(_session, method, url, json=None, headers=None, timeout=None):
        assert method == "POST"
        assert headers["Authorization"], "refused once the server has a login"
        resp = rig.post(url[url.index("/api/"):], json)
        return MagicMock(status_code=resp.status_code, text=resp.get_data(as_text=True), json=resp.get_json)

    with patch.object(requests.Session, "request", _local_post), _hold_apply_thread([]):
        body = rig.post("/api/devices/import", {"devices": [device]}).get_json()
    assert (body["imported"], body["failed"]) == (1, 0), body
    if refused:
        error, = body["errors"]
        assert error.startswith(DEVICE_NAME) and "IS-IS could not be removed" in error
        assert ROUTER in rig.frr.routers
        assert rig.row()["isis_config"]["area_id"] == NET
    else:
        assert body["errors"] == []
        rig.frr.assert_no_isis()
        _assert_forgotten(rig, ["BGP"])


# ─── Device Start tells what it restored; DHCP clients ───────────────
#
# A DHCP client's container is dhcp-frr-<id>. Device Start cut
# "ostg-frr-" off the name to get the device id, so no configure found
# the container, and nobody looked at what configure returned.


def _dhcp_client(rig, monkeypatch, **over):
    """A leased DHCP client. Containers are found by name, as in Docker."""
    import docker.errors
    container = rig.mgr.client.containers.get.return_value
    container.name = f"dhcp-frr-{DEVICE_ID}"

    def _name(device_id, device_name=None, dhcp_mode=None):
        mode = dhcp_mode or (rig.db.get_device(device_id) or {}).get("dhcp_mode")
        return f"{'dhcp' if mode == 'client' else 'ostg'}-frr-{device_id}"

    def _get(name):
        if name != container.name:
            raise docker.errors.NotFound(name)
        return container

    rig.mgr._get_container_name.side_effect = _name
    rig.mgr.client.containers.get.side_effect = _get
    monkeypatch.setattr(rig.srv, "ensure_dhcp_services", lambda *a, **k: {"success": True})
    rig.add_device(**{"ipv4_address": "10.77.0.9/30", "dhcp_mode": "client",
                      "dhcp_config": {"mode": "client"}, "protocols": ["DHCP", "IS-IS"], **over})
    return container


def test_apply_on_a_dhcp_client_keeps_the_adjacency(rig, monkeypatch):
    """The request has no address, the row has the leased one: Apply took
    IS-IS off the interface first and put it back."""
    _dhcp_client(rig, monkeypatch, ipv6_address="2001:db8::9")
    config = _client_config("ngt0", ipv4_enabled=True, ipv6_enabled=True)
    assert rig.apply(config, ipv4="").status_code == 200
    dropped = []
    rig.frr.on_isis_dropped = dropped.append
    assert rig.apply(config, ipv4="").status_code == 200
    assert _families(rig)["ngt0"] == {"ip", "ipv6"}
    assert not dropped


def test_device_apply_keeps_the_isis_label_of_a_dhcp_client(rig, quiet_host, monkeypatch):
    dhcp = {"mode": "client", "ipv4_enabled": True}
    _dhcp_client(rig, monkeypatch, dhcp_config=dhcp)
    with _hold_apply_thread([]):
        assert _device_apply(rig, protocols=["DHCP", "BGP", "IS-IS"], ipv4="",
                             dhcp_config=dhcp).status_code == 200
    assert sorted(rig.row()["protocols"]) == ["DHCP", "IS-IS"]


def _dhcp_switched(rig, monkeypatch, to_client):
    """The device has a new container; the former one still runs IS-IS."""
    import docker.errors
    container = _dhcp_client(rig, monkeypatch)
    former = FakeFrr()
    if not to_client:
        rig.db.update_device(DEVICE_ID, {"dhcp_mode": "", "dhcp_config": {}, "ipv4_address": "10.77.0.1"})
        container.name = f"ostg-frr-{DEVICE_ID}"
    other = MagicMock(status="running")
    other.name = f"{'ostg' if to_client else 'dhcp'}-frr-{DEVICE_ID}"
    other.exec_run.side_effect = former.exec_run
    former.session(f"configure terminal\n{ROUTER}\nnet {NET}\nexit\ninterface ngt0\n"
                   "ip address 10.77.0.1/30\nip router isis CORE\nexit\nend")
    former.static_blocks = [[f"router ospf vrf {VRF}", " ospf router-id 192.255.0.11"]]

    def _get(name):
        for known in (container, other):
            if known.name == name:
                return known
        raise docker.errors.NotFound(name)

    rig.mgr.client.containers.get.side_effect = _get
    return former, other


@pytest.mark.parametrize("to_client", [True, False], ids=["to-dhcp", "to-static"])
@pytest.mark.parametrize("how", ["apply", "start", "device-start", "stop", "cleanup", "remove_marked"])
def test_dhcp_switched_leaves_no_isis_in_the_former_container(rig, quiet_host, monkeypatch, how, to_client):
    """It stayed up there with the same NET, and Delete never got to it."""
    former, _other = _dhcp_switched(rig, monkeypatch, to_client)
    rig.db.update_device(DEVICE_ID, {"isis_config": _server_config()})
    with patch("time.sleep"):
        resp = (_device_start(rig) if how == "device-start" else rig.apply(_client_config()) if how == "apply"
                else rig.toggle(how) if how in ("start", "stop") else getattr(rig, how)())
    assert resp.status_code == 200, resp.get_json()
    former.assert_no_isis()
    assert former.static_blocks and former.interfaces["interface ngt0"]["addr"]
    assert "isis" not in former.saved
    if how in ("apply", "start", "device-start"):
        assert ROUTER in rig.frr.routers
    else:
        rig.frr.assert_no_isis()


def test_isis_left_in_the_former_container_fails_the_delete(rig, quiet_host, monkeypatch):
    former, other = _dhcp_switched(rig, monkeypatch, True)
    rig.db.update_device(DEVICE_ID, {"isis_config": _server_config()})
    former.reject[f"no {ROUTER}"] = "% Unknown command: no router"
    rig.configure()                             # that one does not stop it
    assert ROUTER in rig.frr.routers
    resp = rig.cleanup()
    assert resp.status_code == 500 and other.name in resp.get_json()["error"]
    rig.frr.assert_no_isis()                    # the one in use was stopped all the same
    assert rig.row()["isis_config"]["area_id"] == NET
    other.status = "exited"
    assert rig.cleanup().status_code == 200


def _protocol_errors(resp):
    """Device Start still answers 200: older clients read nothing else."""
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["status"] == "started"
    return resp.get_json()["details"].get("protocol_errors")


@pytest.mark.parametrize("dhcp_config", [{"mode": "client"}, {"ipv4_enabled": True}, {}],
                         ids=["mode-in-config", "mode-in-column", "no-config"])
@pytest.mark.parametrize("status", ["running", "exited"])
def test_device_start_restores_a_stopped_isis_on_a_dhcp_client(
        rig, quiet_host, monkeypatch, status, dhcp_config):
    _dhcp_client(rig, monkeypatch, dhcp_config=dhcp_config, bgp_config=_bgp_config(),
                 ospf_config={"area_id": "0.0.0.0"})
    rig.configure()
    assert rig.toggle("stop").status_code == 200
    rig.frr.assert_no_isis()
    if status != "running":
        _stop_container(rig, status)
    with patch("time.sleep"), \
         patch("utils.bgp.configure_bgp_for_device") as bgp, \
         patch("utils.ospf.configure_ospf_neighbor", return_value=True) as ospf:
        assert _protocol_errors(_device_start(rig, "OSPF")) is None
    assert rig.frr.isis_ifaces() == {"ngt0", "lo"} and ROUTER in rig.frr.routers
    assert rig.row()["isis_running"]
    assert not bgp.called  # no BGP on a DHCP client, and that is no error
    assert [call.args[0] for call in ospf.call_args_list] == [DEVICE_ID]


@pytest.mark.parametrize("dhcp_config", [None, {"mode": "client"}, {}],
                         ids=["static", "mode-in-config", "mode-in-column"])
def test_device_start_creates_the_container_and_restores_isis(rig, quiet_host, monkeypatch, dhcp_config):
    import docker.errors
    if dhcp_config is None:
        rig.add_device()
    else:
        _dhcp_client(rig, monkeypatch, dhcp_config=dhcp_config, bgp_config=_bgp_config())
    rig.configure()
    assert rig.toggle("stop").status_code == 200
    found = rig.mgr.client.containers.get.side_effect
    rig.mgr.client.containers.get.side_effect = docker.errors.NotFound("gone")

    def _create(device_id, _config):
        rig.mgr.client.containers.get.side_effect = found
        return rig.mgr._get_container_name(device_id)

    with patch("time.sleep"), patch("utils.bgp.configure_bgp_for_device") as bgp:
        # Docker refuses: the device starts, IS-IS does not.
        rig.mgr.start_frr_container.return_value = None
        assert _protocol_errors(_device_start(rig)) == {
            "IS-IS": "the FRR container could not be created"}
        rig.frr.assert_no_isis()
        rig.mgr.start_frr_container.side_effect = _create
        assert _protocol_errors(_device_start(rig)) is None
    assert ROUTER in rig.frr.routers and not bgp.called


def _slow_isisd(container, seconds):
    """start-frr.sh starts isisd last, seconds after the container.
    Until then a show fails, but vtysh exits 0 after a whole session.
    Returns the clock and the time.sleep that drives it."""
    clock = {"now": 0, "isisd_up": 0}
    start, run = container.start.side_effect, container.exec_run.side_effect

    def _start():
        start()
        clock["isisd_up"] = clock["now"] + seconds

    def _exec(cmd, *_a, **_kw):
        if clock["now"] < clock["isisd_up"] and re.search("(show|router) isis", str(cmd)):
            return _ExecResult(0 if "EOF" in str(cmd) else 1, b"isisd is not running")
        return run(cmd)

    container.start.side_effect = _start
    container.exec_run.side_effect = _exec
    return clock, lambda s: clock.update(now=clock["now"] + s)


@pytest.mark.parametrize("dhcp_client", [False, True])
def test_device_start_waits_for_isisd_of_a_stopped_device(rig, quiet_host, monkeypatch, dhcp_client):
    """Live, FRR 8.5.2: isisd was up 10.7 s after `docker start`, and
    Device Start gave up after 9.7 s when IS-IS is the only protocol."""
    if dhcp_client:
        _dhcp_client(rig, monkeypatch)
    else:
        rig.add_device()
    rig.configure()
    _clock, sleep = _slow_isisd(_stop_container(rig), 12)
    with patch("time.sleep", side_effect=sleep):
        assert _protocol_errors(_device_start(rig)) is None
    assert ROUTER in rig.frr.routers


def test_device_start_does_not_wait_forever_for_isisd(rig, quiet_host):
    """The client gives a Device Start 30 s."""
    rig.add_device()
    rig.configure()
    clock, sleep = _slow_isisd(_stop_container(rig), 999)
    with patch("time.sleep", side_effect=sleep):
        assert _protocol_errors(_device_start(rig)) == {"IS-IS": "isisd is not running"}
    assert clock["now"] < 20


# The wait does not hold the lock, so another request can get in. It is
# newer than the config that waits.


def _metrics(rig):
    """In FRR ("" without IS-IS) and in the row."""
    iface = rig.frr.interfaces.get("interface ngt0") or {}
    return (iface.get("isis") or {"leaves": {}})["leaves"].get("metric", ""), rig.row()["isis_config"]["metric"]


def _at(clock, sleep, when, request):
    """A time.sleep during which `request` comes in, once it is `when`."""
    answers = []

    def _sleep(seconds):
        sleep(seconds)
        if clock["now"] >= when and not answers:
            answers.append(None)    # the request may sleep, too
            answers[0] = request()
    return _sleep, answers


def _wait_for_isisd_and(rig, waiting, when, request, isisd_up=8):
    """Device Start (of a stopped / a missing container) or Device Apply
    waits for isisd with metric 10, since 5 / 3 / 1. Returns the answer
    to `request`."""
    import docker.errors
    rig.add_device(protocols=["BGP", "IS-IS"], ipv6_address="2001:db8::1")
    rig.configure()
    clock, sleep = _slow_isisd(_stop_container(rig), isisd_up)
    sleep, answers = _at(clock, sleep, when, request)
    container = rig.mgr.client.containers.get.return_value
    if waiting == "device-apply":
        container.start()
        _device_apply_held(rig)(sleep)
    else:
        if waiting == "device-start-new":
            def _create(device_id, _config):
                container.start()
                rig.mgr.client.containers.get.side_effect = None
                return f"ostg-frr-{device_id}"
            rig.mgr.client.containers.get.side_effect = docker.errors.NotFound("gone")
            rig.mgr.start_frr_container.side_effect = _create
        with patch("time.sleep", side_effect=sleep):
            assert _protocol_errors(_device_start(rig)) is None
    assert len(answers) == 1
    return answers[0]


WAITING = pytest.mark.parametrize("waiting", ["device-start", "device-start-new", "device-apply"])


@WAITING
@pytest.mark.parametrize("when", [6, 8], ids=["isisd-down", "isisd-up"])
@pytest.mark.parametrize("request_, status, left", [
    (lambda rig: rig.apply(_client_config(metric="77")), 200, ("77", "77")),
    (lambda rig: rig.toggle("stop"), 200, ("", "10")),
    (lambda rig: rig.toggle("start", _client_config(metric="77")), 200, ("77", "10")),
    (lambda rig: rig.apply(_client_config(metric="77", ipv4_enabled=False)), 500, ("", "77")),
], ids=["apply", "stop", "start", "apply-without-family"])
def test_isis_changed_while_an_older_config_waits_for_isisd(rig, quiet_host, waiting, when, request_, status, left):
    """It answered 200, and seconds later the old config was back. A Start
    stores no config; Device Apply does, and has to run what it stores."""
    if waiting == "device-apply" and left == ("77", "10"):
        left = ("10", "10")
    resp = _wait_for_isisd_and(rig, waiting, when, lambda: request_(rig))
    assert resp.status_code == status, resp.get_json()
    assert _metrics(rig) == left


@WAITING
def test_failed_request_does_not_stop_a_waiting_config(rig, quiet_host, waiting):
    """Start used to answer 200 while isisd was down."""
    resp = _wait_for_isisd_and(rig, waiting, 5, lambda: rig.toggle("start", _client_config(metric="77")), isisd_up=11)
    assert resp.status_code == 500
    assert resp.get_json()["error"] == "Failed to start ISIS: isisd is not running"
    assert _metrics(rig) == ("10", "10")


def test_start_without_isisd_fails_in_time(rig):
    """The client gives a Start 10 s."""
    rig.add_device()
    clock, sleep = _slow_isisd(rig.mgr.client.containers.get.return_value, 0)
    clock["isisd_up"] = 999
    with patch("time.sleep", side_effect=sleep):
        assert rig.toggle("start").status_code == 500
    assert clock["now"] < 8
    assert not rig.row()["isis_running"]


def test_isis_applied_before_isisd_of_a_starting_device_is_up(rig, quiet_host):
    """Apply gave up after 4 s; it used to queue behind Device Start."""
    resp = _wait_for_isisd_and(rig, "device-start", 5, lambda: rig.apply(_client_config(metric="77")), isisd_up=11)
    assert resp.status_code == 200, resp.get_json()
    assert _metrics(rig) == ("77", "77")


def test_isis_applied_to_a_stopped_device(rig):
    rig.add_device()
    rig.configure()
    _clock, sleep = _slow_isisd(_stop_container(rig), 12)
    with patch("time.sleep", side_effect=sleep):
        resp = rig.apply(_client_config(metric="77"))
    assert resp.status_code == 200, resp.get_json()
    assert _metrics(rig) == ("77", "77")


def test_isis_applied_without_isisd_fails_in_time(rig):
    """The client gives an Apply 30 s."""
    rig.add_device()
    clock, sleep = _slow_isisd(_stop_container(rig), 999)
    with patch("time.sleep", side_effect=sleep):
        resp = rig.apply(_client_config())
    assert resp.status_code == 500
    assert "isisd is not running" in resp.get_json()["error"]
    assert clock["now"] < 20


@pytest.mark.parametrize("waiting", ["apply", "start"])
@pytest.mark.parametrize("later", ["stop", "apply"])
def test_later_isis_request_beats_a_waiting_apply_or_start(rig, waiting, later):
    """Both wait for isisd without the lock. They used to run last, over
    the Stop or Apply that was sent after them, and answered 200."""
    rig.add_device()
    rig.configure()
    clock, sleep = _slow_isisd(rig.mgr.client.containers.get.return_value, 0)
    clock["isisd_up"] = 3
    sleep, answers = _at(clock, sleep, 3, lambda: rig.toggle("stop") if later == "stop"
                         else rig.apply(_client_config(metric="77")))
    with patch("time.sleep", side_effect=sleep):
        resp = (rig.apply(_client_config(metric="20")) if waiting == "apply"
                else rig.toggle("start", _client_config(metric="20")))
    assert answers[0].status_code == 200, answers[0].get_json()
    assert resp.status_code == 409, resp.get_json()
    assert "later IS-IS request" in resp.get_json()["error"]
    if later == "apply":
        assert _metrics(rig) == ("77", "77")
    else:   # an Apply still leaves its config for the next Start
        assert _metrics(rig) == ("", "20" if waiting == "apply" else "10")
        rig.frr.assert_no_isis()
        _assert_db_stopped(rig)


def test_later_start_beats_a_stop_that_waited(rig, monkeypatch):
    """For the lock, or for the row."""
    rig.add_device()
    rig.configure()
    real, answers = rig.db.get_device, []

    def _get(device_id, *a, **k):
        if sys._getframe(1).f_code.co_name == "stop_isis" and not answers:
            answers.append(rig.toggle("start").status_code)
        return real(device_id, *a, **k)

    monkeypatch.setattr(rig.db, "get_device", _get)
    resp = rig.toggle("stop")
    assert answers == [200]
    assert resp.status_code == 409 and "later IS-IS request" in resp.get_json()["error"]
    assert ROUTER in rig.frr.routers and rig.row()["isis_running"]


def test_older_apply_does_not_undo_the_route_pools_of_a_later_one(rig):
    rig.add_device()
    _attach_pools(rig)
    clock, sleep = _slow_isisd(rig.mgr.client.containers.get.return_value, 0)
    clock["isisd_up"] = 3
    sleep, answers = _at(clock, sleep, 3, lambda: rig.apply(_client_config(route_pools={"IPv4": ["P2"]})))
    with patch("time.sleep", side_effect=sleep):
        assert rig.apply(_client_config(route_pools={"IPv4": ["P1"]})).status_code == 409
    assert answers[0].status_code == 200
    assert rig.db.get_device_route_pools(DEVICE_ID) == {**OTHER_POOLS, f"{NET}:IPv4": ["P2"]}
    assert rig.row()["isis_config"]["route_pools"] == {"IPv4": ["P2"]}


def test_failed_apply_keeps_the_attached_route_pools(rig):
    rig.add_device()
    _attach_pools(rig, **{f"{NET}:IPv4": ["P1"]})
    rig.frr.reject[f"net {NET}"] = "% Invalid NET"
    assert rig.apply(_client_config(route_pools={"IPv4": ["P2"]})).status_code == 500
    assert rig.db.get_device_route_pools(DEVICE_ID) == {**OTHER_POOLS, f"{NET}:IPv4": ["P1"]}


@pytest.mark.parametrize("request_, left", [
    (lambda rig: rig.toggle("stop"), ("", "10")),
    (lambda rig: rig.toggle("start", _client_config(metric="77")), ("10", "10")),
], ids=["stop", "start"])
def test_isis_request_before_device_apply_writes_the_row(rig, quiet_host, monkeypatch, request_, left):
    """A Stop in the first seconds of Device Apply was overwritten."""
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    from utils import isis
    real, answers = isis.drop_unticked_isis, []

    def _meanwhile(*args, **kwargs):
        answers.append(request_(rig).status_code)
        return real(*args, **kwargs)

    monkeypatch.setattr(isis, "drop_unticked_isis", _meanwhile)
    _device_apply_held(rig)()
    assert answers == [200]
    assert _metrics(rig) == left


def test_apply_sent_before_device_start_has_the_newer_config(rig, quiet_host):
    """Device Start brings no config, it reads the row's; the Apply may
    store a new one between that and FRR."""
    rig.add_device(protocols=["BGP", "IS-IS"], bgp_config=_bgp_config())
    rig.configure()
    clock, sleep = _slow_isisd(rig.mgr.client.containers.get.return_value, 0)
    clock["isisd_up"] = 3
    started, answers = [], []
    row_read, applied = threading.Event(), threading.Event()

    def _during_bgp(*_a, **_k):     # Device Start has read the row by now
        clock["now"] = 3
        row_read.set()
        applied.wait(5)

    def _sleep(seconds):    # the Apply waits for isisd
        if threading.current_thread() is apply and not started:
            started.append(threading.Thread(target=lambda: started.append(_device_start(rig)), daemon=True))
            started[0].start()
            row_read.wait(5)

    def _apply():
        answers.append(rig.apply(_client_config(metric="77")).status_code)
        applied.set()

    apply = threading.Thread(target=_apply, daemon=True)
    with patch("utils.bgp.configure_bgp_for_device", side_effect=_during_bgp), \
         patch("time.sleep", side_effect=_sleep):
        apply.start()
        apply.join(20)
        started[0].join(20)
    assert answers == [200] and started[1].status_code == 200
    assert _metrics(rig) == ("77", "77")


@pytest.mark.parametrize("newer_first", [False, True])
def test_newer_device_apply_wins(rig, quiet_host, newer_first):
    """Both answered; their threads run in any order."""
    rig.add_device(protocols=["BGP", "IS-IS"])
    older = _device_apply_held(rig)
    newer = _device_apply_held(rig, isis_config=_client_config("ngt0", metric="77"))
    for run in (newer, older) if newer_first else (older, newer):
        run()
    assert _metrics(rig) == ("77", "77")


# `read`: the row is read once at the start, then before each write
@pytest.mark.parametrize("read", [1, 2, 3])
def test_isis_applied_before_device_apply_writes_the_row(rig, quiet_host, monkeypatch, read):
    """It came in later than Device Apply, so it stays."""
    rig.add_device(protocols=["BGP", "IS-IS"])
    real, seen, answers, thread = rig.db.get_device, [], [], threading.Thread

    def _get(device_id, *a, **k):
        row = real(device_id, *a, **k)
        if sys._getframe(1).f_code.co_name == "apply_device":
            seen.append(1)
            if len(seen) == read:
                with patch.object(threading, "Thread", thread):  # _device_apply_held holds them back
                    answers.append(rig.apply(_client_config(metric="77")).status_code)
        return row

    monkeypatch.setattr(rig.db, "get_device", _get)
    _device_apply_held(rig)()
    assert answers == [200]
    assert _metrics(rig) == ("77", "77")


def test_configure_does_not_wait_for_a_running_isisd(rig):
    """`show isis` is no complete command: isisd never looked ready."""
    rig.add_device()
    with patch("time.sleep") as sleep:
        rig.configure()
    assert not sleep.called


def test_device_start_names_a_protocol_it_could_not_restore(rig, quiet_host):
    rig.add_device(protocols=["BGP", "IS-IS"])
    rig.configure()
    assert rig.toggle("stop").status_code == 200
    rig.frr.reject[f"net {NET}"] = "% Invalid NET"
    assert _protocol_errors(_device_start(rig)) == {"IS-IS": "% Invalid NET"}
    rig.frr.reject.clear()
    assert _protocol_errors(_device_start(rig)) is None
    with patch.object(rig.srv, "_configure_routing_protocols", side_effect=RuntimeError("x")), \
         patch("time.sleep"):
        assert _protocol_errors(_device_start(rig)) == {"IS-IS": "x"}


@pytest.mark.parametrize("bgp, ospf, errors", [
    (True, True, None),
    (False, True, {"BGP": "see the server log"}),
    (True, False, {"OSPF": "see the server log"}),
    (RuntimeError("bgpd is not running"), False, {"BGP": "bgpd is not running", "OSPF": "see the server log"}),
])
@pytest.mark.parametrize("container", ["found", "created"])
def test_device_start_names_bgp_and_ospf_too(rig, quiet_host, container, bgp, ospf, errors):
    """Both answer False when FRR refuses; it was taken for a success."""
    import docker.errors
    from utils.ospf import pop_ospf_error
    pop_ospf_error()        # of an earlier test: the real function does it, not the one below
    rig.add_device(bgp_config=_bgp_config(), ospf_config={"area_id": "0.0.0.0"})
    rig.configure()
    if container == "created":
        rig.mgr.client.containers.get.side_effect = docker.errors.NotFound("gone")

        def _create(device_id, _config):
            rig.mgr.client.containers.get.side_effect = None
            return f"ostg-frr-{device_id}"
        rig.mgr.start_frr_container.side_effect = _create
    with patch("time.sleep"), \
         patch("utils.bgp.configure_bgp_for_device", side_effect=[bgp]), \
         patch("utils.ospf.configure_ospf_neighbor", side_effect=[ospf]):
        assert _protocol_errors(_device_start(rig, "OSPF")) == errors
    assert ROUTER in rig.frr.routers


def test_pending_removal_is_not_a_protocol_to_restore(rig, quiet_host):
    """Device Apply stores the marker of a deleted BGP or OSPF."""
    marker = {"_marked_for_removal": True}
    rig.add_device(protocols=["BGP", "OSPF"], bgp_config=marker, ospf_config=marker)
    with patch("time.sleep"), \
         patch("utils.bgp.configure_bgp_for_device", return_value=False), \
         patch("utils.ospf.configure_ospf_neighbor", return_value=False):
        assert _protocol_errors(_device_start(rig)) is None


@pytest.mark.parametrize("isis_config", [{}, {"_marked_for_removal": True}],
                         ids=["ticked-only", "deleted-on-an-older-server"])
def test_device_start_without_isis_reports_nothing(rig, quiet_host, isis_config):
    rig.add_device(protocols=["IS-IS"], isis_config=isis_config)
    assert _protocol_errors(_device_start(rig)) is None
    rig.frr.assert_no_isis()


@pytest.mark.parametrize("fails", [False, True], ids=["skipped", "failed-before"])
def test_isis_deleted_during_device_start_is_no_error(rig, quiet_host, fails):
    from utils import isis
    rig.add_device(protocols=["BGP", "IS-IS"], bgp_config=_bgp_config())
    rig.configure()
    real = isis.configure_isis_neighbor

    def _configure(*args, **kwargs):
        if fails:
            assert rig.cleanup().status_code == 200
            return False
        return real(*args, **kwargs)

    with patch("utils.bgp.configure_bgp_for_device", side_effect=lambda *_a, **_k:
               fails or rig.cleanup()), \
         patch("utils.isis.configure_isis_neighbor", side_effect=_configure):
        assert _protocol_errors(_device_start(rig)) is None
    rig.frr.assert_no_isis()


@pytest.mark.parametrize("client_now", [True, False], ids=["dhcp-client", "static-again"])
def test_server_start_corrects_the_isis_status_of_a_dhcp_client(rig, monkeypatch, client_now):
    """The one check at server start; the loop skips a stopped device.
    A dhcp-frr container of a device that is static again is ignored."""
    from utils import frr_docker, isis_monitor
    container = _dhcp_client(rig, monkeypatch)
    if not client_now:
        rig.db.update_device(DEVICE_ID, {"dhcp_mode": "", "dhcp_config": {}})
    container.status = "exited"
    rig.db.update_device(DEVICE_ID, {
        "status": "Stopped", "isis_running": True, "isis_established": True, "isis_state": "Up"})
    rig.mgr.client.containers.list.return_value = [container]
    monkeypatch.setattr(frr_docker, "frr_manager", rig.mgr)
    monitor = isis_monitor.ISISMonitor.__new__(isis_monitor.ISISMonitor)
    monitor.device_db = rig.db
    monitor.check_existing_containers()
    assert rig.row()["isis_state"] == ("Down" if client_now else "Up")


# ─── The shared normaliser ───────────────────────────────────────────


@pytest.mark.parametrize("raw,want", [
    ("ngt0", "ngt0"), ("TG 0 - ngt0", "ngt0"), ("TG 0 - Port: ens4np0", "ens4np0"),
    ("Port: x1", "x1"), ("- ens4np0", "ens4np0"), (" - ens4np0", "ens4np0"),
    ('"TG 1 - ens2f0np0",', "ens2f0np0"), ("vlan20", "vlan20"),
    ("vlan20@ens4np0", "vlan20"), ("ens4np0.100", "ens4np0.100"),
    ("TG 0", ""), ("", ""), (None, ""), ("Port:", ""), ("vlan0", ""),
    ("a" * 16, ""), ("a" * 15, "a" * 15), ("e;rm", ""), ("e$x", ""), ("e/x", ""),
    ("e'x", ""), ("..", ""),
])
def test_normalize_isis_interface(raw, want):
    from utils.isis import normalize_isis_interface
    assert normalize_isis_interface(raw) == want
