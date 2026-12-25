"""What Add Stream says about a value is what the server sends. When the
server learns to send it, the text has to change as well."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.ui_old_streams import old_stream  # noqa: E402
from tests.ui_stream_ports import run  # noqa: E402


def sent(kind, **more):
    """The frame that the server builds, with these values of UDP."""
    from scapy.all import Ether
    from utils.generic import build_generic_packet, get_packet_config
    stream = old_stream(kind)
    stream["protocol_data"]["ipv4"].update(ipv4_mf=False, ipv4_fragment_offset="0")
    stream["protocol_data"]["udp"].update(more)
    return Ether(bytes(build_generic_packet(stream, get_packet_config(stream), 0)))


def texts():
    out = run("""
def look(d):
    t = d.protocol_data_tabs; page = lambda name: t.widget([t.tabText(n) for n in range(t.count())].index(name))
    text = lambda name: " ".join(one.text() for one in page(name).findChildren(QLabel))
    return {"icmp": text("ICMP"), "pattern": d.payload_pattern.toolTip(), "payload": text("Payload"),
            "udp": d.override_udp_checksum_checkbox.text(), "udp tip": d.override_udp_checksum_checkbox.toolTip()}
left("TG 0 - ens1f0np0"); say(got=dialog(w.open_add_stream_dialog, look)[0])
""")
    return out["got"]


def test_the_texts_say_what_is_sent():
    from scapy.all import ICMP, UDP
    said = texts()
    own = [sent("udp", udp_checksum=one)[UDP].chksum for one in ("0x1234", "0x4321")]
    assert ("not sent" in said["udp"]) == (own[0] == own[1]) == ("right checksum" in said["udp tip"])
    repeated = bytes(sent("udp"))[42:].startswith(b"\xde\xad\xbe\xef" * 3)
    assert ("Repeated to the frame size" in said["pattern"]) == repeated == (
        "Repeated to the frame size" in said["payload"])
    assert sent("icmp")[ICMP].type == 8 and "ping" in said["icmp"]
    assert ("Over IPv6 the packets are not a ping" in said["icmp"]) == (sent("icmp over ipv6").payload.nh != 58)


def test_a_dhcpv6_preset_sends_a_solicit():
    from scapy.layers.dhcp6 import DHCP6_Solicit
    frame = sent("udp", udp_preset="DHCPv6 (546→547)", udp_source_port="546", udp_destination_port="547",
                 bootp_msg_type="DHCPREQUEST", bootp_hostname="my-host")
    assert DHCP6_Solicit in frame and b"my-host" not in bytes(frame)
