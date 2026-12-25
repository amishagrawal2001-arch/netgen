#uec.py

from utils.rocev2 import build_rocev2_payload  # ✅ Required import
from scapy.all import Ether, IP, IPv6, UDP, Raw

def uec_payload(qp, pasid, stream_data):
    """What a UEC packet carries, without what fills the frame."""
    protocol_data = stream_data.get("protocol_data", {}) or {}
    uec           = stream_data.get("uec", {}) or protocol_data.get("uec", {}) or {}
    roce_cfg      = stream_data.get("rocev2", {}) or protocol_data.get("rocev2", {}) or {}

    # Base payload
    base_payload = f"UEC QP={qp} PASID={pasid}".encode()

    # Optional RoCEv2 “embedding” inside payload (your earlier behavior)
    if uec.get("enable_rocev2", False):
        # Create a modified stream_data with QP value for RoCEv2 BTH
        # The build_rocev2_payload function expects stream_data and reads QP from it
        rocev2_stream_data = stream_data.copy()
        # Ensure protocol_data.rocev2 exists and has the QP value
        if "protocol_data" not in rocev2_stream_data:
            rocev2_stream_data["protocol_data"] = {}
        if "rocev2" not in rocev2_stream_data["protocol_data"]:
            rocev2_stream_data["protocol_data"]["rocev2"] = {}
        # Set the destination QP for RoCEv2 BTH (use UEC's QP value)
        rocev2_stream_data["protocol_data"]["rocev2"]["rocev2_destination_qp"] = qp
        # Preserve other RoCEv2 settings from roce_cfg
        rocev2_stream_data["protocol_data"]["rocev2"].update(roce_cfg)
        # Build RoCEv2 payload (BTH header)
        rocev2_blob = build_rocev2_payload(rocev2_stream_data)
        base_payload += b"\n" + rocev2_blob + b"\n"
    return base_payload

def generate_uec_rocev2_packet(src_mac, dst_mac, qp, pasid, stream_data, src_ip=None, dst_ip=None, src_ipv6=None, dst_ipv6=None,
                               vlan_id=None):
    protocol_sel  = stream_data.get("protocol_selection", {}) or {}
    protocol_data = stream_data.get("protocol_data", {}) or {}
    mac_cfg       = protocol_data.get("mac", {}) or {}
    ipv4_cfg      = protocol_data.get("ipv4", {}) or {}
    ipv6_cfg      = protocol_data.get("ipv6", {}) or {}
    uec           = stream_data.get("uec", {}) or protocol_data.get("uec", {}) or {}

    # Resolve L3
    l3_protocol = (stream_data.get("L3")
                   or protocol_sel.get("L3")
                   or "IPv4")

    # MACs (prefer args, then protocol_data.mac)
    src_mac = src_mac or mac_cfg.get("mac_source_address") or "00:00:00:00:00:02"
    dst_mac = dst_mac or mac_cfg.get("mac_destination_address") or "00:00:00:00:00:01"

    # VLAN — v0.5.124: use the shared resolver so UEC respects the
    # operator's Untagged/Tagged toggle. Pre-fix this site only
    # checked `vlan_id > 0`, so a stream toggled from Tagged to
    # Untagged kept its stale vlan_id in protocol_data and got
    # tagged on the wire. Same shape as the srv06 srv06 saga
    # surface fixed in v0.5.121 (DPDK) and v0.5.123 (scapy generic).
    from utils.vlan_helpers import resolve_tx_vlan_id, with_vlan
    vlan_id = vlan_id or resolve_tx_vlan_id(stream_data)

    # ECN handling (lowest 2 bits of IPv4 TOS / IPv6 TC)
    ecn_map = {"Not-ECT": 0b00, "ECT(1)": 0b01, "ECT(0)": 0b10, "CE": 0b11}
    ecn = ecn_map.get(uec.get("ecn", "Not-ECT"), 0)

    base_payload = uec_payload(qp, pasid, stream_data)

    # Build L2
    pkt = with_vlan(Ether(src=src_mac, dst=dst_mac), stream_data, vlan_id)

    # L3/L4 (choose IPv4 or IPv6 properly)
    # Use incremented IP addresses if provided, otherwise fall back to config
    if l3_protocol == "IPv6":
        ip_src = src_ipv6 or ipv6_cfg.get("ipv6_source", "2001:db8::1")
        ip_dst = dst_ipv6 or ipv6_cfg.get("ipv6_destination", "2001:db8::2")
        tc     = int(ipv6_cfg.get("ipv6_traffic_class", 0)) & 0xFC  # clear ECN bits
        tc    |= (ecn & 0x3)
        # Use UEC flow_label if specified, otherwise use IPv6 flow_label
        flow_label = int(uec.get("flow_label", ipv6_cfg.get("ipv6_flow_label", 0)))
        pkt  /= IPv6(src=ip_src, dst=ip_dst,
                     hlim=int(ipv6_cfg.get("ipv6_hop_limit", 64)),
                     tc=tc,
                     fl=flow_label)
        pkt  /= UDP(sport=12345, dport=4791)
    else:
        ip_src = src_ip or ipv4_cfg.get("ipv4_source", "10.0.0.1")
        ip_dst = dst_ip or ipv4_cfg.get("ipv4_destination", "11.0.0.2")
        # Set DSCP=0 for now; put ECN in lowest 2 bits
        tos = (0 << 2) | (ecn & 0x3)
        pkt /= IP(src=ip_src, dst=ip_dst,
                  ttl=int(ipv4_cfg.get("ipv4_ttl", 64)),
                  tos=tos)
        pkt /= UDP(sport=12345, dport=4791)

    pkt /= Raw(load=base_payload)

    return pkt
