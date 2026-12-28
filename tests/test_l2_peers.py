"""The devices at the other end of the ports (utils/l2_peers.py), starting an
L2 emulation on several ports (utils/l2_protocols.py), and their endpoints.

Frames come from the generators themselves or are written out by hand; the
sockets and the clock are fakes. The addresses and names are made up.
"""

import random
import struct
import threading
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
    assert (igmp["address"], igmp["reports"]) == (
        "10.0.0.3", [(P._ALL_BUT, "239.1.1.1", [])])
    assert P.parse_frame(frame("igmp", type_code=0x17))["reports"] == [
        (P._ONLY, "239.1.1.1", [])]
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


def named(name):
    return lldp_frame((1, b"\x07" + name.encode()), (2, b"\x07p"),
                      (3, b"\0\x78"))


def test_a_flood_of_made_up_devices_stays_small():
    table, _ = table_with(*(named(f"x{n}") for n in range(P._MAX_PEERS + 50)))
    assert len(table.peers()) == P._MAX_PEERS


def bfd_frame(n):
    raw = bytearray(frame("bfd", src_ip=f"10.0.{n // 250}.{n % 250 + 1}"))
    raw[14 + 20 + 8 + 4:14 + 20 + 8 + 12] = struct.pack("!II", n + 1, 0)
    return bytes(raw)


def test_as_many_peers_as_sessions_and_still_the_switch():
    """500 sessions can run on a port. 256 of their peers filled the table,
    and the switch's LLDP and LACP found no room any more."""
    assert P._MAX_PEERS >= L.MAX_SCALE_COUNT
    table, _ = table_with(*map(bfd_frame, range(500)), frame("lldp"),
                          frame("lacp"))
    found = [p["protocol"] for p in table.peers()]
    assert (found.count("bfd"), found.count("lldp"), found.count("lacp")) == (
        500, 1, 1)
    sessions = [session("bfd", f"s{n}", my_discriminator=n + 1,
                        dst_ip=f"10.0.{n // 250}.{n % 250 + 1}")
                for n in range(500)]
    began = time.monotonic()
    out = P.describe(sessions, table.peers())
    assert time.monotonic() - began < 2
    assert all(len(v["peers"]) == 1 for v in out["sessions"].values())


def test_peers_that_restarted_take_the_place_of_the_lost():
    """After a restart of BFD every session has another discriminator. The
    old ones kept a full table for two minutes, and living peers out."""
    table, clock = table_with(*map(bfd_frame, range(500)))
    ours = [session("bfd", f"s{n}", my_discriminator=1,
                    dst_ip=f"10.0.{n // 250}.{n % 250 + 1}")
            for n in range(500)]
    again = []
    for n in range(500):
        raw = bytearray(bfd_frame(n))
        raw[14 + 20 + 8 + 4:14 + 20 + 8 + 8] = struct.pack("!I", n + 5001)
        again.append(P.parse_frame(bytes(raw)))
    for _ in range(6):
        clock.now += 1
        for peer in again:
            table.heard("eth1", peer)
    living = {p["address"] for p in table.peers() if not p["lost"]}
    assert len(living) == 500
    out = P.describe(ours, table.peers())
    alive = {p["id"] for p in out["peers"] if not p["lost"]}
    assert all(alive & set(s["peers"]) for s in out["sessions"].values())


def test_a_flood_against_a_full_table_costs_little():
    """Each refused peer looked at all the others twice."""
    table, clock = table_with(*(named(f"x{n}") for n in range(P._MAX_PEERS)))
    new = [P.parse_frame(named(f"y{n}")) for n in range(5000)]
    began = time.monotonic()
    for peer in new:
        table.heard("eth1", peer)
    assert time.monotonic() - began < 0.2
    assert {p["name"][0] for p in table.peers()} == {"x"}
    # A place is free with the first goodbye, and when some are lost.
    left = named("x3")
    table.heard("eth1", {**P.parse_frame(left), "left": True})
    table.heard("eth1", new[0])
    table.heard("eth1", new[1])
    names = {p["name"] for p in table.peers()}
    assert "y0" in names and not {"x3", "y1"} & names
    clock.now += 125
    table.heard("eth1", new[2])
    assert "y2" in {p["name"] for p in table.peers()}
    table.drop_port("eth1")
    assert table._full == {}


def igmp3(*records, src="10.0.0.3"):
    """An IGMPv3 report: (record type, group, source, ...)."""
    import socket
    body = b"\x22\0\0\0\0\0" + struct.pack("!H", len(records))
    for kind, group, *sources in records:
        body += struct.pack("!BBH", kind, 0, len(sources)) + b"".join(
            map(socket.inet_aton, (group, *sources)))
    ip = struct.pack("!BBHHHBBH", 0x45, 0, 20 + len(body), 0, 0, 1, 2, 0)
    return (bytes.fromhex("01005e000016020000000007") + b"\x08\0" + ip
            + socket.inet_aton(src) + socket.inet_aton("224.0.0.22") + body)


def groups_after(*reports):
    table, _ = table_with(*reports)
    return table.peers()[0]["info"]["groups"]


def test_igmpv3_a_group_is_left_with_its_last_source():
    g, a, b = "232.1.1.1", "10.9.9.1", "10.9.9.2"
    assert groups_after(igmp3((5, g, a, b))) == [g]
    assert groups_after(igmp3((5, g, a, b)), igmp3((6, g, a))) == [g]
    assert groups_after(igmp3((5, g, a, b)), igmp3((6, g, a)),
                        igmp3((6, g, b))) == []
    assert groups_after(igmp3((3, g, a)), igmp3((3, g))) == []
    # From everywhere, some sources less: still a member.
    assert groups_after(igmp3((4, g)), igmp3((6, g, a))) == [g]
    assert groups_after(igmp3((4, g)), igmp3((5, g, a)), igmp3((6, g, a))) == [g]
    assert groups_after(igmp3((6, g, a))) == []
    # A router asked about one source: the answer names only that one.
    assert groups_after(igmp3((5, g, a, b)), igmp3((1, g, a)),
                        igmp3((6, g, a))) == [g]
    assert groups_after(igmp3((4, g)), igmp3((1, g, a)),
                        igmp3((6, g, a))) == [g]
    assert groups_after(igmp3((5, g, a)), igmp3((1, g))) == []
    assert groups_after(igmp3((5, g, a)), igmp3((1, g, a), (2, "239.1.1.1"))
                        ) == [g, "239.1.1.1"]


def test_old_groups_make_room_for_new_ones():
    table, clock = table_with(*(frame("igmp", group=f"239.1.1.{n}")
                                for n in range(P._MAX_GROUPS_PER_PEER)))
    for _ in range(6):
        clock.now += 60
        table.heard("eth1", P.parse_frame(frame("igmp", group="239.2.2.1")))
    p, = table.peers()
    assert p["info"]["groups"] == ["239.2.2.1"]


def test_a_router_that_lost_the_querier_election():
    table, clock = table_with(frame("igmp", type_code=0x11))
    assert P.peer_text(table.peers()[0]).startswith("Asks")
    for _ in range(5):
        clock.now += 60
        table.heard("eth1", P.parse_frame(frame("igmp")))
    assert P.peer_text(table.peers()[0]) == "Joined 239.1.1.1"


def test_a_goodbye_keeps_the_name_of_the_device():
    """The last LLDP frame has only the IDs; the row then read
    "02:00:00:00:00:07, 651" for the switch that had left."""
    ids = (1, b"\x04\x02\0\0\0\0\7"), (2, b"\x07651")
    table, _ = table_with(
        lldp_frame(*ids, (3, b"\0\x78"), (4, b"et-0/0/12"), (5, b"leaf-8")),
        lldp_frame(*ids, (3, b"\0\0")))
    p, = table.peers()
    assert (p["name"], p["port"], P.peer_text(p)) == (
        "leaf-8", "et-0/0/12", "Left")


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
    # The thread closes it right after it has said that it ends.
    assert until(lambda: finder.made["eth1"][0].closed)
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


def test_an_odd_name_does_not_end_the_listener(finder):
    def port_index(name, real=finder._port_index):
        if name in (5, "et\0h"):
            raise (TypeError if name == 5 else ValueError)("odd")
        return real(name)
    finder._port_index = port_index
    finder.watch(["eth1", 5, "et\0h"])
    assert until(lambda: finder.table.peers())
    time.sleep(0.1)
    assert finder.state()["eth1"]["listening"]
    assert finder.state()[5]["error"]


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


def test_a_device_that_left_is_listed_once():
    """The LLDP service remembers it for some seconds more."""
    ids = (1, b"\x04\x02\0\0\0\0\7"), (2, b"\x07651")
    here = lldp_frame(*ids, (3, b"\0\x78"), (5, b"leaf-1"))
    table, clock = table_with(here, lldp_frame(*ids, (3, b"\0\0")))
    ours = [session("lldp")]
    out = P.describe(ours, table.peers(), {"eth1": [neighbor()]})
    assert [p["text"] for p in out["peers"]] == ["Left"]
    assert len(out["sessions"]["s1"]["peers"]) == 1
    # Only silent for us, but the service still hears it.
    table, clock = table_with(here)
    clock.now += 125
    out = P.describe(ours, table.peers(), {"eth1": [neighbor()]})
    assert [(p["source"], p["lost"]) for p in out["peers"]] == [
        ("lldpd", False)]


def test_a_bfd_peer_that_we_asked_to_be_slow_is_not_lost():
    raw = frame("bfd", desired_min_tx_us=300000)
    for asked, age, lost in ((5_000_000, 6, False), (5_000_000, 19, True),
                             (300_000, 6, True)):
        table, clock = table_with(raw)
        clock.now += age
        out = P.describe([session(
            "bfd", dst_ip="10.0.0.5", my_discriminator=0x22,
            required_min_rx_us=asked)], table.peers())
        assert out["peers"][0]["lost"] is lost


@pytest.mark.parametrize("vlan", (100, "100"))
def test_a_vlan_given_as_text_is_the_same_vlan(vlan):
    out = described([session("pim", vlan_id=vlan), session(
        "pim", "odd", vlan_id="x")], frame("pim", vlan_id=100))
    assert [len(out["sessions"][s]["peers"]) for s in ("s1", "odd")] == [1, 0]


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
    net = tmp_path / "net"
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
    monkeypatch.setattr(P, "_SYS_NET", str(net))
    assert P.network_cards() == ["eth0", "eth1"]
    a, b, c = P.port_facts(["eth0", "eth1", "br0"], {"eth0": "because"})
    assert (a["management"], a["up"], a["speed_mbps"], a["mac"], a["card"]) == (
        True, True, 1000, "02:00:00:00:00:0a", True)
    assert a["management_why"] == "because"
    assert (b["management"], b["up"], b["speed_mbps"]) == (False, False, 0)
    assert not c["card"]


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


def test_the_members_of_a_lag_send_from_their_own_address(
        started, monkeypatch):
    """Both sent from the first one's; its other end was then taken for the
    first port of this server itself."""
    frames = []
    monkeypatch.setattr(L, "_register_and_start",
                        lambda sess, build, *a: frames.append(bytes(build())))
    L.start_on_ports("lacp", ["eth1", "eth2"], 1, {}, "bundle")
    assert sorted(f[6:12].hex(":") for f in frames) == [
        "02:00:00:00:01:01", "02:00:00:00:01:02"]
    assert {P.parse_frame(f)["info"]["actor"]["system"]
            for f in frames} == {"02:00:00:00:01:01"}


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


@pytest.mark.parametrize("proto,field,want", (
    ("vrrp", "vrid", [1, 2]), ("igmp", "group", ["239.1.1.1", "239.1.1.2"]),
    ("vrrp", "virtual_ips", [["192.168.1.1"], ["192.168.1.254"]]),
    ("pim", "generation_id", [0xABCDEF01, 0xABCDEF02]),
    ("bfd", "my_discriminator", [0x11111111, 0x11111112])))
def test_what_the_request_leaves_out_counts_on_too(
        started, monkeypatch, proto, field, want):
    """netgen-cli sends only what is typed. Every port was VRID 1 then."""
    monkeypatch.setattr(L, "_resolve_dst_mac", lambda *a, **k: MAC)
    L.start_on_ports(proto, ["eth1", "eth2"], 1, {field: None}, "count")
    assert sorted(s.config[field] for s in started) == want


def test_bfd_without_a_discriminator_on_two_ports(started, monkeypatch):
    monkeypatch.setattr(L, "_resolve_dst_mac", lambda *a, **k: MAC)
    L.start_on_ports("bfd", ["eth1", "eth2"], 1, {}, "same")
    assert configs(started, "my_discriminator") == [0x11111111, 0x11111112]


def test_addresses_of_hosts_count_past_the_end_of_the_network():
    assert [L._next_host("192.168.1.254", n) for n in (0, 1, 2)] == [
        "192.168.1.254", "192.168.1.1", "192.168.1.2"]
    assert L._increment_last_octet("fe80::5", 1) == "fe80::6"
    assert L._increment_last_octet("2001:db8:1:2::ff", 1) == "2001:db8:1:2::100"
    assert L._increment_last_octet(MAC, 1) == "02:00:00:00:00:08"
    kw = L._scale_kwargs_vrrp({"vrid": 255, "virtual_ips": [
        "192.168.1.254", "fe80::1"]}, 1, "eth1")
    assert (kw["vrid"], kw["virtual_ips"]) == (1, ["192.168.1.1", "fe80::2"])


def test_numbers_stay_inside_their_field(started, monkeypatch):
    monkeypatch.setattr(L, "_resolve_dst_mac", lambda *a, **k: MAC)
    L.start_on_ports("lacp", ["eth1", "eth2"], 2, {"port_number": 65534},
                     "bundle")
    assert sorted(configs(started, "port_number")) == [1, 2, 65534, 65535]
    started.clear()
    L.start_on_ports("bfd", ["eth1", "eth2"], 1, {
        "my_discriminator": 0xFFFFFFFF}, "same")
    assert sorted(configs(started, "my_discriminator")) == [1, 0xFFFFFFFF]


def test_one_lag_takes_the_mac_of_a_port_that_exists(started):
    """With a typed-in name that does not exist first, the LAG got the fixed
    address that two netgen servers would share."""
    L.start_on_ports("lacp", ["typo0", "eth1", "eth2"], 1, {}, "bundle")
    assert configs(started, "system_mac") == ["02:00:00:00:01:01"] * 2


def test_stop_all_ends_a_start_that_is_still_going_on(monkeypatch):
    stopped, made = [], []

    def slow(iface, **_kw):
        made.append(iface)
        if len(made) == 3:              # while it waits for an address
            L.stop_all_sessions()
        return f"sid{len(made)}"
    monkeypatch.setattr(L, "start_igmp", slow)
    monkeypatch.setattr(L, "stop_session", lambda s: stopped.append(s))
    with pytest.raises(RuntimeError, match="stopped during the start"):
        L.start_scaled("igmp", "eth1", 50, {"group": "239.1.1.1"})
    assert len(made) == 3 and stopped == ["sid3"]
    # The next start is not affected.
    made[:] = [0] * 5
    assert len(L.start_scaled("igmp", "eth1", 2, {"group": "239.1.1.1"})) == 2


def test_stop_all_is_told_for_the_whole_start(monkeypatch):
    """It said "started on 1 of 3 ports" for sessions that were stopped."""
    monkeypatch.setattr(L, "_port_exists", lambda i: True)
    monkeypatch.setattr(L, "_iface_mac", lambda i: MAC)
    monkeypatch.setattr(L, "stop_session", lambda s: None)
    ready = threading.Barrier(3, timeout=5)

    def slow(iface, **_kw):
        if iface != "eth1":
            ready.wait()
            time.sleep(0.05)
        return iface

    def stop():
        ready.wait()
        L.stop_all_sessions()
    monkeypatch.setattr(L, "start_lldp", slow)
    t = threading.Thread(target=stop)
    t.start()
    with pytest.raises(RuntimeError, match="stopped during the start"):
        L.start_on_ports("lldp", ["eth1", "eth2", "eth3"], 1, {})
    t.join()


def test_an_lldp_name_may_be_empty_on_purpose(started):
    L.start_scaled("lldp", "eth1", 3, {"chassis_id": "sw", "system_name": ""})
    assert {s.config["system_name"] for s in started} == {""}
    started.clear()
    L.start_scaled("lldp", "eth1", 2, {"chassis_id": ""})
    assert len({s.config["chassis_id"] for s in started}) == 2
    assert all(s.config["chassis_id"] for s in started)


def test_the_reason_of_a_failed_start_is_told(started, monkeypatch):
    def broken(**_kw):
        raise ValueError("no route to it")
    monkeypatch.setattr(L, "start_lldp", broken)
    got, = L.start_on_ports("lldp", ["eth1"], 1, {})
    assert "no route to it" in got["error"]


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
    monkeypatch.setattr(l2_routes, "_management_ports", None)
    monkeypatch.setattr(l2_routes, "_protected_cache", {})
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


@pytest.mark.parametrize("body", (
    {"iface": ["eth1"]}, {"iface": 5}, {"iface": {"a": 1}}, ["eth1"], "eth1"))
def test_a_port_that_is_no_name_starts_nothing(api, started, body):
    """The session started, and the peers of all ports were gone with it."""
    r = api.post("/api/l2/lldp/start", json=body)
    assert r.status_code == 400 and r.get_json()["error"]
    assert started == [] and api.watched == []
    assert api.get("/api/l2/peers").status_code == 200


def test_the_servers_own_ports_are_marked(api, monkeypatch):
    asked = []

    def own():
        asked.append(1)
        return {"bond0": "you are connected through it",
                "eth1": "bond0 runs on it"}
    d = api.get("/api/l2/peers").get_json()
    assert d["management_known"] is False       # nobody told
    monkeypatch.setattr(l2_routes, "_management_ports", own)
    for _ in range(3):
        d = api.get("/api/l2/peers").get_json()
    assert d["management_known"] is True and len(asked) == 1
    assert [(p["iface"], p["management"], p["management_why"])
            for p in d["ports"]] == [
        ("eth1", True, "bond0 runs on it"), ("eth2", False, "")]
    # Another client may come in over another port.
    api.get("/api/l2/peers", environ_base={"REMOTE_ADDR": "192.0.2.77"})
    assert len(asked) == 2


def test_the_marks_belong_to_the_address_the_client_used(api, monkeypatch):
    """The same client over a second address of the server comes in over
    another port."""
    class Sock:
        def __init__(self, ip):
            self.ip = ip

        def getsockname(self):
            return self.ip, 5050

    def own():
        from flask import request
        return {{"10.0.0.5": "eth1", "10.20.0.5": "eth2"}[
            request.environ["werkzeug.socket"].getsockname()[0]]: "yours"}
    monkeypatch.setattr(l2_routes, "_management_ports", own)
    for ip, port in (("10.0.0.5", "eth1"), ("10.20.0.5", "eth2")) * 2:
        d = api.get("/api/l2/peers", environ_overrides={
            "werkzeug.socket": Sock(ip)}).get_json()
        assert [p["iface"] for p in d["ports"] if p["management"]] == [port]


def test_not_known_is_not_the_same_as_none(api, monkeypatch):
    def broken():
        raise RuntimeError("ip: command not found")
    monkeypatch.setattr(l2_routes, "_management_ports", broken)
    d = api.get("/api/l2/peers").get_json()
    assert d["supported"] and d["management_known"] is False


def test_the_server_asks_the_check_that_guards_its_cards():
    text = (ROOT / "run_tgen_server.py").read_text()
    assert "management_ports=_management_ifaces)" in text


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


def test_the_servers_own_tunnel_is_no_neighbor(monkeypatch):
    monkeypatch.setattr(P.socket, "gethostname", lambda: "tgen-1")
    one = {"chassis_id": "02:00:00:00:00:01", "port_id": "x", "sys_name": "tgen-1.lab"}
    lldp = {"veth5010": [one], "eth1": [one], "eth2": [dict(one, sys_name="leaf-1")]}
    ports = [{"iface": "eth1", "card": True, "mac": ""}, {"iface": "veth5010", "card": False, "mac": ""}]
    # Two cards of one server on one cable are worth a line.
    assert [p["iface"] for p in P.describe([], [], lldp, ports)["peers"]] == ["eth1", "eth2"]
