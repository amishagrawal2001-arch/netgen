"""Where one server finds the other for an RDMA test.

The client gave it the host of the URL. That is often a name, and the other
server could have no address for it, or a wrong one (127.0.1.1 on a cloned
server): "Couldn't connect to tgen-b". The server now says at which address
the client reached it.
"""
import os
import tempfile
import types

import pytest

os.environ.setdefault("NETGEN_DB_PATH", os.path.join(tempfile.mkdtemp(), "n.db"))
from widgets.rdma_run import Half, RdmaRunWindow  # noqa: E402


@pytest.mark.parametrize("url,said,peer", [
    ("http://tgen-b:5050", {"reached_at": "192.0.2.20"}, "192.0.2.20"),
    ("http://tgen-b:5050", {}, "tgen-b"),                       # an older server
    ("http://192.0.2.7:5050", {"reached_at": "192.0.2.20"}, "192.0.2.7"),
    ("http://[2001:db8::7]:5050", {"reached_at": "192.0.2.20"}, "2001:db8::7")])
def test_the_client_side_gets_an_address(url, said, peer):
    assert RdmaRunWindow._peer_addr(None, Half(url, {}), said) == peer


@pytest.mark.parametrize("local,ipv6,said", [
    ("192.0.2.20", False, "192.0.2.20"), ("::ffff:192.0.2.20", False, "192.0.2.20"),
    ("192.0.2.20", True, None), ("2001:db8::7", True, "2001:db8::7"), ("2001:db8::7", False, None),
    ("127.0.0.1", False, None), ("fe80::1%eno1", True, None), ("0.0.0.0", False, None), (None, False, None)])
def test_the_server_says_where_it_was_reached(local, ipv6, said):
    import run_tgen_server as srv
    socket = types.SimpleNamespace(getsockname=lambda: (local, 5050)) if local else None
    with srv.app.test_request_context("/", environ_overrides={"werkzeug.socket": socket}):
        assert srv._reached_at(ipv6) == said


# ───────── a card that a netgen device has put into its VRF

CARD, VRF = "ens2f0np0", "vrf-1a2b3c"


@pytest.fixture
def in_vrf(monkeypatch, tmp_path):
    from utils import rdma_perf
    (tmp_path / CARD).mkdir()
    (tmp_path / CARD / "master").symlink_to(tmp_path / VRF)
    lab = types.SimpleNamespace(kind="vrf", way=f"192.0.2.20 dev {CARD} table 1001 src 192.0.2.10 uid 0")

    def run(cmd, **_kw):
        said = lab.way if cmd[2:4] == ["route", "get"] else (
            f"9: {VRF}: <UP>" if lab.kind == cmd[-1] and VRF in cmd else "")
        return types.SimpleNamespace(returncode=0 if said else 1, stdout=said, stderr="")
    monkeypatch.setattr(rdma_perf, "_NET_SYSFS_ROOT", str(tmp_path))
    monkeypatch.setattr(rdma_perf, "_list_net_ifaces", lambda dev: [CARD] if dev == "mlx5_0" else [])
    monkeypatch.setattr(rdma_perf.subprocess, "run", run)
    return lab


@pytest.mark.parametrize("role,device,peer,way,inside", [
    ("client", "mlx5_0", "192.0.2.20", None, True),
    ("client", "mlx5_0", "198.51.100.9", f"198.51.100.9 via 192.0.2.1 dev {CARD} table 1001", False),
    ("client", "mlx5_0", "203.0.113.4", "local 203.0.113.4 dev lo table local src 203.0.113.4", False),
    ("client", "mlx5_0", "192.0.2.10", f"local 192.0.2.10 dev {VRF} table 1001 src 192.0.2.10", False),
    ("client", "mlx5_0", "203.0.113.5", "203.0.113.5 dev eno1 src 192.0.2.10 uid 0", False),     # management network
    ("client", "mlx5_0", "192.0.2.20", "192.0.2.20 dev vlan12 table 1001 src 192.0.2.10", False),  # of another VRF
    ("client", "mlx5_0", "tgen-b", None, False), ("client", "mlx5_0", "192.0.2.20", "", False),
    ("client", "mlx5_1", "192.0.2.20", None, False), ("server", "mlx5_0", "", None, False)])
def test_a_client_half_runs_where_its_neighbor_is(in_vrf, role, device, peer, way, inside):
    from utils import rdma_perf
    in_vrf.way = in_vrf.way if way is None else way
    assert rdma_perf._within_vrf(["ib_write_bw"], role, {"device": device, "peer_addr": peer}) == (
        ["ip", "vrf", "exec", VRF, "ib_write_bw"] if inside else ["ib_write_bw"])


def test_the_address_in_a_vrf_is_no_use_to_the_other_server(in_vrf):
    import run_tgen_server as srv
    assert srv._select_listen_addr_for("mlx5_0", 1) is None
    in_vrf.kind = "bridge"
    from utils import rdma_perf
    assert rdma_perf.vrf_of_card("mlx5_0") == ""
