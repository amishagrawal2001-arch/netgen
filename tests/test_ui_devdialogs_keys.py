"""The keys of the Devices tab."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402


def test_ctrl_s_saves_and_ctrl_x_stops_nothing():
    """With two meanings in one window, Ctrl+S did neither of them."""
    out = run_client("""
    tab("Devices")
    dt, done = w.devices_tab, []
    w.all_devices["TG 0 - ens1f0np0"] = [{
        "Device Name": "device1", "device_id": "id1", "Interface": "TG 0 - ens1f0np0", "VLAN": "1",
        "IPv4": "10.0.0.1", "Status": "Stopped", "protocols": []}]
    dt.update_device_table(w.all_devices); dt.devices_table.selectAll()
    w.save_session = lambda *a, **k: done.append("saved")
    keys = {s.key().toString() for s in dt.findChildren(QShortcut)}
    w.activateWindow(); dt.devices_table.setFocus(); pump(.2)
    QTest.keyClick(dt.devices_table, Qt.Key_S, Qt.ControlModifier); pump(.2)
    QTest.keyClick(dt.devices_table, Qt.Key_X, Qt.ControlModifier); pump(.2)
    say(done=done, keys=sorted(keys), boxes=BOXES,
        asked=[a for a in SERVERS[0].asked if "/stop" in a[1] or "/start" in a[1]])
    """)
    assert out["done"] == ["saved"]
    assert not {"Ctrl+S", "Ctrl+X"} & set(out["keys"]) and "Ctrl+Return" in out["keys"]
    assert out["asked"] == [] and out["boxes"] == []
