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

The fake container below models the FRR rules those bugs depend on, so
the tests assert the resulting FRR state, not the command strings.
"""
from __future__ import annotations

import copy
import os
import re
import subprocess
import sys
import tempfile
import threading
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
            # vrf-lite backend: the name alone identifies the interface.
            self._cur = next(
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
        if w[0] == "is-type":
            self.routers[self._cur]["is-type"] = w[1]
            return True, ""
        if w[0] == "net":
            if w[1] not in self.routers[self._cur]["net"]:
                self.routers[self._cur]["net"].append(w[1])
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

    def configure(self, **cfg):
        from utils import isis
        row = self.row()
        config = _server_config(**cfg)
        assert isis.configure_isis_neighbor(
            DEVICE_ID, config, DEVICE_NAME,
            ipv4=row["ipv4_address"], ipv6=row["ipv6_address"]) is True
        # Lines other features own; IS-IS stop must keep them.
        self.frr.interfaces["interface ngt0"]["extra"] = [
            "description Uplink-interface", "ip ospf area 0.0.0.0",
        ] if "interface ngt0" in self.frr.interfaces else []
        self.frr.static_blocks = [
            [f"router bgp 65001 vrf {VRF}", " neighbor 10.77.0.2 remote-as 65002"],
            [f"router ospf vrf {VRF}", " ospf router-id 192.255.0.11"],
        ]

    def post(self, path, body):
        with self.srv.app.test_client() as client:
            return client.post(path, json=body)

    # The three requests the client really sends.

    def toggle(self, action, isis_config=None, **over):
        """Start/Stop button: widgets/devices_tab.py builds this dict;
        top-level ``interface`` is normalised, isis_config is not."""
        body = {
            "device_id": DEVICE_ID, "device_name": DEVICE_NAME,
            "interface": "ngt0", "mac": "00:11:22:33:44:55", "vlan": "0",
            "ipv4": "10.77.0.1", "ipv6": "", "protocols": ["IS-IS"],
            "ipv4_mask": "30", "ipv6_mask": "64",
            "isis_config": _client_config() if isis_config is None else isis_config,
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


@pytest.fixture
def rig(tmp_path, monkeypatch):
    import run_tgen_server as srv
    from utils.device_database import DeviceDatabase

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
        assert "docker exec" in text, f"unexpected host command: {cmd!r}"
        res = frr.exec_run(text)
        return subprocess.CompletedProcess(cmd, 0, res.output.decode(), "")

    monkeypatch.setattr(subprocess, "run", _host_run)
    with patch.object(srv, "device_db", db), \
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
