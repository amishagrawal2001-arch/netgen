"""Count addresses up, for several devices at once.

``place`` says where to count, from the right: 0 is the last octet, hextet or
byte. What is full carries over to the left, as in any number. Where the
addresses end, these raise ValueError with a text for the user. What is no
address of that kind comes back as it is.
"""
import ipaddress


def _next_ip(kind, name, address, step):
    try:
        start = kind(address)
    except ValueError:
        return address
    try:
        return str(start + step)
    except ValueError:
        last = kind(2 ** start.max_prefixlen - 1)
        raise ValueError(f"the {name} addresses end at {last}") from None


def increment_ipv4(address, step, place=0):
    return _next_ip(ipaddress.IPv4Address, "IPv4", address, step * 256 ** place)


def increment_ipv6(address, step, place=0):
    return _next_ip(ipaddress.IPv6Address, "IPv6", address, step * 65536 ** place)


def increment_mac(mac, step, place=0):
    try:
        parts = bytes(int(part, 16) for part in mac.split(":"))
    except (AttributeError, ValueError):
        return mac
    if len(parts) != 6:
        return mac
    value = int.from_bytes(parts, "big") + step * 256 ** place
    if value >= 2 ** 48:
        raise ValueError("the MAC addresses end at ff:ff:ff:ff:ff:ff")
    return value.to_bytes(6, "big").hex(":")


def is_multicast_mac(mac):
    """No device can have such an address. (The first byte is odd.)"""
    return int(mac.split(":")[0], 16) % 2 == 1


def can_be_an_address(address):
    """Not for a multicast address, 0.0.0.0, 127.0.0.1, 240.0.0.0 and up"""
    address = ipaddress.ip_address(address)
    return not (address.is_multicast or address.is_unspecified or address.is_loopback
                or (address.version == 4 and address.is_reserved))


def numbered_name(base, number, taken):
    """The name of device `number` (from 1) of several with the same `base`,
    where the names in `taken` are in use. "device" is the default base."""
    name = f"device{number}" if base == "device" else f"{base}_{number}"
    free, n = name, 1
    while free in taken:
        n += 1
        free = f"{name}_{n}"
    return free
