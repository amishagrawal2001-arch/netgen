"""The devices at the other end of the ports (utils/l2_peers.py), starting an
L2 emulation on several ports (utils/l2_protocols.py), and their endpoints.

Frames come from the generators themselves or are written out by hand; the
sockets and the clock are fakes. The addresses and names are made up.
"""

import random
import struct
import sys
import time
from pathlib import Path

import pytest
from flask import Flask

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import netgen_cli
from server import l2_routes
from utils import l2_peers as P
from utils import l2_protocols as L
from utils.l2_protocols import build_preview_frame

MAC = "02:00:00:00:00:07"
SETTINGS = {
    "lldp": {"chassis_id": "sw1", "port_id": "et-0/0/1", "system_name": "leaf-1",
             "src_mac": MAC},
    "lacp": {"system_mac": MAC, "port_number": 7, "key": 3, "state": 0x3D},
    "vrrp": {"version": 3, "vrid": 5, "priority": 200, "src_ip": "10.0.0.2",
             "virtual_ips": ["10.0.0.1"]},
    "igmp": {"version": 2, "group": "239.1.1.1", "src_ip": "10.0.0.3",
             "src_mac": MAC},
    "pim": {"src_ip": "10.0.0.4", "src_mac": MAC, "hold_time": 105,
            "dr_priority": 9, "generation_id": 1},
    "bfd": {"src_ip": "10.0.0.5", "dst_ip": "10.0.0.6", "src_mac": MAC,
            "dst_mac": "02:00:00:00:00:08", "my_discriminator": 0x11,
            "your_discriminator": 0x22, "state": 3, "detect_mult": 3},
}


def frame(proto, **more):
    return bytes(build_preview_frame(proto, {**SETTINGS[proto], **more}))


# --------------------------------------------------------------------- parsing


@pytest.mark.parametrize("proto", P.PROTOCOLS)
def test_every_protocol_that_we_send_is_understood(proto):
    peer = P.parse_frame(frame(proto))
    assert peer["protocol"] == proto
    assert peer["mac"] == (MAC if proto != "vrrp" else "00:00:5e:00:01:05")
    assert (peer["vlan"], peer["outer_vlan"]) == (None, None)


def test_the_preview_shows_a_zero_as_zero():
    """It showed the default, while the sender sent the 0."""
    assert P.parse_frame(frame("vrrp", priority=0))["info"]["priority"] == 0
    assert P.parse_frame(frame("pim", hold_time=0))["info"]["hold_time"] == 0
    assert P.parse_frame(frame("bfd", state=0))["info"]["state"] == "AdminDown"
    assert P.parse_frame(frame("lacp", state=0))["info"]["actor"]["state"] == 0
    assert P.parse_frame(frame("vrrp", priority=None))["info"]["priority"] == 100


def test_what_the_frames_say():
    lldp = P.parse_frame(frame("lldp"))
    assert (lldp["name"], lldp["port"], lldp["life_s"]) == (
        "leaf-1", "et-0/0/1", 120.0)
    lacp = P.parse_frame(frame("lacp"))["info"]["actor"]
    assert (lacp["system"], lacp["port"], lacp["key"], lacp["state"]) == (
        MAC, 7, 3, 0x3D)
    vrrp = P.parse_frame(frame("vrrp"))["info"]
    assert (vrrp["version"], vrrp["vrid"], vrrp["priority"],
            vrrp["virtual_ips"]) == (3, 5, 200, ["10.0.0.1"])
    igmp = P.parse_frame(frame("igmp"))
    assert (igmp["address"], igmp["joined"]) == ("10.0.0.3", ["239.1.1.1"])
    assert P.parse_frame(frame("igmp", type_code=0x17))["gone"] == ["239.1.1.1"]
    assert P.parse_frame(frame("igmp", type_code=0x11))["info"]["querier"]
    pim = P.parse_frame(frame("pim"))
    assert (pim["life_s"], pim["info"]["dr_priority"]) == (105.0, 9)
    assert P.parse_frame(frame("pim", hold_time=0))["left"]
    bfd = P.parse_frame(frame("bfd"))["info"]
    assert (bfd["state"], bfd["discriminator"], bfd["your_discriminator"]) == (
        "Up", 0x11, 0x22)


@pytest.mark.parametrize("proto", P.PROTOCOLS)
def test_vlan_tags_in_the_frame_and_taken_off_by_the_kernel(proto):
    one = P.parse_frame(frame(proto, vlan_id=100))
    assert (one["vlan"], one["outer_vlan"]) == (100, None)
    two = P.parse_frame(frame(proto, vlan_id=100, outer_vlan_id=200))
    assert (two["vlan"], two["outer_vlan"]) == (100, 200)
    # Linux takes the outer tag off and passes it next to the frame.
    assert P.parse_frame(frame(proto), [100])["vlan"] == 100
    got = P.parse_frame(frame(proto, vlan_id=100), [200])
    assert (got["vlan"], got["outer_vlan"]) == (100, 200)
    # The same device in two VLANs is two peers; VLAN 0 is no VLAN.
    assert one["key"] != P.parse_frame(frame(proto))["key"]
    assert P.parse_frame(frame(proto), [0])["key"] == P.parse_frame(
        frame(proto))["key"]


def lldp_frame(*tlvs):
    body = b"".join(struct.pack("!H", k << 9 | len(v)) + v for k, v in tlvs)
    return bytes.fromhex("0180c200000e") + b"\x02\0\0\0\0\7\x88\xcc" + body


def test_a_switch_that_sends_an_index_as_port_id():
    """Some switches send "651" as the port and its name as the text."""
    got = P.parse_frame(lldp_frame(
        (1, b"\x04\x02\0\0\0\0\7"), (2, b"\x07651"), (3, b"\0\x78"),
        (4, b"et-0/0/12:1"), (5, b"leaf-8"), (6, b"Example\nNOS\0 1.0"),
        (7, b"\0\x14\0\x14"), (8, b"\x05\x01\xc0\0\x02\x08\x02\0\0\0\x01\0"),
        (0, b"")))
    assert (got["name"], got["port"], got["address"]) == (
        "leaf-8", "et-0/0/12:1", "192.0.2.8")
    assert got["info"]["chassis_id"] == MAC
    assert got["info"]["capabilities"] == ["switch", "router"]
    assert got["info"]["sys_descr"] == "Example NOS 1.0"    # one plain line


def test_lldp_goodbye_and_nonsense():
    assert P.parse_frame(lldp_frame(
        (1, b"\x07a"), (2, b"\x07b"), (3, b"\0\0")))["left"]
    assert P.parse_frame(lldp_frame((1, b"\x07a"), (2, b"\x07b"))) is None
    assert P.parse_frame(b"") is None
    assert P.parse_frame(b"\0" * 60) is None


def test_no_bytes_from_the_wire_make_it_fail():
    rnd = random.Random(7)
    whole = [frame(p, **v) for p in P.PROTOCOLS
             for v in ({}, {"vlan_id": 5}, {"vlan_id": 5, "outer_vlan_id": 6})]
    for _ in range(6000):
        raw = bytearray(rnd.choice(whole))
        for _ in range(rnd.randint(0, 6)):
            raw[rnd.randrange(len(raw))] = rnd.randrange(256)
        peer = P.parse_frame(bytes(raw[:rnd.randint(0, len(raw))]))
        if peer is not None:
            table = P.PeerTable()
            table.heard("eth1", peer)
            P.describe([], table.peers())


# ------------------------------------------------------------------ the filter


def run_filter(raw, outgoing=False):
    """The kernel's socket filter, for the instructions that we use."""
    a = x = 0
    prog = P._filter_program()
    i = 0
    while True:
        code, jt, jf, k = prog[i]
        i += 1
        if code == P._LDW:
            assert k == P._AD_PKTTYPE
            a = P._PACKET_OUTGOING if outgoing else 2
            continue
        size = {P._LDH: 2, P._LDB: 1, P._LDXB: 1, P._LDH_X: 2}.get(code)
        if size:
            at = k + (x if code == P._LDH_X else 0)
            if at + size > len(raw):
                return 0                # a load past the end drops the frame
            v = int.from_bytes(raw[at:at + size], "big")
            if code == P._LDXB:
                x = 4 * (v & 15)
            else:
                a = v
        elif code == P._JEQ:
            i += jt if a == k else jf
        elif code == P._JSET:
            i += jt if a & k else jf
        else:
            assert code == P._RET
            return k


@pytest.mark.parametrize("tags", (
    {}, {"vlan_id": 5}, {"vlan_id": 5, "outer_vlan_id": 6}))
@pytest.mark.parametrize("proto", P.PROTOCOLS)
def test_the_filter_lets_our_protocols_through(proto, tags):
    raw = frame(proto, **tags)
    assert run_filter(raw)
    assert not run_filter(raw, outgoing=True)


def test_the_filter_drops_everything_else():
    from scapy.all import ARP, IP, IPv6, TCP, UDP, Dot1Q, Ether, Raw
    eth = Ether(src=MAC, dst="02:00:00:00:00:08")
    for pkt in (eth / IP() / UDP(dport=5000), eth / IP() / TCP(dport=3784),
                eth / Dot1Q(vlan=5) / IP() / UDP(dport=53),
                eth / IPv6() / UDP(dport=5000), eth / ARP(),
                eth / IP(frag=100) / Raw(struct.pack("!HH", 1, 3784) * 5),
                eth / IP(proto=89) / Raw(b"x" * 40)):
        assert not run_filter(bytes(pkt)), pkt.summary()
    # Options in the IP header move the port number.
    assert run_filter(bytes(eth / IP(options=b"\1" * 8) / UDP(dport=3784)))
    assert run_filter(bytes(eth / IPv6() / UDP(dport=3784)))


def test_the_filter_is_one_that_the_kernel_takes():
    prog = P._filter_program()
    assert len(prog) <= 4096
    for i, (code, jt, jf, k) in enumerate(prog):
        assert 0 <= k < 2 ** 32
        if code in (P._JEQ, P._JSET):       # only forward, and never past the end
            assert i + 1 + max(jt, jf) < len(prog)
    assert prog[-1][0] == P._RET


# --------------------------------------------------------------- what was heard


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def table_with(*frames, iface="eth1"):
    clock = Clock()
    table = P.PeerTable(clock)
    for raw in frames:
        table.heard(iface, P.parse_frame(raw))
    return table, clock


def test_a_peer_counts_its_frames_gets_lost_and_goes():
    table, clock = table_with(frame("lldp"), frame("lldp"))
    p, = table.peers()
    assert (p["frames"], p["lost"], p["source"]) == (2, False, "heard")
    clock.now += 119
    assert not table.peers()[0]["lost"]
    clock.now += 2                          # the TTL was 120
    p, = table.peers()
    assert p["lost"] and P.peer_text(p) == "Lost"
    table.heard("eth1", P.parse_frame(frame("lldp")))
    assert not table.peers()[0]["lost"]     # and it is back
    clock.now += 120 + P._LOST_KEEP_S + 1
    assert table.peers() == []


def test_a_goodbye_ends_a_peer_and_makes_none():
    table, _ = table_with(frame("vrrp", priority=0))
    assert table.peers() == []
    table.heard("eth1", P.parse_frame(frame("vrrp")))
    table.heard("eth1", P.parse_frame(frame("vrrp", priority=0)))
    p, = table.peers()
    assert p["lost"] and P.peer_text(p) == "Left"


def test_igmp_groups_come_and_go():
    table, clock = table_with(frame("igmp"), frame("igmp", group="239.1.1.2"))
    assert table.peers()[0]["info"]["groups"] == ["239.1.1.1", "239.1.1.2"]
    table.heard("eth1", P.parse_frame(frame("igmp", type_code=0x17)))
    p, = table.peers()
    assert p["info"]["groups"] == ["239.1.1.2"]
    assert P.peer_text(p) == "Joined 239.1.1.2"
    clock.now += 200
    table.heard("eth1", P.parse_frame(frame("igmp")))
    clock.now += 100                        # .2 was last heard 300 s ago
    assert table.peers()[0]["info"]["groups"] == ["239.1.1.1"]


def test_a_flood_of_made_up_devices_stays_small():
    table, _ = table_with(*(frame("lldp", chassis_id=f"x{n}")
                            for n in range(P._MAX_PEERS_PER_PORT + 50)))
    assert len(table.peers()) == P._MAX_PEERS_PER_PORT


# ----------------------------------------------------------------- the listener


class FakeSocket:
    """A socket that has frames waiting; a real pipe makes it pollable."""

    def __init__(self, frames=()):
        import os
        self.r, self.w = os.pipe()
        self.frames = list(frames)
        self.closed = False
        if self.frames:
            os.write(self.w, b"x")

    def put(self, raw):
        import os
        self.frames.append(raw)
        os.write(self.w, b"x")

    def fileno(self):
        return self.r

    def recvmsg(self, _size, _anc):
        if not self.frames:
            import os
            os.set_blocking(self.r, False)
            try:
                os.read(self.r, 4096)
            except BlockingIOError:
                pass
            raise BlockingIOError
        return self.frames.pop(0), [], 0, ("eth1", 0x88CC, 2)

    def close(self):
        import os
        if not self.closed:
            self.closed = True
            os.close(self.r)
            os.close(self.w)


def until(check, seconds=4.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def finder():
    made = {}
    index = {"eth1": 5}

    def port_index(name):
        if name not in index:
            raise OSError(19, "No such device")
        return index[name]

    def open_socket(name):
        made.setdefault(name, []).append(FakeSocket([frame("lldp")]))
        return made[name][-1]
    f = P.PeerFinder(open_socket=open_socket, port_index=port_index)
    f.TICK_S = 0.02
    f.made, f.index = made, index
    yield f
    f._wanted.clear()
    f._session_ports = lambda: ()
    until(lambda: f._thread is None)


def test_it_listens_while_somebody_asks_and_then_ends(finder):
    finder.watch(["eth1"], hold_s=0.3)
    assert until(lambda: finder.table.peers())
    assert finder.state()["eth1"]["listening"]
    assert until(lambda: finder._thread is None)
    assert finder.made["eth1"][0].closed
    assert finder.state() == {} and finder.table.peers() == []
    finder.watch(["eth1"], hold_s=0.3)      # a new question starts it again
    assert until(lambda: finder.table.peers())


def test_an_emulation_keeps_its_port_open(finder):
    busy = ["eth1"]
    finder._session_ports = lambda: busy
    finder.watch(["eth1"], hold_s=0.05)
    time.sleep(0.2)
    assert finder.state()["eth1"]["listening"]
    busy.clear()
    assert until(lambda: finder._thread is None)


def test_a_port_that_is_deleted_and_created_again(finder):
    finder.RETRY_S = 60                     # it must not wait for this
    finder.watch(["eth1"])
    assert until(lambda: finder.table.peers())
    index = finder.index.pop("eth1")
    assert until(lambda: finder.state()["eth1"]["error"])
    assert "no such port" in finder.state()["eth1"]["error"]
    assert finder.made["eth1"][0].closed and finder.table.peers() == []
    finder.index["eth1"] = index + 1
    assert until(lambda: finder.table.peers())
    assert finder.state()["eth1"] == {
        "listening": True, "busy": False, "error": ""}


def test_a_port_that_can_not_be_opened_says_why_and_is_not_hammered(finder):
    tries = []

    def refuse(name):
        tries.append(name)
        raise PermissionError(1, "Operation not permitted")
    finder._open_socket = refuse
    finder.watch(["eth1"])
    assert until(lambda: (finder.state().get("eth1") or {}).get("error"))
    time.sleep(0.2)
    assert len(tries) == 1
    assert "root" in finder.state()["eth1"]["error"]


def test_a_flood_does_not_keep_the_listener_busy(finder):
    finder.PER_TICK, finder.TICK_S = 10, 0.05
    finder._open_socket = lambda name: finder.made.setdefault(
        name, FakeSocket([frame("lldp")] * 5000))
    finder.watch(["eth1"])
    assert until(lambda: finder.state().get("eth1", {}).get("busy"))
    time.sleep(0.3)
    assert finder.table.peers()[0]["frames"] < 200


def test_own_frames_are_not_a_peer(finder):
    s = FakeSocket([frame("lldp")])
    s.recvmsg = lambda *_: (s.frames.pop(0), [], 0,
                            ("eth1", 0x88CC, P._PACKET_OUTGOING)) \
        if s.frames else (_ for _ in ()).throw(BlockingIOError())
    finder._open_socket = lambda _name: s
    finder.watch(["eth1"])
    assert until(lambda: not s.frames)
    assert finder.table.peers() == []


def test_the_tag_that_the_card_took_off():
    aux = struct.pack("IIIHHHH", P._AUX_VLAN_VALID, 60, 60, 0, 0,
                      0x6000 | 100, 0x8100)
    assert P._taken_tag([(P._SOL_PACKET, P._PACKET_AUXDATA, aux)]) == [100]
    none = struct.pack("IIIHHHH", 0, 60, 60, 0, 0, 0, 0)
    assert P._taken_tag([(P._SOL_PACKET, P._PACKET_AUXDATA, none)]) == []
    assert P._taken_tag([(1, 2, b"")]) == []


# --------------------------------------------------------------- who is who


def session(proto, sid="s1", iface="eth1", **config):
    return {"session_id": sid, "protocol": proto, "iface": iface,
            "running": True, "config": config}


def described(sessions, *frames, lldp=None, ports=None):
    table, _ = table_with(*frames)
    return P.describe(sessions, table.peers(), lldp, ports)


def test_a_session_gets_the_peers_that_it_talks_to():
    out = described(
        [session("vrrp", "a", vrid=5), session("vrrp", "b", vrid=6),
         session("vrrp", "c", vrid=5, vlan_id=9), session("pim", "d", "eth2"),
         session("bfd", "e", dst_ip="10.0.0.5", my_discriminator=0x22),
         session("bfd", "f", dst_ip="10.0.0.5", my_discriminator=0x33),
         session("bfd", "g", dst_ip="10.0.0.9", my_discriminator=0x22)],
        frame("vrrp"), frame("pim"), frame("bfd"))
    got = {k: len(v["peers"]) for k, v in out["sessions"].items()}
    assert got == {"a": 1, "b": 0, "c": 0, "d": 0, "e": 1, "f": 0, "g": 0}
    assert out["sessions"]["e"]["sees_us"] is True
    assert out["sessions"]["a"]["sees_us"] is None      # VRRP does not tell


def test_lacp_says_whether_the_partner_sees_us():
    raw = bytearray(frame("lacp"))
    ours = session("lacp", system_mac="02:00:00:00:00:99", port_number=4)
    assert described([ours], bytes(raw))["sessions"]["s1"]["sees_us"] is False
    at = 14 + 24
    raw[at + 2:at + 8] = bytes.fromhex("020000000099")
    raw[at + 12:at + 14] = b"\0\4"
    assert described([ours], bytes(raw))["sessions"]["s1"]["sees_us"] is True


def neighbor(name="leaf-1", port="651", text="et-0/0/1", chassis=MAC):
    return {"sys_name": name, "chassis_id": chassis, "port_id": port,
            "port_descr": text, "mgmt_ips": ["192.0.2.1"], "via": "LLDP"}


def test_a_lacp_peer_gets_the_name_from_lldp():
    out = described([], frame("lacp"), lldp={"eth1": [neighbor()]})
    lacp = next(p for p in out["peers"] if p["protocol"] == "lacp")
    assert (lacp["name"], lacp["port"]) == ("leaf-1", "et-0/0/1")
    # Two devices on the port and none has the MAC: better no name.
    out = described([], frame("lacp"), lldp={"eth1": [
        neighbor(chassis="a"), neighbor("leaf-2", chassis="b")]})
    lacp = next(p for p in out["peers"] if p["protocol"] == "lacp")
    assert lacp["name"] == MAC


def test_the_lldp_service_shows_what_it_knows_already():
    out = described([], lldp={"eth1": [neighbor()], "eth2": [
        {**neighbor(), "via": "CDPv2"}], "eth3": [{}]})
    assert [(p["iface"], p["protocol"], p["name"], p["port"], p["source"])
            for p in out["peers"]] == [
        ("eth1", "lldp", "leaf-1", "et-0/0/1", "lldpd"),
        ("eth2", "cdp", "leaf-1", "et-0/0/1", "lldpd")]
    # The same device, heard by us too, is one row.
    raw = lldp_frame((1, b"\x04\x02\0\0\0\0\7"), (2, b"\x07651"),
                     (3, b"\0\x78"), (5, b"leaf-1"))
    out = described([], raw, lldp={"eth1": [neighbor()]})
    assert [p["source"] for p in out["peers"]] == ["heard"]


def test_a_port_of_this_server_at_the_other_end_is_named():
    out = described([], frame("lldp"), ports=[
        {"iface": "eth1", "mac": "02:00:00:00:00:01"},
        {"iface": "eth9", "mac": MAC}])
    assert out["peers"][0]["own_port"] == "eth9"


def test_the_words_for_a_lacp_state():
    for state, text in ((0x3D, "Up"), (0x05, "Negotiating"),
                        (0x0D, "In sync, not up"), (0x45, "Has no partner"),
                        (0x85, "Lost its partner")):
        out = described([], frame("lacp", state=state))
        assert out["peers"][0]["text"] == text


# ------------------------------------------------------------------- the ports


def test_cards_and_the_servers_own_port(tmp_path, monkeypatch):
    net, proc = tmp_path / "net", tmp_path / "proc"
    proc.mkdir()
    for name, kind, card, state, speed in (
            ("eth0", 1, True, "up", "1000"), ("eth1", 1, True, "down", "-1"),
            ("br0", 1, False, "up", "1000"), ("ib0", 32, True, "up", "1000"),
            ("lo", 772, False, "unknown", "")):
        d = net / name
        d.mkdir(parents=True)
        for f, v in (("type", kind), ("operstate", state), ("speed", speed),
                     ("address", "02:00:00:00:00:0A")):
            (d / f).write_text(f"{v}\n")
        if card:
            (d / "device").mkdir()
    (proc / "route").write_text(
        "Iface Destination Gateway Flags RefCnt Use Metric Mask MTU\n"
        "eth0 00000000 0102000A 0003 0 0 0 00000000 0 0 0\n"
        "eth1 0002000A 00000000 0001 0 0 0 00FFFFFF 0 0 0\n")
    monkeypatch.setattr(P, "_SYS_NET", str(net))
    monkeypatch.setattr(P, "_PROC_NET", str(proc))
    assert P.network_cards() == ["eth0", "eth1"]
    a, b = P.port_facts(["eth0", "eth1"])
    assert (a["management"], a["up"], a["speed_mbps"], a["mac"]) == (
        True, True, 1000, "02:00:00:00:00:0a")
    assert (b["management"], b["up"], b["speed_mbps"]) == (False, False, 0)


# -------------------------------------------------- starting on several ports


@pytest.fixture
def started(monkeypatch):
    """Every start that would have sent something, as (protocol, settings)."""
    out = []
    macs = {"eth1": "02:00:00:00:01:01", "eth2": "02:00:00:00:01:02",
            "eth3": "02:00:00:00:01:03"}
    monkeypatch.setattr(L, "_iface_mac", macs.get)
    monkeypatch.setattr(L, "_port_exists", lambda p: p in macs)
    monkeypatch.setattr(L, "_register_and_start",
                        lambda sess, *a: out.append(sess))
    return out


def configs(started, field):
    return [s.config[field] for s in sorted(
        started, key=lambda s: (s.iface, str(s.config[field])))]


def test_lldp_shows_one_device_with_several_ports(started):
    got = L.start_on_ports("lldp", ["eth1", "eth2"], 1, {
        "chassis_id": "me", "system_name": "me", "src_mac": ""})
    assert [(r["iface"], len(r["session_ids"]), r["error"]) for r in got] == [
        ("eth1", 1, ""), ("eth2", 1, "")]
    assert configs(started, "port_id") == ["eth1", "eth2"]
    assert configs(started, "chassis_id") == ["me", "me"]


def test_lldp_never_goes_out_from_an_empty_address(started, monkeypatch):
    """The dialog leaves the source MAC blank. The frames then went out from
    00:00:00:00:00:00, and a switch drops those."""
    frames = []
    monkeypatch.setattr(L, "_register_and_start",
                        lambda sess, build, *a: frames.append(bytes(build())))
    L.start_lldp("eth1", src_mac="", port_id="")
    L.start_lldp("eth1", src_mac=None)
    L.start_lldp("eth1", src_mac="02:00:00:00:00:77", port_id="x")
    assert [f[6:12].hex(":") for f in frames] == [
        "02:00:00:00:01:01", "02:00:00:00:01:01", "02:00:00:00:00:77"]
    assert P.parse_frame(frames[0])["port"] == "eth1"


def test_lacp_as_one_lag_and_as_separate_devices(started):
    L.start_on_ports("lacp", ["eth1", "eth2", "eth3"], 1, {}, "bundle")
    assert configs(started, "system_mac") == ["02:00:00:00:01:01"] * 3
    assert configs(started, "port_number") == [1, 2, 3]
    started.clear()
    L.start_on_ports("lacp", ["eth1", "eth2"], 1, {}, "same")
    assert configs(started, "system_mac") == [
        "02:00:00:00:01:01", "02:00:00:00:01:02"]


def test_numbers_count_on_from_port_to_port(started):
    L.start_on_ports("vrrp", ["eth1", "eth2"], 2, {
        "vrid": 10, "virtual_ips": ["10.0.0.10"]}, "count")
    assert configs(started, "vrid") == [10, 11, 12, 13]
    started.clear()
    L.start_on_ports("vrrp", ["eth1", "eth2"], 2, {
        "vrid": 10, "virtual_ips": ["10.0.0.10"]}, "same")
    assert configs(started, "vrid") == [10, 11, 10, 11]


def test_bfd_sessions_never_share_a_discriminator(started, monkeypatch):
    monkeypatch.setattr(L, "_resolve_dst_mac", lambda *a, **k: MAC)
    for mode in ("same", "count"):
        started.clear()
        L.start_on_ports("bfd", ["eth1", "eth2"], 2, {
            "src_ip": "10.0.0.1", "dst_ip": "10.0.0.2",
            "my_discriminator": 7}, mode)
        assert sorted(configs(started, "my_discriminator")) == [7, 8, 9, 10]


def test_a_port_that_fails_does_not_stop_the_others(started):
    got = L.start_on_ports("lldp", ["eth1", "nope", "eth1", " eth2 "], 1, {})
    assert [(r["iface"], bool(r["session_ids"]), bool(r["error"]))
            for r in got] == [("eth1", True, False), ("nope", False, True),
                              ("eth2", True, False)]


@pytest.mark.parametrize("args", (
    ("lldp", [], 1, {}), ("lldp", [" "], 1, {}), ("nope", ["eth1"], 1, {}),
    ("vrrp", ["eth1"], 1, {}, "bundle"), ("lldp", ["eth1"], 1, {}, "what"),
    ("lldp", ["eth1", "eth2"], 251, {})))
def test_nonsense_is_refused_before_anything_starts(started, args):
    with pytest.raises(ValueError):
        L.start_on_ports(*args)
    assert started == []


def test_scapy_learns_the_new_number_of_a_port(monkeypatch):
    """A port that was deleted and created again has a new number; every
    frame failed with "No such device" until the server was restarted."""
    import socket
    import types

    import scapy.interfaces
    from scapy.all import conf
    known, loads = {"n": 3}, []

    class Ports:
        def reload(self):
            loads.append(1)
            known["n"] = 9
    monkeypatch.setattr(conf, "ifaces", Ports())
    monkeypatch.setattr(scapy.interfaces, "resolve_iface",
                        lambda _i: types.SimpleNamespace(index=known["n"]))
    monkeypatch.setattr(socket, "if_nametoindex", lambda _i: 3)
    L._renew_port("vlan100")
    assert loads == []
    monkeypatch.setattr(socket, "if_nametoindex", lambda _i: 9)
    L._renew_port("vlan100")
    L._renew_port("vlan100")
    assert loads == [1]


# --------------------------------------------------------------- the endpoints


@pytest.fixture
def api(monkeypatch, started):
    watched = []
    monkeypatch.setattr(P, "supported", lambda: True)
    monkeypatch.setattr(P.FINDER, "watch", lambda ports: watched.append(
        list(ports)))
    monkeypatch.setattr(P, "network_cards", lambda: ["eth1", "eth2"])
    monkeypatch.setattr(l2_routes, "_require_role", l2_routes._noop_role)
    monkeypatch.setattr(l2_routes, "_lldp_neighbors", dict)
    app = Flask(__name__)
    app.register_blueprint(l2_routes.l2_bp)
    client = app.test_client()
    client.watched = watched
    return client


def test_start_on_several_ports(api):
    r = api.post("/api/l2/lacp/start", json={
        "ifaces": ["eth1", "eth2", "nope"], "per_port": "bundle", "count": 2})
    d = r.get_json()
    assert (r.status_code, d["count"], d["requested"]) == (200, 4, 6)
    assert [bool(x["error"]) for x in d["results"]] == [False, False, True]
    assert api.watched == [["eth1", "eth2"]]


def test_start_on_one_port_answers_as_before(api):
    d = api.post("/api/l2/lldp/start", json={"iface": "eth1"}).get_json()
    assert set(d) == {"session_id", "protocol", "iface"}
    assert api.watched == [["eth1"]]


@pytest.mark.parametrize("body,code", (
    ({"ifaces": []}, 400), ({"ifaces": "eth1"}, 400), ({"ifaces": [1]}, 400),
    ({"ifaces": ["eth1"], "per_port": "what"}, 400),
    ({"ifaces": ["eth1"], "count": "x"}, 400),
    ({"ifaces": ["eth1"], "count": 501}, 400),
    ({"ifaces": ["nope"]}, 500), ({}, 400)))
def test_a_bad_start_says_why(api, started, body, code):
    r = api.post("/api/l2/lldp/start", json=body)
    assert r.status_code == code and r.get_json()["error"]
    assert started == [] and api.watched == []


def test_peers_endpoint(api, monkeypatch):
    monkeypatch.setattr(l2_routes, "_lldp_neighbors",
                        lambda: {"eth1": [neighbor()]})
    monkeypatch.setattr(L, "list_sessions", lambda: [
        session("lldp", iface="vlan5"),
        {**session("lldp", "old", "vlan6"), "running": False}])
    d = api.get("/api/l2/peers").get_json()
    assert d["supported"] and not d["reason"]
    assert [p["name"] for p in d["peers"]] == ["leaf-1"]
    assert [p["iface"] for p in d["ports"]] == ["eth1", "eth2", "vlan5"]
    assert api.watched == [["eth1", "eth2", "vlan5"]]
    assert list(d["sessions"]) == ["s1"]


def test_peers_when_the_lldp_service_fails_or_the_server_is_no_linux(
        api, monkeypatch):
    def broken():
        raise RuntimeError("lldpctl")
    monkeypatch.setattr(l2_routes, "_lldp_neighbors", broken)
    assert api.get("/api/l2/peers").status_code == 200
    monkeypatch.setattr(P, "supported", lambda: False)
    api.watched.clear()
    d = api.get("/api/l2/peers").get_json()
    assert not d["supported"] and "Linux" in d["reason"]
    assert api.watched == []


def test_who_may_ask(monkeypatch):
    asked = []
    monkeypatch.setattr(
        l2_routes, "_require_role",
        lambda role: lambda fn: lambda *a: (asked.append(role), ("no", 403))[1])
    app = Flask(__name__)
    app.register_blueprint(l2_routes.l2_bp)
    c = app.test_client()
    assert c.get("/api/l2/peers").status_code == 403
    assert c.post("/api/l2/lldp/start", json={}).status_code == 403
    assert asked == ["viewer", "operator"]


# --------------------------------------------------------------------- the CLI


@pytest.mark.parametrize("argv,want", (
    (["start-lldp", "--iface", "eth1"], ("POST", "/api/l2/lldp/start",
                                         {"iface": "eth1"})),
    (["start-lacp", "--iface", "eth1,eth2"], (
        "POST", "/api/l2/lacp/start",
        {"ifaces": ["eth1", "eth2"], "per_port": "bundle", "fast": False})),
    (["start-vrrp", "--iface", "eth1, eth2", "--per-port", "count",
      "--vrid", "4", "--virtual-ips", "10.0.0.1"], (
        "POST", "/api/l2/vrrp/start",
        {"ifaces": ["eth1", "eth2"], "per_port": "count", "vrid": 4})),
    (["peers"], ("GET", "/api/l2/peers", None))))
def test_cli(monkeypatch, capsys, argv, want):
    calls = []

    class Answer:
        status_code = 200

        def json(self):
            return {}

    def api(method, base, path, **kw):
        calls.append((method, path, kw.get("json")))
        return Answer()
    monkeypatch.setattr(netgen_cli, "_api", api)
    monkeypatch.setattr(sys, "argv", ["netgen-cli", "l2", *argv])
    try:
        assert netgen_cli.main() == 0
    except SystemExit as exc:
        assert not exc.code
    method, path, body = calls[0]
    assert (method, path) == want[:2]
    if want[2] is None:
        assert body is None
    else:
        assert want[2].items() <= body.items()
        assert ("iface" in body) != ("ifaces" in body)
