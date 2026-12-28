"""The socket of the receiver that counts the packets of a stream.

That of Scapy has three limits. libpcap keeps what has come in 8 blocks, and
closes one every 0.1 s, however little is in it. When the threads that send keep
the processor for 0.8 s, Linux leaves out what comes then, and it was counted as
lost. Scapy takes each packet apart. That costs more than all the rest, and only
a packet without a mark needs it. And for each packet it gives the processor
away several times, and has to wait for it up to 5 ms when a stream sends.
"""
import ctypes
import select
import socket
import struct
import threading
import time
from ctypes import byref

from scapy.sessions import DefaultSession

# Bytes for one socket, for libpcap 32 blocks, while so many are open. Linux
# keeps this memory for it, so with hundreds of streams each one gets less.
ROOM = 8 << 20
LESS_ROOM = ((32, ROOM), (128, 2 << 20), (float("inf"), 512 << 10))
AT_ONCE = 1000              # packets, then it looks whether it has to stop
_SO_RCVBUFFORCE = 33        # root may pass the limit net.core.rmem_max
_SOL_PACKET, _PACKET_STATISTICS = 263, 6
_PCAP_D_IN, _PACKET_IGNORE_OUTGOING = 1, 23

_here = threading.local()   # .room: for the socket that this thread opens
_open = set()               # the ids of the open sockets


class Frame:
    """A packet as it came"""
    __slots__ = ("original", "sniffed_on", "_layer", "_packet")

    def __init__(self, layer, original):
        self.original, self._layer, self._packet = original, layer, None

    def packet(self):
        """The same, taken apart by Scapy"""
        if self._packet is None:
            try:
                self._packet = self._layer(self.original)
            except Exception:       # broken: the receiver must go on
                from scapy.packet import Raw
                self._packet = Raw(self.original)
        return self._packet


def wait_until_open(sniffer, is_open, seconds=2):
    """AsyncSniffer.start() comes back before its thread has opened the socket.
    A packet sent in between would count as lost. False: it does not open."""
    give_up_at = time.monotonic() + seconds
    while not is_open.wait(.01):
        thread = getattr(sniffer, "thread", None)
        if thread is None or not thread.is_alive() or time.monotonic() > give_up_at:
            return is_open.is_set()
    return True


def _let_libpcap_have_room():
    """Scapy does not ask for the size of the buffer, and after pcap_activate()
    it is too late to set it."""
    try:
        import scapy.libs.winpcapy as pcap
    except (ImportError, OSError):      # no libpcap: Scapy uses a plain socket
        return
    plain = pcap.pcap_activate
    if getattr(plain, "has_room", False):
        return

    def activate(handle):
        room = getattr(_here, "room", 0)
        if room:
            pcap.pcap_set_buffer_size(handle, room)
        return plain(handle)
    activate.has_room = True
    pcap.pcap_activate = activate


def _only_what_comes_in(handle):
    """Leave out what this server sends on the port: the resets with which a
    device answers a TCP stream were counted as its packets. Not with "inbound"
    in the filter: libpcap itself looks at the first packets, and there that is
    never true, so the first 100 of each stream were missing."""
    from scapy.libs import winpcapy as pcap
    try:
        set_direction = pcap._lib.pcap_setdirection
        set_direction.argtypes, set_direction.restype = [ctypes.c_void_p, ctypes.c_int], ctypes.c_int
        return set_direction(ctypes.cast(handle, ctypes.c_void_p), _PCAP_D_IN) == 0
    except (AttributeError, OSError):
        return False


def _reader(handle):
    """A function that gives (when it came, the packet), or None when nothing
    waits. It keeps the processor. None: this libpcap cannot do it."""
    try:
        from scapy.libs import winpcapy as pcap
        read = ctypes.PyDLL(pcap._lib._name).pcap_next_ex
        read.argtypes, read.restype = pcap.pcap_next_ex.argtypes, ctypes.c_int
        header = ctypes.POINTER(pcap.pcap_pkthdr)()
        data = ctypes.POINTER(ctypes.c_ubyte)()
        if pcap.pcap_setnonblock(handle, 1, ctypes.create_string_buffer(256)):
            return None
    except (AttributeError, ImportError, OSError):
        return None
    to_header, to_data = byref(header), byref(data)

    def next_one():
        if read(handle, to_header, to_data) <= 0:
            return None
        about = header.contents
        return (about.ts.tv_sec + about.ts.tv_usec / 1e6,
                ctypes.string_at(data, about.caplen))
    return next_one


class AllThatWaits(DefaultSession):
    """For AsyncSniffer(session=...). That of Scapy reads one packet each time
    that it has asked Linux whether one waits."""
    def recv(self, sock):
        for _ in range(AT_ONCE if getattr(sock, "next_one", None) else 1):
            packet = sock.recv()
            if packet is None:
                return
            yield packet


def roomy_socket(opened):
    """The class for AsyncSniffer(L2socket=...), or None for that of Scapy. Each
    socket that it opens is added to the list ``opened``."""
    from scapy.config import conf
    if not hasattr(socket, "AF_PACKET"):        # not Linux
        return None
    _let_libpcap_have_room()

    class RoomySocket(conf.L2listen):
        next_one = None

        def __init__(self, *args, **kwargs):
            self._lock = threading.Lock()
            self._left_out = self._before = self._behind = 0
            _here.room = room = next(
                size for sockets, size in LESS_ROOM if len(_open) < sockets)
            try:
                super().__init__(*args, **kwargs)
            finally:
                _here.room = 0
            if hasattr(self, "pcap_fd"):
                _only_what_comes_in(self.pcap_fd.pcap)
                self.next_one = _reader(self.pcap_fd.pcap)
            else:
                try:
                    self.ins.setsockopt(_SOL_PACKET, _PACKET_IGNORE_OUTGOING, 1)
                except OSError:
                    pass                # Linux before 4.20
                for option in (_SO_RCVBUFFORCE, socket.SO_RCVBUF):
                    try:
                        self.ins.setsockopt(socket.SOL_SOCKET, option, room)
                        break
                    except OSError:
                        continue
            # Until the filter was set, all that is on the port came here. The
            # stream has not sent anything yet.
            self._look()
            self._before = self._left_out
            _open.add(id(self))
            opened.append(self)

        def recv(self, *args, **kwargs):
            if self.next_one:
                came_at, original = self.next_one() or (0, None)
                layer = self.LL
            else:
                layer, original, came_at = self.recv_raw(*args, **kwargs)
            if not original:
                return None
            self._behind = time.time() - came_at if came_at else 0
            return Frame(layer, original)

        def _look(self):
            if hasattr(self, "pcap_fd"):
                from scapy.libs.winpcapy import pcap_stat, pcap_stats
                seen = pcap_stat()
                if pcap_stats(self.pcap_fd.pcap, byref(seen)) == 0:
                    self._left_out = seen.ps_drop
            else:                       # it counts from 0 again after each look
                self._left_out += struct.unpack("II", self.ins.getsockopt(
                    _SOL_PACKET, _PACKET_STATISTICS, 8))[1]

        def left_out(self):
            """How many packets came that Linux had no room for. They are not
            lost, but the receiver has never seen them."""
            with self._lock:
                if not self.closed:
                    self._look()
                return self._left_out - self._before

        def behind(self):
            """How old, in seconds, the packets are that the receiver reads"""
            return self._behind if self.waits() else 0

        def waits(self):
            """Whether a packet has come that the receiver has not read yet"""
            with self._lock:
                try:
                    if self.closed:
                        return False
                    # Not select(): it refuses a process with 1024 open files.
                    poll = select.poll()
                    poll.register(self.fileno(), select.POLLIN)
                    return any(not event & select.POLLNVAL
                               for _, event in poll.poll(0))
                except (OSError, ValueError):
                    return False

        def close(self):
            with self._lock:            # after this the handle is gone
                if not self.closed:
                    try:
                        self._look()
                    except Exception:
                        pass            # it could not be opened
                _open.discard(id(self))
                super().close()

    return RoomySocket
