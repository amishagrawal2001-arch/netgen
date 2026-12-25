"""v0.5.428: the IS-IS System ID never reached FRR, and default devices
got duplicate NETs.

Pre-fix:
  * utils/isis.py validated ``area_id`` as the full NET and emitted only
    ``net {area_id}``; ``system_id`` went to the DB only. A short area
    (``49.0001``) was rejected with "NET too short ..." -- but the
    /api/device/isis/configure caller only saw a bare 500 "Failed to
    configure ISIS"; the reason was in the server log.
  * widgets/add_device_dialog.py padded a short area with a FIXED
    ``.0000.0000.0001.00``, ignoring the System ID field, so every
    device created with defaults got the same NET (LSDB collisions,
    back-to-back adjacencies never form).
  * System ID edits (IS-IS table, Add/Edit IS-IS dialog) never changed
    the NET that is sent to the server, so they never reached FRR.

Hard constraint locked in here: a config whose area_id already holds a
valid full NET keeps that NET unless the user explicitly changed the
System ID.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

os.environ.setdefault(
    "NETGEN_DB_PATH",
    str(Path(tempfile.gettempdir()) / f"netgen_v05428_isis_net_{os.getpid()}.db"),
)


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication(sys.argv)


# ─── Server: utils/isis.py configure / start ─────────────────────────


class _ExecResult:
    def __init__(self, exit_code=0, output=b""):
        self.exit_code = exit_code
        self.output = output


def _isis_server_mocks(device_row=None):
    """Patch Docker + DB + VRF probe for configure/start_isis_neighbor.

    Returns (patchers, exec_cmds, db_updates)."""
    exec_cmds = []
    db_updates = []

    container = MagicMock()
    container.status = "running"

    def _exec_run(cmd, *a, **kw):
        exec_cmds.append(cmd)
        return _ExecResult(0, b"")

    container.exec_run.side_effect = _exec_run

    mgr = MagicMock()
    mgr._get_container_name.side_effect = (
        lambda device_id, device_name=None, dhcp_mode=None: f"ostg-frr-{device_id}"
    )
    mgr.client.containers.get.return_value = container

    db = MagicMock()
    db.get_device.return_value = device_row or {
        "device_id": "dev-1", "interface": "ens4np0", "vlan": "0",
        "ipv4_address": "10.0.0.1", "ipv6_address": "",
    }
    db.update_device.side_effect = lambda did, data: db_updates.append(data)

    patchers = [
        patch("utils.frr_docker.FRRDockerManager", return_value=mgr),
        patch("utils.device_database.DeviceDatabase", return_value=db),
        patch("utils.isis._isis_vrf_suffix", return_value=""),
    ]
    return patchers, exec_cmds, db_updates


def _vtysh_heredoc(exec_cmds):
    for cmd in exec_cmds:
        if isinstance(cmd, list) and cmd[:2] == ["bash", "-c"]:
            return cmd[2]
    raise AssertionError(f"no vtysh here-doc executed: {exec_cmds!r}")


def _run_with(patchers, fn, *args, **kwargs):
    for p in patchers:
        p.start()
    try:
        return fn(*args, **kwargs)
    finally:
        for p in reversed(patchers):
            p.stop()


def test_configure_builds_net_from_short_area_and_system_id():
    from utils import isis

    patchers, exec_cmds, db_updates = _isis_server_mocks()
    ok = _run_with(
        patchers, isis.configure_isis_neighbor,
        "dev-1",
        {"area_id": "49.0001", "system_id": "1921.6800.1001",
         "interface": "ens4np0", "level": "Level-2"},
        "d1", ipv4="10.0.0.1", ipv6="",
    )
    assert ok is True
    heredoc = _vtysh_heredoc(exec_cmds)
    assert "\nnet 49.0001.1921.6800.1001.00\n" in heredoc
    # DB keeps system_id, consistent with the NET actually used.
    final = db_updates[-1]
    assert final["isis_net"] == "49.0001.1921.6800.1001.00"
    assert final["isis_system_id"] == "1921.6800.1001"
    assert final["isis_config"]["area_id"] == "49.0001.1921.6800.1001.00"
    assert final["isis_config"]["system_id"] == "1921.6800.1001"


def test_configure_full_net_used_as_is_and_db_system_id_matches_it():
    """A valid full NET is never rewritten (even if system_id
    disagrees); the stored system_id follows the NET FRR runs."""
    from utils import isis

    patchers, exec_cmds, db_updates = _isis_server_mocks()
    ok = _run_with(
        patchers, isis.configure_isis_neighbor,
        "dev-1",
        {"area_id": "49.0001.0000.0000.0002.00", "system_id": "1921.6800.1001",
         "interface": "ens4np0"},
        "d1", ipv4="10.0.0.1", ipv6="",
    )
    assert ok is True
    heredoc = _vtysh_heredoc(exec_cmds)
    assert "\nnet 49.0001.0000.0000.0002.00\n" in heredoc
    assert "1921.6800.1001" not in heredoc
    final = db_updates[-1]
    assert final["isis_net"] == "49.0001.0000.0000.0002.00"
    assert final["isis_system_id"] == "0000.0000.0002"
    assert final["isis_config"]["system_id"] == "0000.0000.0002"


def test_configure_short_area_without_system_id_fails_closed():
    from utils import isis

    patchers, exec_cmds, _ = _isis_server_mocks()
    ok = _run_with(
        patchers, isis.configure_isis_neighbor,
        "dev-1", {"area_id": "49.0001", "interface": "ens4np0"}, "d1",
        ipv4="10.0.0.1",
    )
    assert ok is False
    assert exec_cmds == []  # never touched the container


def test_start_builds_net_from_short_area_and_system_id():
    from utils import isis

    patchers, exec_cmds, _ = _isis_server_mocks(device_row={
        "device_id": "dev-1", "vlan": "0", "ipv4_address": "10.0.0.1",
        "ipv6_address": "",
    })
    ok = _run_with(
        patchers, isis.start_isis_neighbor,
        "dev-1", "d1", None,
        {"area_id": "49.0001", "system_id": "1921.6800.1001",
         "interface": "ens4np0"},
    )
    assert ok is True
    assert "\nnet 49.0001.1921.6800.1001.00\n" in _vtysh_heredoc(exec_cmds)


def test_resolve_isis_net_rules():
    from utils.isis import _resolve_isis_net, IsisNetError

    # Short area + valid system id → composed NET.
    assert _resolve_isis_net("49.0001", device_id="d",
                             system_id="1921.6800.1001") == "49.0001.1921.6800.1001.00"
    # Valid full NET → as-is, system_id ignored.
    assert _resolve_isis_net("49.0001.0000.0000.0007.00", device_id="d",
                             system_id="1921.6800.1001") == "49.0001.0000.0000.0007.00"
    # Short area, missing / invalid system id → explicit reason.
    for bad in (None, "", "0000.0000", "zzzz.0000.0001"):
        with pytest.raises(IsisNetError) as exc:
            _resolve_isis_net("49.0001", device_id="d", system_id=bad)
        assert "NET too short" in str(exc.value)
        assert "System ID" in str(exc.value)


# ─── Server: /api/device/isis/configure ──────────────────────────────


def _route_frr_manager():
    mgr = MagicMock()
    mgr._get_container_name.side_effect = (
        lambda device_id, device_name=None, dhcp_mode=None: f"ostg-frr-{device_id}"
    )
    container = MagicMock()
    container.status = "running"
    mgr.client.containers.get.return_value = container
    return mgr


def test_configure_route_short_area_without_system_id_is_400_with_reason():
    import run_tgen_server as srv

    with patch.object(srv, "device_db") as db, \
         patch.object(srv, "isis_monitor"), \
         patch.object(srv, "cleanup_isis_route_advertisement"), \
         patch.object(srv, "configure_isis_route_advertisement"), \
         patch("utils.frr_docker.FRRDockerManager", return_value=_route_frr_manager()):
        db.get_device.return_value = {"device_id": "dev-1"}
        with srv.app.test_client() as client:
            resp = client.post("/api/device/isis/configure", json={
                "device_id": "dev-1", "device_name": "d1",
                "isis_config": {"area_id": "49.0001", "interface": "ens4np0"},
            })

    assert resp.status_code == 400, resp.get_data(as_text=True)
    err = resp.get_json()["error"]
    assert "NET too short" in err
    assert "System ID" in err


def test_configure_route_composes_net_and_keeps_db_consistent():
    import run_tgen_server as srv

    seen = {}

    def _fake_configure(device_id, isis_config, device_name=None, ipv4=None, ipv6=None, removals=None, request=None):
        seen["isis_config"] = dict(isis_config)
        return True

    with patch.object(srv, "device_db") as db, \
         patch.object(srv, "isis_monitor"), \
         patch.object(srv, "cleanup_isis_route_advertisement"), \
         patch.object(srv, "configure_isis_route_advertisement"), \
         patch("utils.frr_docker.FRRDockerManager", return_value=_route_frr_manager()), \
         patch("utils.isis.configure_isis_neighbor", side_effect=_fake_configure):
        db.get_device.return_value = {"device_id": "dev-1", "isis_config": {}}
        db.get_all_route_pools.return_value = []
        with srv.app.test_client() as client:
            resp = client.post("/api/device/isis/configure", json={
                "device_id": "dev-1", "device_name": "d1",
                "isis_config": {"area_id": "49.0001", "system_id": "1921.6800.1001",
                                "interface": "ens4np0"},
            })

    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert seen["isis_config"]["area_id"] == "49.0001.1921.6800.1001.00"
    assert seen["isis_config"]["system_id"] == "1921.6800.1001"
    saved = [c.args[1]["isis_config"] for c in db.update_device.call_args_list
             if "isis_config" in c.args[1]]
    assert saved and saved[-1]["area_id"] == "49.0001.1921.6800.1001.00"
    assert saved[-1]["system_id"] == "1921.6800.1001"


def test_configure_route_full_net_untouched():
    import run_tgen_server as srv

    seen = {}

    def _fake_configure(device_id, isis_config, device_name=None, ipv4=None, ipv6=None, removals=None, request=None):
        seen["isis_config"] = dict(isis_config)
        return True

    with patch.object(srv, "device_db") as db, \
         patch.object(srv, "isis_monitor"), \
         patch.object(srv, "cleanup_isis_route_advertisement"), \
         patch.object(srv, "configure_isis_route_advertisement"), \
         patch("utils.frr_docker.FRRDockerManager", return_value=_route_frr_manager()), \
         patch("utils.isis.configure_isis_neighbor", side_effect=_fake_configure):
        db.get_device.return_value = {"device_id": "dev-1", "isis_config": {}}
        db.get_all_route_pools.return_value = []
        with srv.app.test_client() as client:
            resp = client.post("/api/device/isis/configure", json={
                "device_id": "dev-1", "device_name": "d1",
                "isis_config": {"area_id": "49.0001.0000.0000.0001.00",
                                "system_id": "1921.6800.1001",
                                "interface": "ens4np0"},
            })

    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert seen["isis_config"]["area_id"] == "49.0001.0000.0000.0001.00"
    assert seen["isis_config"]["system_id"] == "0000.0000.0001"


# ─── Client: Add Device dialog ───────────────────────────────────────


_ISIS_IDX = 32  # position of isis_config in AddDeviceDialog.get_values()


def _add_device_dialog(qapp, *, ipv4="192.168.0.2", loopback="", mode="add"):
    from widgets.add_device_dialog import AddDeviceDialog
    dlg = AddDeviceDialog(mode=mode)
    dlg.iface_input.setText("ens4np0")
    dlg.mac_input.setText("aa:bb:cc:dd:ee:01")
    dlg.ipv4_checkbox.setChecked(True)
    dlg.ipv4_input.setText(ipv4)
    dlg.loopback_ipv4_input.setText(loopback)
    dlg.isis_enable_checkbox.setChecked(True)
    return dlg


def _type_into(line_edit, text):
    """Simulate the operator typing (emits textEdited, unlike setText)."""
    from PyQt5.QtTest import QTest
    line_edit.setEnabled(True)
    line_edit.selectAll()
    QTest.keyClicks(line_edit, text)


def test_add_device_default_isis_net_is_per_device_unique(qapp):
    a = _add_device_dialog(qapp, ipv4="192.168.1.1")
    b = _add_device_dialog(qapp, ipv4="192.168.1.2")
    cfg_a = a.get_values()[_ISIS_IDX]
    cfg_b = b.get_values()[_ISIS_IDX]
    assert cfg_a["area_id"] == "49.0001.1921.6800.1001.00"
    assert cfg_a["system_id"] == "1921.6800.1001"
    assert cfg_b["area_id"] == "49.0001.1921.6800.1002.00"
    assert cfg_a["area_id"] != cfg_b["area_id"]
    assert a.isis_system_id_auto is True
    a.deleteLater(); b.deleteLater()


def test_add_device_prefers_loopback_for_derived_system_id(qapp):
    dlg = _add_device_dialog(qapp, ipv4="10.0.0.5", loopback="192.255.0.7")
    cfg = dlg.get_values()[_ISIS_IDX]
    assert cfg["area_id"] == "49.0001.1922.5500.0007.00"
    assert cfg["system_id"] == "1922.5500.0007"
    dlg.deleteLater()


def test_add_device_short_area_uses_system_id_field(qapp):
    dlg = _add_device_dialog(qapp, ipv4="192.168.1.1")
    _type_into(dlg.isis_system_id_input, "AAAA.BBBB.0001")
    cfg = dlg.get_values()[_ISIS_IDX]
    assert cfg["area_id"] == "49.0001.AAAA.BBBB.0001.00"
    assert cfg["system_id"] == "AAAA.BBBB.0001"
    assert dlg.isis_system_id_auto is False
    dlg.deleteLater()


def test_add_device_edit_keeps_existing_full_net_when_system_id_untouched(qapp):
    """Edit pre-fills via setText; a stored (legacy, mismatched)
    system_id must not rewrite a valid full NET."""
    dlg = _add_device_dialog(qapp, ipv4="192.168.1.1", mode="edit")
    dlg.isis_area_id_input.setText("49.0001.0000.0000.0001.00")
    dlg.isis_system_id_input.setText("1921.6800.1001")
    cfg = dlg.get_values()[_ISIS_IDX]
    assert cfg["area_id"] == "49.0001.0000.0000.0001.00"
    assert cfg["system_id"] == "0000.0000.0001"
    dlg.deleteLater()


def test_add_device_edit_explicit_system_id_change_reaches_net(qapp):
    dlg = _add_device_dialog(qapp, ipv4="192.168.1.1", mode="edit")
    dlg.isis_area_id_input.setText("49.0001.0000.0000.0001.00")
    dlg.isis_system_id_input.setText("0000.0000.0001")
    _type_into(dlg.isis_system_id_input, "0000.0000.0042")
    cfg = dlg.get_values()[_ISIS_IDX]
    assert cfg["area_id"] == "49.0001.0000.0000.0042.00"
    assert cfg["system_id"] == "0000.0000.0042"
    dlg.deleteLater()


def test_batch_device_rederives_auto_system_id_per_device():
    """Multi-device Add copies the dialog's isis_config to every
    device; with an auto-assigned System ID each device must get its
    own (derived from its own loopback / IPv4)."""
    from utils.isis_net import rederive_isis_system_id

    base = {"area_id": "49.0001.1921.6800.1001.00", "system_id": "1921.6800.1001",
            "interface": "ens4np0"}
    taken = {"1921.6800.1001"}
    cfg2 = rederive_isis_system_id(base, loopback_ipv4="", ipv4="192.168.1.2",
                                   mac="aa:bb:cc:dd:ee:02", taken=taken)
    assert cfg2["area_id"] == "49.0001.1921.6800.1002.00"
    assert cfg2["system_id"] == "1921.6800.1002"
    assert base["area_id"] == "49.0001.1921.6800.1001.00"  # not mutated
    # IPv4 not incremented → falls through to the (incremented) MAC.
    cfg3 = rederive_isis_system_id(base, loopback_ipv4="", ipv4="192.168.1.1",
                                   mac="aa:bb:cc:dd:ee:03", taken=taken)
    assert cfg3["system_id"] == "aabb.ccdd.ee03"
    assert cfg3["area_id"] == "49.0001.aabb.ccdd.ee03.00"


def test_devices_tab_batch_add_uses_rederive():
    src = (REPO / "widgets" / "devices_tab.py").read_text()
    start = src.index("incremented_isis_config = isis_config.copy()")
    block = src[start:start + 2500]
    assert "rederive_isis_system_id(" in block
    assert "isis_system_id_auto" in src


# ─── Client: Add / Edit IS-IS dialog ─────────────────────────────────


def test_isis_dialog_system_id_edit_reaches_net(qapp):
    from widgets.add_isis_dialog import AddIsisDialog
    dlg = AddIsisDialog(None, "d1", edit_mode=True, isis_config={
        "area_id": "49.0001.0000.0000.0001.00", "system_id": "0000.0000.0001"})
    _type_into(dlg.system_id_input, "1921.6800.1001")
    assert dlg._validate() is True
    vals = dlg.get_values()
    assert vals["area_id"] == "49.0001.1921.6800.1001.00"
    assert vals["system_id"] == "1921.6800.1001"
    dlg.deleteLater()


def test_isis_dialog_untouched_system_id_keeps_full_net(qapp):
    from widgets.add_isis_dialog import AddIsisDialog
    dlg = AddIsisDialog(None, "d1", edit_mode=True, isis_config={
        "area_id": "49.0001.0000.0000.0002.00", "system_id": "1921.6800.1001"})
    vals = dlg.get_values()
    assert vals["area_id"] == "49.0001.0000.0000.0002.00"
    assert vals["system_id"] == "0000.0000.0002"
    dlg.deleteLater()


def test_isis_dialog_accepts_short_area_with_system_id(qapp):
    from widgets.add_isis_dialog import AddIsisDialog
    dlg = AddIsisDialog(None, "d1")
    dlg.area_id_input.setText("49.0002")
    _type_into(dlg.system_id_input, "1921.6800.1001")
    with patch("widgets.add_isis_dialog.QMessageBox.warning") as warn:
        assert dlg._validate() is True
    warn.assert_not_called()
    assert dlg.get_values()["area_id"] == "49.0002.1921.6800.1001.00"
    dlg.deleteLater()


def test_prompt_add_isis_seeds_per_device_net(qapp):
    from utils.devices_tab_isis import ISISHandler

    handler = ISISHandler.__new__(ISISHandler)
    parent = MagicMock()
    sel = MagicMock()
    sel.row.return_value = 0
    parent.devices_table.selectedItems.return_value = [sel]
    parent.devices_table.item.return_value.text.return_value = "dev1"
    parent.COL = {"Device Name": 0}
    parent._device_of_row.return_value = {
        "Device Name": "dev1", "VLAN": "", "Interface": "ens4np0",
        "IPv4": "10.0.0.5", "Loopback IPv4": "192.168.1.1",
    }
    handler.parent = parent

    seen = {}

    class _FakeDialog:
        Accepted = 1

        def __init__(self, parent, device_name, edit_mode=False, isis_config=None):
            seen["isis_config"] = dict(isis_config or {})

        def exec_(self):
            return 0  # cancelled -- we only care about the seeded defaults

    with patch("widgets.add_isis_dialog.AddIsisDialog", _FakeDialog):
        handler.prompt_add_isis()

    assert seen["isis_config"]["system_id"] == "1921.6800.1001"
    assert seen["isis_config"]["area_id"] == "49.0001.1921.6800.1001.00"
    assert seen["isis_config"]["interface"] == "ens4np0"


# ─── Client: IS-IS table System ID inline edit ───────────────────────


class _Item:
    def __init__(self, text):
        self._t = text

    def text(self):
        return self._t

    def data(self, role):
        return None

    def setText(self, t):
        self._t = t


class _Table:
    def __init__(self, cells):
        self._cells = cells

    def item(self, row, col):
        return self._cells.get(col)


def _table_edit(text, stored, column=8):
    from utils.devices_tab_isis import ISISHandler
    device = {"Device Name": "dev1", "protocols": ["IS-IS"],
              "isis_config": dict(stored)}
    handler = ISISHandler.__new__(ISISHandler)
    parent = MagicMock()
    parent._processing_isis_cell_change = False
    parent.isis_table = _Table({0: _Item("dev1"), 2: _Item("IPv4"),
                                column: _Item(text)})
    parent._device_of_row.return_value = device
    handler.parent = parent
    handler.on_isis_table_cell_changed(0, column)
    parent._update_device_protocol.assert_called_once()
    edited, proto, cfg = parent._update_device_protocol.call_args.args
    assert edited is device and proto == "IS-IS"
    return cfg


def test_isis_table_system_id_edit_composes_net(qapp):
    cfg = _table_edit("1921.6800.1001", {
        "area_id": "49.0001.0000.0000.0001.00", "system_id": "0000.0000.0001",
        "ipv4_enabled": True, "ipv6_enabled": False})
    assert cfg["system_id"] == "1921.6800.1001"
    assert cfg["area_id"] == "49.0001.1921.6800.1001.00"


def test_isis_table_unchanged_system_id_keeps_net(qapp):
    cfg = _table_edit("1921.6800.1001", {
        "area_id": "49.0001.0000.0000.0001.00", "system_id": "1921.6800.1001",
        "ipv4_enabled": True, "ipv6_enabled": False})
    assert cfg["area_id"] == "49.0001.0000.0000.0001.00"


def test_isis_table_net_edit_keeps_system_id_in_step(qapp):
    cfg = _table_edit("49.0002.1921.6800.1009.00", {
        "area_id": "49.0001.0000.0000.0001.00", "system_id": "0000.0000.0001",
        "ipv4_enabled": True, "ipv6_enabled": False}, column=7)
    assert cfg["area_id"] == "49.0002.1921.6800.1009.00"
    assert cfg["system_id"] == "1921.6800.1009"


# ─── Pure helpers (utils/isis_net.py) ────────────────────────────────


def test_isis_net_helpers():
    from utils import isis_net as n

    assert n.system_id_from_ipv4("192.168.1.1") == "1921.6800.1001"
    assert n.system_id_from_ipv4("10.20.30.40/32") == "0100.2003.0040"
    assert n.system_id_from_ipv4("garbage") is None
    assert n.system_id_from_mac("AA:BB:CC:DD:EE:FF") == "AABB.CCDD.EEFF"
    assert n.system_id_from_net("49.0001.1921.6800.1001.00") == "1921.6800.1001"
    assert n.system_id_from_net("49.0001") is None
    assert n.is_valid_system_id("1921.6800.1001")
    assert not n.is_valid_system_id("1921.6800")
    assert n.compose_isis_net("49.0001", "1921.6800.1001") == "49.0001.1921.6800.1001.00"
    # FRR wants a dot at 2 then every 5 chars -- odd-byte areas regroup.
    assert n.compose_isis_net("49.0001.02", "AAAA.BBBB.CCCC") == "49.0001.02AA.AABB.BBCC.CC00"
    assert n.validate_isis_net(n.compose_isis_net("49.0001.02", "AAAA.BBBB.CCCC")) is None
    assert n.replace_net_system_id("49.0001.0000.0000.0001.00",
                                   "1921.6800.1001") == "49.0001.1921.6800.1001.00"
    assert n.replace_net_system_id("", "1921.6800.1001") is None
    assert n.replace_net_system_id("49.0001.0000.0000.0001.00", "bad") is None
