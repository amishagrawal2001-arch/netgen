"""The frames of a stream that differ only in their number.

Scapy needs about a millisecond to build one packet with a number in it. So
only a few are built, and for the others the number and the checksum are put
into their bytes."""
import zlib


def _with_number(frame, mark_of, first, start, check):
    """number -> frame, from the ``frame`` with the number ``first``. Its mark is
    at ``start``. ``check``: (place, what stands there for 0) of the checksum."""
    mark = mark_of(first)
    end = start + len(mark)
    if check is None:
        before, after = frame[:start], frame[end:]
        return lambda number: before + mark_of(number) + after
    # The checksum is what 16-bit words lack to a multiple of 65535. So it goes
    # down by as much as the mark goes up.
    place, zero = check
    weight = 256 if (end - place) % 2 else 1
    both = int.from_bytes(frame[place:place + 2], "big") + weight * int.from_bytes(mark, "big")
    before, between, after = frame[:place], frame[place + 2:start], frame[end:]

    def make(number):
        mark = mark_of(number)
        checksum = (both - weight * int.from_bytes(mark, "big")) % 65535 or zero
        return b"".join((before, checksum.to_bytes(2, "big"), between, mark, after))
    return make


def _up_to_the_crc(frame, mark_of, first, start):
    """The mark and all that follows it in a RoCEv2 frame, which ends with a
    CRC-32. When only one part of a frame changes, its CRC changes by as much as
    that of this part."""
    rest = frame[start + len(mark_of(first)):-4]
    both = int.from_bytes(frame[-4:], "little") ^ zlib.crc32(mark_of(first) + rest)

    def make(number):
        part = mark_of(number) + rest
        return part + (both ^ zlib.crc32(part)).to_bytes(4, "little")
    return make


def with_number(frame, first, way):
    """number -> frame, from the ``frame`` with the number ``first``. ``way``: what
    numbered_frames() has found out for a frame of this size. None when the mark
    is not there."""
    mark_of, to_the_crc, check = way
    if mark_of is None:
        return lambda _number: frame        # it has no room for a number
    start = frame.find(mark_of(first))
    if start < 0:
        return None
    return _with_number(
        frame, _up_to_the_crc(frame, mark_of, first, start) if to_the_crc else mark_of,
        first, start, check)


def numbered_frames(build, marks, first, udp, ways=None):
    """number -> frame, for each number with as many digits as ``first``.

    ``build(number)``: the frame as Scapy makes it. ``marks``: the forms that a
    mark can have, each a function number -> bytes. ``udp``: whether the frame
    has a UDP checksum. That is never 0, because 0 means that there is none.

    ``ways``: a dict that the caller keeps for the packets of a stream, which
    differ in their addresses. What was found out for one is used for the next.

    What this returns was compared with some frames from Scapy. When it can't
    be done in this way, that is ``build`` itself."""
    low, high = 10 ** (len(str(first)) - 1), 10 ** len(str(first)) - 1
    if first < 10:
        low = 0
    frame = build(first)
    samples = {first: frame}
    size = len(frame), len(str(first))
    if ways and size in ways:
        other = high if first != high else low
        samples[other] = build(other)
        make = with_number(frame, first, ways[size])
        if make and make(other) == samples[other]:
            return make
    for n in {low, low + (high - low) * 7 // 11, high} - set(samples):
        samples[n] = build(n)
    if all(other == frame for other in samples.values()):
        if ways is not None:
            ways[size] = None, 0, None
        return lambda _number: frame        # it has no room for a number
    zero = 0xFFFF if udp else 0
    for mark_of in marks:
        start = frame.find(mark_of(first))
        if start < 0:
            continue
        for to_the_crc, changing in enumerate(
                (mark_of, _up_to_the_crc(frame, mark_of, first, start))):
            end = start + len(changing(first))
            changed = [place for other in samples.values() if len(other) == len(frame)
                       for place in range(len(frame))
                       if not start <= place < end and other[place] != frame[place]]
            # A checksum is at an even place: all headers have an even length. Perhaps
            # only its second byte is another one in these samples.
            check = (min(changed) // 2 * 2, zero) if changed else None
            if check and check[0] > start - 2:
                continue
            make = _with_number(frame, changing, first, start, check)
            if all(make(n) == other for n, other in samples.items()):
                if ways is not None:
                    ways[size] = mark_of, to_the_crc, check
                return make
    return build
