"""What Scapy puts on the wire. The same address went out for 100 ms, so 100
flows took 10 seconds. An ARP packet lost its VLAN tag, MPLS inside a tag was
called IPv4, an odd VLAN number set the DEI bit, and a ping over IPv6 had no
ICMP header."""
import os
import sys
import time

import pytest

pytest.importorskip("scapy")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scapy.all import ARP, IP, TCP, UDP, Dot1Q, Ether, ICMPv6EchoRequest, IPv6      # noqa: E402

import multithreaded_traffic_gen as gen     # noqa: E402
from tests.test_rx_counts_its_own_stream import receiver        # noqa: E402,F401
from tests.test_ui_addstream1_loss_mark import all_by_scapy, on_wire      # noqa: E402,F401
from tests.test_ui_exact_numbers import STREAM, numbers, sender     # noqa: E402,F401
from utils.stream_hints import last_of, size_of     # noqa: E402

V6 = {"L3": "IPv6"}
KINDS = {"udp": {}, "tcp": {"L4": "TCP"}, "udp6": V6, "icmp": {"L4": "ICMP"},
         "icmp6": {**V6, "L4": "ICMP"}, "rocev2": {"L4": "RoCEv2"}, "uec": {"L4": "UEC"},
         "arp": {"L3": "ARP", "L4": "None"}}


def data(**more):
    given = {name: dict(values) for name, values in STREAM["protocol_data"].items()}
    for name, values in more.items():
        given.setdefault(name, {}).update(values)
    return {"protocol_data": given}


SOURCES = {"ipv4_source_mode": "Increment", "ipv4_source_increment_count": "100",
           "ipv4_source_increment_step": "1"}


# ------------------------------------------------------------ the headers

@pytest.mark.parametrize("loss", [False, True])
@pytest.mark.parametrize("kind", KINDS)
def test_the_vlan_tag(on_wire, kind, loss):     # noqa: F811
    def tag(**vlan):
        own = vlan.pop("own", False)
        frame = on_wire(**KINDS[kind], VLAN="Tagged", flow_tracking_enabled=loss,
                        override_settings={"override_vlan_tpid": own}, **data(vlan=vlan))[0]
        assert own or Ether(frame)[Dot1Q].payload.name == {"arp": "ARP"}.get(
            kind, "IPv6" if "6" in kind else "IP")
        return frame[12:16].hex()
    assert tag(vlan_id="10", vlan_tpid="88 A8") == "8100000a"
    assert tag(vlan_id="11", vlan_priority="5") == "8100a00b"
    assert tag(vlan_id="10", vlan_cfi_dei="1") == "8100100a"
    assert tag(vlan_id="10", vlan_tpid="88 A8", own=True) == "88a8000a"


@pytest.mark.parametrize("kind", KINDS)
def test_no_tag_when_untagged(on_wire, kind):       # noqa: F811
    assert Dot1Q not in Ether(on_wire(**KINDS[kind], VLAN="Untagged", **data(vlan={"vlan_id": "10"}))[0])


@pytest.mark.parametrize("kind", ["rocev2", "uec", "udp"])
def test_vlans_in_turn(on_wire, kind):      # noqa: F811
    frames = on_wire(**KINDS[kind], VLAN="Tagged", **data(vlan={
        "vlan_id": "10", "vlan_increment": True, "vlan_increment_count": "3"}))
    assert [Ether(one)[Dot1Q].vlan for one in frames[:4]] == [10, 11, 12, 10]


@pytest.mark.parametrize("loss", [False, True])
@pytest.mark.parametrize("kind", ["udp", "tcp", "udp6"])
def test_mpls_inside_a_vlan(on_wire, kind, loss):       # noqa: F811
    from scapy.contrib.mpls import MPLS
    frame = on_wire(**KINDS[kind], L2="MPLS", VLAN="Tagged", flow_tracking_enabled=loss,
                    **data(vlan={"vlan_id": "10"}, mpls={"mpls_label": "100"}))[0]
    assert frame[16:18].hex() == "8847"
    layers = Ether(frame)
    assert layers[MPLS].label == 100 and (TCP if kind == "tcp" else UDP) in layers


@pytest.mark.parametrize("size", [100, 128, 1518])
def test_a_ping_over_ipv6(on_wire, size):       # noqa: F811
    from scapy.layers.inet6 import in6_chksum
    for frame in on_wire(**KINDS["icmp6"], frame_size=size)[:3]:
        packet = Ether(frame)
        assert (packet[IPv6].nh, packet[ICMPv6EchoRequest].type, len(frame)) == (58, 128, size - 4)
        assert packet[IPv6].plen == len(frame) - 54
        assert in6_chksum(58, packet[IPv6], frame[54:]) == 0, "a host drops a wrong checksum"


def test_a_ping_over_ipv6_is_counted_as_ours(sender):       # noqa: F811
    cable, runs = sender
    seen, row = runs(max_packets=500, **KINDS["icmp6"])
    assert row["rx_count"] == cable.sent == 500 and seen[-1] == (500, 500, 0)


# ------------------------------------------------------------ in turn

@pytest.mark.parametrize("loss", [False, True])
def test_each_frame_has_the_next_address(on_wire, loss):        # noqa: F811
    frames = [Ether(one) for one in on_wire(flow_tracking_enabled=loss, **data(ipv4=SOURCES, udp={
        "udp_increment_source_port": True, "udp_source_port_count": "2"}))]
    assert [one[IP].src for one in frames] == [f"10.0.0.{n}" for n in range(1, 101)] * 2
    assert [one[UDP].sport for one in frames] == [4791, 4792] * 100
    for one in frames[:3]:
        sent = one[UDP].chksum
        del one[UDP].chksum
        assert Ether(bytes(one))[UDP].chksum == sent


def test_nothing_is_missing_when_the_addresses_change(sender):      # noqa: F811
    cable, runs = sender
    seen, row = runs(max_packets=12000, frame_type="IMIX", **data(ipv4=SOURCES))
    assert row["rx_count"] == cable.sent == 12000
    assert all((expected, missing) == (sent, 0) for sent, expected, missing in seen)


@pytest.mark.parametrize("kind", ["udp", "rocev2", "uec", "arp"])
def test_the_sizes_are_mixed_within_a_batch(on_wire, kind):     # noqa: F811
    def sizes(**more):
        return [len(one) + 4 for one in on_wire(**KINDS[kind], **more)]
    mixed = sizes(frame_type="IMIX")
    assert set(mixed) <= {64, 66, 80, 576, 1518} and 80 < sum(one < 100 for one in mixed) < 150
    assert len(set(sizes(frame_type="Random", frame_min=100, frame_max=1000))) > 100


def test_queue_pairs_and_gids_in_turn(on_wire):     # noqa: F811
    frames = on_wire(L4="RoCEv2", **data(rocev2={
        "rocev2_destination_qp": "7", "rocev2_qp_increment": True, "rocev2_qp_count": "3",
        "rocev2_destination_gid": "0:0:0:0:0:ffff:192.0.2.1",
        "rocev2_gid_destination_mode": "Increment", "rocev2_gid_destination_count": "2"}))
    assert [int.from_bytes(one[47:50], "big") for one in frames[:4]] == [7, 8, 9, 7]
    assert [Ether(one)[IP].dst for one in frames[:3]] == ["192.0.2.1", "192.0.2.2", "192.0.2.1"]


def test_uec_spray_in_turn(on_wire):        # noqa: F811
    frames = on_wire(L4="UEC", uec={"qp_start": 1000, "qp_end": 1003, "pasid_start": 5, "pasid_end": 6,
                                    "enable_spray": True})
    assert [one[42:].split(b"\\n")[0][:18] for one in frames[:5]] == [
        b"UEC QP=1000 PASID=", b"UEC QP=1001 PASID=", b"UEC QP=1002 PASID=", b"UEC QP=1003 PASID=",
        b"UEC QP=1000 PASID="]


# ------------------------------------------------------------ the time it takes

@pytest.fixture
def slow(sender, monkeypatch):      # noqa: F811
    """Building a packet takes 1 ms, sending nothing."""
    _cable, runs = sender
    frames, built, real = [], [], gen.build_generic_packet
    monkeypatch.setattr(gen, "sendp", lambda packets, **_kw: frames.extend(map(bytes, packets)))

    def build(*args, **kw):
        built.append(kw["src_ip"])
        gen.time.t += .001
        return real(*args, **kw)
    monkeypatch.setattr(gen, "build_generic_packet", build)
    monkeypatch.setattr(gen, "KEPT_PACKETS", 300)

    def send(count, packets, **more):
        frames.clear(), built.clear()
        began = gen.time.t
        runs(max_packets=packets, flow_tracking_enabled=False, **data(
            ipv4={**SOURCES, "ipv4_source_increment_count": str(count)}), **more)
        return [Ether(one)[IP].src for one in frames], built[1:], gen.time.t - began     # one is a sample
    return send


def test_a_packet_is_built_once(slow, monkeypatch):
    """Without a number in it, and when Scapy has to build each."""
    all_by_scapy(monkeypatch)
    sources, built, took = slow(100, 5000)
    assert set(built) == set(sources) and len(set(sources)) == 100 and len(built) == 101
    assert max(map(sources.count, set(sources))) < 200, "each about as often"
    assert took == pytest.approx(5, abs=.2)


@pytest.mark.parametrize("count", [100, 3000])
@pytest.mark.parametrize("rate", [{"mode": "pps", "pps": 1000}, {"mode": "line"}], ids=["1000", "line"])
def test_every_address_as_often_as_the_others(slow, count, rate):
    """From the first packet on: at the start they were all still to be built,
    and one address was sent 1,000 times and another one 3 times."""
    sources, built, _took = slow(count, 6000, tx_rate=rate)
    assert sources == [f"10.0.{n // 256}.{n % 256}" for n in range(1, count + 1)] * (6000 // count)
    assert len(built) <= 4


def test_the_rate_is_kept_with_very_many_addresses(slow, monkeypatch):
    """There is no time to build a new packet for each frame. Every address is
    sent, in its turn, and some more than once."""
    all_by_scapy(monkeypatch)
    sources, built, took = slow(3000, 20000, tx_rate={"mode": "pps", "pps": 5000})
    assert took == pytest.approx(4, abs=.2)
    first = list(dict.fromkeys(sources))
    assert first == list(dict.fromkeys(built))[:len(first)] and 900 < len(first) < 1200


def test_line_rate_does_not_wait_for_new_packets(slow, monkeypatch):
    all_by_scapy(monkeypatch)
    sent = gen.sendp

    def sendp(packets, **kw):
        gen.time.t += .00001 * len(packets)
        sent(packets, **kw)
    monkeypatch.setattr(gen, "sendp", sendp)
    sources, built, took = slow(3000, 60000, tx_rate={"mode": "line"})
    assert len(sources) == 60000 and .7 < took < .9, "0.6 s to send them"
    assert 150 < len(set(sources)) < 250, "a quarter of the time is for new ones"


def test_the_work_for_many_addresses_is_done_once(on_wire):     # noqa: F811
    began = time.perf_counter()
    gen_frames = on_wire(**data(ipv4=SOURCES))
    assert len(gen_frames) == 200 and time.perf_counter() - began < 5


def test_what_can_not_be_built_ends_the_stream(sender, monkeypatch):        # noqa: F811
    def bad(*_args, **_kw):
        raise ValueError("no such address")
    for name, more in (("build_generic_packet", {}), ("generate_rocev2_packet", KINDS["rocev2"]),
                       ("generate_uec_rocev2_packet", KINDS["uec"]), ("generate_arp_packet", KINDS["arp"])):
        monkeypatch.setattr(gen, name, bad)
        cable, runs = sender
        _, row = runs(max_packets=100, **more)
        assert cable.sent == 0 and row["last_error"] == "The packets can't be built: no such address"


# ------------------------------------------------------------ the window

def test_from_where_to_where():
    assert last_of("10.0.0.1", "100", "1") == "10.0.0.100"
    assert last_of("02:00:00:00:00:64", "100", "1", down=True) == "02:00:00:00:00:01"
    assert last_of("2001:db8::1", "3", "16") == "2001:db8::21"
    assert last_of("0:0:0:0:0:ffff:192.0.2.1", "2", "1") == "0:0:0:0:0:ffff:192.0.2.2"
    assert last_of("4000", "95", "1") == "4094"
    assert [last_of(*one) for one in (("10.0.0.1", "1", "1"), ("", "5", "1"), ("x", "5", "1"),
                                      ("10.0.0.1", "", "1"), ("255.255.255.255", "2", "1"))] == [""] * 5
    assert size_of({"frame_type": "IMIX"}) == "64, 576 and 1518 bytes (IMIX)"
    assert size_of({"frame_type": "Random", "frame_min": 64, "frame_max": "900"}) == "64 to 900 bytes"
    assert size_of({"protocol_selection": {"frame_size": "128"}}) == "128 bytes"


def test_the_window_says_the_range_and_the_packet_view_all():
    pytest.importorskip("PyQt5")
    from tests.test_ui_addstream3_engine import WINDOW
    from tests.ui_stream_ports import run
    out = run(WINDOW + """
def view(d):
    names = [d.tabs.tabText(i) for i in range(d.tabs.count())]
    d.tabs.setCurrentIndex(0); d.tabs.setCurrentIndex(names.index("Packet View")); pump(.1)
    said, t = {}, d.packet_tree
    for n in range(t.topLevelItemCount()):
        top = t.topLevelItem(n); said[top.text(0)] = top.text(1)
        assert top.isExpanded() or not top.childCount()
        for k in range(top.childCount()): said[top.text(0) + " " + top.child(k).text(0)] = top.child(k).text(1)
    assert t.columnWidth(0) >= t.sizeHintForColumn(0)
    return said
def look(d):
    use(d, "scapy"); d.l3_ipv4.setChecked(True); d.l4_udp.setChecked(True); d.vlan_tagged.setChecked(True); d.source_field.setText("10.0.0.1")
    lines = lambda: [one.text() for one in d.protocol_data_tabs.findChildren(QLabel) if "the next one in each frame" in one.text() and not one.isHidden()]
    seen = [lines()]
    d.source_mode_dropdown.setCurrentText("Increment"); seen.append([d.source_increment_count.text(), lines()])
    d.source_increment_count.setText("3"); d.source_increment_step.setText("2"); seen.append(lines())
    d.source_mode_dropdown.setCurrentText("Fixed"); seen.append(lines()); d.source_mode_dropdown.setCurrentText("Increment")
    d.vlan_id_field.setText("4090"); d.vlan_increment_checkbox.click(); seen.append([d.vlan_increment_count.text(), [one for one in lines() if "VLANs" in one]])
    seen.append(view(d)); use(d, "rdma"); seen.append(view(d)); use(d, "scapy")
    d.enable_pcap_checkbox.click(); d.pcap_file_path.setText("/x/y.pcap"); seen.append(view(d)); return seen
say(seen=new(look))
""")
    none, first, three, fixed, vlan, view, rdma, file = out["seen"]
    assert none == fixed == []
    assert first == ["100", ["100 addresses: 10.0.0.1 to 10.0.0.100, the next one in each frame."]]
    assert three == ["3 addresses: 10.0.0.1 to 10.0.0.5, the next one in each frame."]
    assert vlan == ["5", ["5 VLANs: 4090 to 4094, the next one in each frame."]]
    assert view["Engine"] == "Scapy" and view["Frames"].endswith("bytes, 1,000 pps, until stopped")
    assert view["L3 Source"] == "10.0.0.1 to 10.0.0.5 (3)" and view["VLAN VLAN ID"] == "4090 to 4094 (5)"
    assert rdma == {"Engine": "RDMA (perftest)", "Duration": "Until stopped"}
    assert file == {"Engine": "Scapy", "PCAP file": "/x/y.pcap", "Frames": "As recorded, 1 loop"}


# ------------------------------------------------------------ the numbers

@pytest.mark.parametrize("size", [64, 100, 129, 1518])
@pytest.mark.parametrize("kind", ["udp", "tcp", "udp6", "icmp", "icmp6", "rocev2", "uec"])
def test_the_numbers_are_as_scapy_puts_them_in(on_wire, monkeypatch, kind, size):     # noqa: F811
    """After the first packet less is built for each. It is the same packet."""
    more = dict(KINDS[kind], frame_size=size, VLAN="Tagged", **data(
        vlan={"vlan_id": "10"}, ipv4=SOURCES, ipv6={
            "ipv6_source": "2001:db8::1", "ipv6_source_mode": "Increment",
            "ipv6_source_increment_count": "100", "ipv6_source_increment_step": "1"}))
    built = []
    real = gen._append_sig_with_seq
    monkeypatch.setattr(gen, "_append_sig_with_seq", lambda *a, **kw: built.append(a[2]) or real(*a, **kw))
    fast = on_wire(**more)
    assert len(built) <= 3 * 8, "eight for each length of the number"
    all_by_scapy(monkeypatch)
    assert on_wire(**more) == fast and len(set(fast)) >= 100
