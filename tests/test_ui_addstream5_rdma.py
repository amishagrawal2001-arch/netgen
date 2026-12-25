"""An RDMA stream in Add and Edit Stream: where its peer waits, what must run
there, and the card and address that the server takes for it."""
import os
import sys

import pytest

pytest.importorskip("PyQt5")
pytest.importorskip("flask")
pytest.importorskip("scapy")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.fake_perftest import perftest        # noqa: E402,F401
from tests.test_stream_dpdk_receiver_end import lab, server     # noqa: E402,F401
from tests.test_ui_addstream3_checks import RED     # noqa: E402
from tests.test_ui_rdmasrv_streams import api, clients, start, stream, waits       # noqa: E402,F401
from tests.ui_stream_ports import run       # noqa: E402
from utils import rdma_perf     # noqa: E402
from utils.rdma_stream_engine import peer_command, split_peer       # noqa: E402
from utils.stream_input import validate_host    # noqa: E402

RDMA = RED + """
def rdma(d): d.engine_combo.setCurrentIndex(d.engine_combo.findData("rdma")); pump(.05)
def test(d, name): d.rdma_test_combo.setCurrentIndex(d.rdma_test_combo.findData(name)); pump(.05)
def told(d): pump(.05); return d._rdma_peer_hint.text().split("\\n")[1]
"""


def test_the_window_asks_where_the_peer_waits():
    out = run(RDMA + """
def look(d):
    rdma(d); got = [saves(d), sorted(red(d))]
    d.rdma_peer_field.setText("10.0.0.2:19000"); got.append(sorted(red(d)))
    d.rdma_peer_field.setText("tgen-2"); d.rdma_port_field.setText("0"); got.append(sorted(red(d)))
    d.rdma_port_field.setText("19,001"); got.append([sorted(red(d)), d.rdma_port_field.text(), saves(d)]); return got
say(got=new(look), rdma=everything()[0]["rdma"])
""")
    (refused, texts), wrong, with_port, no_port, right = out["got"]
    assert not refused and "RDMA peer address: is empty" in texts[0]
    assert wrong == with_port == ["rdma_peer_field"] and no_port == ["rdma_port_field"]
    assert right == [[], "19001", [True, []]]
    assert out["rdma"] == {"test": "send_bw", "device": "", "peer_addr": "tgen-2", "peer_port": "19001", "msg_size": 65536,
                           "qp_count": 1, "duration": 30, "gid_index": -1, "bidirectional": False}


def test_the_window_says_what_must_wait_on_the_peer():
    out = run(RDMA + """
def look(d):
    rdma(d); d.rdma_peer_field.setText("10.0.0.2"); got = [told(d)]
    d.rdma_qp_count_spin.setValue(4); d.rdma_bidir_check.setChecked(True); d.rdma_duration_spin.setValue(9); got.append(told(d))
    d.rdma_peer_field.setText("2001:db8::2"); test(d, "write_lat"); got.append(told(d))
    return got, [d.rdma_qp_count_spin.isEnabled(), d.rdma_duration_spin.isEnabled(), d.rdma_bidir_check.isEnabled()], d._engine_hint.text()
say(got=new(look))
""")["got"]
    assert out[0] == [
        "ib_send_bw -p 18515 -s 65536 -D 30 --report_gbits",
        "ib_send_bw -p 18515 -s 65536 -q 4 -D 9 -b --report_gbits",
        "ib_write_lat -p 18515 --ipv6-addr -s 65536 -n 10000"]
    assert out[1] == [False] * 3
    assert "duration" in out[2] and "loss is not measured" in out[2]


def test_edit_shows_the_port_of_an_older_stream():
    """There the port stood behind the address, or nowhere."""
    out = run(RDMA + """
got = []
def look(d): got.append([d.rdma_peer_field.text(), d.rdma_port_field.text(), d.rdma_device_field.text(), d.rdma_gid_index_spin.value()])
for name in ("behind", "v6", "without"): edit(name, look)
say(got=got)
""", """
STREAMS["TG 0 - Port: ens1f0np0"] = [stream(name, name, engine="rdma", rdma=dict(more, test="send_bw", device="mlx5_1", gid_index=0))
    for name, more in (("behind", {"peer_addr": "10.0.0.2:19000"}), ("v6", {"peer_addr": "[::1]:19000"}), ("without", {"peer_addr": "10.0.0.2"}))]
write_session()
""")["got"]
    assert out == [["10.0.0.2", "19000", "mlx5_1", 0], ["::1", "19000", "mlx5_1", 0], ["10.0.0.2", "18515", "mlx5_1", 0]]


@pytest.mark.parametrize("text, right", [
    ("10.0.0.2", True), ("2001:db8::2", True), ("tgen-2.lab", True), ("10.0.0", False), ("10.0.0.300", False),
    ("", False), ("a b", False), ("-x", False), ("a;b", False)])
def test_what_a_peer_can_be(text, right):
    assert (validate_host(text) is None) == right


def test_a_port_behind_the_address():
    assert [split_peer(one) for one in ("10.0.0.2:19000", "[::1]:19000", "[::1]", "::1", "", None)] == [
        ("10.0.0.2", "19000"), ("::1", "19000"), ("::1", ""), ("::1", ""), ("", ""), ("", "")]


@pytest.fixture
def cards(tmp_path, monkeypatch):
    """mlx5_2 has two ports: the second one belongs to ngt0."""
    def write(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    for port, card, addresses in ((1, "other", ["fe80::1"]), (2, "ngt0", ["fe80::2", "::ffff:10.9.0.1", "::ffff:127.0.0.1"])):
        for n, address in enumerate(addresses):
            base = tmp_path / "mlx5_2" / "ports" / str(port)
            write(base / "gids" / str(n), address)
            write(base / "gid_attrs" / "types" / str(n), "RoCE v2")
            write(base / "gid_attrs" / "ndevs" / str(n), card)
    monkeypatch.setattr(rdma_perf, "_IB_SYSFS_ROOT", str(tmp_path))


def test_a_stream_uses_the_card_of_its_tx_port(api, cards):       # noqa: F811
    """It always took mlx5_0 and the GID 3, also when another card had the port."""
    port = waits(device=None)
    status, said = start(api, stream(device="", gid_index=-1, peer_port=str(port)))
    assert status == 200, said
    words = clients(api)[-1]
    assert [words[words.index(one) + 1] for one in ("-d", "-i", "-x")] == ["mlx5_2", "2", "2"]


def test_a_tx_port_without_an_rdma_device_is_said(api, cards):    # noqa: F811
    status, said = api("traffic/start", {"streams": {"TG 0 - Port: ngt1": [{
        **stream(device="", gid_index=-1, peer_port=1), "rx_port": "TG 0 - Port: ngt0"}]}})
    assert status == 409 and "ngt1 is not the card of an RDMA device" in str(said)


def test_the_command_for_the_peer_is_what_a_server_would_run(api):        # noqa: F811
    said = rdma_perf.start_perftest("server", "read_bw", {"msg_size": 4096, "duration": 20, "qp_count": 2})
    ran = " ".join(["ib_read_bw", *said["cmd"][1:]]).replace(" -i 1", "")
    assert peer_command({"test": "read_bw", "msg_size": 4096, "duration": 20, "qp_count": 2,
                         "peer_addr": "10.0.0.2", "peer_port": said["listen_port"]}) == ran
