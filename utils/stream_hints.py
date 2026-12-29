"""The gray texts beside the values in Add and Edit Stream: what the server
makes of them. No window here."""
from utils.helpers import increment_gid, increment_ip, increment_mac
from utils import pcap
from utils.pcap import as_recorded, settings_of

_L3 = {"ARP": 28, "IPv4": 20, "IPv6": 40}
# RoCEv2 and UEC with UDP; RoCEv2 ends with a checksum of its own.
_L4 = {"ICMP": 8, "IGMP": 8, "TCP": 20, "UDP": 8, "RoCEv2": 24, "UEC": 30}
SCAPY_REACHES = 200_000     # packets per second, on most servers
SCAPY_IS_SLOW = "Scapy sends far less than this."


def last_of(first, count, step, down=False):
    """The last of ``count`` addresses, ports ... from ``first`` on. Empty when
    there is only one, or when the fields can't be used."""
    first = str(first or "").strip()
    try:
        distance = (int(count) - 1) * int(step) * (-1 if down else 1)
        if first.count(":") == 5 and "::" not in first and "." not in first:
            last = increment_mac(first, distance)
        elif ":" in first:
            last = increment_gid(first, distance)
        elif "." in first:
            last = increment_ip(first, distance)
        else:
            last = str(int(first) + distance)
    except (TypeError, ValueError):
        return ""
    return "" if last.lower() == first.lower() else last


def _value_of(stream, key):
    """Old sessions have it in protocol_selection only"""
    return stream.get(key) or (stream.get("protocol_selection") or {}).get(key)


def rate_of(stream):
    """The rate of a stream, for the table"""
    recorded = settings_of(stream)
    if _value_of(stream, "engine") == "rdma":
        return "—"      # its test sends as fast as it can
    if recorded:
        rate, speed = pcap.rate_of(recorded), pcap.speed_of(recorded)
        return (f"{rate:,.0f} pps" if rate else "Fastest" if not as_recorded(recorded) else
                "As recorded" if speed == 1 else f"{speed:g}× as recorded")
    kind = _value_of(stream, "stream_rate_type") or "Packets Per Second (PPS)"
    key, unit = {"Packets Per Second (PPS)": ("stream_pps_rate", "pps"),
                 "Bit Rate (bps)": ("stream_bit_rate", "bit/s"),
                 "Load (%)": ("stream_load_percentage", "%")}.get(
        kind, ("stream_bit_rate", "Mbit/s") if kind.startswith("Bit Rate") else ("", ""))
    value = str(_value_of(stream, key) or "").strip()
    if not key or not value:
        return kind if not key else "—"
    return f"{int(value):,} {unit}" if value.isdigit() else f"{value} {unit}"


def size_of(stream):
    """The frame sizes of a stream"""
    kind = _value_of(stream, "frame_type")
    if kind == "IMIX":
        return "64, 576 and 1518 bytes (IMIX)"
    if kind == "Random":
        return f"{_value_of(stream, 'frame_min')} to {_value_of(stream, 'frame_max')} bytes"
    return f"{_value_of(stream, 'frame_size') or 64} bytes"


def duration_of(stream):
    """When a stream ends by itself, for the table"""
    recorded = settings_of(stream)
    seconds = _value_of(stream, "stream_duration_seconds")
    ends = f"{seconds} s" if (
        _value_of(stream, "stream_duration_mode") == "Seconds" and seconds) else ""
    if recorded and _value_of(stream, "engine") != "rdma":
        loops = str(recorded.get("pcap_loop_count", 1))
        ends = " or ".join(filter(None, (
            "" if loops == "0" else "1 loop" if loops == "1" else f"{loops} loops", ends)))
    return ends or "Until stopped"


def smallest_frame(stream):
    """The bytes that the headers of a stream need, with the FCS. The server
    sends no shorter frame, whatever the frame size says."""
    data = stream.get("protocol_data") or {}
    size = 14 + 4 + 4 * (stream.get("VLAN") in ("Tagged", "Stacked"))
    if stream.get("L2") == "MPLS":
        size += 4 * max(1, len((data.get("mpls") or {}).get("mpls_labels") or ()))
    size += _L3.get(stream.get("L3"), 0) + _L4.get(stream.get("L4"), 0)
    udp = data.get("udp") or {}
    if stream.get("L4") == "UDP":
        if str(udp.get("udp_preset")).startswith("DHCPv6"):
            size += 48
        elif udp.get("udp_bootp_enabled") or str(udp.get("udp_preset")).startswith("BOOTP"):
            asked = [one for one in str(udp.get("bootp_prl") or "").split(",") if one.strip()]
            name = str(udp.get("bootp_hostname") or "").strip()
            size += 246 + len(asked) + (2 + len(name) if name else 0)
    return max(size, 64)


def frame_text(stream, ports):
    """About the frame size, "" for nothing. `ports` is [(name, MTU)], with 0
    for an MTU that is not known."""
    least, most = {
        "Random": (stream.get("frame_min"), stream.get("frame_max")),
        "IMIX": (64, 1518)}.get(stream.get("frame_type"), (stream.get("frame_size"),) * 2)
    try:
        least, most = int(least), int(most)
    except (TypeError, ValueError):
        return ""
    needs, said = smallest_frame(stream), []
    if least < needs:
        said.append(f"This packet has at least {needs} bytes.")
    # The MTU counts neither the MAC addresses nor the FCS, and Linux lets a tag pass.
    inside = max(most, needs) - 18 - 4 * (stream.get("VLAN") in ("Tagged", "Stacked"))
    small = [(name, mtu) for name, mtu in dict.fromkeys(ports) if 0 < mtu < inside]
    if small:
        names = [name for name, _ in small]
        mtu = min(mtu for _, mtu in small)
        said.append(f"{these(names)} {'has' if len(names) == 1 else 'have'} MTU {mtu}, "
                    "larger frames may be dropped.")
    return " ".join(said)


def these(ports):
    """ens1 and ens2, or 5 ports"""
    names = list(dict.fromkeys(ports))
    return " and ".join(names) if len(names) < 3 else f"{len(names)} ports"


def in_words(pps):
    return f"{pps / 1e6:,.1f} Mpps" if pps >= 1_000_000 else f"{pps:,} packets per second"


def pps_of(kind, value, size, mbps):
    """The packets per second that both engines make of a rate. `mbps` is the
    speed of the port, for Load (%)."""
    if kind == "Packets Per Second (PPS)":
        return int(value)
    if kind == "Load (%)":
        return mbps * 1_000_000 // ((max(64, size) + 20) * 8) * value // 100
    return value * 1_000_000 // ((size + 20) * 8)


def rate_text(kind, value, size, ports, dpdk, could_be_dpdk=True):
    """(what a rate means in packets per second, whether that is a warning).
    `ports` is [(name, speed in Mbit/s)], with 0 for a speed that nobody
    knows and None for one that is asked for now. `dpdk`: DPDK sends."""
    advice = SCAPY_IS_SLOW + " Use DPDK for high rates." * could_be_dpdk
    if kind == "Line Rate":
        return ("", False) if dpdk else (advice, True)
    each = " for each port" if len(ports) > 1 else ""
    if kind == "Packets Per Second (PPS)":
        said, fastest = "", int(value)
    elif kind == "Bit Rate":
        fastest = pps_of(kind, value, size, 0)
        said = f"{value:,} Mbit/s at {size} bytes = {in_words(fastest)}{each}."
    else:
        unknown = [name for name, mbps in ports if not mbps]
        if dpdk and unknown:
            waits = any(mbps is None for _, mbps in ports)
            return ("", False) if waits else (
                f"Load (%) can't be used on {these(unknown)}: netgen doesn't know the speed of "
                f"{'its link' if len(unknown) == 1 else 'their links'}. Use PPS or Bit Rate, or "
                f"bind the card again while its port is up.", True)
        speeds = {}
        for name, mbps in ports or [("", 0)]:
            speeds.setdefault(mbps or 0, []).append(name)
        parts, fastest = [], 0
        for mbps, names in speeds.items():
            pps = pps_of(kind, value, size, mbps or 1000)
            fastest = max(fastest, pps)
            speed = mbps or 1000
            speed = f"{speed / 1000:g} Gbit/s" if speed >= 1000 else f"{speed} Mbit/s"
            parts.append((f"{these(names)}: " if len(speeds) > 1 else "")
                         + ("" if mbps else "Port speed unknown, 1 Gbit/s is assumed. ")
                         + f"{value} % of {speed} at {size} bytes = {in_words(pps)}")
        said = "; ".join(parts) + f"{each}."
    if dpdk or fastest <= SCAPY_REACHES:
        return said, False
    return f"{said} {advice}".strip(), True
