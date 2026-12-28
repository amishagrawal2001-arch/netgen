"""v0.5.114: what the server recommends to count a stream with, in
/api/interfaces/<iface>/rx_engine_advice, and what the stream dialog
makes of it.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch, mock_open

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def test_bifurcated_detector_true_for_mellanox():
    """mlx5_core driver + infiniband devnode = bifurcated
    Mellanox, the srv06 case."""
    from utils.nic_counters import is_mellanox_bifurcated_kernel
    with patch(
        "utils.nic_counters.iface_to_pci_bdf",
        return_value="0000:2b:00.0",
    ), patch("os.readlink", return_value="../drivers/mlx5_core"), \
         patch("os.path.isdir", return_value=True):
        assert is_mellanox_bifurcated_kernel("ens2f0np0") is True


def test_bifurcated_detector_false_for_intel():
    """i40e / ixgbe / etc — not bifurcated Mellanox, no warning."""
    from utils.nic_counters import is_mellanox_bifurcated_kernel
    with patch(
        "utils.nic_counters.iface_to_pci_bdf",
        return_value="0000:2b:00.0",
    ), patch("os.readlink", return_value="../drivers/i40e"):
        assert is_mellanox_bifurcated_kernel("eth0") is False


def test_bifurcated_detector_false_when_no_pci_bdf():
    """vfio-bound or unplugged iface → no BDF → cannot detect →
    return False (don't false-positive)."""
    from utils.nic_counters import is_mellanox_bifurcated_kernel
    with patch(
        "utils.nic_counters.iface_to_pci_bdf",
        return_value=None,
    ):
        assert is_mellanox_bifurcated_kernel("vfio-iface") is False


def test_bifurcated_detector_false_when_no_infiniband_devnode():
    """mlx5_core driver but no infiniband subdir — virtual
    function or legacy non-RDMA Mellanox. Not the chip family
    that triggers the bug."""
    from utils.nic_counters import is_mellanox_bifurcated_kernel
    with patch(
        "utils.nic_counters.iface_to_pci_bdf",
        return_value="0000:2b:00.0",
    ), patch("os.readlink", return_value="../drivers/mlx5_core"), \
         patch("os.path.isdir", return_value=False):
        assert is_mellanox_bifurcated_kernel("ens2f0np0") is False


def _advice(shares, nvidia=True, receiver="/usr/local/bin/rx_worker", pages=1024):
    from run_tgen_server import app
    with patch(
        "utils.nic_counters.is_mellanox_bifurcated_kernel", return_value=nvidia,
    ), patch(
        "utils.dpdk_rx_worker._resolve_rx_worker_bin", return_value=receiver,
    ), patch(
        "utils.dpdk_rx_worker.shares_the_card", return_value=shares,
    ), patch("utils.hugepages.for_dpdk", return_value=(pages, "2 MB")):
        with app.test_client() as c:
            r = c.get("/api/interfaces/ens2f0np0/rx_engine_advice")
    assert r.status_code == 200
    return r.get_json()


def test_dpdk_counts_on_cards_of_nvidia():
    """Scapy was recommended there: DPDK "often" had a count of 0. That came
    from the VLAN tag of the sender. At 400 Gbit/s Scapy shows 80 % loss, and
    DPDK 0.01 %."""
    body = _advice(shares=True)
    assert body["recommended"] == "dpdk" and body["bifurcated_mellanox"] is False
    assert "Linux keeps all other packets" in body["reason"]


def test_not_with_an_old_program_that_takes_the_whole_port():
    body = _advice(shares=False)
    assert body["recommended"] == "scapy" and body["bifurcated_mellanox"] is True
    assert "devices on this port and Scapy get no packets" in body["reason"]
    assert "Rebuild DPDK" in body["reason"]


def test_nor_without_dpdk():
    """The card was the reason, also on a server without DPDK."""
    assert "not installed" in _advice(shares=True, receiver=None)["reason"]
    assert "huge pages" in _advice(shares=True, pages=0)["reason"]


def _advice_on_normal_nic(receiver="/usr/local/bin/rx_worker", pages=1024):
    from run_tgen_server import app
    with patch(
        "utils.nic_counters.is_mellanox_bifurcated_kernel",
        return_value=False,
    ), patch(
        "utils.dpdk_rx_worker._resolve_rx_worker_bin", return_value=receiver,
    ), patch("utils.hugepages.for_dpdk", return_value=(pages, "2 MB")):
        with app.test_client() as c:
            r = c.get("/api/interfaces/eth0/rx_engine_advice")
    assert r.status_code == 200
    return r.get_json()


def test_advice_endpoint_does_not_promise_dpdk_on_normal_nic():
    """rx_worker asked other cards for features that only NVIDIA's have, and
    ended. The advice was that it is reliable there."""
    body = _advice_on_normal_nic()
    assert body["recommended"] == "scapy"
    assert "may not start on this card" in body["reason"]
    assert body["bifurcated_mellanox"] is False


def test_advice_endpoint_returns_scapy_when_dpdk_is_not_ready():
    """Without the receiver program or huge pages each start fell back."""
    body = _advice_on_normal_nic(receiver=None)
    assert body["recommended"] == "scapy" and "not installed" in body["reason"]
    body = _advice_on_normal_nic(pages=0)
    assert body["recommended"] == "scapy" and "huge pages" in body["reason"]


def test_advice_endpoint_rejects_path_traversal():
    """Same iface-name validator as the MAC endpoint — must
    reject overlong / shell-meta / path-traversal names."""
    from run_tgen_server import app
    bad = ["../etc/passwd", "abcdefghijklmnop", "eth$0", ""]
    with app.test_client() as c:
        for name in bad:
            r = c.get(f"/api/interfaces/{name}/rx_engine_advice")
            assert r.status_code in (400, 404), (
                f"name {name!r} should be rejected, got "
                f"{r.status_code}"
            )


def test_dialog_defaults_rx_engine_to_recommended_on_add(qapp, monkeypatch, asks_at_once):
    """v0.5.114: Add Stream (no saved rx_engine) → combo defaults
    to whatever the server recommends for the card that receives, when
    DPDK sends and the loss is measured. A plain stream does not get a
    DPDK receiver that nobody chose."""
    from widgets.stream_dialog import AddStreamDialog

    def _fake_get(url, *a, **kw):
        class _R:
            ok = True
            def json(self): return {
                "interface": "eth0",
                "recommended": "dpdk",
                "reason": "Standard NIC",
                "bifurcated_mellanox": False,
            }
        return _R()
    monkeypatch.setattr("requests.get", _fake_get)

    d = AddStreamDialog(
        parent=None,
        interface="TG 0 - Port: eth0",
        stream_data=None,
        server_interfaces=[{
            "tg_id": "0",
            "address": "http://192.0.2.1:5050",
            "online": True,
        }],
    )
    asked = []
    monkeypatch.setattr("requests.get", lambda url, **kw: asked.append(url) or _fake_get(url))
    try:
        d.populate_stream_fields({})  # Add path — no saved data
        assert d.rx_engine_combo.currentData() == "scapy"
        d.engine_combo.setCurrentIndex(d.engine_combo.findData("dpdk"))
        assert d.rx_engine_combo.currentData() == "scapy", "nothing is counted"
        assert not [url for url in asked if "rx_engine_advice" in url]
        d.rx_port_dropdown.addItem("TG 0 - eth1", "TG 0 - Port: eth1")
        d.rx_port_dropdown.setCurrentText("TG 0 - eth1")
        assert d.rx_engine_combo.currentData() == "dpdk"
        assert [url[-33:] for url in asked if "rx_engine_advice" in url] == [
            "/interfaces/eth1/rx_engine_advice"]
        d.enable_timestamps_checkbox.click()
        assert d.rx_engine_combo.currentData() == "scapy", "DPDK measures no latency"
        d.enable_timestamps_checkbox.click()
        assert d.rx_engine_combo.currentData() == "dpdk"
        d.flow_tracking_checkbox.click()
        assert d.rx_engine_combo.currentData() == "scapy"
    finally:
        d.deleteLater()


def test_dialog_respects_explicit_rx_engine_on_edit(qapp, monkeypatch, asks_at_once):
    """Edit path: stream_data has explicit rx_engine="scapy" →
    combo MUST stay at scapy even if server recommends dpdk.
    Operator's choice wins."""
    from widgets.stream_dialog import AddStreamDialog

    def _fake_get(url, *a, **kw):
        class _R:
            ok = True
            def json(self): return {
                "recommended": "dpdk",
                "reason": "Standard NIC",
                "bifurcated_mellanox": False,
            }
        return _R()
    monkeypatch.setattr("requests.get", _fake_get)

    d = AddStreamDialog(
        parent=None,
        interface="TG 0 - Port: eth0",
        stream_data={"rx_engine": "scapy"},
        server_interfaces=[{
            "tg_id": "0",
            "address": "http://192.0.2.1:5050",
            "online": True,
        }],
    )
    try:
        d.populate_stream_fields({"rx_engine": "scapy"})
        assert d.rx_engine_combo.currentData() == "scapy"
    finally:
        d.deleteLater()


@pytest.mark.parametrize("reason, said", (
    ("The DPDK programs there are old: ...", "The DPDK programs there are old: ..."),
    ("Mellanox bifurcated kernel-bound NIC. Use Scapy until rte_flow rules land.",
     "DPDK counts on this card, but while it does, the devices on this port")))
def test_dialog_says_why_scapy_is_recommended_when_dpdk_shall_count(
    qapp, monkeypatch, asks_at_once, reason, said,
):
    """It warned in red that the count "often" drops to 0, for a card that
    counts 400 Gbit/s with DPDK. An older server still gives such a reason."""
    from widgets.stream_dialog import AddStreamDialog

    def _fake_get(url, *a, **kw):
        class _R:
            ok = True
            def json(self): return {
                "recommended": "scapy",
                "reason": reason,
                "bifurcated_mellanox": True,
            }
        return _R()
    monkeypatch.setattr("requests.get", _fake_get)

    d = AddStreamDialog(
        parent=None,
        interface="TG 0 - Port: ens2f0np0",
        stream_data=None,
        server_interfaces=[{
            "tg_id": "0",
            "address": "http://192.0.2.1:5050",
            "online": True,
        }],
    )
    d.show()
    try:
        d.rx_port_dropdown.addItem("TG 0 - ens2f1np1", "TG 0 - Port: ens2f1np1")
        d.rx_port_dropdown.setCurrentText("TG 0 - ens2f1np1")
        # Manually override to DPDK (against recommendation)
        idx = d.rx_engine_combo.findData("dpdk")
        d.rx_engine_combo.setCurrentIndex(idx)
        d._refresh_rx_engine_advice()
        assert not d._rx_engine_advice_label.isHidden()
        text = d._rx_engine_advice_label.text()
        assert "recommends <b>Scapy</b>" in text and said in text and "counters to 0" not in text
        d.rx_engine_combo.setCurrentIndex(d.rx_engine_combo.findData("scapy"))
        assert d._rx_engine_advice_label.isHidden()     # who chooses Scapy needs no advice
    finally:
        d.deleteLater()
