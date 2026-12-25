"""v0.5.428: deleting one address family of BGP or OSPF reaches the server.

F7  OSPF: Delete turned the family off locally, then Apply put the database's
    "enabled" back and sent a partial apply, so it kept running.
F9  BGP: with a surviving neighbor selected, Apply was partial as well, and
    the server configured the deleted family again.

The client now lists the family in "_removed_address_families" of the config
until the server answered 200.
"""
import os

import pytest
import requests

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from tests.test_v05428_bgp_ospf_client_removal import (  # noqa: E402,F401
    BGP, BGP4, BOTH, OSPF, OSPF4, _edit_device, env, isis_env, quiet)
from tests.test_v05428_isis_client_failure_reports import (  # noqa: E402
    FAIL_JSON, IFACE, OK, OTHER_SERVER, PENDING_CONFIG, SERVER, _remove_server_tg1,
    _select_device)

LIST = "_removed_address_families"
DUAL = {BGP: dict(BGP4, ipv6_enabled=True, bgp_neighbor_ipv6="2001:db8::1",
                  bgp_update_source_ipv6="2001:db8::2"),
        OSPF: dict(OSPF4, ipv6_enabled=True, area_id="0.0.0.5",
                   area_id_ipv4="0.0.0.5", area_id_ipv6="0.0.0.6")}
FAMILY = pytest.mark.parametrize("af", ["ipv4", "ipv6"])
LABEL = {"ipv4": "IPv4", "ipv6": "IPv6"}
OTHER = {"ipv4": "ipv6", "ipv6": "ipv4"}


def _add(env, p, config=None, in_db=True, **extra):
    """A device with both families, also in the server's database."""
    device = p.add(env, IPv6="2001:db8::2", config=config or DUAL[p], **extra)
    if in_db:
        env.db["d-1"] = {"protocols": [p.name], p.key: dict(DUAL[p])}
    return device


def _without_flags(p, *afs):
    """The config as older clients wrote it: no ipv4_enabled / ipv6_enabled."""
    return {k: v for k, v in DUAL[p].items() if k not in {f"{af}_enabled" for af in afs}}


def _config(p, device):
    protocols = device["protocols"]
    return protocols[p.name] if isinstance(protocols, dict) else device[p.key]


def _delete(env, p, af):
    row = [t for _, t in p.shown(env)].index(LABEL[af])
    p.delete(env, row=row)


def _sent(env, p, path=None):
    """The configs POSTed to `path` (default: the protocol's configure route)."""
    return [j[p.key] for j in env.sent(path or p.configure)]


# ── Delete records it, Apply sends it until a 200 ─────────────────

@BOTH
@FAMILY
def test_delete_records_the_family(env, p, af):
    device = _add(env, p)
    _delete(env, p, af)
    config = _config(p, device)
    assert config[LIST] == [af]
    assert config[f"{af}_enabled"] is False and config[f"{OTHER[af]}_enabled"] is True
    assert env.posts == [] and env.mw.saves >= 1
    assert p.shown(env) == [("dev1", LABEL[OTHER[af]])]


@BOTH
@FAMILY
@pytest.mark.parametrize("select", [None, "dev1"], ids=["nothing-selected", "survivor-selected"])
def test_apply_sends_the_deleted_family(env, p, af, select):
    """The database still has both families on: that must not win."""
    device = _add(env, p)
    _delete(env, p, af)
    told = p.apply(env, select)
    config, = _sent(env, p)
    assert config[LIST] == [af]
    assert config[f"{af}_enabled"] is False and config[f"{OTHER[af]}_enabled"] is True
    # Servers before v0.5.428 only remove a family in a full apply.
    assert "_apply_address_families" not in config
    assert "❌" not in told

    assert LIST not in _config(p, device)                # confirmed
    assert _config(p, device)[f"{af}_enabled"] is False
    assert p.shown(env) == [("dev1", LABEL[OTHER[af]])]
    p.apply(env, select)
    assert LIST not in _sent(env, p)[0]


@BOTH
@FAMILY
@pytest.mark.parametrize("select", [None, "dev1"], ids=["nothing-selected", "survivor-selected"])
def test_a_failed_apply_keeps_it(env, p, af, select):
    device = _add(env, p)
    _delete(env, p, af)
    env.answer = FAIL_JSON
    told = p.apply(env, select)
    assert "❌ dev1" in told and "area-tag instance does not exist" in told
    assert f"{LABEL[af]} {p.name} may still be running" in told
    config = _config(p, device)
    assert config[LIST] == [af] and config[f"{af}_enabled"] is False
    assert p.shown(env) == [("dev1", LABEL[OTHER[af]])]

    env.answer = OK
    p.apply(env, select)
    assert _sent(env, p)[0][LIST] == [af]
    assert LIST not in _config(p, device)


@BOTH
def test_device_start_and_apply_do_not_repeat_it(env, p):
    """Only a configure or apply request removes a family."""
    _add(env, p)
    _delete(env, p, "ipv6")
    p.apply(env)
    for payload in env.sent("/api/device/start"):
        assert LIST not in str(payload)


@BOTH
def test_another_server_can_not_confirm_it(env, p):
    """The device's own server is not in this client: the selected one is not
    asked, and the family stays on the list."""
    device = _add(env, p, iface="TG 1 - ngt1")
    _delete(env, p, "ipv6")
    _remove_server_tg1(env)
    env.posts.clear()
    assert "its server (TG 1) is not in this client" in p.apply(env)
    assert env.posts == []
    assert _config(p, device)[LIST] == ["ipv6"]


@BOTH
def test_apply_goes_to_the_server_that_runs_the_device(env, p):
    device = _add(env, p, iface="TG 1 - ngt1")
    _delete(env, p, "ipv6")
    p.apply(env)
    assert [u for u, _ in env.posts if u.endswith(p.configure)] == [f"{OTHER_SERVER}{p.configure}"]
    assert LIST not in _config(p, device)


# ── Device-level Apply ────────────────────────────────────────────

@BOTH
@FAMILY
def test_device_apply_sends_it(env, p, af):
    """/api/device/apply configures in the background, so its 200 proves
    nothing; the configure request after it does."""
    device = _add(env, p)
    _delete(env, p, af)
    env.by_path[p.configure] = FAIL_JSON
    assert env.tab._apply_device_to_server_sync(SERVER, device) is False
    assert _sent(env, p, "/api/device/apply")[0][LIST] == [af]
    assert _sent(env, p)[0][LIST] == [af]
    assert _config(p, device)[LIST] == [af]

    del env.by_path[p.configure]
    env.posts.clear()
    assert env.tab._apply_device_to_server_sync(SERVER, device) is True
    assert _sent(env, p, "/api/device/apply")[0][LIST] == [af] == _sent(env, p)[0][LIST]
    assert LIST not in _config(p, device)
    assert _config(p, device)[f"{af}_enabled"] is False


# ── Adding it again takes it off the list ─────────────────────────

def _add_both(env, monkeypatch, p):
    from widgets.add_bgp_dialog import AddBgpDialog
    from widgets.add_ospf_dialog import AddOspfDialog

    def ospf(dialog):
        dialog.enable_ipv4_checkbox.setChecked(False)    # OSPF Add is additive
        dialog.enable_ipv6_checkbox.setChecked(True)
        return dialog.Accepted

    def bgp(dialog):
        dialog.ipv4_enabled.setChecked(True)
        dialog.ipv6_enabled.setChecked(True)
        dialog.bgp_neighbor_ipv4_input.setText("10.77.0.1")
        dialog.bgp_neighbor_ipv6_input.setText("2001:db8::1")
        return dialog.Accepted

    monkeypatch.setattr(AddOspfDialog, "exec_", ospf)
    monkeypatch.setattr(AddBgpDialog, "exec_", bgp)
    _select_device(env, "dev1")
    getattr(getattr(env.tab, f"{p.slug}_handler"), f"prompt_add_{p.slug}")()


@BOTH
def test_adding_the_family_again_takes_it_off_the_list(env, monkeypatch, p):
    device = _add(env, p)
    _delete(env, p, "ipv6")
    _add_both(env, monkeypatch, p)
    config = _config(p, device)
    assert LIST not in config and config["ipv6_enabled"] is config["ipv4_enabled"] is True
    assert p.shown(env) == [("dev1", "IPv4"), ("dev1", "IPv6")]
    p.apply(env)
    assert LIST not in _sent(env, p)[0]


@BOTH
def test_editing_the_family_that_is_left_keeps_it(env, monkeypatch, p):
    from widgets.add_bgp_dialog import AddBgpDialog
    from widgets.add_ospf_dialog import AddOspfDialog
    for cls in (AddBgpDialog, AddOspfDialog):
        monkeypatch.setattr(cls, "exec_", lambda d: d.Accepted)
    device = _add(env, p)
    _delete(env, p, "ipv6")
    p.rows(env)
    p.table(env).selectRow(0)
    p.click(env, "edit")
    assert _config(p, device)[LIST] == ["ipv6"] and p.shown(env) == [("dev1", "IPv4")]
    p.apply(env)
    assert _sent(env, p)[0][LIST] == ["ipv6"]


@BOTH
def test_edit_device_records_and_clears_it(env, monkeypatch, p):
    # Edit Device takes the gateway as the BGP neighbor
    device = _add(env, p, **{"IPv6 Gateway": "2001:db8::1"})

    def tick(on):
        return lambda d: getattr(d, f"{p.slug}_toggle_ipv6").setChecked(on)

    _edit_device(env, monkeypatch, p, tick(False))
    config = _config(p, device)
    assert config[LIST] == ["ipv6"] and config["ipv6_enabled"] is False

    _edit_device(env, monkeypatch, p, lambda d: d.mtu_input.setText("9000"))
    assert _config(p, device)[LIST] == ["ipv6"]           # an unrelated edit

    _edit_device(env, monkeypatch, p, tick(True))
    config = _config(p, device)
    assert LIST not in config and config["ipv6_enabled"] is True


@BOTH
def test_edit_device_does_not_delete_a_family_without_a_flag(env, monkeypatch, p):
    """Older configs have no ipv6_enabled although IPv6 is on. An unrelated
    edit must not turn it off."""
    config = {k: v for k, v in DUAL[p].items() if k != "ipv6_enabled"}
    device = _add(env, p, config=config, **{"IPv6 Gateway": "2001:db8::1"})
    _edit_device(env, monkeypatch, p, lambda d: d.mtu_input.setText("9000"))
    assert LIST not in _config(p, device)
    assert _config(p, device)["ipv6_enabled"] is True


# ── It survives a reload, and works on old sessions ───────────────

@BOTH
def test_it_survives_a_session_reload(env, p, tmp_path):
    _add(env, p)
    _delete(env, p, "ipv6")
    env.mw._current_session_path = str(tmp_path / "session.json")
    env.mw._save_session_impl()
    env.mw.load_session(skip_servers=True)
    env.mw.server_url = SERVER
    device = env.mw.all_devices[IFACE][0]
    assert _config(p, device)[LIST] == ["ipv6"]
    p.apply(env)
    assert _sent(env, p)[0][LIST] == ["ipv6"]


@BOTH
def test_old_format_device(env, p):
    """Old sessions keep the configs in a protocols dict."""
    device = _add(env, p)
    device["protocols"] = {p.name: device.pop(p.key)}
    _delete(env, p, "ipv6")
    assert _config(p, device)[LIST] == ["ipv6"] and p.key not in device
    p.apply(env)
    assert _sent(env, p)[0][LIST] == ["ipv6"]
    assert LIST not in _config(p, device) and p.shown(env) == [("dev1", "IPv4")]


@BOTH
def test_deleting_the_other_family_too_is_a_whole_removal(env, p):
    device = _add(env, p)
    _delete(env, p, "ipv6")
    _delete(env, p, "ipv4")
    assert [u for u, _ in env.posts] == [f"{SERVER}{p.cleanup}"]
    assert p.pending(device)


# ── Why OSPF Apply reads the database (kept) ──────────────────────

def test_ospf_apply_of_one_family_keeps_the_other_ones_database_flag(env):
    """Applying the IPv4 row must not turn IPv6 off in the database because
    this client did not know it is on."""
    config = {k: v for k, v in DUAL[OSPF].items() if k != "ipv6_enabled"}
    _add(env, OSPF, config=config, in_db=True)
    OSPF.rows(env)
    OSPF.apply(env, "dev1")                              # the first row: IPv4
    sent, = _sent(env, OSPF)
    assert sent["_apply_address_families"] == ["IPv4"]
    assert sent["ipv4_enabled"] is sent["ipv6_enabled"] is True and LIST not in sent


def test_ospf_apply_of_one_family_keeps_local_changes_of_the_other(env):
    """They are not applied yet; the reload after the Apply lost them."""
    device = _add(env, OSPF)
    device["ospf_config"]["area_id_ipv6"] = "0.0.0.9"
    device["ospf_config"]["route_pools"] = {"IPv4": [], "IPv6": ["new"]}
    env.db["d-1"]["ospf_config"]["hello_interval"] = "7"
    OSPF.apply(env, "dev1")
    config = device["ospf_config"]
    assert config["area_id_ipv6"] == "0.0.0.9" and config["route_pools"]["IPv6"] == ["new"]
    assert config["hello_interval"] == "7"               # the reload still works


@pytest.mark.parametrize("local,merged", [
    ({"IPv4": ["mine"], "IPv6": []}, {"IPv4": ["db"], "IPv6": []}),          # detached here
    ({"IPv4": ["mine"]}, {"IPv4": ["db"], "IPv6": ["db"]}),                  # unknown here
])
def test_ospf_apply_of_one_family_and_the_pools_of_the_other(env, local, merged):
    device = _add(env, OSPF)
    device["ospf_config"]["route_pools"] = local
    env.db["d-1"]["ospf_config"]["route_pools"] = {"IPv4": ["db"], "IPv6": ["db"]}
    OSPF.apply(env, "dev1")
    assert device["ospf_config"]["route_pools"] == merged


@pytest.mark.parametrize("deleted", ["ipv4", "all"])
def test_ospf_deleted_while_an_apply_runs_stays_deleted(env, deleted):
    """The reload after the Apply brings the server's record, which still has it."""
    device = _add(env, OSPF)
    post = requests.post

    def delete_meanwhile(url, **kw):
        if url.endswith(OSPF.configure):
            if deleted == "all":
                device["ospf_config"] = dict(PENDING_CONFIG)
            else:
                device["ospf_config"].update({"ipv4_enabled": False, LIST: ["ipv4"]})
        return post(url, **kw)

    requests.post = delete_meanwhile
    try:
        OSPF.apply(env, "dev1")
    finally:
        requests.post = post
    if deleted == "all":
        assert OSPF.pending(device)
    else:
        assert device["ospf_config"][LIST] == ["ipv4"]
        assert device["ospf_config"]["ipv4_enabled"] is False


def test_ospf_failed_apply_does_not_reload_the_old_config(env):
    device = _add(env, OSPF)
    device["ospf_config"]["area_id_ipv4"] = "0.0.0.9"
    env.answer = FAIL_JSON
    OSPF.apply(env, "dev1")
    assert device["ospf_config"]["area_id_ipv4"] == "0.0.0.9"


def test_ospf_selection_of_an_earlier_apply_is_forgotten(env):
    _add(env, OSPF)
    OSPF.apply(env, "dev1")
    assert _sent(env, OSPF)[0]["_apply_address_families"] == ["IPv4"]
    OSPF.apply(env)
    sent, = _sent(env, OSPF)
    assert "_apply_address_families" not in sent and sent["area_id_ipv6"] == "0.0.0.6"


# ── BGP: only the last neighbor of a family removes the family ────

def test_bgp_one_of_several_neighbors_is_not_a_removed_family(env):
    device = _add(env, BGP, config=dict(DUAL[BGP], bgp_neighbor_ipv6="2001:db8::1,2001:db8::9"))
    _delete(env, BGP, "ipv6")
    config = device["bgp_config"]
    assert config["bgp_neighbor_ipv6"] == "2001:db8::9"
    assert LIST not in config and config["ipv6_enabled"] is True


def test_bgp_family_without_a_flag(env):
    """Older configs have no ipv6_enabled: the server takes that as on."""
    config = {k: v for k, v in DUAL[BGP].items() if k != "ipv6_enabled"}
    device = _add(env, BGP, config=config)
    _delete(env, BGP, "ipv6")
    assert device["bgp_config"]["ipv6_enabled"] is False
    assert device["bgp_config"][LIST] == ["ipv6"]


def test_bgp_partial_apply_is_unchanged_without_a_deleted_family(env):
    _add(env, BGP)
    BGP.apply(env, "dev1")
    sent, = _sent(env, BGP)
    assert sent["_apply_address_families"] == ["ipv4"] and LIST not in sent


# ── BGP: every way to lose a family's last neighbor lists the family ─

def _clear_cell(env, monkeypatch, af):
    BGP.rows(env)
    row = [t for _, t in BGP.shown(env)].index(LABEL[af])
    env.tab.bgp_table.item(row, 3).setText("")


def _edit_bgp(env, monkeypatch, af):
    """Edit BGP on the family's row: tick the other family instead."""
    from widgets.add_bgp_dialog import AddBgpDialog

    def other_only(dialog):
        getattr(dialog, f"{af}_enabled").setChecked(False)
        getattr(dialog, f"{OTHER[af]}_enabled").setChecked(True)
        return dialog.Accepted

    monkeypatch.setattr(AddBgpDialog, "exec_", other_only)
    env.tab.bgp_table.selectRow([t for _, t in BGP.shown(env)].index(LABEL[af]))
    BGP.click(env, "edit")


def _add_bgp(env, monkeypatch, af):
    """Add BGP with only the other family ticked."""
    from widgets.add_bgp_dialog import AddBgpDialog

    def other_only(dialog):
        getattr(dialog, f"{af}_enabled").setChecked(False)
        getattr(dialog, f"{OTHER[af]}_enabled").setChecked(True)
        getattr(dialog, f"bgp_neighbor_{OTHER[af]}_input").setText(
            DUAL[BGP][f"bgp_neighbor_{OTHER[af]}"])
        return dialog.Accepted

    monkeypatch.setattr(AddBgpDialog, "exec_", other_only)
    _select_device(env, "dev1")
    env.tab.prompt_add_bgp()


def _no_address(env, monkeypatch, af):
    _edit_device(env, monkeypatch, BGP,
                 lambda d: getattr(d, f"{af}_checkbox").setChecked(False))


def _no_gateway(env, monkeypatch, af):
    _edit_device(env, monkeypatch, BGP,
                 lambda d: getattr(d, f"{af}_gateway_input").setText(""))


LOSE = pytest.mark.parametrize(
    "lose", [_clear_cell, _edit_bgp, _add_bgp, _no_address, _no_gateway],
    ids=lambda f: f.__name__.strip("_"))
GATEWAYS = {"IPv4 Gateway": "10.77.0.1", "IPv6 Gateway": "2001:db8::1"}


@FAMILY
@LOSE
@pytest.mark.parametrize("select", [None, "dev1"], ids=["nothing-selected", "survivor-selected"])
def test_bgp_family_that_lost_its_last_neighbor_is_removed(env, monkeypatch, lose, af, select):
    """Its row is gone, so only the other family can be selected. The Apply
    was partial then: the session kept running, out of sight."""
    device = _add(env, BGP, **GATEWAYS)
    lose(env, monkeypatch, af)
    assert device["bgp_config"][LIST] == [af]
    assert BGP.shown(env) == [("dev1", LABEL[OTHER[af]])]
    env.answer = FAIL_JSON
    assert f"{LABEL[af]} BGP may still be running" in BGP.apply(env, select)
    env.answer = OK
    BGP.apply(env, select)
    sent, = _sent(env, BGP)
    assert sent[LIST] == [af] and "_apply_address_families" not in sent
    assert not sent.get(f"bgp_neighbor_{af}")
    assert LIST not in device["bgp_config"]


@FAMILY
def test_bgp_cleared_neighbor_is_retired_until_one_is_typed_in_again(env, monkeypatch, af):
    device = _add(env, BGP)
    _clear_cell(env, monkeypatch, af)
    # As after Delete: Edit Device would add a ticked family again
    assert device["bgp_config"][f"{af}_enabled"] is False
    # The table is not rebuilt yet: the empty cell is still there
    row = [r[2] for r in env.rows(env.tab.bgp_table)].index(LABEL[af])
    env.tab.bgp_table.item(row, 3).setText(DUAL[BGP][f"bgp_neighbor_{af}"])
    assert LIST not in device["bgp_config"]
    assert device["bgp_config"][f"{af}_enabled"] is True


def test_bgp_clearing_one_of_several_neighbors_keeps_the_family(env, monkeypatch):
    device = _add(env, BGP, config=dict(DUAL[BGP], bgp_neighbor_ipv6="2001:db8::1,2001:db8::9"))
    _clear_cell(env, monkeypatch, "ipv6")
    config = device["bgp_config"]
    assert config["bgp_neighbor_ipv6"] == "2001:db8::9"
    assert LIST not in config and config["ipv6_enabled"] is True


@pytest.mark.parametrize("old_format", [False, True], ids=["list", "protocols-dict"])
@pytest.mark.parametrize("handler", ["tab", "bgp_handler"])
def test_bgp_edit_of_one_family_does_not_remove_the_other(env, monkeypatch, handler, old_format):
    """Not even when the config has no flag for it, or is in the old format."""
    from widgets.add_bgp_dialog import AddBgpDialog
    monkeypatch.setattr(AddBgpDialog, "exec_", lambda d: d.Accepted)
    device = _add(env, BGP, config=_without_flags(BGP, "ipv4", "ipv6"))
    if old_format:
        device["protocols"] = {"BGP": device.pop("bgp_config")}
    BGP.rows(env)
    env.tab.bgp_table.selectRow(0)
    (env.tab if handler == "tab" else env.tab.bgp_handler).prompt_edit_bgp()
    assert LIST not in _config(BGP, device)
    assert _config(BGP, device).get("ipv6_enabled") is not False
    assert BGP.shown(env) == [("dev1", "IPv4"), ("dev1", "IPv6")]


# ── OSPF configs without flags: nothing is off that was not deleted ──

def _edit_ospf(env, monkeypatch, area=None):
    """Edit OSPF on the IPv4 row."""
    from widgets.add_ospf_dialog import AddOspfDialog

    def accept(dialog):
        if area:
            dialog.area_id_input.setText(area)
        return dialog.Accepted

    monkeypatch.setattr(AddOspfDialog, "exec_", accept)
    OSPF.rows(env)
    env.tab.ospf_table.selectRow(0)
    OSPF.click(env, "edit")


@pytest.mark.parametrize("select", [None, "dev1"], ids=["nothing-selected", "row-selected"])
@pytest.mark.parametrize("missing", [("ipv4", "ipv6"), ("ipv6",)], ids=["no-flags", "no-ipv6-flag"])
def test_ospf_edit_without_flags_does_not_turn_a_family_off(env, monkeypatch, missing, select):
    """Edit OSPF wrote False for a flag it did not find, and Apply then removed
    the family from the server."""
    device = _add(env, OSPF, config=_without_flags(OSPF, *missing))
    _edit_ospf(env, monkeypatch, area="0.0.0.9")
    assert OSPF.shown(env) == [("dev1", "IPv4"), ("dev1", "IPv6")]
    OSPF.apply(env, select)
    sent, = _sent(env, OSPF)
    assert sent["ipv4_enabled"] is sent["ipv6_enabled"] is True and LIST not in sent
    assert sent["area_id_ipv4"] == "0.0.0.9"
    assert OSPF.shown(env) == [("dev1", "IPv4"), ("dev1", "IPv6")]
    assert device["ospf_config"]["ipv6_enabled"] is True


def _add_ospf_ipv6(env, monkeypatch):
    from widgets.add_ospf_dialog import AddOspfDialog

    def ipv6_only(dialog):
        dialog.enable_ipv4_checkbox.setChecked(False)
        dialog.enable_ipv6_checkbox.setChecked(True)
        return dialog.Accepted

    monkeypatch.setattr(AddOspfDialog, "exec_", ipv6_only)
    _select_device(env, "dev1")
    env.tab.ospf_handler.prompt_add_ospf()


@pytest.mark.parametrize("select", [None, "dev1"], ids=["nothing-selected", "row-selected"])
def test_ospf_add_without_flags_does_not_turn_the_other_family_off(env, monkeypatch, select):
    """Add only adds, also when the config does not say what is on."""
    _add(env, OSPF, config=_without_flags(OSPF, "ipv4", "ipv6"))
    _add_ospf_ipv6(env, monkeypatch)
    assert OSPF.shown(env) == [("dev1", "IPv4"), ("dev1", "IPv6")]
    OSPF.apply(env, select)
    sent, = _sent(env, OSPF)
    assert sent["ipv4_enabled"] is sent["ipv6_enabled"] is True


def test_ospf_add_to_an_old_format_device_only_adds(env, monkeypatch):
    device = _add(env, OSPF, config=dict(DUAL[OSPF], ipv6_enabled=False))
    device["protocols"] = {"OSPF": device.pop("ospf_config")}
    _add_ospf_ipv6(env, monkeypatch)
    assert LIST not in _config(OSPF, device)
    assert OSPF.shown(env) == [("dev1", "IPv4"), ("dev1", "IPv6")]


def test_ospf_with_both_families_off_is_not_a_removal(env):
    """Sessions saved after an older client's Edit OSPF look like this. Only
    Delete removes OSPF."""
    _add(env, OSPF, config=dict(DUAL[OSPF], ipv4_enabled=False, ipv6_enabled=False))
    OSPF.apply(env)
    sent, = _sent(env, OSPF)
    assert sent["ipv4_enabled"] is sent["ipv6_enabled"] is True
    assert OSPF.shown(env) == [("dev1", "IPv4"), ("dev1", "IPv6")]


# ── OSPF: a partial apply sends the area ──────────────────────────

@FAMILY
def test_ospf_apply_of_one_family_sends_its_area(env, af):
    """Without it the server configured area 0.0.0.0, and the reload brought
    the old area back."""
    device = _add(env, OSPF)
    device["ospf_config"][f"area_id_{af}"] = "0.0.0.9"
    rows = OSPF.rows(env)
    env.tab.ospf_table.clearSelection()
    env.tab.ospf_table.selectRow([r[3] for r in rows].index(LABEL[af]))
    OSPF.click(env, "apply")
    assert env.spin(lambda: env.boxes)
    sent, = _sent(env, OSPF)
    assert sent["_apply_address_families"] == [LABEL[af]]
    assert sent[f"area_id_{af}"] == "0.0.0.9" and sent["area_id"] == "0.0.0.5"
    assert f"area_id_{OTHER[af]}" not in sent            # not part of this apply


# ── The route pools of what was deleted go too ────────────────────

POOLS = {BGP: {"10.77.0.1": ["p4"], "2001:db8::1": ["p6"]},
         OSPF: {"IPv4": ["p4"], "IPv6": ["p6"]}}
POOL_KEY = {BGP: {"ipv4": "10.77.0.1", "ipv6": "2001:db8::1"}, OSPF: LABEL}


def _add_with_pools(env, p, pools=None, **config):
    device = _add(env, p, config=dict(DUAL[p], route_pools=pools or dict(POOLS[p]), **config))
    env.db["d-1"][p.key]["route_pools"] = dict(POOLS[p])
    return device


@BOTH
@FAMILY
@pytest.mark.parametrize("select", [None, "dev1"], ids=["nothing-selected", "survivor-selected"])
def test_the_pools_of_a_deleted_family_are_detached(env, p, af, select):
    device = _add_with_pools(env, p)
    gone, kept = POOL_KEY[p][af], POOL_KEY[p][OTHER[af]]
    _delete(env, p, af)
    for answer in (FAIL_JSON, OK):
        env.answer = answer
        p.apply(env, select)
        # Empty, not left out: older servers then take the routes away
        assert _sent(env, p)[0]["route_pools"] == {gone: [], kept: POOLS[p][kept]}
    # From then on the server knows nothing of it
    assert _config(p, device)["route_pools"] == {kept: POOLS[p][kept]}
    p.apply(env)
    assert _sent(env, p)[0]["route_pools"] == {kept: POOLS[p][kept]}


@BOTH
def test_adding_a_deleted_family_again_does_not_bring_its_pools_back(env, monkeypatch, p):
    device = _add_with_pools(env, p)
    _delete(env, p, "ipv6")
    _add_both(env, monkeypatch, p)
    assert not _config(p, device)["route_pools"].get(POOL_KEY[p]["ipv6"])
    p.apply(env)
    assert _sent(env, p)[0]["route_pools"][POOL_KEY[p]["ipv6"]] == []
    # It is in use again, so the empty list is its real state
    assert _config(p, device)["route_pools"][POOL_KEY[p]["ipv4"]] == ["p4"]


@BOTH
def test_device_apply_detaches_them_too(env, p):
    device = _add_with_pools(env, p)
    _delete(env, p, "ipv6")
    assert env.tab._apply_device_to_server_sync(SERVER, device) is True
    empty = {POOL_KEY[p]["ipv6"]: [], POOL_KEY[p]["ipv4"]: ["p4"]}
    assert _sent(env, p, "/api/device/apply")[0]["route_pools"] == empty
    assert _sent(env, p)[0]["route_pools"] == empty
    assert _config(p, device)["route_pools"] == {POOL_KEY[p]["ipv4"]: ["p4"]}


@BOTH
def test_pools_left_by_an_older_client_are_not_attached(env, p):
    """It kept the pools of a deleted family in the session."""
    off = {"ipv6_enabled": False}
    if p is BGP:
        off["bgp_neighbor_ipv6"] = ""
    _add_with_pools(env, p, **off)
    env.db["d-1"][p.key].update(off)
    p.apply(env)
    assert _sent(env, p)[0]["route_pools"] == {POOL_KEY[p]["ipv6"]: [], POOL_KEY[p]["ipv4"]: ["p4"]}


def test_ospf_old_format_pools_of_a_deleted_family(env):
    """A list holds the pools of IPv4."""
    device = _add(env, OSPF, config=dict(DUAL[OSPF], route_pools=["p4"]))
    _delete(env, OSPF, "ipv4")
    OSPF.apply(env)
    assert _sent(env, OSPF)[0]["route_pools"] == {"IPv4": []}
    assert not device["ospf_config"].get("route_pools")


TWO = {"bgp_neighbor_ipv6": "2001:db8::1,2001:db8::9"}


def test_bgp_the_pools_of_one_deleted_neighbor(env):
    pools = dict(POOLS[BGP], **{"2001:db8::9": ["p9"]})
    device = _add_with_pools(env, BGP, pools=pools, **TWO)
    _delete(env, BGP, "ipv6")                            # its first neighbor
    BGP.apply(env)
    assert _sent(env, BGP)[0]["route_pools"] == dict(pools, **{"2001:db8::1": []})
    assert device["bgp_config"]["route_pools"] == {"10.77.0.1": ["p4"], "2001:db8::9": ["p9"]}


def test_bgp_apply_of_one_family_leaves_the_pools_of_the_other_alone(env):
    """The deleted IPv6 neighbor still runs after an apply of IPv4: naming it
    would make the server take its routes away."""
    pools = dict(POOLS[BGP], **{"2001:db8::9": ["p9"]})
    device = _add_with_pools(env, BGP, pools=pools, **TWO)
    _delete(env, BGP, "ipv6")
    BGP.apply(env, "dev1")                               # the first row: IPv4
    sent, = _sent(env, BGP)
    assert sent["_apply_address_families"] == ["ipv4"]
    assert sent["route_pools"] == {"10.77.0.1": ["p4"], "2001:db8::9": ["p9"]}
    BGP.apply(env)                                       # and now IPv6 as well
    assert _sent(env, BGP)[0]["route_pools"]["2001:db8::1"] == []
    assert "2001:db8::1" not in device["bgp_config"]["route_pools"]


def test_bgp_the_pools_of_a_changed_neighbor_address(env):
    """The old address is gone, like a deleted one."""
    _add_with_pools(env, BGP)
    BGP.rows(env)
    env.tab.bgp_table.item(1, 3).setText("2001:db8::7")
    BGP.apply(env)
    assert _sent(env, BGP)[0]["route_pools"] == {"10.77.0.1": ["p4"], "2001:db8::1": []}


def test_bgp_a_cleared_neighbor_keeps_its_pools_until_apply(env, monkeypatch):
    """Typing it in again undoes the clearing, Apply makes it final."""
    device = _add_with_pools(env, BGP)
    _clear_cell(env, monkeypatch, "ipv6")
    row = [r[2] for r in env.rows(env.tab.bgp_table)].index("IPv6")
    env.tab.bgp_table.item(row, 3).setText("2001:db8::1")
    assert device["bgp_config"]["route_pools"] == POOLS[BGP]
    _clear_cell(env, monkeypatch, "ipv6")
    BGP.apply(env)
    assert device["bgp_config"]["route_pools"] == {"10.77.0.1": ["p4"]}


def test_ospf_without_an_address_or_flags_keeps_its_pools(env):
    """A DHCP device: nothing here says that a family is off."""
    config = dict(_without_flags(OSPF, "ipv4", "ipv6"), route_pools=dict(POOLS[OSPF]))
    _add(env, OSPF, config=config).update(IPv4="", IPv6="")
    OSPF.apply(env)
    sent, = _sent(env, OSPF)
    assert sent["route_pools"] == POOLS[OSPF]
