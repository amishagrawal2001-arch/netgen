"""The MTU of a device: kept by the client, and by the server for the others."""
import sqlite3
import textwrap

import pytest

from tests.test_same_vlan_on_two_cards import D1, body, lab, post  # noqa: F401


def apply(lab, **more):
    del lab.kernel.commands[:]
    post(lab, "/api/device/apply", body(D1, **more))
    return ([c.split()[-1] for c in lab.kernel.commands if " mtu " in c], lab.db.get_device(D1)["mtu"])


def test_the_server_keeps_the_mtu(lab):
    assert apply(lab, mtu="9000") == (["9000"], 9000)
    assert apply(lab) == (["9000"], 9000)                    # from a client that does not know it
    assert apply(lab, mtu=None) == (["9000"], 9000)          # as in an exported file
    assert apply(lab, mtu="1400") == (["1400"], 1400)


def test_without_an_mtu_a_new_device_has_1500(lab):
    assert apply(lab) == (["1500"], 1500)


def test_an_older_database_gets_the_column_and_says_unknown(tmp_path):
    from utils import device_database
    path = str(tmp_path / "devices.db")
    db = device_database.DeviceDatabase(path)
    db.add_device({"device_id": "d1", "device_name": "device1", "interface": "ens1f0np0"})
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE devices DROP COLUMN mtu")
    device_database._MIGRATIONS_APPLIED_FOR_PATHS.discard(path)
    db = device_database.DeviceDatabase(path)
    assert db.get_device("d1")["mtu"] is None
    db.update_device("d1", {"mtu": 9000})
    assert db.get_device("d1")["mtu"] == 9000


def run(code):
    pytest.importorskip("PyQt5")
    from tests.client_window import run_client
    return run_client(textwrap.dedent("""
    tab("Devices")
    dt, IFACE, sent = w.devices_tab, "TG 0 - ens1f0np0", []
    def answer(request):
        sent.append(request.body)
        return 200, {"success": True}
    SERVERS[0].answers["/api/device/apply"] = answer
    def device():
        return w.all_devices[IFACE][0]
    def edit(todo):
        dt.update_device_table(w.all_devices); dt.devices_table.selectRow(0)
        got = []
        def go():
            dialog = app.activeModalWidget()
            try:
                got.append(dialog.mtu_input.text()); todo(dialog); dialog.ok_button.click()
            finally:
                if dialog.isVisible():
                    dialog.reject()
        QTimer.singleShot(150, go)
        dt.prompt_edit_device()
        return got[0]
    """) + textwrap.dedent(code))


def test_one_new_device_keeps_its_mtu_and_an_edit_too():
    """Only a batch had it. Edit showed 1500 for each device, and OK stored
    that."""
    out = run("""
    top = w.server_tree.topLevelItem(0)
    w.server_tree.setCurrentItem(top.child(0)); top.child(0).setSelected(True)
    def go():
        dialog = app.activeModalWidget()
        dialog.mtu_input.setText("9000"); dialog.ok_button.click()
        if dialog.isVisible():
            dialog.reject()
    QTimer.singleShot(150, go)
    dt.prompt_add_device()
    say(new=device().get("MTU"))
    shown = edit(lambda dialog: dialog.vlan_input.setText("7"))
    dt._apply_device_to_server_sync(SERVERS[0].url, device())
    say(shown=shown, edited=[device()["MTU"], device()["VLAN"]], sent=[s.get("mtu") for s in sent])
    """)
    assert out["new"] == out["shown"] == "9000"
    assert out["edited"] == ["9000", "7"]
    assert out["sent"] == ["9000"]


def test_a_device_from_the_server_has_the_mtu_of_the_server():
    """1500 was sent for it, whatever the server had."""
    out = run("""
    rows = [{"device_id": "a", "device_name": "device1", "interface": "ens1f0np0", "vlan": 5,
             "ipv4_address": "10.0.0.1", "protocols": [], "mtu": 9000, "status": "Stopped"}]
    SERVERS[0].answers["/api/device/database/devices"] = lambda _r: {"count": 1, "devices": rows}
    dt.reload_devices_from_server(); wait(lambda: w.all_devices.get(IFACE))
    dt._apply_device_to_server_sync(SERVERS[0].url, device())
    say(shown=edit(lambda dialog: None))
    device().update(MTU="", mtu=None)           # a server that does not know it
    dt._apply_device_to_server_sync(SERVERS[0].url, device())
    say(sent=["mtu" in s and s["mtu"] for s in sent])
    """)
    assert out["shown"] == "9000"
    assert out["sent"] == ["9000", False]
