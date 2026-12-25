"""The frames of a stream whose packets have other addresses, ports ... in turn.

Scapy needs one or two milliseconds for a packet. So it builds the first one, and
for the others the addresses and the checksums are put into its bytes."""
import logging
import random
import socket
import struct
import time
import zlib
from itertools import cycle

from utils.numbered_frames import numbered_frames, with_number


def _mac(value):
    return bytes.fromhex(value.replace(":", "").replace("-", ""))


def _ipv4(value):
    return socket.inet_pton(socket.AF_INET, value)


def _ipv6(value):
    return socket.inet_pton(socket.AF_INET6, value)


def _whole(size):
    return lambda value: int(value).to_bytes(size, "big")


def _sum(data, place, start):
    """The 16-bit words from ``start`` on, as far as ``data`` is a part of them.
    Only the rest of a division by 65535 matters for a checksum."""
    return int.from_bytes(data, "big") * (256 if (place + len(data) - start) % 2 else 1)


class _FromTheFirst:
    """The values of a packet -> its bytes. ``pkt`` is the first one, which has
    ``values``, and ``frame`` its bytes, with its mark. ``names``: the values that
    are other ones in turn."""

    def __init__(self, pkt, frame, values, names):
        from scapy.layers.inet import IP, TCP, UDP
        from scapy.layers.inet6 import ICMPv6EchoRequest, IPv6
        from scapy.layers.l2 import Dot1Q
        size = len(bytes(pkt))
        if size != len(frame):
            raise ValueError("another size")

        def vlan(value):
            if not 0 <= int(value) < 4096:
                raise ValueError(f"{value} is no VLAN")
            return ((frame[14] & 0xF0) << 8 | int(value)).to_bytes(2, "big")

        def start_of(layer):
            return size - len(bytes(pkt[layer]))
        places = {"dst_mac": (0, _mac), "src_mac": (6, _mac)}
        if isinstance(pkt.payload, Dot1Q):
            places["vlan_id"] = 14, vlan
        self.ip, self.checks = None, []     # (its place, what stands there for 0, what it covers)
        if IP in pkt:
            self.ip = ip = start_of(IP)
            places.update(src_ip=(ip + 12, _ipv4), dst_ip=(ip + 16, _ipv4))
            addresses = ip + 12, ip + 20
            self.checks.append((ip + 10, 0, [addresses]))
        elif IPv6 in pkt:
            self.ip = ip = start_of(IPv6)
            places.update(src_ipv6=(ip + 8, _ipv6), dst_ipv6=(ip + 24, _ipv6))
            addresses = ip + 8, ip + 40
        for layer, name, check, zero in ((UDP, "udp", 6, 0xFFFF), (TCP, "tcp", 16, 0),
                                         (ICMPv6EchoRequest, None, 2, 0)):
            if self.ip is None or layer not in pkt:
                continue
            at = start_of(layer)
            if name:
                places.update({f"{name}_sport": (at, _whole(2)), f"{name}_dport": (at + 2, _whole(2))})
            if name == "tcp":
                places["tcp_seq"] = at + 4, _whole(4)
            if name == "udp":
                room = size - at - 8
                places.update(payload=(at + 8, lambda value: value[:room]), qp=(at + 13, _whole(3)))
            if name != "udp" or frame[at + 6:at + 8] != b"\0\0":     # there: no checksum
                self.checks.append((at + check, zero, [addresses, (at, size)]))
        self.has_crc = any(type(layer).__name__ == "BTH" for layer in _layers(pkt))
        self.frame = frame
        self.places = [(name, *places[name], places[name][1](values[name]))
                       for name in names if name in places]
        for name, place, _in_bytes, value in self.places:
            if frame[place:place + len(value)] != value:
                raise ValueError(f"{name} is not at {place}")

    def __call__(self, values):
        old, new, changed = self.frame, bytearray(self.frame), []
        for name, place, in_bytes, before in self.places:
            value = in_bytes(values[name])
            if value != before:
                if len(value) != len(before):
                    raise ValueError(f"{name} has another length")
                new[place:place + len(value)] = value
                changed.append((place, before, value))
        if self.has_crc:
            # A CRC changes by as much as that of the part that is another one.
            # The addresses belong to it, the cards and the VLAN do not.
            covered = [place for place, _, _ in changed if place >= self.ip]
            if covered:
                start, end = min(covered), len(old) - 4
                crc = (int.from_bytes(old[end:], "little") ^ zlib.crc32(old[start:end])
                       ^ zlib.crc32(new[start:end])).to_bytes(4, "little")
                changed.append((end, old[end:], crc))
                new[end:] = crc
        for at, zero, ranges in self.checks:
            more = 0
            for place, before, value in changed:
                for start, end in ranges:
                    if start <= place < end:
                        more += _sum(value, place, start) - _sum(before, place, start)
            if more:
                check = (int.from_bytes(old[at:at + 2], "big") - more) % 65535 or zero
                new[at:at + 2] = check.to_bytes(2, "big")
        return bytes(new)


def _layers(pkt):
    while pkt:
        yield pkt
        pkt = pkt.payload


_NOT_THIS_WAY = ValueError, TypeError, OSError, OverflowError, struct.error


class FramesInTurn:
    """``next()`` makes the frames of a stream, a batch at a time.

    ``build(which, size)``: the packet as Scapy builds it. After ``kinds`` packets
    they begin again. ``size()``: that of the next frame, and ``sizes``: whether it
    is another one each time. ``values(which)``: the addresses, ports ... of a
    packet; without them Scapy builds each. ``number(packet, n)``: the bytes with
    the number n, and ``marks``: see numbered_frames(). Without them all frames of
    a packet are the same. ``most``: so many are kept, to be sent again."""

    def __init__(self, build, kinds, size, sizes=False, values=None, number=None, marks=(),
                 most=2048, clock=time.perf_counter):
        self.build, self.kinds, self.size, self.sizes = build, kinds, size, sizes
        self.number, self.marks, self.most, self.clock = number, marks, most, clock
        self.values = values or (lambda _which: {})
        one, other = self.values(0), self.values(1)
        self.names = [name for name in one if one[name] != other[name]]
        self.upcoming, self.built, self.ways = 0, 0, {}
        self.began, self.rounds, self.spent = None, 0, 0
        self._begin(0)

    def _begin(self, digits):
        """The numbers have so many digits now, and each frame is another one."""
        self.digits = digits
        self.first = {}     # (size, length of the payload): _FromTheFirst, or None: only by Scapy
        self.ready = {}     # length of the payload: the sizes that need no Scapy
        self.kept, self.keys = {}, []       # {(which, size): number -> frame}
        self.replaced = self.sent_again = 0

    def next(self, count, first, interval):
        """``count`` frames. ``first``: the number of the first one. ``interval``:
        until the next batch. Building them may take a part of that."""
        now = self.clock()
        if self.began is None:
            self.began = self.since = now
        self.rounds += 1
        behind = now - self.began > self.rounds * interval      # always so at line rate
        full = len(self.kept) >= self.most
        if behind or full:
            # The rate comes first. And when there are more than can be kept, it never
            # ends, and the other streams need the time too.
            part = 1 / 10 if behind and full else 1 / 4
            self.left = min((now - self.since) * part - self.spent, max(interval * part, .01))
        else:
            self.left = max(interval / 2, .01)
            self.since, self.spent = now, 0
        # To put an address into the bytes is quick. It has a time of its own, or an
        # address would lose its turn when Scapy took long.
        self.more, self.used, self.used_by_bytes = interval / 2, 0, 0
        if not self.number:
            return self._frames(range(count))
        frames, end = [], first + count
        while first < end:
            digits = len(str(first))
            if digits != self.digits:
                self._begin(digits)
            upto = min(end, 10 ** digits)
            frames += self._frames(range(first, upto))
            first = upto
        return frames

    def _frames(self, numbers):
        frames = []
        for at, n in enumerate(numbers):
            if not self.sizes and len(self.kept) == self.kinds:
                return frames + self._of_those_kept(numbers[at:])
            frames.append(self._one(n)(n))
        return frames

    def _of_those_kept(self, numbers):
        size, count = self.size(), len(numbers)
        if self.kinds == 1:
            make = self.kept[0, size]
            return list(map(make, numbers)) if self.number else [make(0)] * count
        makers = [self.kept[which % self.kinds, size]
                  for which in range(self.upcoming, self.upcoming + min(count, self.kinds))]
        self.upcoming += count
        return [make(n) for make, n in zip(cycle(makers), numbers)]

    def _one(self, n):
        """number -> frame, for the packet whose turn it is. When there is no time
        to make it, those that are kept go out again, also in turn."""
        which, size = self.upcoming % self.kinds, self.size()
        make = self.kept.get((which, size))
        if not make:
            began, built = self.clock(), self.built
            make = self._new(which, size, n)
            took = self.clock() - began
            if self.built > built:
                self.used, self.spent = self.used + took, self.spent + took
            else:
                self.used_by_bytes += took
        if make:
            self.upcoming += 1
            return make
        self.sent_again += 1
        return self.kept[self.keys[self.sent_again % len(self.keys)]]

    def _new(self, which, size, n):
        """None: there is no time for it."""
        values = self.values(which)
        length = len(values.get("payload") or b"")
        by_scapy = self.used < self.left or not self.kept
        in_bytes = len(self.kept) < self.most or self.used_by_bytes < self.more
        if (size, length) not in self.first:
            if by_scapy:
                first = self.first[size, length] = self._first(which, values, size, n)
                in_bytes = True
                if first:
                    self.ready.setdefault(length, []).append(size)
            elif in_bytes and length in self.ready:
                # Another size, but the addresses whose turn it is.
                size = random.choice(self.ready[length])
                if (which, size) in self.kept:
                    return self.kept[which, size]
            else:
                return None
        first, make = self.first[size, length], None
        if first:
            if not in_bytes:
                return None
            try:
                make = first(values)
            except _NOT_THIS_WAY:
                pass
        if not make:
            if not by_scapy:
                return None
            make = self._numbered(self.build(which, size), n)
        self._keep((which, size), make)
        return make

    def _keep(self, key, make):
        if len(self.keys) < self.most:
            self.keys.append(key)
        else:
            place = self.replaced % self.most       # that of the oldest one
            del self.kept[self.keys[place]]
            self.keys[place] = key
            self.replaced += 1
        self.kept[key] = make

    def _numbered(self, pkt, n):
        from scapy.layers.inet import UDP
        self.built += 1
        if not self.number:
            frame = bytes(pkt)
            return lambda _n: frame
        return numbered_frames(
            lambda number: self.number(pkt, number), self.marks, n, UDP in pkt, self.ways)

    def _first(self, which, values, size, n):
        """values -> (number -> frame), from the packet ``which`` with this size.
        None when that is not what Scapy builds."""
        pkt = self.build(which, size)
        make = self._numbered(pkt, n)
        if self.kinds == 1:
            return lambda _values: make
        frame = make(n)
        way = self.ways.get((len(frame), self.digits))
        if not self.names or self.number and not way:
            return None

        def of(values):
            other = others(values)
            return with_number(other, n, way) if self.number else lambda _n: other
        last = 10 ** self.digits - 1
        try:
            others = _FromTheFirst(pkt, frame, values, self.names)
            compared = {self.kinds - 1} if any(self.first.values()) else {
                0, 1, self.kinds // 2, self.kinds - 1}
            for one in compared - {which}:
                theirs = self.values(one)
                if len(theirs.get("payload") or b"") != len(values.get("payload") or b""):
                    continue
                built = self.build(one, size)
                if of(theirs)(last) != (self.number(built, last) if self.number else bytes(built)):
                    raise ValueError(f"packet {one} is another one")
        except _NOT_THIS_WAY as why:
            logging.info(f"[TX] Scapy builds each packet of {size} bytes: {why}")
            return None
        return of
