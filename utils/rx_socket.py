"""The socket of the receiver that counts the packets of a stream.

That of Scapy has two limits. libpcap keeps what has come in 8 blocks, and
closes one every 0.1 s, however little is in it. When the threads that send keep
the processor for 0.8 s, Linux leaves out what comes then, and it was counted as
lost. And Scapy takes each packet apart. That costs more than all the rest, and
only a packet without a mark needs it.
"""
import select
import socket
import struct
import threading
import time
from ctypes import byref

ROOM = 8 << 20              # bytes, for libpcap 32 blocks
_SO_RCVBUFFORCE = 33        # root may pass the limit net.core.rmem_max
_SOL_PACKET, _PACKET_STATISTICS = 263, 6

_here = threading.local()   # .room: for the socket that this thread opens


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


def roomy_socket(opened):
    """The class for AsyncSniffer(L2socket=...), or None for that of Scapy. Each
    socket that it opens is added to the list ``opened``."""
    from scapy.config import conf
    if not hasattr(socket, "AF_PACKET"):        # not Linux
        return None
    _let_libpcap_have_room()

    class RoomySocket(conf.L2listen):
        def __init__(self, *args, **kwargs):
            self._lock, self._left_out = threading.Lock(), 0
            _here.room = ROOM
            try:
                super().__init__(*args, **kwargs)
            finally:
                _here.room = 0
            if not hasattr(self, "pcap_fd"):
                for option in (_SO_RCVBUFFORCE, socket.SO_RCVBUF):
                    try:
                        self.ins.setsockopt(socket.SOL_SOCKET, option, ROOM)
                        break
                    except OSError:
                        continue
            opened.append(self)

        def recv(self, *args, **kwargs):
            layer, original, _time = self.recv_raw(*args, **kwargs)
            return Frame(layer, original) if original else None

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
                return self._left_out

        def waits(self):
            """Whether a packet has come that the receiver has not read yet"""
            with self._lock:
                try:
                    return not self.closed and bool(
                        select.select([self.fileno()], [], [], 0)[0])
                except (OSError, ValueError):
                    return False

        def close(self):
            with self._lock:            # after this the handle is gone
                if not self.closed:
                    try:
                        self._look()
                    except Exception:
                        pass            # it could not be opened
                super().close()

    return RoomySocket
