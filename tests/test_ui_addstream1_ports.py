"""What the stream of each port gets (utils/stream_ports.py), without a window."""
import copy

import pytest

from utils.stream_ports import (
    NO_MAC, PAIRS, SAME, counted_elsewhere, first_mac, for_server, forget_port_macs,
    free_name, free_names,
    loss_of, mac_in, macs_of, names_on, partners, port_of, rx_of, same_port,
    stream_key, streams_for_ports)

A, B, C, D = (f"TG 0 - ens{n}f0" for n in "1234")
FAR = "TG 1 - ens1f0"       # the name of A on another server
MACS = {A: "02:00:00:00:00:0a", B: "02:00:00:00:00:0b", C: "02:00:00:00:00:0c",
        D: "02:00:00:00:00:0d", FAR: "02:00:00:00:01:0a"}


def mac_of(port):
    return MACS.get(port, "")


def details(name="", **mac):
    return {
        "name": name, "rx_port": SAME, "flow_tracking_enabled": True, "engine": "scapy",
        "protocol_selection": {"name": name, "L4": "UDP", "flow_tracking_enabled": True},
        "protocol_data": {
            "mac": dict({"mac_source_mode": "Fixed", "mac_source_address": "",
                         "mac_source_count": "1", "mac_source_step": "1",
                         "mac_destination_mode": "Fixed", "mac_destination_address": "",
                         "mac_destination_count": "1", "mac_destination_step": "1"}, **mac),
            "ipv4": {"ipv4_source": "10.0.0.1", "ipv4_source_mode": "Increment",
                     "ipv4_source_increment_count": "100", "ipv4_source_increment_step": "2",
                     "ipv4_destination": "11.0.0.2", "ipv4_destination_mode": "Fixed",
                     "ipv4_destination_increment_count": "1",
                     "ipv4_destination_increment_step": "1", "ipv4_ttl": "64"},
            "udp": {"udp_source_port": "1234", "udp_destination_port": "5001",
                    "udp_increment_source_port": True, "udp_source_port_count": "8",
                    "udp_increment_destination_port": False, "udp_destination_port_count": "1"},
        }, "override_settings": {"override_source_udp_port": True,
                                 "override_destination_udp_port": False}}


def made(ports, rx=SAME, names=(), **more):
    streams, problem = streams_for_ports(details(**more), ports, rx, names, mac_of)
    assert problem == ""
    return streams


def macs(stream):
    mac = stream["protocol_data"]["mac"]
    return mac["mac_source_address"], mac["mac_destination_address"]


@pytest.mark.parametrize("text", [
    "TG 0 - ens1f0", "TG 0 - Port: ens1f0", "TG 0 - Port: • ens1f0", "tg 0 - ens1f0"])
def test_every_spelling_of_a_port_is_that_port(text):
    assert port_of(text) == A and stream_key(text) == "TG 0 - Port: ens1f0"
    assert same_port(text, A) and same_port(text, "ens1f0") and same_port("Port: ens1f0", text)
    assert not same_port(text, FAR) and not same_port(text, B)


def test_the_rx_port_of_a_stream():
    for own in ("", None, SAME, "TG 0 - Port: ens1f0", "TG 0 - ens1f0", "ens1f0"):
        assert rx_of({"rx_port": own}, A) == SAME
    assert rx_of({"rx_port": "TG 1 - Port: ens1f0"}, A) == FAR
    assert rx_of({"rx_port": "ens2f0"}, A) == B
    assert [loss_of(A, rx) for rx in (SAME, A, B, FAR)] == [
        "not measured", "not measured", "measured", "measured"]
    assert loss_of(A, B, wanted=False) == "not measured"


def test_each_port_gets_its_own_macs_and_the_rest_is_the_same():
    streams = made([A, B], C)
    assert [port for port, _ in streams] == [A, B]
    assert [macs(s) for _, s in streams] == [(MACS[A], MACS[C]), (MACS[B], MACS[C])]
    assert [s["rx_port"] for _, s in streams] == ["TG 0 - Port: ens3f0"] * 2
    first, second = (s["protocol_data"] for _, s in streams)
    assert first["ipv4"] == second["ipv4"] == details()["protocol_data"]["ipv4"]
    assert first["udp"] is not second["udp"], "a change of one must not reach the other"


def test_a_typed_mac_is_the_same_on_all_ports():
    router = "02:aa:00:00:00:01"
    streams = made([A, B], C, mac_destination_address=router)
    assert [macs(s) for _, s in streams] == [(MACS[A], router), (MACS[B], router)]


def test_without_an_rx_port_the_destination_is_never_the_sender():
    streams = made([A, B])
    assert [macs(s)[1] for _, s in streams] == [NO_MAC] * 2
    assert [s["flow_tracking_enabled"] for _, s in streams] == [False] * 2
    assert [s["rx_port"] for _, s in streams] == [SAME] * 2


def test_loss_is_measured_also_from_another_server():
    streams = made([A, FAR], B)
    for key in ("top", "protocol_selection"):
        assert [(s if key == "top" else s[key])["flow_tracking_enabled"]
                for _, s in streams] == [True, True]
    assert [s["rx_port"] for _, s in streams] == ["TG 0 - Port: ens2f0"] * 2


def test_the_server_that_sends_gets_told_who_counts():
    """An older server leaves out what it doesn't know. It must not look for
    the port of another server on itself: all would be lost."""
    (_, near), = made([A], B)
    (_, far), = made([A], FAR)
    there = {"url": "http://192.0.2.2:5050", "ticket": "t", "interface": "ens1f0"}
    assert for_server(near, A, there) is near
    sent = for_server(far, A, there)
    assert sent["rx_elsewhere"] == there
    assert "rx_elsewhere" not in for_server(far, A)
    assert sent["rx_port"] == SAME
    assert not sent["flow_tracking_enabled"] and not sent["protocol_selection"]["flow_tracking_enabled"]
    assert far["flow_tracking_enabled"] and far["rx_port"] == "TG 1 - Port: ens1f0", "as the user chose it"
    for more in ({"flow_tracking_enabled": False, "protocol_selection": {}}, {"engine": "rdma"},
                 {"pcap_stream": {"pcap_enabled": True, "pcap_file_path": "/a.pcap"}}):
        assert counted_elsewhere(dict(far, **more), A) is None
        assert "rx_elsewhere" not in for_server(dict(far, **more), A, there)
    assert counted_elsewhere(far, A) == FAR and counted_elsewhere(near, A) is None


def test_the_second_of_a_pair_sends_the_way_back():
    streams = made([A, B, C, D], PAIRS)
    assert [s["rx_port"][-6:] for _, s in streams] == ["ens2f0", "ens1f0", "ens4f0", "ens3f0"]
    assert [macs(s) for _, s in streams] == [
        (MACS[A], MACS[B]), (MACS[B], MACS[A]), (MACS[C], MACS[D]), (MACS[D], MACS[C])]
    there, back = (s["protocol_data"] for _, s in streams[:2])
    assert there == dict(details()["protocol_data"], mac=there["mac"])
    assert back["ipv4"] == {
        "ipv4_source": "11.0.0.2", "ipv4_source_mode": "Fixed",
        "ipv4_source_increment_count": "1", "ipv4_source_increment_step": "1",
        "ipv4_destination": "10.0.0.1", "ipv4_destination_mode": "Increment",
        "ipv4_destination_increment_count": "100", "ipv4_destination_increment_step": "2",
        "ipv4_ttl": "64"}
    assert back["udp"] == {
        "udp_source_port": "5001", "udp_destination_port": "1234",
        "udp_increment_source_port": False, "udp_source_port_count": "1",
        "udp_increment_destination_port": True, "udp_destination_port_count": "8"}
    assert streams[1][1]["override_settings"] == {
        "override_source_udp_port": False, "override_destination_udp_port": True}


def test_a_typed_mac_changes_sides_on_the_way_back():
    own = "02:aa:00:00:00:01"
    there, back = (s for _, s in made([A, B], PAIRS, mac_source_address=own,
                                      mac_source_mode="Increment", mac_source_count="9"))
    assert macs(there) == (own, MACS[B]) and macs(back) == (MACS[B], own)
    assert back["protocol_data"]["mac"]["mac_destination_mode"] == "Increment"
    assert back["protocol_data"]["mac"]["mac_destination_count"] == "9"
    assert back["protocol_data"]["mac"]["mac_source_mode"] == "Fixed"


def test_pairs_are_within_one_server_and_need_two():
    assert partners([A, FAR, B, "TG 1 - ens2f0"]) == (
        {A: B, B: A, FAR: "TG 1 - ens2f0", "TG 1 - ens2f0": FAR}, "")
    assert streams_for_ports(details(), [A, B, C], PAIRS, (), mac_of) == (
        [], "Pairs need an even number of ports on each server. TG 0 has 3.")
    assert "TG 0 has 1." in streams_for_ports(details(), [A, FAR], PAIRS, (), mac_of)[1]


def test_ports_that_do_not_go_together():
    assert streams_for_ports(details(), [A, B], B, (), mac_of)[1] == (
        "TG 0 - ens2f0 is also a TX port. Choose another RX port or untick it.")
    assert streams_for_ports(details(), [A], A, (), mac_of)[1] == (
        "TG 0 - ens1f0 is also the TX port. Choose another RX port.")
    assert not streams_for_ports(details(), [A], FAR, (), mac_of)[1]
    rdma = dict(details(), engine="rdma")
    assert streams_for_ports(rdma, [A, B], SAME, (), mac_of)[1] == (
        "RDMA sends from one port only.")
    assert not streams_for_ports(rdma, [A], SAME, (), mac_of)[1]


def test_macs_that_count_do_not_meet_those_of_the_next_port():
    """The ports of one card have neighbouring MACs."""
    streams = made([A, B], C, mac_source_mode="Increment", mac_source_count="50")
    blocks = [macs_of(s["protocol_data"]["mac"], "source") for _, s in streams]
    assert blocks == [("02:00:0a:00:00:01", "02:00:0a:00:00:32"),
                      ("02:00:0b:00:00:01", "02:00:0b:00:00:32")]
    down = first_mac(MACS[A], "Decrement", "50", "2")
    assert macs_of({"mac_source_address": down, "mac_source_mode": "Decrement",
                    "mac_source_count": "50", "mac_source_step": "2"}, "source") == (
        "02:00:0a:00:00:63", "02:00:0a:00:00:01")
    assert first_mac("", "Increment", 5, 1) == ""
    assert macs_of({"mac_source_address": "nonsense", "mac_source_mode": "Increment",
                    "mac_source_count": "x"}, "source") == ("nonsense", "")


def test_names_count_on_over_all_ports():
    assert [s["name"] for _, s in made([A, B, C], names={"Stream_2"})] == [
        "Stream_1", "Stream_3", "Stream_4"]
    named = made([A, B], name="web")
    assert [(s["name"], s["protocol_selection"]["name"]) for _, s in named] == [
        ("web_1", "web_1"), ("web_2", "web_2")]
    assert free_names("web_7", 2, {"web_8"}) == ["web_7", "web_9"]


def test_one_name_is_kept_unless_it_is_taken():
    assert free_name("web", {"video"}) == "web" and free_name("web_3", ()) == "web_3"
    assert free_name("web", {"web", "web_1"}) == "web_2"
    assert free_name("web_3", {"web_3"}) == "web_4"
    assert free_name("", {"Stream_1"}) == free_name(" ", {"Stream_1"}) == "Stream_2"


def test_names_are_those_of_the_port_on_its_server():
    streams = {"TG 0 - Port: ens1f0": [{"name": "a"}, {"protocol_selection": {"name": "b"}}],
               "TG 1 - Port: ens1f0": [{"name": "c"}]}
    assert names_on(streams, A) == {"a", "b"} and names_on(streams, FAR) == {"c"}


def test_a_copied_stream_leaves_the_macs_of_its_old_ports_behind():
    def after(source, destination, rx=B):
        stream = details(mac_source_address=source, mac_destination_address=destination)
        forget_port_macs(stream, A, rx, mac_of)
        return macs(stream)
    assert after(MACS[A], MACS[B]) == ("", "")
    assert after(NO_MAC, "") == ("", "")
    assert after(MACS[C], "02:aa:00:00:00:01") == (MACS[C], "02:aa:00:00:00:01")
    assert after(MACS[A].upper(), MACS[A], SAME) == ("", ""), "its own MAC as destination"
    forget_port_macs({}, A, SAME, mac_of)       # an old stream without MACs


def test_the_macs_come_from_the_server_of_the_port():
    servers = [{"tg_id": 0, "interfaces": [{"name": "ens1f0", "mac_address": MACS[A].upper()},
                                           {"name": "vlan1", "mac_address": NO_MAC}, "ens9"]},
               {"tg_id": "1", "interfaces": [{"name": "ens1f0", "mac_address": MACS[FAR]}]},
               {"tg_id": 2}]
    assert mac_in(servers, A) == MACS[A] and mac_in(servers, FAR) == MACS[FAR]
    for port in ("TG 0 - vlan1", "TG 0 - ens9", "TG 2 - ens1f0", "TG 3 - ens1f0"):
        assert mac_in(servers, port) == ""


def test_a_stream_of_an_old_session_is_still_measured_after_paste():
    old = details("web")
    old.pop("flow_tracking_enabled", None)
    old["protocol_selection"] = {"name": "web", "flow_tracking_enabled": True}
    (_, stream), = streams_for_ports(old, [A], B, (), mac_of)[0]
    assert stream["flow_tracking_enabled"] is True


def test_what_belongs_to_the_old_port_is_left_out_and_the_original_stays():
    one = dict(details("web"), stream_id="x", interface="ens1f0", port="TG 0 - Port: ens1f0")
    before = copy.deepcopy(one)
    (port, stream), = streams_for_ports(one, [B], SAME, (), mac_of)[0]
    assert port == B and stream["name"] == "web" and one == before
    assert not {"stream_id", "interface", "port"} & set(stream)
