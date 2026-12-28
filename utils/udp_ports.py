"""The UDP ports of test traffic."""

# A card with RDMA keeps all packets to this port to itself. Neither Linux nor
# DPDK gets them, so nobody can count them.
RDMA = 4791
# What DPDK sends when a stream names no port
SOURCE, DESTINATION = 1234, 5001


def goes_to_rdma(stream) -> bool:
    l4 = stream.get("L4") or (stream.get("protocol_selection") or {}).get("L4")
    udp = (stream.get("protocol_data") or {}).get("udp") or {}
    return l4 in ("RoCEv2", "UEC") or (
        l4 == "UDP" and str(udp.get("udp_destination_port")).strip() == str(RDMA))
