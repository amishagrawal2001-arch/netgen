"""BGP-related functionality for DevicesTab.

This module contains all BGP-specific methods extracted from devices_tab.py
to improve code organization and maintainability.
"""

from PyQt5.QtWidgets import (
    QTableWidgetItem, QMessageBox, QDialog, QTableWidget, 
    QPushButton, QVBoxLayout, QHBoxLayout, QLabel
)
from PyQt5.QtCore import Qt, QSize, QThread, pyqtSignal
from PyQt5.QtGui import QIcon
import requests
import logging

from utils.bgp import normalize_neighbor_ip
from utils.device_db_snapshot import FRESH_SEC, PENDING
from utils.devices_tab_background import in_background, side_by_side, tell, wait_for_turn
from utils.devices_tab_rows import device_cell, device_key, keeps_view, select_again
from utils.pending_apply import applied as edits_applied, edited, edits
from utils.qthread_keepalive import keep
from utils.server_errors import (
    answer_warnings, applied_line, keep_apply_warnings, protocol_errors, request_error_reason, response_reason)
from utils.table_look import set_table_look
logger = logging.getLogger(__name__)
import ipaddress
import json


# ── Removing BGP or OSPF (used by devices_tab_ospf.py and widgets/devices_tab.py too) ──
#
# Delete marks the whole protocol with {"_marked_for_removal": True}: it stays
# in the table as "Pending Removal" until the server confirmed. Deleting one
# address family turns it off and lists it in REMOVED_FAMILIES of the config
# that is left; the list is sent until the server answered 200.

CONFIG_KEYS = {"BGP": "bgp_config", "OSPF": "ospf_config", "IS-IS": "isis_config"}
REMOVED_FAMILIES = "_removed_address_families"
FAMILIES = {"ipv4": "IPv4", "ipv6": "IPv6"}         # key prefix in a config: name in the tables


def protocol_config(device, protocol):
    """The config of `protocol` (see CONFIG_KEYS) on `device`, {} if it has
    none. Old sessions keep it in a protocols dict."""
    if protocol == "IS-IS":
        from utils.devices_tab_isis import ISISHandler
        config = ISISHandler._isis_config(device)
    else:
        protocols = device.get("protocols")
        config = (protocols.get(protocol) if isinstance(protocols, dict) else None) or device.get(CONFIG_KEYS[protocol])
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except ValueError:
            config = None
    return config if isinstance(config, dict) else {}


def store_protocol_config(device, protocol, config):
    if isinstance(device.get("protocols"), dict):
        device["protocols"][protocol] = config
    else:
        device[CONFIG_KEYS[protocol]] = config


def flatten_protocols(device):
    """Turn an old protocols dict into the list used today, without losing
    the configs (and removal markers) in it."""
    protocols = device.get("protocols")
    if isinstance(protocols, dict):
        for protocol, key in CONFIG_KEYS.items():
            config = protocol_config(device, protocol)
            if config:
                device[key] = config
        device["protocols"] = sorted(protocols)


def drop_protocol(device, protocol):
    """Forget `protocol` on `device`, its label included."""
    device.pop(CONFIG_KEYS[protocol], None)
    protocols = device.get("protocols")
    if isinstance(protocols, dict):
        protocols.pop(protocol, None)
    elif isinstance(protocols, list) and protocol in protocols:
        protocols.remove(protocol)


def is_pending_removal(device, protocol):
    """True if Delete marked `protocol` for removal on this device."""
    return bool(protocol_config(device, protocol).get("_marked_for_removal"))


def real_config(config):
    """`config` without what only this client uses, or {} when nothing real is
    left of it (a removal marker is not a config)."""
    if not isinstance(config, dict) or config.get("_marked_for_removal"):
        return {}
    real = {k: v for k, v in config.items() if not str(k).startswith("_")}
    return real if any(v not in (None, "", {}, []) for v in real.values()) else {}


def active_families(device, protocol, config):
    """The address families that `config` (BGP or OSPF) turns on."""
    if not real_config(config):
        return set()
    if protocol == "BGP":
        return {af for af in FAMILIES
                if config.get(f"bgp_neighbor_{af}") and config.get(f"{af}_enabled") is not False}
    # Same rule as the OSPF table: no flag means "the device has such an address"
    return {af for af, name in FAMILIES.items()
            if config.get(f"{af}_enabled", bool(device.get(name)))}


def removed_families(device, protocol, config):
    """The deleted families listed in `config`. One that is on again is not
    deleted."""
    listed = {str(af).lower() for af in config.get(REMOVED_FAMILIES) or []}
    return sorted((listed & set(FAMILIES)) - active_families(device, protocol, config))


def families_on_server(device, protocol):
    """The address families of `protocol` the server may be running: the ones
    that are on here, and the deleted ones it did not confirm yet."""
    if is_pending_removal(device, protocol):
        return set(FAMILIES)
    config = protocol_config(device, protocol)
    return (active_families(device, protocol, config)
            | set(removed_families(device, protocol, config)))


def list_removed_families(device, protocol, config, removed=()):
    """Add `removed` to the deleted families in `config`, and take off the
    ones it turns on. So with families_on_server() of before a change, it
    lists what the change took away. Returns `config`."""
    config[REMOVED_FAMILIES] = [*(config.get(REMOVED_FAMILIES) or []), *removed]
    config[REMOVED_FAMILIES] = removed_families(device, protocol, config)
    if not config[REMOVED_FAMILIES]:
        del config[REMOVED_FAMILIES]
    return config


def with_route_pools(tab, table, go_on):
    """go_on(pools), when the servers of the chosen rows said which route
    pools they have: a client that was started anew knows none of them, and
    not those of other clients. A pool that is known here stays as it is here."""
    if getattr(tab, "_asking_for_pools", False):
        return
    devices = [tab._device_of_row(row, table) for row in {item.row() for item in table.selectedItems()}]
    servers = sorted({tab._get_server_url_from_interface(device.get("Interface", ""), device)
                      for device in devices if isinstance(device, dict)} - {None, ""})

    def ask(url):
        from widgets.add_bgp_route_dialog import pools_of_server
        try:
            return pools_of_server(url), ""
        except Exception as exc:
            return [], request_error_reason(exc)

    def answered(answers, _error):
        tab._asking_for_pools = False
        window = tab.main_window
        window.bgp_route_pools = pools = getattr(window, "bgp_route_pools", None) or []
        for found, _problem in answers or []:
            known = {pool.get("name") for pool in pools}
            pools.extend(pool for pool in found if pool["name"] not in known)
        problems = "; ".join(dict.fromkeys(problem for _found, problem in answers or [] if problem))
        if pools:
            if problems:
                tell(tab, f"The route pools of the server could not be fetched: {problems}.")
            return lambda: go_on(pools)
        return lambda: QMessageBox.warning(
            tab, "No Route Pools",
            f"The route pools could not be fetched from the server: {problems}." if problems else
            "No route pools have been defined.\n\n"
            "Please use 🗂️ 'Manage Route Pools' button (in Devices tab) to create pools first.")

    tab._asking_for_pools = True
    in_background(tab, lambda: side_by_side(ask, servers), answered, doing="Fetching the route pools from the server…")


def attached_pools(config):
    """The route pools attached in `config`, by neighbor IP (BGP) or by
    "IPv4" / "IPv6" (OSPF, where an old config has a list: those of IPv4)."""
    pools = config.get("route_pools") or {}
    if isinstance(pools, list):
        return {"IPv4": pools}
    return pools if isinstance(pools, dict) else {}


def unused_pools(device, protocol, config):
    """The keys in attached_pools() of a BGP neighbor that is gone, or of an
    OSPF family that is off."""
    active = active_families(device, protocol, config)
    if protocol == "BGP":
        used = {ip.strip() for af in active for ip in config[f"bgp_neighbor_{af}"].split(",")}
    elif active:
        used = {name for af, name in FAMILIES.items() if config.get(f"{af}_enabled", True)}
    else:
        return []                                      # Apply takes the flags from the database
    return [key for key in attached_pools(config) if key not in used]


def config_to_send(device, protocol, selected=()):
    """The config of `protocol` for a configure or apply request: the real
    fields, plus the families the server still has to remove. {} when there
    is none, or it is marked for removal. `selected`: the families ("IPv4")
    of a partial apply."""
    config = protocol_config(device, protocol)
    real = real_config(config)
    if not real:
        return {}
    removed = removed_families(device, protocol, config)
    unused = unused_pools(device, protocol, config)
    if unused:
        # An empty list detaches them. First, because that also takes routes away
        # which the pools of another neighbor need. In a partial apply not those
        # of the other family: the server may still use them.
        everything = removed or not selected
        real["route_pools"] = {
            **{key: [] for key in unused
               if everything or ("IPv6" if key == "IPv6" or ":" in key else "IPv4") in selected},
            **{key: pools for key, pools in attached_pools(config).items() if key not in unused}}
    return {**real, REMOVED_FAMILIES: removed} if removed else real


def _moved_neighbors(neighbors, before, after, chosen_here):
    """The neighbors of one family after Edit Device. `before` and `after`:
    the neighbor that its dialog makes of the gateway or the remote loopback.
    `chosen_here`: Use Loopback is on, or was."""
    if not neighbors or before == after:
        return neighbors or [after]
    if before in neighbors:
        return list(dict.fromkeys(after if ip == before else ip for ip in neighbors))
    return [after] if chosen_here else neighbors


def bgp_after_edit(stored, new, before, after, leased=False):
    """The BGP config after Edit Device: `new` is the answer of its dialog,
    which does not show all that `stored` has. `before` and `after`: the
    device before and after the edit. `leased`: its address comes by DHCP."""
    config = {**stored, **new}
    for key in ("bgp_keepalive", "bgp_hold_time"):      # not in the dialog
        if stored.get(key):
            config[key] = stored[key]
    local_as, remote_as = config.get("bgp_asn"), config.get("bgp_remote_asn")
    config["mode"] = "iBGP" if local_as and str(local_as) == str(remote_as) else "eBGP"
    if "bgp_mode" in stored:
        config["bgp_mode"] = config["mode"]

    pools = dict(attached_pools(stored))
    active = active_families(before, "BGP", stored)
    for af, name in FAMILIES.items():
        neighbor_key, source_key = f"bgp_neighbor_{af}", f"bgp_update_source_{af}"
        if not new.get(f"{af}_enabled"):
            config[neighbor_key] = config[source_key] = ""
            continue
        loopback_key = "bgp_remote_loopback_ip" + ("v6" if af == "ipv6" else "")
        was = str((stored.get(loopback_key) if stored.get("use_loopback_ip")
                   else before.get(f"{name} Gateway")) or "").strip()
        now = str(new.get(neighbor_key) or "").strip()
        if af in active:
            old = [ip.strip() for ip in stored[neighbor_key].split(",") if ip.strip()]
            if now or leased:
                neighbors = _moved_neighbors(
                    old, was, now or was, stored.get("use_loopback_ip") or new.get("use_loopback_ip"))
            elif before.get(name) and not after.get(name):
                neighbors = []                          # the address of this family is gone
            else:
                neighbors = [ip for ip in old if ip != was]     # so is a neighbor at the gateway
            config[neighbor_key] = ",".join(neighbors)
            if was in old and was not in neighbors and now in neighbors and pools.get(was):
                # The empty list detaches them from the former neighbor
                pools[now], pools[was] = [*pools.get(now, []), *pools[was]], []
        # Sessions that start at an address of the device follow it
        for key in (name, f"Loopback {name}"):
            if stored.get(source_key) and stored[source_key] == before.get(key):
                config[source_key] = after.get(key) or ""
                break
    if pools:
        config["route_pools"] = pools
    if config.get("bgp_neighbor_ipv4"):
        config["peer_ip"] = config["bgp_neighbor_ipv4"].split(",")[0]
    else:
        config.pop("peer_ip", None)
    return config


def forget_removed(tab, device, protocol, server_url, sent):
    """`server_url` answered 200 to a configure request with the config `sent`:
    forget the families and the route pools that it removed. Only the
    device's own server can say so."""
    if tab.isis_handler._isis_server_url(device, server_url) != server_url:
        return
    config = protocol_config(device, protocol)
    families = sent.get(REMOVED_FAMILIES, [])
    detached = [key for key in unused_pools(device, protocol, config)
                if attached_pools(sent).get(key) == []]
    if families:
        config[REMOVED_FAMILIES] = [af for af in config.get(REMOVED_FAMILIES) or []
                                    if str(af).lower() not in families]
        list_removed_families(device, protocol, config)
    if detached:
        config["route_pools"] = {key: pools for key, pools in attached_pools(config).items()
                                 if key not in detached}
    if families or detached:
        store_protocol_config(device, protocol, config)


def protocol_applied(device, protocol, families):
    """The server has these families of `protocol` as they are here. One that
    is off is part of every apply."""
    on = active_families(device, protocol, protocol_config(device, protocol))
    edits_applied(device, protocol, {*families, *(set(FAMILIES) - on)})


def protocols_to_send(device, protocols):
    """`protocols` without the ones marked for removal on `device`."""
    return [p for p in protocols if p not in CONFIG_KEYS or not is_pending_removal(device, p)]


def keep_pending_removals(device, row):
    """What to take over from `row`, the server's record of `device`. A
    removal of BGP or OSPF the server has not confirmed yet is kept. (IS-IS:
    ISISHandler.keep_pending_removal.)"""
    row = dict(row)
    for protocol in ("BGP", "OSPF"):
        key = CONFIG_KEYS[protocol]
        if is_pending_removal(device, protocol):
            row[key] = {"_marked_for_removal": True}
        elif removed_families(device, protocol, protocol_config(device, protocol)):
            row[key] = protocol_config(device, protocol)
        else:
            continue
        if "protocols" in row and protocol not in (row["protocols"] or []):
            row["protocols"] = [*(row["protocols"] or []), protocol]
    return row


def _still_configured(server_url, protocol, device_id):
    """Whether the server's own record of the device still has `protocol`.
    True as well when it cannot be read."""
    try:
        row = requests.get(f"{server_url}/api/device/database/devices/{device_id}", timeout=5)
        if row.status_code == 404:
            return False
        row = row.json() if row.status_code == 200 else None
        protocols = row["protocols"] if isinstance(row, dict) else None
    except Exception as e:
        logger.warning(f"[{protocol} CLEANUP] Could not read the device's record: {e}")
        return True
    return (not isinstance(row, dict) or protocol in (protocols or [])
            or bool(real_config(protocol_config(row, protocol))))


def ask_server_to_remove(server_url, protocol, device_id, timeout):
    """Remove `protocol` from one device: ("removed", ""), ("gone", "") when
    the server no longer has the device, or ("failed", why)."""
    try:
        response = requests.post(f"{server_url}/api/{protocol.lower()}/cleanup",
                                 json={"device_id": device_id}, timeout=timeout)
    except Exception as e:
        logger.warning(f"[{protocol} CLEANUP] {device_id}: {e}")
        return "failed", request_error_reason(e)
    if response.status_code == 404:
        return "gone", ""
    if response.status_code != 200:
        logger.error(f"[{protocol} CLEANUP] {device_id}: HTTP {response.status_code}: "
                     f"{response.text[:500]}")
        return "failed", response_reason(response)
    try:
        body = response.json()
    except Exception:
        body = None
    # Servers before v0.5.428 answer 200 even if they removed nothing.
    if (isinstance(body, dict) and body.get("docker_cleanup") is False
            and _still_configured(server_url, protocol, device_id)):
        logger.error(f"[{protocol} CLEANUP] {device_id}: 200, but nothing was removed")
        return "failed", "the server did not remove it (it may be an older version)"
    return "removed", ""


class _DeleteNotes:
    """Stands in for QMessageBox while several rows are deleted: the user has
    agreed once, and gets one list in the end."""

    def __init__(self):
        self.lines = []

    def question(self, *_args):
        return QMessageBox.Yes

    def information(self, _parent, title, text):
        # Only marked: the server was not asked.
        mark = "⚠️ " if title.endswith("Marked for Removal") else "✅ "
        self.lines.append(mark + " ".join(text.split()))

    def warning(self, _parent, _title, text):
        self.lines.append("❌ " + " ".join(text.split()))


def selected_families(table, family_column):
    """[(device id, "IPv4" / "IPv6")] of the selected rows, in their order.
    With both rows of a device: "", all of it. So is a blank cell, of an
    older session or while the table is built: nothing is left behind."""
    families = {}
    for row in sorted({item.row() for item in table.selectedItems()}):
        family = table.item(row, family_column)
        families.setdefault(device_key(table, row), set()).add(family.text() if family else "")
    return [(key, "" if len(found) > 1 else found.pop()) for key, found in families.items()]


def delete_rows(tab, protocol, targets, delete_one):
    """v0.5.428: Delete took the first selected row only and said nothing of
    the others. ``delete_one(*target, box)`` for each: (device id, address
    family or "" for all of it, ...). When a server has to be asked it returns
    (device id, ask, tell): ask() runs in a thread, ``tell(*answer)`` follows
    in the window's one."""
    targets = list(dict.fromkeys(targets))
    def shown_name(device_id):
        device = tab._find_device(device_id)
        return device.get("Device Name") if device else device_id
    shown = "\n".join("• " + " ".join(filter(None, (shown_name(device), *what)))
                      for device, *what in targets[:15])
    if len(targets) > 15:
        shown += f"\n… and {len(targets) - 15} more"
    if len(targets) > 1 and QMessageBox.question(
            tab, "Confirm Deletion", f"Delete {protocol} of these {len(targets)}?\n\n{shown}",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
        return
    boxes = [_DeleteNotes() for _ in targets] if len(targets) > 1 else [QMessageBox]
    jobs = [job for target, box in zip(targets, boxes) if (job := delete_one(*target, box))]

    def tell(answers):
        for (_id, _ask, tell_one), answer in zip(jobs, answers):
            tell_one(*answer)
        if len(targets) == 1:
            return
        from widgets.devices_tab import MultiDeviceResultsDialog
        lines = [line for notes in boxes for line in notes.lines]
        failed = sum(line.startswith("❌") for line in lines)
        summary = f"{len(targets) - failed} of {len(targets)} done." if failed else f"All {len(targets)} done."
        MultiDeviceResultsDialog(f"Delete {protocol}", summary, lines, tab).exec_()

    if not jobs:
        tell([])
        return
    names = ", ".join(shown_name(device_id) for device_id, *_ in jobs[:3]) + (", …" if len(jobs) > 3 else "")
    in_background(
        tab, lambda: [ask() for _id, ask, _tell in jobs],
        lambda answers, _error: lambda: tell(answers),
        doing=f"Deleting {protocol} of {names} on the server…",
        devices=[device_id for device_id, *_ in jobs])


def delete_protocol(tab, protocol, device, update_table, box=None):
    """Delete all of `protocol`, once the user agreed: mark it for removal
    here, and say what happened. For delete_rows() to ask the server that runs
    the device."""
    box = box or QMessageBox
    device_id = device.get("device_id")
    server_url = tab.isis_handler._isis_server_url(device, tab.get_server_url(silent=True))

    store_protocol_config(device, protocol, {"_marked_for_removal": True})
    update_table()
    if hasattr(tab.main_window, "save_session"):
        tab.main_window.save_session()

    if not (device_id and server_url):
        _tell_deleted(tab, protocol, device, box, "local", "")
        return None
    return (device_id, lambda: ask_server_to_remove(server_url, protocol, device_id, 10),
            lambda outcome, reason: _tell_deleted(
                tab, protocol, tab._find_device(device_id) or device, box, outcome, reason))


def _tell_deleted(tab, protocol, device, box, outcome, reason):
    """Say what the server did about a Delete."""
    name, apply = device.get("Device Name", ""), f"'Apply {protocol} Configuration'"
    # Not when it was added again while the server was asked
    marked = is_pending_removal(device, protocol)
    if outcome == "failed":
        box.warning(
            tab, f"{protocol} Not Removed from Server",
            f"Could not remove {protocol} for '{name}' from the server:\n{reason}\n\n"
            f"{protocol} may still be running there."
            + (f" It is marked for removal: click {apply} to try again." if marked else ""))
    elif outcome == "local":
        missing_tg = tab.isis_handler._isis_missing_tg(device)
        if missing_tg:
            next_step = (f"Its server ({missing_tg}) is not in this client, so {protocol} may "
                         f"still be running there. {apply} will remove it from this client only.")
        else:
            next_step = f"Select a server and click {apply} to remove it there."
        box.information(
            tab, f"{protocol} Configuration Marked for Removal",
            f"{protocol} for '{name}' is only marked for removal in this client; "
            f"the server was not contacted.\n\n{next_step}")
    else:
        done = ("was removed from the server" if outcome == "removed"
                else "is already gone from the server")
        box.information(
            tab, f"{protocol} Configuration Removed from Server",
            f"{protocol} for '{name}' {done}."
            + (f"\n\nClick {apply} to finish removing it from this client." if marked else ""))


def remove_protocol_from_devices(tab, protocol, devices, server_url):
    """Finish the pending removals: {"results": lines, "success_count",
    "failed_count"}. A device whose server did not confirm stays pending, so
    the next Apply tries again. No Qt calls: runs in the Apply workers."""
    results, success_count, failed_count = [], 0, 0
    wait_for_turn(devices)
    for device in devices:
        name, device_id = device.get("Device Name", "Unknown"), device.get("device_id")
        own_url = tab.isis_handler._isis_server_url(device, server_url)
        missing_tg = tab.isis_handler._isis_missing_tg(device)
        outcome, reason = "local", ""
        if not device_id:
            outcome, reason = "failed", "missing device ID"
        elif own_url:
            outcome, reason = ask_server_to_remove(own_url, protocol, device_id, 30)
        if outcome == "failed":
            results.append(f"❌ {name}: {protocol} not removed from the server: {reason}\n"
                           f"It is still marked for removal. Click Apply to try again.")
            failed_count += 1
            continue
        drop_protocol(device, protocol)
        edits_applied(device, protocol)
        success_count += 1
        if outcome == "removed":
            results.append(f"✅ {name}: {protocol} removed (server + local)")
        elif outcome == "gone":
            results.append(f"✅ {name}: {protocol} removed (already gone from the server)")
        else:
            why = (f"Its server ({missing_tg}) is not in this client, so {protocol} may still "
                   f"be running there." if missing_tg else "No server was asked.")
            results.append(f"⚠️ {name}: {protocol} removed locally only. {why}")
    return {"results": results, "success_count": success_count, "failed_count": failed_count}


def split_apply(tab, table, protocol, type_column):
    """What an Apply covers: (devices to configure, devices to remove
    `protocol` from, {device id: types of its selected rows}). No row
    selected means every device: see agrees_to_all()."""
    selected, chosen = {}, []
    for row in sorted({index.row() for index in table.selectedIndexes()}):
        device, kind = tab._device_of_row(row, table), table.item(row, type_column)
        chosen.append(device)
        if device:
            selected.setdefault(device.get("device_id"), set()).add(kind.text().strip() if kind else "")
    to_apply, to_remove = [], []
    for devices in tab.main_window.all_devices.values():
        for device in devices:
            if chosen and not any(device is one for one in chosen):
                continue
            if is_pending_removal(device, protocol):
                to_remove.append(device)
            elif real_config(protocol_config(device, protocol)):
                to_apply.append(device)
            elif selected:                  # listed in the table, but has no config
                to_remove.append(device)
    return to_apply, to_remove, selected


def agrees_to_all(tab, table, protocol, devices, verb="Apply"):
    """No row is selected, and Apply, Start or Stop goes to every device: ask
    once, unless that is only one."""
    if len(devices) < 2 or table.selectedIndexes():
        return True
    servers = {}
    for device in devices:
        servers[str(device.get("Interface") or "").partition(" - ")[0]] = tab._server_of(device)
    where = "".join(f"\n• {name} ({url or 'not in this client'})"
                    for name, url in servers.items()) if len(servers) > 1 else ""
    what = "Apply to" if verb == "Apply" else f"{verb} {protocol} on"
    return QMessageBox.question(
        tab, f"{verb} {protocol}",
        f"{what} all {len(devices)} devices?" + (f"\n\nThey are on these servers:{where}" if where else "")
        + f"\n\nNo row is selected. To {verb.lower()} only some, answer No and select their rows first.",
        QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes


def show_apply_results(tab, protocol, applied, removed):
    """One dialog for an Apply. Both arguments are shaped like the result of
    remove_protocol_from_devices()."""
    if applied["success_count"]:
        tab.refresh_stopped_devices()
    done = applied["success_count"] + removed["success_count"]
    failed = applied["failed_count"] + removed["failed_count"]
    lines = applied["results"] + removed["results"]
    if not failed and not any(line.startswith("⚠️") for line in lines):
        if applied["success_count"] and removed["success_count"]:
            title = f"{protocol} Operations Completed"
            message = (f"Successfully applied {protocol} to {applied['success_count']} device(s) "
                       f"and removed {protocol} from {removed['success_count']} device(s).")
        elif applied["success_count"]:
            title = f"{protocol} Applied Successfully"
            message = (f"{protocol} configuration applied successfully for "
                       f"{applied['success_count']} device(s).")
        else:
            title = f"{protocol} Removed Successfully"
            message = (f"{protocol} configuration removed successfully from "
                       f"{removed['success_count']} device(s).")
        QMessageBox.information(tab, title, message)
        return
    message = f"Completed {done} of {done + failed} {protocol} operations."
    if not failed:
        title = f"{protocol} Operations Completed"
    elif done:
        title = f"{protocol} Operations Partially Completed"
    else:
        title = f"{protocol} Operations Failed"
        message = f"Failed to complete any {protocol} operations."
    from widgets.devices_tab import MultiDeviceResultsDialog
    MultiDeviceResultsDialog(title, message, lines, tab).exec_()


def failed_apply_line(name, protocol, reason, removed):
    """The results line of a device whose config was not applied. `removed`:
    the deleted families it was to remove."""
    line = f"❌ {name}: {reason}"
    if removed:
        families = " and ".join(FAMILIES[af] for af in removed)
        line += (f"\nThe deleted {families} {protocol} may still be running on the server. "
                 f"Click Apply to try again.")
    return line


def add_pending_removal_row(table, device, protocol, type_column):
    """Show a deleted `protocol` until the server confirmed. Nothing in the
    row can be edited."""
    row = table.rowCount()
    table.insertRow(row)
    for column in range(table.columnCount()):
        item = device_cell(device, {0: None, type_column: "Pending Removal"}.get(column, ""))
        item.setFlags(item.flags() & ~Qt.ItemIsEditable)
        item.setToolTip(f"{protocol} is marked for removal. Click 'Apply {protocol} "
                        f"Configuration' to finish removing it.")
        table.setItem(row, column, item)


def say_already_marked(tab, protocol, name, box=None):
    """Delete was clicked on a "Pending Removal" row."""
    (box or QMessageBox).information(
        tab, "Already Marked for Removal",
        f"{protocol} for '{name}' is already marked for removal. Click 'Apply {protocol} "
        f"Configuration' to finish removing it.")


def say_marked_for_removal(tab, protocol, name):
    """Edit was clicked on a "Pending Removal" row."""
    QMessageBox.information(
        tab, "Marked for Removal",
        f"{protocol} for '{name}' is marked for removal. Click 'Apply {protocol} Configuration' "
        f"to finish removing it, or add {protocol} to the device again.")


def _find_neighbor(row, neighbor_ip):
    """(what the server said about this neighbor or None, all of the device)"""
    neighbors = row.get("bgp_neighbors")
    if isinstance(neighbors, str):
        try:
            neighbors = json.loads(neighbors)
        except ValueError:
            neighbors = None
    wanted = normalize_neighbor_ip(neighbor_ip)
    return next((neighbor for neighbor in neighbors or ()
                 if normalize_neighbor_ip(neighbor.get("neighbor_ip")) == wanted), None), neighbors


def _state_of_neighbor(row, neighbor_ip):
    """The state of one BGP neighbor from the server's row of the device. An
    older server only knows one state for all neighbors of an address family:
    with several, each was shown as "Established" when one of them was."""
    neighbor, neighbors = _find_neighbor(row, neighbor_ip)
    if neighbor:
        return neighbor.get("state") or "Unknown"
    if neighbors:
        return "Idle"                       # the server lists others, not this one
    family = "ipv6" if ":" in neighbor_ip else "ipv4"
    if row.get(f"bgp_{family}_established"):
        return "Established"
    state = row.get(f"bgp_{family}_state", "Unknown")
    return state if state != "Unknown" else "Idle"


def _same_network(address, mask, other):
    try:
        network = ipaddress.ip_interface(f"{str(address).split('/')[0]}/{mask}").network
        return ipaddress.ip_address(other.split("%")[0]) in network or ipaddress.ip_address(
            other.split("%")[0]).is_link_local
    except ValueError:
        return True                         # not known: no advice about a gateway


class BGPHandler:
    """Handler class for BGP-related functionality in DevicesTab."""
    
    def __init__(self, parent_tab):
        """Initialize BGP handler with reference to parent DevicesTab.
        
        Args:
            parent_tab: The DevicesTab instance that owns this handler.
        """
        self.parent = parent_tab
    

    def setup_bgp_subtab(self):
        """Setup the BGP sub-tab with BGP-specific functionality."""
        layout = QVBoxLayout(self.parent.bgp_subtab)
        # Tight chrome — matches the Devices tab so the action bar
        # sits flush against the bottom edge of the panel instead of
        # floating with default Qt margins (~11px on each side).
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(2)

        # BGP Neighbors Table - each neighbor IP gets its own row
        bgp_headers = ["Device", "BGP Status", "Neighbor Type", "Neighbor IP", "Source IP", "BGP Local AS", "BGP Remote AS", "State", "Routes", "Route Pools", "Keepalive", "Hold-time"]
        self.parent.bgp_table = QTableWidget(0, len(bgp_headers))
        self.parent.bgp_table.setWordWrap(False)  # else cut at a hyphen or a colon
        self.parent.bgp_table.setHorizontalHeaderLabels(bgp_headers)
        self.parent.BGP_COL = {h: i for i, h in enumerate(bgp_headers)}
        
        # Enable inline editing for the BGP table
        self.parent.bgp_table.setEditTriggers(QTableWidget.DoubleClicked | QTableWidget.EditKeyPressed)
        self.parent.bgp_table.setSelectionBehavior(QTableWidget.SelectRows)
        
        # Connect selection changed signal to update attach button state
        self.parent.bgp_table.selectionModel().selectionChanged.connect(self.on_bgp_selection_changed)
        
        # Connect cell changed signal for handling checkbox changes
        self.parent.bgp_table.cellChanged.connect(self.on_bgp_table_cell_changed)
        
        # v0.3.11: filter input ABOVE the table — parity with
        # Devices / Streams / L2 Emulation / Stateful TCP tabs. Shared
        # helper handles the cell-widget fallback + reapply hook.
        try:
            from utils.table_filter_bar import make_table_filter_row
            _bgp_filter_row, self.parent._bgp_filter_input = (
                make_table_filter_row(
                    table=self.parent.bgp_table,
                    columns=(
                        "Device", "Neighbor Type", "Neighbor IP",
                        "Source IP", "BGP Local AS", "BGP Remote AS",
                        "State",
                    ),
                    placeholder=(
                        "Device / Neighbor IP / AS / State …"
                    ),
                    tooltip=(
                        "Substring filter — Device / Neighbor / AS / "
                        "State columns. Case-insensitive."
                    ),
                )
            )
            self.parent.put_beside_tabs(self.parent.bgp_subtab, _bgp_filter_row)
        except Exception as _e:
            import logging as _lg
            _lg.warning(f"[BGP TAB] filter row unavailable: {_e}")

        # Section header removed — tab name + column headers carry it.
        set_table_look(self.parent.bgp_table)
        layout.addWidget(self.parent.bgp_table)

        # v0.2.88: empty-state placeholder. A fresh session with no
        # BGP configured used to render this table as a blank
        # rectangle — operators couldn't tell "no BGP yet" from
        # "broken connection".
        try:
            from widgets.empty_state_overlay import EmptyStateOverlay
            self.parent.bgp_empty_state = EmptyStateOverlay(
                self.parent.bgp_table,
                "No BGP neighbours configured.\n\n"
                "Add one with the Add button below, or configure "
                "BGP on a device via the main Devices table "
                "(right-click → Edit → enable BGP)."
            )
        except Exception:
            pass  # overlay is advisory; never block sub-tab render

        # v0.2.95: Delete-key shortcut + right-click context menu.
        # Lifts the v0.2.74/v0.2.85 main-Devices-table affordances
        # over to the BGP sub-tab so the keyboard + mouse-RMB UX is
        # the same wherever the operator is. Scoped to the table
        # widget so inline-edit Delete doesn't fire the row-delete.
        try:
            from PyQt5.QtWidgets import QShortcut, QMenu
            from PyQt5.QtGui import QKeySequence
            from PyQt5.QtCore import Qt as _Qt
            _bgp_del = QShortcut(
                QKeySequence(_Qt.Key_Delete), self.parent.bgp_table,
            )
            _bgp_del.setContext(_Qt.WidgetShortcut)
            _bgp_del.activated.connect(self.parent.prompt_delete_bgp)

            self.parent.bgp_table.setContextMenuPolicy(_Qt.CustomContextMenu)
            def _on_bgp_ctx(pos):
                menu = QMenu(self.parent.bgp_table)
                act_refresh = menu.addAction("Refresh BGP status")
                act_apply   = menu.addAction("Apply BGP configurations")
                menu.addSeparator()
                act_delete  = menu.addAction("Delete selected BGP")
                act = menu.exec_(self.parent.bgp_table.viewport().mapToGlobal(pos))
                if act is act_refresh:
                    try: self.parent.refresh_bgp_status()
                    except Exception: pass
                elif act is act_apply:
                    try: self.parent.apply_bgp_configurations()
                    except Exception: pass
                elif act is act_delete:
                    try: self.parent.prompt_delete_bgp()
                    except Exception: pass
            self.parent.bgp_table.customContextMenuRequested.connect(_on_bgp_ctx)
        except Exception:
            pass  # never block sub-tab render on shortcut/menu wiring
        
        # BGP action bar — same chrome as the Devices action row
        # (grey footer QFrame, BTN_BASE / BTN_APPLY styles, 28×24 px
        # buttons, vertical divider between config and runtime
        # groups). Previously this was a bare QHBoxLayout of stock
        # QPushButtons at 32×28 with no background, which looked like
        # a different application from the rest of the tab.
        from PyQt5.QtWidgets import QFrame
        from PyQt5.QtCore import Qt
        action_bar = QFrame()
        action_bar.setStyleSheet(
            "QFrame { background-color: #f3f4f6; "
            "border-top: 1px solid #e5e7eb; border-radius: 0; }"
        )
        bgp_controls = QHBoxLayout(action_bar)
        bgp_controls.setAlignment(Qt.AlignLeft)
        bgp_controls.setSpacing(6)
        bgp_controls.setContentsMargins(6, 4, 6, 4)

        BTN_BASE = (
            "QPushButton {"
            "  border: 1px solid #cbd5e1;"
            "  border-radius: 5px;"
            "  background-color: #ffffff;"
            "  padding: 0px;"
            "}"
            "QPushButton:hover { background-color: #f1f5f9; border-color: #94a3b8; }"
            "QPushButton:pressed { background-color: #e2e8f0; }"
            "QPushButton:disabled { background-color: #f9fafb; border-color: #e5e7eb; }"
        )
        BTN_APPLY = (
            "QPushButton {"
            "  border: 1px solid #2563eb;"
            "  border-radius: 5px;"
            "  background-color: #ffffff;"
            "  color: #1d4ed8;"
            "  padding: 0px;"
            "}"
            "QPushButton:hover { background-color: #eff6ff; border-color: #1d4ed8; }"
            "QPushButton:pressed { background-color: #dbeafe; }"
        )
        BTN_W, BTN_H, ICON_PX = 28, 24, 14

        def load_icon(filename: str) -> QIcon:
            from utils.qicon_loader import qicon
            return qicon("resources", f"icons/{filename}")

        def _bgp_btn(icon_name, tooltip, style=BTN_BASE):
            b = QPushButton()
            if icon_name:
                b.setIcon(load_icon(icon_name))
                b.setIconSize(QSize(ICON_PX, ICON_PX))
            b.setFixedSize(BTN_W, BTN_H)
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip(tooltip)
            b.setStyleSheet(style)
            return b

        # Config group (left)
        self.parent.add_bgp_button            = _bgp_btn("add.png",     "Add BGP")
        self.parent.edit_bgp_button           = _bgp_btn("edit.png",    "Edit BGP Configuration")
        self.parent.delete_bgp_button         = _bgp_btn("remove.png",  "Delete BGP Configuration")
        self.parent.attach_route_pools_button = _bgp_btn("readd.png",   "Attach Route Pools to BGP Neighbor")

        # Runtime group (right)
        self.parent.apply_bgp_button   = _bgp_btn("apply.png",   "Apply BGP configurations to server", style=BTN_APPLY)
        self.parent.bgp_start_button   = _bgp_btn("start.png",   "Start BGP")
        self.parent.bgp_stop_button    = _bgp_btn("stop.png",    "Stop BGP")
        self.parent.bgp_refresh_button = _bgp_btn("refresh.png", "Refresh BGP Status")

        # Wire signals
        self.parent.add_bgp_button.clicked.connect(self.parent.prompt_add_bgp)
        self.parent.edit_bgp_button.clicked.connect(self.parent.prompt_edit_bgp)
        self.parent.delete_bgp_button.clicked.connect(self.parent.prompt_delete_bgp)
        self.parent.attach_route_pools_button.clicked.connect(self.parent.prompt_attach_route_pools)
        self.parent.apply_bgp_button.clicked.connect(self.parent.apply_bgp_configurations)
        self.parent.bgp_start_button.clicked.connect(self.parent.start_bgp_protocol)
        self.parent.bgp_stop_button.clicked.connect(self.parent.stop_bgp_protocol)
        self.parent.bgp_refresh_button.clicked.connect(self.parent.refresh_bgp_status)

        # Layout: config | sep | runtime  (matches Devices action row)
        for b in (self.parent.add_bgp_button, self.parent.edit_bgp_button,
                  self.parent.delete_bgp_button, self.parent.attach_route_pools_button):
            bgp_controls.addWidget(b)

        sep = QLabel()
        sep.setFixedSize(1, BTN_H)
        sep.setStyleSheet("background-color: #cbd5e1; margin: 0 6px;")
        bgp_controls.addSpacing(4)
        bgp_controls.addWidget(sep)
        bgp_controls.addSpacing(4)

        for b in (self.parent.apply_bgp_button, self.parent.bgp_start_button,
                  self.parent.bgp_stop_button, self.parent.bgp_refresh_button):
            bgp_controls.addWidget(b)

        bgp_controls.addStretch(1)
        layout.addWidget(action_bar)


    def refresh_bgp_status(self):
        """Refresh BGP neighbor status.

        Probe scope:
          * If specific BGP-table rows are selected, hit the
            per-device /api/bgp/status/<id> for each unique device —
            cheaper than re-probing the entire fleet, and writes the
            same fields to the DB on the server side.
          * If nothing is selected, fall back to the
            /api/bgp/monitor/force-check fleet-wide probe.

        Either way, kick the probe before re-rendering the table so
        the UI doesn't just re-display whatever the periodic 30s
        monitor last wrote.
        """
        try:
            import requests
            server_url = self.parent.get_server_url(silent=True)
            if not server_url:
                return

            # The devices of the selected BGP rows, each on its own server.
            selected_device_ids = {}
            try:
                tbl = self.parent.bgp_table
                for row in {it.row() for it in tbl.selectedItems()}:
                    device = self.parent._device_of_row(row, tbl)
                    own_url = device and self.parent._server_of(device)
                    if own_url and device.get("device_id"):
                        selected_device_ids[device["device_id"]] = own_url
            except Exception as sel_exc:
                logger.debug(f"[BGP REFRESH] selection scan failed: {sel_exc}")

            # v0.5.426 (audit stream-NN3): both the selective per-
            # device GET loop (timeout=10 each) and the fleet-wide
            # force-check POST (timeout=15) now run on a background
            # QThread. Pre-fix the Refresh BGP button could freeze
            # the UI for N × 10s (selective, N selected devices) or
            # 15s (force-check) on an unreachable server. Table
            # repaint from cache still schedules at the end so the
            # UI stays responsive even when the server is dead.
            from PyQt5.QtCore import QThread, pyqtSignal, QTimer

            class _BgpRefreshWorker(QThread):
                finished_probe = pyqtSignal()

                def __init__(self, url, sel_ids):
                    super().__init__()
                    self._url = url
                    self._sel = sel_ids

                def run(self):
                    if self._sel:
                        for did, own_url in self._sel.items():
                            try:
                                r = requests.get(
                                    f"{own_url}/api/bgp/status/{did}", timeout=10
                                )
                                if r.status_code == 200:
                                    logger.info(f"[BGP REFRESH] selective probe OK for {did}")
                                else:
                                    logger.warning(
                                        f"[BGP REFRESH] selective probe HTTP {r.status_code} for {did}"
                                    )
                            except Exception as exc:
                                logger.warning(
                                    f"[BGP REFRESH] selective probe failed for {did}: {exc}"
                                )
                    else:
                        try:
                            fc = requests.post(
                                f"{self._url}/api/bgp/monitor/force-check", timeout=15
                            )
                            if fc.status_code == 200:
                                logger.info("[BGP REFRESH] force-check OK")
                            else:
                                logger.warning(f"[BGP REFRESH] force-check returned HTTP {fc.status_code}")
                        except Exception as exc:
                            logger.warning(f"[BGP REFRESH] force-check failed (will show cached state): {exc}")
                    self.finished_probe.emit()

            _w = _BgpRefreshWorker(server_url, selected_device_ids)
            def _after_probe():
                # The probe just rewrote the DB rows: render from a fetch made after it.
                self.parent.device_db_snapshot.refresh_after_write("bgp", self.parent.update_bgp_table)
            _w.finished_probe.connect(_after_probe)
            try:
                from utils.qthread_keepalive import keep as _keep
                _keep(_w)
            except Exception:
                pass
            _w.start()
            if selected_device_ids:
                logger.info(
                    f"[BGP REFRESH] BGP status refresh scheduled "
                    f"(selective, {len(selected_device_ids)} device(s), async)"
                )
            else:
                logger.info("[BGP REFRESH] BGP status refresh scheduled (fleet, async)")
        except Exception as e:
            logger.error(f"Error refreshing BGP status: {e}")


    def on_bgp_selection_changed(self):
        """Update attach button tooltip when selection changes."""
        selection_model = self.parent.bgp_table.selectionModel()
        total_rows = self.parent.bgp_table.rowCount()
        selected_count = len(selection_model.selectedRows()) if selection_model else 0
        
        # Keep the same icon, just update tooltip
        if selected_count == total_rows and total_rows > 0:
            self.parent.attach_route_pools_button.setToolTip("Attach Route Pools to All BGP Neighbors")
        else:
            self.parent.attach_route_pools_button.setToolTip("Attach Route Pools to BGP Neighbor")



    def _routes_item(self, device_id, neighbor_ip, state):
        """The cell with the routes of a session. It was "0" for every one,
        also when the neighbor had sent some."""
        found, row = self.parent.device_db_snapshot.lookup(device_id)
        neighbor = _find_neighbor(row, neighbor_ip)[0] if found != PENDING and row else None
        received, sent = ((neighbor or {}).get(f"prefixes_{way}") for way in ("received", "sent"))
        if state != "Established":
            item = QTableWidgetItem("0")
        elif received is None:              # an older server does not say
            item = QTableWidgetItem("")
            item.setToolTip("This server does not tell how many routes there are.")
        else:
            item = QTableWidgetItem(f"{received} in / {sent or 0} out")
            item.setToolTip(f"{received} routes accepted from {neighbor_ip}, {sent or 0} sent to it.")
        item.setFlags(item.flags() & ~Qt.ItemIsEditable)
        return item

    def _get_single_bgp_neighbor_state(self, device_id, neighbor_ip, device_info=None):
        """Helper function to get BGP state for a single neighbor (used in parallel execution)."""
        try:
            return self.parent._get_bgp_neighbor_state(device_id, neighbor_ip, device_info)
        except Exception as e:
            logging.error(f"[BGP PARALLEL] Error getting state for {neighbor_ip}: {e}")
            return "Error"


    def _get_bgp_neighbor_state_from_database(self, device_id, neighbor_ip, device_info=None):
        """The state of this neighbor, as the server saw it last."""
        try:
            found, row = self.parent.device_db_snapshot.lookup(device_id)
            if found == PENDING:
                return "Checking"
            if row is None:
                return "Unknown"
            if row.get("status", "Unknown") != "Running":
                return "Device Not Started"
            state = _state_of_neighbor(row, neighbor_ip)
            if state == "Established" or not device_info:
                return state
            # The address family of the neighbor counts: a device with IPv6
            # only was "Device Not Configured", also when its BGP was up.
            family = "IPv6" if ":" in neighbor_ip else "IPv4"
            address = device_info.get(family) or row.get(
                "dhcp_lease_ip6" if family == "IPv6" else "dhcp_lease_ip")
            if not address:
                return "Device Not Configured" if state in ("Idle", "Unknown") else state
            gateway = device_info.get(f"{family} Gateway") or (
                family == "IPv4" and device_info.get("Gateway")) or row.get(
                "dhcp_lease_gateway6" if family == "IPv6" else "dhcp_lease_gateway")
            mask = device_info.get(f"{family.lower()}_mask") or ("64" if family == "IPv6" else "24")
            if not gateway and not _same_network(address, mask, neighbor_ip):
                return "Gateway Not Configured"
            return state
        except Exception as e:
            logger.debug(f"[DEBUG] Error getting BGP state for {neighbor_ip}: {e}")
            return "Unknown"


    def _get_bgp_neighbor_state(self, device_id, neighbor_ip, device_info=None):
        """Get BGP neighbor state - now uses database instead of direct server check"""
        return self.parent._get_bgp_neighbor_state_from_database(device_id, neighbor_ip, device_info)


    @keeps_view("bgp")
    def update_bgp_table(self, neighbors=None):
        """Update the BGP table with neighbor information - one row per neighbor IP."""
        # Don't rebuild while the user has an inline editor open in this
        # table — a rebuild (setRowCount + setItem) would discard the edit
        # and close the editor. Monitoring repaints on its next pass once
        # the editor closes; explicit refreshes run with no editor open,
        # so they're unaffected. (Same class of fix as the Streams table.)
        try:
            from utils.qt_table_guard import table_has_open_editor
            if table_has_open_editor(self.parent.bgp_table):
                # A render queued on a fetch would be lost: retry it.
                if self.parent.device_db_snapshot.is_delivering():
                    self.parent.device_db_snapshot.defer("bgp", self.parent.update_bgp_table)
                return
        except Exception:
            pass

        # Auto-start BGP monitoring if we have BGP devices and monitoring is not active
        if not self.parent.bgp_monitoring_active:
            has_bgp_devices = False
            for iface, devices in self.parent.main_window.all_devices.items():
                for device in devices:
                    if "protocols" in device and "BGP" in device["protocols"]:
                        # Handle both old format (dict) and new format (list)
                        if isinstance(device["protocols"], dict):
                            bgp_config = device["protocols"]["BGP"]
                        else:
                            bgp_config = device.get("bgp_config", {})
                        
                        if not bgp_config.get("_marked_for_removal", False):
                            has_bgp_devices = True
                            break
                if has_bgp_devices:
                    break
            
            if has_bgp_devices:
                logger.info("[BGP AUTO-START] Auto-starting BGP monitoring for existing BGP devices")
                self.parent.start_bgp_monitoring()

        # Block cellChanged signals while we rebuild the table — without
        # this, every setItem() below fires the on_bgp_table_cell_changed
        # handler, which interprets each populate write as a user edit
        # and triggers save_session(). With the periodic BGP monitor
        # auto-started for any BGP device (it polls every ~20–30s), this
        # caused save_session() to fire every 23s — the periodic save
        # noise the user was seeing in the logs. Mirrors the same guard
        # already applied in update_ospf_table / update_isis_table.
        #
        # QSignalBlocker is RAII-style — restores the previous block
        # state when the variable goes out of scope at function return,
        # so we don't have to wrap the rest of the method in try/finally.
        from PyQt5.QtCore import QSignalBlocker
        _bgp_signal_blocker = QSignalBlocker(self.parent.bgp_table)  # noqa: F841

        if neighbors is not None:
            # Update from server data - one row per neighbor
            # OPTIMIZATION: Use setRowCount with final count instead of clear+insertRow for better performance
            neighbor_count = len(neighbors)
            current_rows = self.parent.bgp_table.rowCount()
            
            # Only resize if needed to avoid unnecessary UI updates
            if neighbor_count != current_rows:
                self.parent.bgp_table.setRowCount(neighbor_count)
            
            # Disable sorting temporarily for faster updates.
            # v0.2.91: also snapshot the operator's chosen sort column
            # + direction so the rebuild doesn't blow away their
            # "Sort by State" / "Sort by Local AS" pick.
            was_sorting_enabled = self.parent.bgp_table.isSortingEnabled()
            from utils.table_sort_state import capture_sort_state
            _bgp_sort_state = capture_sort_state(self.parent.bgp_table)
            if was_sorting_enabled:
                self.parent.bgp_table.setSortingEnabled(False)
            
            for row, neighbor in enumerate(neighbors):
                
                # Debug: Check if neighbor is a dict or list
                if not isinstance(neighbor, dict):
                    logger.warning(f"[BGP TABLE DEBUG] Warning: neighbor is not a dict, it's {type(neighbor)}: {neighbor}")
                    continue
                
                device_name = neighbor.get("device", "Unknown")
                neighbor_ip = neighbor.get("neighbor_ip", "")
                neighbor_type = "IPv6" if ":" in neighbor_ip else "IPv4"
                bgp_status = neighbor.get("state", "Idle")
                
                # Device name (column 0)
                self.parent.bgp_table.setItem(row, 0, device_cell(neighbor, device_name))
                
                # BGP Status (column 1) - Icon only, no text or background color
                bgp_status_item = QTableWidgetItem("")  # Empty text, icon only
                if bgp_status == "Established":
                    bgp_status_item.setIcon(self.parent.green_dot)
                    bgp_status_item.setToolTip("BGP Established")
                elif bgp_status == "Stopping":
                    bgp_status_item.setIcon(self.parent.yellow_dot)
                    bgp_status_item.setToolTip("BGP Stopping")
                elif bgp_status in ["Idle", "Connect", "Active"]:
                    bgp_status_item.setIcon(self.parent.orange_dot)
                    bgp_status_item.setToolTip(f"BGP {bgp_status}")
                elif bgp_status in ["Unknown", "Unknown (No Gateway)", "Gateway Not Configured", "Device Not Configured"]:
                    bgp_status_item.setIcon(self.parent.red_dot)
                    bgp_status_item.setToolTip(f"BGP {bgp_status}")
                else:
                    bgp_status_item.setIcon(self.parent.orange_dot)
                    bgp_status_item.setToolTip(f"BGP {bgp_status}")
                bgp_status_item.setFlags(bgp_status_item.flags() & ~Qt.ItemIsEditable)
                self.parent.bgp_table.setItem(row, 1, bgp_status_item)
                
                # Neighbor Type (column 2)
                self.parent.bgp_table.setItem(row, 2, QTableWidgetItem(neighbor_type))
                
                # Neighbor IP (column 3)
                self.parent.bgp_table.setItem(row, 3, QTableWidgetItem(neighbor_ip))
                
                # Source IP (column 4)
                source_ip = neighbor.get("source_ip", "")
                self.parent.bgp_table.setItem(row, 4, QTableWidgetItem(source_ip))
                
                # Local AS (column 5)
                self.parent.bgp_table.setItem(row, 5, QTableWidgetItem(str(neighbor.get("local_as", ""))))
                
                # Remote AS (column 6)
                self.parent.bgp_table.setItem(row, 6, QTableWidgetItem(str(neighbor.get("remote_as", ""))))
                
                # State (column 7)
                self.parent.bgp_table.setItem(row, 7, QTableWidgetItem(neighbor.get("state", "Idle")))
                
                # Routes (column 8)
                self.parent.bgp_table.setItem(row, 8, QTableWidgetItem(str(neighbor.get("routes", 0))))
                
                # Route Pools (column 9) - Try to find device and get route pools
                # OPTIMIZATION: Cache device lookup to avoid repeated nested loops
                route_pools_str = ""
                if not hasattr(self, '_device_cache'):
                    self._device_cache = {}
                if device_name not in self._device_cache:
                    # Build cache on first access
                    for iface, devices in self.parent.main_window.all_devices.items():
                        for dev in devices:
                            dev_name = dev.get("Device Name")
                            if dev_name:
                                self._device_cache[dev_name] = dev
                
                dev = self._device_cache.get(device_name)
                if dev:
                    bgp_cfg = dev.get("bgp_config", {})
                    route_pools = bgp_cfg.get("route_pools", {}).get(neighbor_ip, [])
                    route_pools_str = ", ".join(route_pools) if route_pools else ""
                pool_item = QTableWidgetItem(route_pools_str)
                pool_item.setToolTip(f"Attached route pools: {route_pools_str if route_pools_str else 'None'}")
                self.parent.bgp_table.setItem(row, 9, pool_item)
                
                # Keepalive (column 10) - Default 30 seconds
                keepalive = neighbor.get("keepalive", "30")
                keepalive_item = QTableWidgetItem(str(keepalive))
                keepalive_item.setToolTip("BGP Keepalive timer in seconds (default: 30)")
                self.parent.bgp_table.setItem(row, 10, keepalive_item)
                
                # Hold-time (column 11) - Default 90 seconds
                hold_time = neighbor.get("hold_time", "90")
                hold_time_item = QTableWidgetItem(str(hold_time))
                hold_time_item.setToolTip("BGP Hold-time timer in seconds (default: 90)")
                self.parent.bgp_table.setItem(row, 11, hold_time_item)
            
            # Re-enable sorting if it was enabled, then restore the
            # operator's pre-rebuild sort column + direction.
            if was_sorting_enabled:
                self.parent.bgp_table.setSortingEnabled(True)
                from utils.table_sort_state import restore_sort_state
                restore_sort_state(self.parent.bgp_table, _bgp_sort_state)
        else:
            # Update from device configurations - one row per neighbor IP
            try:
                self.parent.device_db_snapshot.ensure_fresh("bgp", self.parent.update_bgp_table)

                # Get selected interfaces from server_tree (same logic as device table)
                selected_interfaces = set()
                if hasattr(self.parent.main_window, 'server_tree') and self.parent.main_window.server_tree:
                    tree = self.parent.main_window.server_tree
                    for item in tree.selectedItems():
                        parent = item.parent()
                        if parent:
                            # Extract TG ID from custom widget (QWidget with QLabel)
                            tg_id = None
                            tg_id_widget = tree.itemWidget(parent, 0)
                            if tg_id_widget:
                                tg_id_label = tg_id_widget.findChild(QLabel)
                                if tg_id_label:
                                    tg_id = tg_id_label.text().strip()
                            
                            # Fallback: extract from server_interfaces using parent index
                            if not tg_id:
                                parent_index = tree.indexOfTopLevelItem(parent)
                                if parent_index >= 0 and hasattr(self.parent.main_window, "server_interfaces"):
                                    if parent_index < len(self.parent.main_window.server_interfaces):
                                        server = self.parent.main_window.server_interfaces[parent_index]
                                        tg_id = f"TG {server.get('tg_id', '0')}"
                            
                            # If still no TG ID, try text(0) as last resort
                            if not tg_id:
                                tg_id = parent.text(0).strip()
                            
                            port_name = item.text(0).replace("• ", "").strip()  # Remove bullet prefix
                            if tg_id and port_name:
                                selected_interfaces.add(f"{tg_id} - {port_name}")  # Match server tree format
                
                # Using selected interfaces or all devices
                
                self.parent.bgp_table.setRowCount(0)
                
                bgp_device_count = 0
                # Use same filtering logic as device table - show only selected interfaces
                interfaces_to_show = selected_interfaces if selected_interfaces else list(self.parent.main_window.all_devices.keys())
                for iface in interfaces_to_show:
                    # Check both new format and old format for backward compatibility
                    devices = self.parent.main_window.all_devices.get(iface, [])
                    if not devices:
                        # Try old format with "Port:" and bullet
                        old_format = iface.replace(" - ", " - Port: • ")
                        devices = self.parent.main_window.all_devices.get(old_format, [])
                    if not devices:
                        continue
                    for device in devices:
                        # v0.5.428: the marker has no neighbors, so the row
                        # used to vanish before the removal was finished.
                        if is_pending_removal(device, "BGP"):
                            add_pending_removal_row(self.parent.bgp_table, device, "BGP", 2)
                            continue
                        if "protocols" in device and "BGP" in device["protocols"]:
                            # Handle both old format (dict) and new format (list)
                            if isinstance(device["protocols"], dict):
                                bgp_config = device["protocols"]["BGP"]
                            else:
                                bgp_config = device.get("bgp_config", {})
                            
                            bgp_device_count += 1
                            
                            # Get IPv4 neighbor IPs
                            ipv4_neighbors = bgp_config.get("bgp_neighbor_ipv4", "")
                            ipv4_ips = [ip.strip() for ip in ipv4_neighbors.split(",") if ip.strip()] if ipv4_neighbors else []
                            
                            # Get IPv6 neighbor IPs
                            ipv6_neighbors = bgp_config.get("bgp_neighbor_ipv6", "")
                            ipv6_ips = [ip.strip() for ip in ipv6_neighbors.split(",") if ip.strip()] if ipv6_neighbors else []
                            
                            # Create rows for IPv4 neighbors
                            for ipv4_ip in ipv4_ips:
                                row = self.parent.bgp_table.rowCount()
                                self.parent.bgp_table.insertRow(row)
                                
                                # Device name (column 0)
                                self.parent.bgp_table.setItem(row, 0, device_cell(device))
                                
                                # BGP Status (column 1) - Icon only, no text or background color
                                bgp_state = self.parent._get_bgp_neighbor_state(device.get("device_id"), ipv4_ip, device)
                                bgp_status_item = QTableWidgetItem("")  # Empty text, icon only
                                if bgp_state == "Established":
                                    bgp_status_item.setIcon(self.parent.green_dot)
                                    bgp_status_item.setToolTip("BGP Established")
                                elif bgp_state in ["Idle", "Connect", "Active"]:
                                    bgp_status_item.setIcon(self.parent.orange_dot)
                                    bgp_status_item.setToolTip(f"BGP {bgp_state}")
                                elif bgp_state == "Checking":
                                    bgp_status_item.setToolTip("Checking BGP status…")
                                elif bgp_state in ["Unknown", "Unknown (No Gateway)", "Gateway Not Configured", "Device Not Configured", "Device Not Started"]:
                                    bgp_status_item.setIcon(self.parent.red_dot)
                                    bgp_status_item.setToolTip(f"BGP {bgp_state}")
                                elif "No Gateway" in bgp_state:
                                    bgp_status_item.setIcon(self.parent.orange_dot)
                                    bgp_status_item.setToolTip(bgp_state)
                                else:
                                    bgp_status_item.setIcon(self.parent.orange_dot)
                                    bgp_status_item.setToolTip(f"BGP {bgp_state}")
                                bgp_status_item.setFlags(bgp_status_item.flags() & ~Qt.ItemIsEditable)
                                self.parent.bgp_table.setItem(row, 1, bgp_status_item)
                                
                                # Neighbor Type (column 2)
                                self.parent.bgp_table.setItem(row, 2, QTableWidgetItem("IPv4"))
                                
                                # Neighbor IP (column 3)
                                self.parent.bgp_table.setItem(row, 3, QTableWidgetItem(ipv4_ip))
                                
                                # Source IP (column 4)
                                source_ipv4 = bgp_config.get("bgp_update_source_ipv4", "")
                                self.parent.bgp_table.setItem(row, 4, QTableWidgetItem(source_ipv4))
                                
                                # Local AS (column 5)
                                self.parent.bgp_table.setItem(row, 5, QTableWidgetItem(bgp_config.get("bgp_asn", "")))
                                
                                # Remote AS (column 6)
                                self.parent.bgp_table.setItem(row, 6, QTableWidgetItem(bgp_config.get("bgp_remote_asn", "")))
                                
                                # State (column 7) - get real BGP state
                                self.parent.bgp_table.setItem(row, 7, QTableWidgetItem(bgp_state))
                                
                                # Routes (column 8)
                                self.parent.bgp_table.setItem(row, 8, self._routes_item(
                                    device.get("device_id"), ipv4_ip, bgp_state))
                                
                                # Route Pools (column 9) - show attached pool names
                                route_pools = bgp_config.get("route_pools", {}).get(ipv4_ip, [])
                                pool_names = ", ".join(route_pools) if route_pools else ""
                                pool_item = QTableWidgetItem(pool_names)
                                pool_item.setToolTip(f"Attached route pools: {pool_names if pool_names else 'None'}")
                                self.parent.bgp_table.setItem(row, 9, pool_item)
                                
                                # Keepalive (column 10) - Default 30 seconds
                                keepalive = bgp_config.get("bgp_keepalive", "30")
                                keepalive_item = QTableWidgetItem(str(keepalive))
                                keepalive_item.setToolTip("BGP Keepalive timer in seconds (default: 30)")
                                self.parent.bgp_table.setItem(row, 10, keepalive_item)
                                
                                # Hold-time (column 11) - Default 90 seconds
                                hold_time = bgp_config.get("bgp_hold_time", "90")
                                hold_time_item = QTableWidgetItem(str(hold_time))
                                hold_time_item.setToolTip("BGP Hold-time timer in seconds (default: 90)")
                                self.parent.bgp_table.setItem(row, 11, hold_time_item)
                            
                            # Create rows for IPv6 neighbors
                            for ipv6_ip in ipv6_ips:
                                row = self.parent.bgp_table.rowCount()
                                self.parent.bgp_table.insertRow(row)
                                
                                # Device name (column 0)
                                self.parent.bgp_table.setItem(row, 0, device_cell(device))
                                
                                # BGP Status (column 1) - Icon only, no text or background color
                                bgp_state = self.parent._get_bgp_neighbor_state(device.get("device_id"), ipv6_ip, device)
                                bgp_status_item = QTableWidgetItem("")  # Empty text, icon only
                                if bgp_state == "Established":
                                    bgp_status_item.setIcon(self.parent.green_dot)
                                    bgp_status_item.setToolTip("BGP Established")
                                elif bgp_state in ["Idle", "Connect", "Active"]:
                                    bgp_status_item.setIcon(self.parent.orange_dot)
                                    bgp_status_item.setToolTip(f"BGP {bgp_state}")
                                elif bgp_state == "Checking":
                                    bgp_status_item.setToolTip("Checking BGP status…")
                                elif bgp_state in ["Unknown", "Unknown (No Gateway)", "Gateway Not Configured", "Device Not Configured", "Device Not Started"]:
                                    bgp_status_item.setIcon(self.parent.red_dot)
                                    bgp_status_item.setToolTip(f"BGP {bgp_state}")
                                elif "No Gateway" in bgp_state:
                                    bgp_status_item.setIcon(self.parent.orange_dot)
                                    bgp_status_item.setToolTip(bgp_state)
                                else:
                                    bgp_status_item.setIcon(self.parent.orange_dot)
                                    bgp_status_item.setToolTip(f"BGP {bgp_state}")
                                bgp_status_item.setFlags(bgp_status_item.flags() & ~Qt.ItemIsEditable)
                                self.parent.bgp_table.setItem(row, 1, bgp_status_item)
                                
                                # Neighbor Type (column 2)
                                self.parent.bgp_table.setItem(row, 2, QTableWidgetItem("IPv6"))
                                
                                # Neighbor IP (column 3)
                                self.parent.bgp_table.setItem(row, 3, QTableWidgetItem(ipv6_ip))
                                
                                # Source IP (column 4)
                                source_ipv6 = bgp_config.get("bgp_update_source_ipv6", "")
                                self.parent.bgp_table.setItem(row, 4, QTableWidgetItem(source_ipv6))
                                
                                # Local AS (column 5)
                                self.parent.bgp_table.setItem(row, 5, QTableWidgetItem(bgp_config.get("bgp_asn", "")))
                                
                                # Remote AS (column 6)
                                self.parent.bgp_table.setItem(row, 6, QTableWidgetItem(bgp_config.get("bgp_remote_asn", "")))
                                
                                # State (column 7) - get real BGP state
                                self.parent.bgp_table.setItem(row, 7, QTableWidgetItem(bgp_state))
                                
                                # Routes (column 8)
                                self.parent.bgp_table.setItem(row, 8, self._routes_item(
                                    device.get("device_id"), ipv6_ip, bgp_state))
                                
                                # Route Pools (column 9) - show attached pool names
                                route_pools = bgp_config.get("route_pools", {}).get(ipv6_ip, [])
                                pool_names = ", ".join(route_pools) if route_pools else ""
                                pool_item = QTableWidgetItem(pool_names)
                                pool_item.setToolTip(f"Attached route pools: {pool_names if pool_names else 'None'}")
                                self.parent.bgp_table.setItem(row, 9, pool_item)
                                
                                # Keepalive (column 10) - Default 30 seconds
                                keepalive = bgp_config.get("bgp_keepalive", "30")
                                keepalive_item = QTableWidgetItem(str(keepalive))
                                keepalive_item.setToolTip("BGP Keepalive timer in seconds (default: 30)")
                                self.parent.bgp_table.setItem(row, 10, keepalive_item)
                                
                                # Hold-time (column 11) - Default 90 seconds
                                hold_time = bgp_config.get("bgp_hold_time", "90")
                                hold_time_item = QTableWidgetItem(str(hold_time))
                                hold_time_item.setToolTip("BGP Hold-time timer in seconds (default: 90)")
                                self.parent.bgp_table.setItem(row, 11, hold_time_item)
                
                # BGP table updated
                # v0.3.11: reapply any active substring filter so it
                # survives this rebuild. Without this, the periodic
                # refresh would un-hide every row mid-typing.
                try:
                    from utils.table_filter_bar import reapply_filter
                    reapply_filter(getattr(self.parent, "_bgp_filter_input", None))
                except Exception:
                    pass
            except Exception as e:
                logger.error(f"Error updating BGP table: {e}")


    def _safe_update_bgp_table(self):
        """Safely update BGP table (for parallel execution)."""
        try:
            logger.info("[PROTOCOL REFRESH] Refreshing BGP table...")
            self.parent.update_bgp_table()
        except Exception as e:
            logging.error(f"[BGP REFRESH ERROR] {e}")
    

    def _apply_bgp_to_server_sync(self, server_url, device_info):
        """Apply BGP configuration synchronously (for use in background workers)."""
        import requests
        
        try:
            device_name = device_info.get("Device Name", "")
            device_id = device_info.get("device_id", "")
            
            bgp_config = config_to_send(device_info, "BGP")
            
            if not bgp_config:
                return True  # No BGP config to apply
            
            # Get IPv4/IPv6 from device_info, with fallback to database if not available
            # This is important for DHCP server devices where IPv4 might not be in device_info
            ipv4 = device_info.get("IPv4", "")
            ipv6 = device_info.get("IPv6", "")
            
            # If IPv4/IPv6 not in device_info, try to get from database
            if not ipv4 or not ipv6:
                try:
                    import requests
                    device_response = requests.get(f"{server_url}/api/device/{device_id}", timeout=10)
                    if device_response.status_code == 200:
                        device_data = device_response.json()
                        if not ipv4:
                            ipv4 = device_data.get("ipv4_address", "")
                        if not ipv6:
                            ipv6 = device_data.get("ipv6_address", "")
                except Exception as e:
                    logging.warning(f"[BGP APPLY] Could not retrieve device data from server: {e}")
            
            # Prepare BGP payload using the configure endpoint (same as the original)
            bgp_payload = {
                "device_id": device_id,
                "device_name": device_name,
                "interface": device_info.get("Interface", ""),
                "vlan": device_info.get("VLAN", "0"),
                "ipv4": ipv4,
                "ipv6": ipv6,
                "ipv4_mask": device_info.get("ipv4_mask", "24"),
                "ipv6_mask": device_info.get("ipv6_mask", "64"),
                "gateway": device_info.get("Gateway", ""),  # Keep for backward compatibility
                "ipv4_gateway": device_info.get("IPv4 Gateway", ""),  # Include IPv4 gateway for static route
                "ipv6_gateway": device_info.get("IPv6 Gateway", ""),  # Include IPv6 gateway for static route
                "bgp_config": bgp_config,
                "all_route_pools": getattr(self.parent.main_window, 'bgp_route_pools', [])  # Include all route pools for generation
            }
            
            # Make synchronous request to the configure endpoint
            response = requests.post(f"{server_url}/api/device/bgp/configure", json=bgp_payload, timeout=(10, 60))
            if response.status_code == 200:
                forget_removed(self.parent, device_info, "BGP", server_url, bgp_config)
                # v0.5.197: server now returns non-fatal `warnings`
                # (e.g. attached pool doesn't exist on server). Stash
                # them on device_info so the outer apply path can
                # surface a toast — same pattern as _apply_error.
                # (v0.5.428: added to those of the Device Apply before it.)
                keep_apply_warnings(device_info, response)
                return True

            # Surface the actual server error so the caller can show
            # something more useful than "BGP configuration failed
            # (check server logs)". Try to extract a structured
            # `error` field first; fall back to the raw response
            # body (truncated). Stashed on device_info["_apply_error"]
            # so devices_tab.py's apply path picks it up.
            err_msg = f"HTTP {response.status_code}"
            try:
                body = response.json()
                if isinstance(body, dict):
                    err_msg = body.get("error") or body.get("message") or err_msg
                    # Some BGP errors carry a `details` field with
                    # the FRR vtysh stderr — include it for context.
                    details = body.get("details") or body.get("stderr")
                    if details:
                        err_msg = f"{err_msg} — {str(details)[:200]}"
            except Exception:
                # Non-JSON or empty body
                if response.text:
                    err_msg = f"{err_msg}: {response.text[:200]}"
            full_err = f"BGP configure: {err_msg}"
            logger.error(
                f"[BGP APPLY] {device_name} configure failed → {full_err}"
            )
            device_info["_apply_error"] = full_err
            return False

        except Exception as e:
            logger.error(f"Exception in sync BGP apply for '{device_name}': {e}")
            device_info["_apply_error"] = f"BGP configure: {request_error_reason(e)}"
            return False
    

    def _set_bgp_interim_stopping_state(self, device_id, selected_neighbors):
        """Set interim 'Stopping' state for selected BGP neighbors."""
        logger.info(f"[BGP INTERIM] Setting 'Stopping' state for device {device_id}, neighbors: {selected_neighbors}")
        
        # Find rows in BGP table that match the device and selected neighbors
        for row in range(self.parent.bgp_table.rowCount()):
            device_item = self.parent.bgp_table.item(row, 0)  # Device column
            neighbor_item = self.parent.bgp_table.item(row, 3)  # Neighbor IP column
            
            if device_item and neighbor_item:
                table_device_name = device_item.text()
                table_neighbor_ip = neighbor_item.text()
                
                # Check if this row matches our device
                if device_key(self.parent.bgp_table, row) == device_id:
                    # If specific neighbors are selected, only set stopping for those
                    # If no specific neighbors, set stopping for all neighbors of this device
                    if not selected_neighbors or table_neighbor_ip in selected_neighbors:
                        # Set the status to "Stopping" with yellow dot
                        status_item = QTableWidgetItem("")
                        status_item.setIcon(self.parent.yellow_dot)
                        status_item.setToolTip("BGP Stopping")
                        status_item.setFlags(status_item.flags() & ~Qt.ItemIsEditable)
                        self.parent.bgp_table.setItem(row, 1, status_item)
                        
                        logger.info(f"[BGP INTERIM] Set 'Stopping' state for {table_device_name} -> {table_neighbor_ip}")


    def prompt_attach_route_pools(self):
        """Open dialog to attach route pools to selected BGP neighbors (Step 2: Attach to BGP)."""
        # Get selection from BGP table (not devices table)
        selected_items = self.parent.bgp_table.selectedItems()
        if not selected_items:
            # No rows selected - select all rows
            total_rows = self.parent.bgp_table.rowCount()
            if total_rows > 0:
                self.parent.bgp_table.selectAll()
                logger.info(f"[BGP TABLE] All {total_rows} rows selected")
                return
            else:
                QMessageBox.warning(self.parent, "No BGP Neighbors", "No BGP neighbors are configured. Please add BGP neighbors first.")
                return
        
        with_route_pools(self.parent, self.parent.bgp_table, self._attach_route_pools)

    def _attach_route_pools(self, available_pools):
        """The dialog, for the rows that are chosen now."""
        selected_items = self.parent.bgp_table.selectedItems()

        # Collect all selected BGP neighbors
        selected_neighbors = []
        processed_devices = set()
        
        for item in selected_items:
            row = item.row()
            device_name = self.parent.bgp_table.item(row, 0).text()  # Device column
            neighbor_ip = self.parent.bgp_table.item(row, 3).text()  # Neighbor IP column
            
            # Avoid duplicates
            neighbor_key = (device_key(self.parent.bgp_table, row), neighbor_ip)
            if neighbor_key in processed_devices:
                continue
            processed_devices.add(neighbor_key)
            
            device_info = self.parent._device_of_row(row, self.parent.bgp_table)
            
            if not device_info:
                logger.warning(f"[BGP ROUTE POOLS] Warning: Could not find device '{device_name}'")
                continue
            
            # Ensure device_info is a dictionary - handle list case
            if not isinstance(device_info, dict):
                logger.warning(f"[BGP ROUTE POOLS] Warning: device_info is not a dict for '{device_name}', it's {type(device_info)}")
                # Try to extract dict from list if it's a list
                if isinstance(device_info, list) and len(device_info) > 0:
                    logger.info(f"[BGP ROUTE POOLS] Attempting to extract dict from list...")
                    device_info = device_info[0] if isinstance(device_info[0], dict) else None
                    if device_info is None:
                        logger.info(f"[BGP ROUTE POOLS] Could not extract dict from list for '{device_name}'")
                        continue
                else:
                    continue
            
            # Final check - ensure device_info is now a dict
            if not isinstance(device_info, dict):
                logger.error(f"[BGP ROUTE POOLS] Final check failed: device_info is still not a dict for '{device_name}'")
                continue
            
            if is_pending_removal(device_info, "BGP"):
                continue
            
            # Get BGP config for this device
            # Check if BGP is in the protocols list
            protocols = device_info.get("protocols", [])
            if not isinstance(protocols, list) or "BGP" not in protocols:
                logger.warning(f"[BGP ROUTE POOLS] Warning: Device '{device_name}' does not have BGP configured")
                continue
            
            # Get the actual BGP configuration
            bgp_config = device_info.get("bgp_config", {})
            if not bgp_config:
                logger.warning(f"[BGP ROUTE POOLS] Warning: Device '{device_name}' does not have BGP configuration")
                continue
            
            selected_neighbors.append({
                "device_name": device_name,
                "neighbor_ip": neighbor_ip,
                "device_info": device_info,
                "bgp_config": bgp_config
            })
        
        if not selected_neighbors:
            QMessageBox.warning(self.parent, "No Valid BGP Neighbors", 
                              "No valid BGP neighbors found in the selection.")
            return
        
        # If only one neighbor, use the original dialog
        if len(selected_neighbors) == 1:
            neighbor = selected_neighbors[0]
            device_name = neighbor["device_name"]
            neighbor_ip = neighbor["neighbor_ip"]
            bgp_config = neighbor["bgp_config"]
            
            # Get existing attached pool names for this BGP neighbor
            if "route_pools" not in bgp_config:
                bgp_config["route_pools"] = {}
            
            attached_pool_names = bgp_config["route_pools"].get(neighbor_ip, [])
            
            # Open dialog
            from widgets.add_bgp_route_dialog import AttachRoutePoolsDialog
            dialog = AttachRoutePoolsDialog(self.parent, 
                                            device_name=f"{device_name} → {neighbor_ip}", 
                                            available_pools=available_pools,
                                            attached_pools=attached_pool_names,
                                            bgp_config=bgp_config)
            if dialog.exec_() != dialog.Accepted:
                return
            
            # Get selected pools
            selected_pools = dialog.get_attached_pools()
            
            # Save to BGP config (per neighbor IP)
            bgp_config["route_pools"][neighbor_ip] = selected_pools
            
            # Mark device as needing apply
            edited(neighbor["device_info"], "BGP", ["ipv6" if ":" in neighbor_ip else "ipv4"])
            
            # Save to session
            self.parent.main_window.save_session()
            
            # Refresh BGP table to show updated pool assignments
            self.parent.update_bgp_table()
            
            # Calculate total routes
            total_routes = 0
            for pool_name in selected_pools:
                for pool in available_pools:
                    if pool["name"] == pool_name:
                        total_routes += pool["count"]
                        break
            
            logger.info(f"[BGP ROUTE POOLS] Attached {len(selected_pools)} pool(s) ({total_routes} routes) to BGP neighbor {neighbor_ip} on device '{device_name}'")
            QMessageBox.information(self.parent, "Route Pools Attached", 
                                  f"Attached {len(selected_pools)} route pool(s) to BGP neighbor {neighbor_ip}.\n\n"
                                  f"Device: {device_name}\n"
                                  f"Total routes to advertise: {total_routes}\n\n"
                                  f"Click 'Apply BGP' to configure routes on server.")
            return
        
        # Multiple neighbors selected - show dialog for bulk attachment
        from PyQt5.QtWidgets import (
            QDialog,
            QVBoxLayout,
            QLabel,
            QListWidget,
            QDialogButtonBox,
            QGroupBox,
        )
        
        class BulkAttachRoutePoolsDialog(QDialog):
            def __init__(self, parent, selected_neighbors, available_pools):
                super().__init__(parent)
                self.selected_neighbors = selected_neighbors
                self.available_pools = available_pools
                self.setWindowTitle("Attach Route Pools to Multiple BGP Neighbors")
                self.setFixedSize(600, 400)
                self.setup_ui()
            
            def setup_ui(self):
                layout = QVBoxLayout(self)
                
                # Selected neighbors info
                neighbors_group = QGroupBox("Selected BGP Neighbors")
                neighbors_layout = QVBoxLayout(neighbors_group)
                
                neighbors_text = f"Selected {len(self.selected_neighbors)} BGP neighbor(s)"
                neighbors_label = QLabel(neighbors_text)
                neighbors_label.setWordWrap(True)
                neighbors_layout.addWidget(neighbors_label)
                layout.addWidget(neighbors_group)
                
                # Available pools
                pools_group = QGroupBox("Available Route Pools")
                pools_layout = QVBoxLayout(pools_group)
                
                self.pools_list = QListWidget()
                self.pools_list.setSelectionMode(QListWidget.MultiSelection)
                
                for pool in self.available_pools:
                    pool_item = f"{pool['name']} - {pool['subnet']} ({pool['count']} routes)"
                    self.pools_list.addItem(pool_item)
                
                pools_layout.addWidget(self.pools_list)
                layout.addWidget(pools_group)
                
                # Buttons
                button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
                button_box.accepted.connect(self.accept)
                button_box.rejected.connect(self.reject)
                layout.addWidget(button_box)
            
            def get_selected_pools(self):
                selected_items = self.pools_list.selectedItems()
                selected_pool_names = []
                for item in selected_items:
                    pool_name = item.text().split(" - ")[0]
                    selected_pool_names.append(pool_name)
                return selected_pool_names
        
        # Open bulk dialog
        dialog = BulkAttachRoutePoolsDialog(self.parent, selected_neighbors, available_pools)
        if dialog.exec_() != dialog.Accepted:
            return
        
        # Get selected pools
        selected_pools = dialog.get_selected_pools()
        
        if not selected_pools:
            QMessageBox.warning(self.parent, "No Pools Selected", "Please select at least one route pool to attach.")
            return
        
        # Apply to all selected neighbors
        total_neighbors = 0
        total_routes = 0
        
        for neighbor in selected_neighbors:
            device_name = neighbor["device_name"]
            neighbor_ip = neighbor["neighbor_ip"]
            bgp_config = neighbor["bgp_config"]
            
            # Initialize route_pools if not exists
            if "route_pools" not in bgp_config:
                bgp_config["route_pools"] = {}
            
            # Save to BGP config (per neighbor IP)
            bgp_config["route_pools"][neighbor_ip] = selected_pools
            
            # Mark device as needing apply
            edited(neighbor["device_info"], "BGP", ["ipv6" if ":" in neighbor_ip else "ipv4"])
            
            total_neighbors += 1
            
            # Calculate routes for this neighbor
            for pool_name in selected_pools:
                for pool in available_pools:
                    if pool["name"] == pool_name:
                        total_routes += pool["count"]
                        break
        
        # Save to session
        self.parent.main_window.save_session()
        
        # Refresh BGP table to show updated pool assignments
        self.parent.update_bgp_table()
        
        logger.info(f"[BGP ROUTE POOLS] Attached {len(selected_pools)} pool(s) to {total_neighbors} BGP neighbor(s)")
        QMessageBox.information(self.parent, "Route Pools Attached", 
                              f"Successfully attached {len(selected_pools)} route pool(s) to {total_neighbors} BGP neighbor(s).\n\n"
                              f"Total routes to advertise: {total_routes}\n\n"
                              f"Click 'Apply BGP' to configure routes on server.")


    def prompt_add_bgp(self):
        """Add BGP configuration to selected device."""
        selected_items = self.parent.devices_table.selectedItems()
        if not selected_items:
            QMessageBox.warning(self.parent, "No Selection", "Please select a device to add BGP configuration.")
            return

        row = selected_items[0].row()
        device = self.parent._device_in_row(row)    # another row can be there after the dialog
        device_name = self.parent.devices_table.item(row, self.parent.COL["Device Name"]).text()
        
        # Get device IP addresses and gateway addresses from the table
        device_ipv4 = self.parent.devices_table.item(row, self.parent.COL["IPv4"]).text() if self.parent.devices_table.item(row, self.parent.COL["IPv4"]) else ""
        device_ipv6 = self.parent.devices_table.item(row, self.parent.COL["IPv6"]).text() if self.parent.devices_table.item(row, self.parent.COL["IPv6"]) else ""
        gateway_ipv4 = self.parent.devices_table.item(row, self.parent.COL["IPv4 Gateway"]).text() if self.parent.devices_table.item(row, self.parent.COL["IPv4 Gateway"]) else ""
        gateway_ipv6 = self.parent.devices_table.item(row, self.parent.COL["IPv6 Gateway"]).text() if self.parent.devices_table.item(row, self.parent.COL["IPv6 Gateway"]) else ""
        
        from widgets.add_bgp_dialog import AddBgpDialog
        dialog = AddBgpDialog(self.parent, device_name, edit_mode=False, device_ipv4=device_ipv4, device_ipv6=device_ipv6, gateway_ipv4=gateway_ipv4, gateway_ipv6=gateway_ipv6)
        if dialog.exec_() != dialog.Accepted:
            return

        bgp_config = dialog.get_values()
        
        # Update the device with BGP configuration
        self.parent._update_device_protocol(device, "BGP", bgp_config)


    def prompt_edit_bgp(self):
        """Edit BGP configuration for selected device."""
        selected_items = self.parent.bgp_table.selectedItems()
        if not selected_items:
            QMessageBox.warning(self.parent, "No Selection", "Please select a BGP configuration to edit.")
            return

        # Get unique rows from selection
        selected_rows = set()
        for item in selected_items:
            selected_rows.add(item.row())
        
        if len(selected_rows) > 1:
            QMessageBox.warning(self.parent, "Multiple Selection", "Please select only one BGP configuration to edit.")
            return
        
        row = list(selected_rows)[0]
        device_name = self.parent.bgp_table.item(row, 0).text()  # Device column
        
        # Detect which address family is selected (IPv4 or IPv6)
        neighbor_type_item = self.parent.bgp_table.item(row, 2)  # Column 2 is "Neighbor Type"
        if neighbor_type_item:
            protocol_type = neighbor_type_item.text().strip()
            is_ipv6 = protocol_type == "IPv6"
        else:
            # Fallback: assume IPv4 if not found
            is_ipv6 = False
        
        device_info = self.parent._device_of_row(row, self.parent.bgp_table)
        
        if device_info and is_pending_removal(device_info, "BGP"):
            say_marked_for_removal(self.parent, "BGP", device_name)
            return
        if not device_info or "protocols" not in device_info or "BGP" not in device_info["protocols"]:
            QMessageBox.warning(self.parent, "No BGP Configuration", f"No BGP configuration found for device '{device_name}'.")
            return

        # Get device IP addresses and gateway addresses from device_info
        device_ipv4 = device_info.get("IPv4", "")
        device_ipv6 = device_info.get("IPv6", "")
        gateway_ipv4 = device_info.get("IPv4 Gateway", "")
        gateway_ipv6 = device_info.get("IPv6 Gateway", "")

        # Handle both old format (dict) and new format (list)
        if isinstance(device_info["protocols"], dict):
            current_bgp = device_info["protocols"]["BGP"]
        else:
            current_bgp = device_info.get("bgp_config", {})
        
        # Create dialog with current BGP configuration in edit mode
        from widgets.add_bgp_dialog import AddBgpDialog
        dialog = AddBgpDialog(self.parent, device_name, edit_mode=True, device_ipv4=device_ipv4, device_ipv6=device_ipv6, gateway_ipv4=gateway_ipv4, gateway_ipv6=gateway_ipv6)
        
        # Pre-populate the dialog with current values (common fields)
        dialog.bgp_mode_combo.setCurrentText(current_bgp.get("bgp_mode", "eBGP"))
        dialog.bgp_asn_input.setText(current_bgp.get("bgp_asn", ""))
        dialog.bgp_remote_asn_input.setText(current_bgp.get("bgp_remote_asn", ""))
        
        # Pre-populate timer fields
        dialog.bgp_keepalive_input.setValue(int(current_bgp.get("bgp_keepalive", "30")))
        dialog.bgp_hold_time_input.setValue(int(current_bgp.get("bgp_hold_time", "90")))
        
        # Pre-populate only the selected address family's fields
        if is_ipv6:
            # Editing IPv6 row - only show IPv6 fields
            dialog.ipv4_enabled.setChecked(False)
            dialog.ipv6_enabled.setChecked(True)
            
            # Get the specific IPv6 neighbor IP from the selected row
            neighbor_ip_item = self.parent.bgp_table.item(row, 3)  # Column 3 is "Neighbor IP"
            if neighbor_ip_item:
                selected_neighbor_ipv6 = neighbor_ip_item.text().strip()
                # Get all IPv6 neighbors and update the selected one
                all_ipv6_neighbors = [ip.strip() for ip in current_bgp.get("bgp_neighbor_ipv6", "").split(",") if ip.strip()]
                # Pre-populate with all IPv6 neighbors (the selected one will be updated)
                dialog.bgp_neighbor_ipv6_input.setText(current_bgp.get("bgp_neighbor_ipv6", ""))
                dialog.bgp_update_source_ipv6_input.setText(current_bgp.get("bgp_update_source_ipv6", ""))
            else:
                dialog.bgp_neighbor_ipv6_input.setText(current_bgp.get("bgp_neighbor_ipv6", ""))
                dialog.bgp_update_source_ipv6_input.setText(current_bgp.get("bgp_update_source_ipv6", ""))
            
            # Clear IPv4 fields
            dialog.bgp_neighbor_ipv4_input.clear()
            dialog.bgp_update_source_ipv4_input.clear()
        else:
            # Editing IPv4 row - only show IPv4 fields
            dialog.ipv4_enabled.setChecked(True)
            dialog.ipv6_enabled.setChecked(False)
            
            # Get the specific IPv4 neighbor IP from the selected row
            neighbor_ip_item = self.parent.bgp_table.item(row, 3)  # Column 3 is "Neighbor IP"
            if neighbor_ip_item:
                selected_neighbor_ipv4 = neighbor_ip_item.text().strip()
                # Get all IPv4 neighbors and update the selected one
                all_ipv4_neighbors = [ip.strip() for ip in current_bgp.get("bgp_neighbor_ipv4", "").split(",") if ip.strip()]
                # Pre-populate with all IPv4 neighbors (the selected one will be updated)
                dialog.bgp_neighbor_ipv4_input.setText(current_bgp.get("bgp_neighbor_ipv4", ""))
                dialog.bgp_update_source_ipv4_input.setText(current_bgp.get("bgp_update_source_ipv4", ""))
            else:
                dialog.bgp_neighbor_ipv4_input.setText(current_bgp.get("bgp_neighbor_ipv4", ""))
                dialog.bgp_update_source_ipv4_input.setText(current_bgp.get("bgp_update_source_ipv4", ""))
            
            # Clear IPv6 fields
            dialog.bgp_neighbor_ipv6_input.clear()
            dialog.bgp_update_source_ipv6_input.clear()
        
        if dialog.exec_() != dialog.Accepted:
            return

        new_bgp_config = dialog.get_values()
        
        # Preserve existing route pools when editing
        if "route_pools" in current_bgp:
            new_bgp_config["route_pools"] = current_bgp["route_pools"]
        
        # Merge with existing BGP config to preserve the other address family
        merged_bgp_config = current_bgp.copy()
        
        # Only update the selected address family's configuration
        if is_ipv6:
            # Update IPv6 fields only
            merged_bgp_config["bgp_neighbor_ipv6"] = new_bgp_config.get("bgp_neighbor_ipv6", "")
            merged_bgp_config["bgp_update_source_ipv6"] = new_bgp_config.get("bgp_update_source_ipv6", "")
            merged_bgp_config["ipv6_enabled"] = new_bgp_config.get("ipv6_enabled", True)
        else:
            # Update IPv4 fields only
            merged_bgp_config["bgp_neighbor_ipv4"] = new_bgp_config.get("bgp_neighbor_ipv4", "")
            merged_bgp_config["bgp_update_source_ipv4"] = new_bgp_config.get("bgp_update_source_ipv4", "")
            merged_bgp_config["ipv4_enabled"] = new_bgp_config.get("ipv4_enabled", True)
        
        # Update common fields (these apply to both families)
        merged_bgp_config["bgp_mode"] = new_bgp_config.get("bgp_mode", merged_bgp_config.get("bgp_mode", "eBGP"))
        merged_bgp_config["bgp_asn"] = new_bgp_config.get("bgp_asn", merged_bgp_config.get("bgp_asn", ""))
        merged_bgp_config["bgp_remote_asn"] = new_bgp_config.get("bgp_remote_asn", merged_bgp_config.get("bgp_remote_asn", ""))
        merged_bgp_config["bgp_keepalive"] = new_bgp_config.get("bgp_keepalive", merged_bgp_config.get("bgp_keepalive", "30"))
        merged_bgp_config["bgp_hold_time"] = new_bgp_config.get("bgp_hold_time", merged_bgp_config.get("bgp_hold_time", "90"))
        
        # Update the device using the protocol update method
        self.parent._update_device_protocol(device_info, "BGP", merged_bgp_config)
        
        select_again(self.parent.bgp_table, device_info, 2, "IPv6" if is_ipv6 else "IPv4")
        
        # Save session
        if hasattr(self.parent.main_window, "save_session"):
            self.parent.main_window.save_session()


    def prompt_delete_bgp(self):
        """Delete BGP configuration for the row-selected device / neighbor.

        v0.5.207: parity with OSPF v0.5.205, adapted for BGP's
        per-neighbor row model. Pre-fix the handler read only
        column 0 (device name) and always fired
        `/api/bgp/cleanup` for the whole device — so a click on
        ANY neighbor row nuked EVERY BGP session on that router
        (both AFs, every peer). BGP's blast radius per click was
        worse than OSPF's because the BGP table shows one row
        per neighbor per AF (`bgp_headers` at line 41), so a
        device with 4 peers had 4 rows and any one Delete
        wiped all four.

        New semantics:
          * Read the row's Neighbor Type (col 2) + Neighbor IP
            (col 3). Remove ONLY that specific neighbor IP from
            the AF's comma-separated `bgp_neighbor_ipv4` or
            `bgp_neighbor_ipv6` string. `/api/bgp/cleanup` is
            SKIPPED — whole-device cleanup would drop all other
            peers too. Save + refresh; next Apply BGP
            Configuration reconciles via the v0.5.199 cleanup-
            then-configure path.
          * If BOTH neighbor lists become empty after the
            removal, this was the last peer → full-device
            removal, same shape as pre-fix (marks bgp_config for
            removal and fires `/api/bgp/cleanup`).
          * Row with no scope info (blank Neighbor IP or a
            transitional cell) falls through to full removal so
            nothing gets silently orphaned.
        """
        selected_items = self.parent.bgp_table.selectedItems()
        if not selected_items:
            QMessageBox.warning(self.parent, "No Selection", "Please select a BGP configuration to delete.")
            return

        # Column 0 = Device, 2 = Neighbor Type, 3 = Neighbor IP.
        # See `bgp_headers` at line 41 of this file.
        table, targets = self.parent.bgp_table, []
        for row in sorted({item.row() for item in selected_items}):
            targets.append((device_key(table, row), *(
                item.text().strip() if item else ""
                for item in (table.item(row, 2), table.item(row, 3)))))
        delete_rows(self.parent, "BGP", targets, self._delete_bgp)

    def _delete_bgp(self, device_id, neighbor_type, neighbor_ip, box):
        """Delete one neighbor, or all of BGP with the last one."""
        device_info = self.parent._find_device(device_id)
        device_name = device_info.get("Device Name", "") if device_info else device_id

        if device_info and is_pending_removal(device_info, "BGP"):
            say_already_marked(self.parent, "BGP", device_name, box)
            return
        if not (device_info and "protocols" in device_info
                and "BGP" in device_info["protocols"]):
            box.warning(self.parent, "No BGP Configuration",
                        f"No BGP configuration found for device '{device_name}'.")
            return

        # Extract current bgp_config in a format-agnostic way
        # (handles both old dict `protocols["BGP"]` layout and
        # new list layout with sibling `bgp_config`).
        if isinstance(device_info["protocols"], dict):
            bgp_config = device_info["protocols"].get("BGP", {}) or {}
        else:
            bgp_config = device_info.get("bgp_config", {}) or {}

        # Peel out the current per-AF neighbor lists. Comma-
        # separated strings per `on_bgp_table_cell_changed` at
        # ~line 1516-1520.
        def _split(csv):
            return [ip.strip() for ip in (csv or "").split(",") if ip.strip()]
        ipv4_ips = _split(bgp_config.get("bgp_neighbor_ipv4", ""))
        ipv6_ips = _split(bgp_config.get("bgp_neighbor_ipv6", ""))

        # Per-neighbor removal — only when the row provides both
        # scope pieces AND the neighbor is actually in the
        # config's list AND removing it leaves at least one
        # other neighbor. Otherwise fall through to full-removal.
        can_scope = (
            neighbor_type in ("IPv4", "IPv6")
            and neighbor_ip
            and (
                (neighbor_type == "IPv4" and neighbor_ip in ipv4_ips)
                or (neighbor_type == "IPv6" and neighbor_ip in ipv6_ips)
            )
        )

        if can_scope:
            # Compute post-removal state.
            new_ipv4 = [ip for ip in ipv4_ips if ip != neighbor_ip] \
                if neighbor_type == "IPv4" else list(ipv4_ips)
            new_ipv6 = [ip for ip in ipv6_ips if ip != neighbor_ip] \
                if neighbor_type == "IPv6" else list(ipv6_ips)

            if new_ipv4 or new_ipv6:
                # At least one peer survives → per-neighbor path.
                reply = box.question(
                    self.parent, "Confirm Deletion",
                    f"Remove {neighbor_type} BGP neighbor {neighbor_ip} "
                    f"from '{device_name}'?\n\n"
                    f"Other BGP peers on this device will keep running.\n"
                    f"Click 'Apply BGP Configuration' after to sync.",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if reply != QMessageBox.Yes:
                    return
                bgp_config["bgp_neighbor_ipv4"] = ",".join(new_ipv4)
                bgp_config["bgp_neighbor_ipv6"] = ",".join(new_ipv6)
                # If the AF lost its last peer, flip its enable
                # flag off so the table + apply pipeline treat
                # the AF as retired. v0.5.428: also when it had no
                # flag (the server takes that as on), and list it
                # for the server: with a row of the other AF selected,
                # Apply told the server to leave this one alone.
                af = neighbor_type.lower()
                removed = [] if bgp_config[f"bgp_neighbor_{af}"] else [af]
                if removed:
                    bgp_config[f"{af}_enabled"] = False
                if neighbor_ip in attached_pools(bgp_config):
                    bgp_config["route_pools"] = {**bgp_config["route_pools"], neighbor_ip: []}
                store_protocol_config(device_info, "BGP", list_removed_families(
                    device_info, "BGP", bgp_config, removed))
                edited(device_info, "BGP", [af])

                self.parent.update_bgp_table()
                if hasattr(self.parent.main_window, "save_session"):
                    self.parent.main_window.save_session()

                box.information(
                    self.parent, "BGP Neighbor Removed",
                    f"{neighbor_type} BGP neighbor {neighbor_ip} "
                    f"removed from '{device_name}'. Click 'Apply BGP "
                    f"Configuration' to sync the change to the server."
                )
                return
            # else: neighbor list would be empty → fall through
            # to full-device removal below.

        # Full removal path — original semantics.
        reply = box.question(
            self.parent, "Confirm Deletion",
            f"Are you sure you want to delete BGP configuration for '{device_name}'?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply != QMessageBox.Yes:
            return

        return delete_protocol(self.parent, "BGP", device_info, self.parent.update_bgp_table, box)


    def on_bgp_table_cell_changed(self, row, column):
        """Handle cell changes in BGP table - handles inline editing with separate rows per neighbor."""
        # Get table items with null checks
        device_item = self.parent.bgp_table.item(row, 0)
        if not device_item:
            return
        device_info = self.parent._device_of_row(row, self.parent.bgp_table)
        
        if device_info and "protocols" in device_info and "BGP" in device_info["protocols"]:
            # Handle both old format (dict) and new format (list)
            if isinstance(device_info["protocols"], dict):
                bgp_config = device_info["protocols"]["BGP"]
            else:
                bgp_config = device_info.get("bgp_config", {})
            before_edit = dict(bgp_config)
            
            if column == 3:  # Neighbor IP changed (column 3 after adding BGP Status)
                neighbor_ip_item = self.parent.bgp_table.item(row, 3)
                neighbor_type_item = self.parent.bgp_table.item(row, 2)
                
                if neighbor_ip_item and neighbor_type_item:
                    neighbor_ip = neighbor_ip_item.text().strip()
                    neighbor_type = neighbor_type_item.text()
                    af = neighbor_type.lower()
                    families_before = families_on_server(device_info, "BGP")

                    # v0.5.428: this device's other neighbors of the family, as
                    # the table shows them. The row was looked up by column 1,
                    # the status icon: every edit changed the first neighbor.
                    table = self.parent.bgp_table
                    def neighbors(rows):
                        found = []
                        for i in rows:
                            kind, ip = table.item(i, 2), table.item(i, 3)
                            if (kind and ip and kind.text() == neighbor_type
                                    and device_key(table, i) == device_key(table, row)):
                                found.append(ip.text().strip())
                        return [ip for ip in found if ip]
                    above = neighbors(range(row))
                    below = neighbors(range(row + 1, self.parent.bgp_table.rowCount()))
                    
                    # Validate IP address format
                    try:
                        if neighbor_type == "IPv4":
                            if neighbor_ip:  # Only validate if not empty
                                ipaddress.IPv4Address(neighbor_ip)
                        elif neighbor_type == "IPv6":
                            if neighbor_ip:  # Only validate if not empty
                                ipaddress.IPv6Address(neighbor_ip)
                    except ipaddress.AddressValueError:
                        QMessageBox.warning(self.parent, f"Invalid {neighbor_type} Address", 
                                          f"'{neighbor_ip}' is not a valid {neighbor_type} address.")
                        # Revert to original value
                        before = [ip.strip() for ip in (bgp_config.get(f"bgp_neighbor_{af}") or "").split(",")
                                  if ip.strip()]
                        neighbor_ip_item.setText(
                            before[len(above)] if len(before) > len(above) + len(below) else "")
                        return
                    
                    if af in FAMILIES:
                        bgp_config[f"bgp_neighbor_{af}"] = ",".join(filter(None, [*above, neighbor_ip, *below]))
                    
                    # v0.5.428: clearing a family's last neighbor deletes the
                    # family, like Delete. Typing one in again undoes that.
                    if af in families_before:
                        bgp_config[f"{af}_enabled"] = bool(bgp_config[f"bgp_neighbor_{af}"])
                        list_removed_families(device_info, "BGP", bgp_config, [af])
            
            elif column == 4:  # Source IP changed (column 4 after adding BGP Status)
                source_ip_item = self.parent.bgp_table.item(row, 4)
                neighbor_type_item = self.parent.bgp_table.item(row, 2)
                
                if source_ip_item and neighbor_type_item:
                    source_ip = source_ip_item.text().strip()
                    neighbor_type = neighbor_type_item.text()
                    
                    # Validate source IP address format
                    try:
                        if neighbor_type == "IPv4":
                            if source_ip:  # Only validate if not empty
                                ipaddress.IPv4Address(source_ip)
                        elif neighbor_type == "IPv6":
                            if source_ip:  # Only validate if not empty
                                ipaddress.IPv6Address(source_ip)
                    except ipaddress.AddressValueError:
                        QMessageBox.warning(self.parent, f"Invalid {neighbor_type} Source Address", 
                                          f"'{source_ip}' is not a valid {neighbor_type} address.")
                        # Revert to original value
                        if neighbor_type == "IPv4":
                            original_source = bgp_config.get("bgp_update_source_ipv4", "")
                            source_ip_item.setText(original_source)
                        elif neighbor_type == "IPv6":
                            original_source = bgp_config.get("bgp_update_source_ipv6", "")
                            source_ip_item.setText(original_source)
                        return
                    
                    if neighbor_type == "IPv4":
                        bgp_config["bgp_update_source_ipv4"] = source_ip
                    elif neighbor_type == "IPv6":
                        bgp_config["bgp_update_source_ipv6"] = source_ip
            
            elif column == 5:  # Local AS changed (column 5 after adding BGP Status)
                local_as_item = self.parent.bgp_table.item(row, 5)
                if local_as_item:
                    local_as = local_as_item.text().strip()
                    
                    # Validate AS number
                    try:
                        if local_as:  # Only validate if not empty
                            asn = int(local_as)
                            if asn <= 0 or asn > 4294967295:  # Valid ASN range
                                raise ValueError("ASN out of range")
                    except ValueError:
                        QMessageBox.warning(self.parent, "Invalid Local AS Number", 
                                          f"'{local_as}' is not a valid AS number (must be 1-4294967295).")
                        # Revert to original value
                        original_asn = bgp_config.get("bgp_asn", "")
                        local_as_item.setText(original_asn)
                        return
                    
                    bgp_config["bgp_asn"] = local_as
            
            elif column == 6:  # Remote AS changed (column 6 after adding BGP Status)
                remote_as_item = self.parent.bgp_table.item(row, 6)
                if remote_as_item:
                    remote_as = remote_as_item.text().strip()
                    
                    # Validate AS number
                    try:
                        if remote_as:  # Only validate if not empty
                            asn = int(remote_as)
                            if asn <= 0 or asn > 4294967295:  # Valid ASN range
                                raise ValueError("ASN out of range")
                    except ValueError:
                        QMessageBox.warning(self.parent, "Invalid Remote AS Number", 
                                          f"'{remote_as}' is not a valid AS number (must be 1-4294967295).")
                        # Revert to original value
                        original_remote_asn = bgp_config.get("bgp_remote_asn", "")
                        remote_as_item.setText(original_remote_asn)
                        return
                    
                    bgp_config["bgp_remote_asn"] = remote_as
            
            elif column == 10:  # Keepalive timer changed (column 10)
                keepalive_item = self.parent.bgp_table.item(row, 10)
                if keepalive_item:
                    keepalive = keepalive_item.text().strip()
                    
                    # Validate keepalive timer
                    try:
                        if keepalive:  # Only validate if not empty
                            timer_value = int(keepalive)
                            if timer_value < 1 or timer_value > 65535:  # Valid keepalive range
                                raise ValueError("Keepalive out of range")
                    except ValueError:
                        QMessageBox.warning(self.parent, "Invalid Keepalive Timer", 
                                          f"'{keepalive}' is not a valid keepalive timer (must be 1-65535 seconds).")
                        # Revert to original value
                        original_keepalive = bgp_config.get("bgp_keepalive", "30")
                        keepalive_item.setText(original_keepalive)
                        return
                    
                    bgp_config["bgp_keepalive"] = keepalive
            
            elif column == 11:  # Hold-time timer changed (column 11)
                hold_time_item = self.parent.bgp_table.item(row, 11)
                if hold_time_item:
                    hold_time = hold_time_item.text().strip()
                    
                    # Validate hold-time timer
                    try:
                        if hold_time:  # Only validate if not empty
                            timer_value = int(hold_time)
                            if timer_value < 3 or timer_value > 65535:  # Valid hold-time range
                                raise ValueError("Hold-time out of range")
                    except ValueError:
                        QMessageBox.warning(self.parent, "Invalid Hold-time Timer", 
                                          f"'{hold_time}' is not a valid hold-time timer (must be 3-65535 seconds).")
                        # Revert to original value
                        original_hold_time = bgp_config.get("bgp_hold_time", "90")
                        hold_time_item.setText(original_hold_time)
                        return
                    
                    bgp_config["bgp_hold_time"] = hold_time
            
            if bgp_config != before_edit:       # not when only an icon changed
                row_family = self.parent.bgp_table.item(row, 2)
                edited(device_info, "BGP", [af for af, name in FAMILIES.items()
                                            if row_family and row_family.text() == name])

            # Save session
            if hasattr(self.parent.main_window, "save_session"):
                self.parent.main_window.save_session()


    def _cleanup_bgp_table_for_device(self, device_id, device_name):
        """Clean up BGP table entries for a removed device."""
        try:
            logger.debug(f"[DEBUG BGP CLEANUP] Cleaning up BGP entries for device '{device_name}' (ID: {device_id})")
            
            # Remove BGP table rows that match this device
            rows_to_remove = []
            for row in range(self.parent.bgp_table.rowCount()):
                # Check if this row belongs to the removed device
                if device_key(self.parent.bgp_table, row) == (device_id or device_name):
                    rows_to_remove.append(row)
                    logger.debug(f"[DEBUG BGP CLEANUP] Found BGP row {row} for device '{device_name}'")
            
            # Remove rows in reverse order to maintain indices
            for row in sorted(rows_to_remove, reverse=True):
                self.parent.bgp_table.removeRow(row)
                logger.debug(f"[DEBUG BGP CLEANUP] Removed BGP table row {row}")
            
            # Also clean up BGP protocol data from device protocols
            # Remove BGP protocol from the device in all_devices
            for iface, devices in self.parent.main_window.all_devices.items():
                for device in devices:
                    if (device.get("device_id") or device.get("Device Name")) == (device_id or device_name):
                        # Remove BGP from protocols if it exists (handle both old and new formats)
                        if "protocols" in device:
                            if isinstance(device["protocols"], list) and "BGP" in device["protocols"]:
                                device["protocols"].remove("BGP")
                                logger.debug(f"[DEBUG BGP CLEANUP] Removed BGP protocol from device '{device_name}'")
                                
                                # If no protocols left, remove the protocols key entirely
                                if not device["protocols"]:
                                    del device["protocols"]
                                    logger.debug(f"[DEBUG BGP CLEANUP] Removed empty protocols from device '{device_name}'")
                            elif isinstance(device["protocols"], dict) and "BGP" in device["protocols"]:
                                # Handle old format for backward compatibility
                                del device["protocols"]["BGP"]
                                logger.debug(f"[DEBUG BGP CLEANUP] Removed BGP protocol from device '{device_name}' (old format)")
                                
                                # If no protocols left, remove the protocols key entirely
                                if not device["protocols"]:
                                    del device["protocols"]
                                    logger.debug(f"[DEBUG BGP CLEANUP] Removed empty protocols from device '{device_name}'")
                        
                        # Also remove bgp_config if it exists
                        if "bgp_config" in device:
                            del device["bgp_config"]
                            logger.debug(f"[DEBUG BGP CLEANUP] Removed bgp_config from device '{device_name}'")
                        break
            
            logger.debug(f"[DEBUG BGP CLEANUP] Removed {len(rows_to_remove)} BGP entries for device '{device_name}'")
            
        except Exception as e:
            logger.error(f"Failed to cleanup BGP entries for device '{device_name}': {e}")


    def apply_bgp_configurations(self):
        """Apply BGP configurations to the server for selected BGP table rows."""
        server_url = self.parent.get_server_url()
        if not server_url:
            QMessageBox.critical(self.parent, "No Server", "No server selected.")
            return

        devices_to_apply_bgp, devices_to_remove_bgp, device_address_families = split_apply(
            self.parent, self.parent.bgp_table, "BGP", 2)  # Column 2 is "Neighbor Type"
        if not devices_to_apply_bgp and not devices_to_remove_bgp:
            if not any(self.parent.main_window.all_devices.values()):
                QMessageBox.information(self.parent, "No Devices", 
                                      "No devices found to apply BGP configuration to.")
            else:
                QMessageBox.information(self.parent, "No BGP Configuration", 
                                      "No devices have BGP configuration to apply or remove.")
            return
        if not agrees_to_all(self.parent, self.parent.bgp_table, "BGP",
                             devices_to_apply_bgp + devices_to_remove_bgp):
            return
        
        # CRITICAL: Run BGP apply operations in background thread to prevent UI blocking
        # Use QThread to handle blocking network requests asynchronously
        class ApplyBGPWorker(QThread):
            finished = pyqtSignal(dict)  # Emit results dict when done
            
            def __init__(self, server_url, devices_to_apply_bgp, devices_to_remove_bgp, device_address_families, parent_handler):
                super().__init__()
                self.server_url = server_url
                self.devices_to_apply_bgp = devices_to_apply_bgp
                self.devices_to_remove_bgp = devices_to_remove_bgp
                self.device_address_families = device_address_families
                self.parent_handler = parent_handler
            
            def run(self):
                """Run BGP apply operations in background thread."""
                applied = {"results": [], "success_count": 0, "failed_count": 0,
                           "devices": []}   # (device, families applied, its edits) of each success
                tab = self.parent_handler.parent

                def failed(device_name, reason, removed=()):
                    applied["results"].append(failed_apply_line(device_name, "BGP", reason, removed))
                    applied["failed_count"] += 1
                    logger.error(f"Failed to apply BGP for {device_name}: {reason}")
        
                # Handle BGP application
                wait_for_turn(self.devices_to_apply_bgp)
                for device_info in self.devices_to_apply_bgp:
                    device_name = device_info.get("Device Name", "Unknown")
                    device_id = device_info.get("device_id")
                    
                    if not device_id:
                        failed(device_name, "missing device ID")
                        continue
                    
                    no_server = tab.isis_handler._no_server(device_info)
                    if no_server:
                        failed(device_name, no_server)
                        continue

                    # Its own server: another one can not confirm a removal
                    server_url = tab.isis_handler._isis_server_url(device_info, self.server_url)
                    removed_afs = []
                    edits_sent = edits(device_info)
                    try:
                        # Prepare BGP configuration payload
                        bgp_config = config_to_send(
                            device_info, "BGP", self.device_address_families.get(device_id, ()))
                        removed_afs = bgp_config.get(REMOVED_FAMILIES, [])
                        
                        # If specific address families were selected, add flag to indicate partial apply
                        # v0.5.428: not after a family was deleted. Servers before v0.5.428
                        # took a partial apply as "leave the deleted family alone".
                        if device_id in self.device_address_families and not removed_afs:
                            selected_families = self.device_address_families[device_id]
                            # Convert to list format expected by server
                            apply_families = []
                            if "IPv4" in selected_families:
                                apply_families.append("ipv4")
                            if "IPv6" in selected_families:
                                apply_families.append("ipv6")
                            
                            if apply_families:
                                bgp_config["_apply_address_families"] = apply_families
                                logging.debug(f"[BGP APPLY] Device {device_name}: Applying only selected address families: {apply_families}")
                        
                        payload = {
                            "device_id": device_id,
                            "device_name": device_name,
                            "interface": device_info.get("Interface", ""),
                            "vlan": device_info.get("VLAN", "0"),
                            "ipv4": device_info.get("IPv4", ""),
                            "ipv6": device_info.get("IPv6", ""),
                            "gateway": device_info.get("Gateway", ""),  # Include gateway for static route
                            "bgp_config": bgp_config,
                            "all_route_pools": getattr(tab.main_window, 'bgp_route_pools', []),  # Include all route pools for generation
                        }
                        
                        # Send BGP configuration to server
                        response = requests.post(
                            f"{server_url}/api/device/bgp/configure",
                            json=payload,
                            timeout=(10, 60),
                        )
                        
                        if response.status_code == 200:
                            applied["success_count"] += 1
                            problems = answer_warnings(response)
                            applied["devices"].append(
                                (device_info, bgp_config.get("_apply_address_families") or list(FAMILIES), edits_sent))
                            forget_removed(tab, device_info, "BGP", server_url, bgp_config)
                            logger.info(f"BGP configuration applied for {device_name}")
                            
                            # After successful BGP configuration, start the BGP service.
                            # v0.5.428: without a config, so that the server uses the one it
                            # just stored. Ours may have edits in rows that were not selected.
                            try:
                                start_payload = {
                                    "device_id": device_id,
                                    "device_name": device_name,
                                    "interface": device_info.get("Interface", ""),
                                    "mac": device_info.get("MAC Address", ""),
                                    "vlan": device_info.get("VLAN", "0"),
                                    "ipv4": device_info.get("IPv4", ""),
                                    "ipv6": device_info.get("IPv6", ""),
                                    "protocols": ["BGP"],
                                    "ipv4_mask": device_info.get("ipv4_mask", "24"),
                                    "ipv6_mask": device_info.get("ipv6_mask", "64"),
                                }
                                
                                start_response = requests.post(
                                    f"{server_url}/api/device/start",
                                    json=start_payload,
                                    timeout=(10, 60),
                                )
                                
                                missing = protocol_errors(start_response)
                                if start_response.status_code != 200:
                                    reason = response_reason(start_response)
                                    problems.append(f"Start failed: {reason}")
                                elif missing:
                                    problems.append("the device runs without " + "; ".join(
                                        f"{protocol} ({reason})" for protocol, reason in missing.items()))
                            except Exception as start_error:
                                reason = request_error_reason(start_error)
                                problems.append(f"Start failed: {reason}")
                            result = applied_line(device_name, "BGP applied", problems)
                            applied["results"].append(result)
                            logger.info(f"BGP Apply: {result}")
                                
                        else:
                            failed(device_name, response_reason(response), removed_afs)
                            
                    except Exception as e:
                        failed(device_name, request_error_reason(e), removed_afs)

                removed = remove_protocol_from_devices(
                    tab, "BGP", self.devices_to_remove_bgp, self.server_url)
                
                # Emit results when done
                self.finished.emit({"applied": applied, "removed": removed})
        
        # Show progress dialog while applying
        from PyQt5.QtWidgets import QProgressDialog
        progress = QProgressDialog("Applying BGP configurations...", "Cancel", 0, 0, self.parent)
        progress.setWindowModality(2)  # Qt.WindowModal
        progress.setCancelButton(None)  # Disable cancel button
        progress.setMinimumDuration(0)  # Show immediately
        progress.show()
        
        # Create and start worker thread
        worker = ApplyBGPWorker(server_url, devices_to_apply_bgp, devices_to_remove_bgp, device_address_families, self)
        keep(worker)
        worker.finished.connect(lambda results: self._on_bgp_apply_finished(results, progress))
        # No finished→deleteLater: destroys the C++ QThread mid-teardown
        # → "QThread: Destroyed while thread is still running" SIGABRT on
        # PyQt5 5.15.11 + Python 3.14. The _bgp_apply_workers list below
        # plus keep() own the lifetime instead.
        worker.start()
        
        # Store worker reference to prevent garbage collection
        if not hasattr(self, '_bgp_apply_workers'):
            self._bgp_apply_workers = []
        self._bgp_apply_workers.append(worker)
        
        # Clean up finished workers
        # CRITICAL: Wrap isRunning() in try-except to handle deleted workers
        def is_worker_running(w):
            try:
                return w.isRunning()
            except RuntimeError:
                # Worker has been deleted, treat as not running
                return False
        
        self._bgp_apply_workers = [w for w in self._bgp_apply_workers if is_worker_running(w)]
        
        # Return early - results will be handled in _on_bgp_apply_finished
        return
    
    def _on_bgp_apply_finished(self, results, progress):
        """Handle BGP apply completion (called from worker thread via signal)."""
        # The server rows just changed: the next render must re-fetch.
        self.parent.device_db_snapshot.invalidate()
        # Close progress dialog
        progress.close()
        
        # Clean up worker reference
        # CRITICAL: Wrap isRunning() in try-except to handle deleted workers
        if hasattr(self, '_bgp_apply_workers'):
            def is_worker_running(w):
                try:
                    return w.isRunning()
                except RuntimeError:
                    # Worker has been deleted, treat as not running
                    return False
            
            self._bgp_apply_workers = [w for w in self._bgp_apply_workers if is_worker_running(w)]
        
        for device, families, edits_sent in results["applied"]["devices"]:
            if edits(device) == edits_sent:
                protocol_applied(device, "BGP", families)

        # Re-render from a fetch made after the apply (off the UI thread).
        self.parent.device_db_snapshot.refresh_after_write("bgp", self.update_bgp_table)
        # A finished removal must not come back with the next session load.
        if hasattr(self.parent.main_window, "save_session"):
            self.parent.main_window.save_session()

        show_apply_results(self.parent, "BGP", results["applied"], results["removed"])


    def start_bgp_protocol(self):
        """Start BGP protocol for selected devices."""
        self.parent._toggle_protocol_action("BGP", starting=True)


    def stop_bgp_protocol(self):
        """Stop BGP protocol for selected devices."""
        self.parent._toggle_protocol_action("BGP", starting=False)


    def start_bgp_monitoring(self):
        """Start periodic BGP status monitoring."""
        if not self.parent.bgp_monitoring_active:
            self.parent.bgp_monitoring_active = True
            self.parent.bgp_monitoring_timer.start(30000)  # Check every 30 seconds to reduce UI load
            # BGP monitoring started
        else:
            # BGP monitoring already active
            pass
    

    def stop_bgp_monitoring(self):
        """Stop periodic BGP status monitoring."""
        if self.parent.bgp_monitoring_active:
            self.parent.bgp_monitoring_active = False
            self.parent.bgp_monitoring_timer.stop()
            # BGP monitoring stopped
        else:
            # BGP monitoring already stopped
            pass
    

    def periodic_bgp_status_check(self):
        """Periodic BGP status check for all devices with BGP configured."""
        if not self.parent.bgp_monitoring_active:
            return
        
        # Check if any devices have BGP configured
        devices_with_bgp = []
        for iface, devices in self.parent.main_window.all_devices.items():
            for device in devices:
                device_protocols = device.get("protocols", {})
                if "BGP" in device_protocols:
                    devices_with_bgp.append(device)
        
        # If no devices have BGP configured, stop monitoring
        if not devices_with_bgp:
            # No devices with BGP configured - stopping monitoring
            self.parent.stop_bgp_monitoring()
            return
            
        # Fetch statuses off the UI thread, then re-render once they land.
        self.parent.device_db_snapshot.request_refresh(
            "bgp", self.parent.update_bgp_table, max_age=FRESH_SEC)
    
