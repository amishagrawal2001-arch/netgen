"""Sends the frames of a stream on Linux, many with one call.

Python gives the processor away in each call that sends. When other streams want
it too, it comes back only after up to 5 ms. sendp() of Scapy makes one call for
each packet, waits once more after it, and opens a socket each time: with five
streams of 400 packets/s, it reached 110.
"""
import ctypes
import errno
import os
import socket

AT_ONCE = 100       # frames; after Stop, no more than these go out


class _Part(ctypes.Structure):          # struct iovec
    _fields_ = [("start", ctypes.c_void_p), ("length", ctypes.c_size_t)]


class _Message(ctypes.Structure):       # struct mmsghdr, with its struct msghdr
    class _Header(ctypes.Structure):
        _fields_ = [("name", ctypes.c_void_p), ("name_length", ctypes.c_uint),
                    ("parts", ctypes.POINTER(_Part)), ("count", ctypes.c_size_t),
                    ("control", ctypes.c_void_p), ("control_length", ctypes.c_size_t),
                    ("flags", ctypes.c_int)]
    _fields_ = [("header", _Header), ("sent", ctypes.c_uint)]


class TxLine:
    def __init__(self, iface):
        # Protocol 0: this socket receives nothing.
        self._socket = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)
        self._socket.bind((iface, 0))
        self._send = ctypes.CDLL(None, use_errno=True).sendmmsg
        self._parts, self._messages = (_Part * AT_ONCE)(), (_Message * AT_ONCE)()
        for part, message in zip(self._parts, self._messages):
            message.header.parts, message.header.count = ctypes.pointer(part), 1

    def send(self, frames):
        """Sends up to AT_ONCE frames, and returns how many went out. An OSError
        when the first one did not."""
        data = b"".join(frames)
        place = ctypes.cast(data, ctypes.c_void_p).value
        for part, frame in zip(self._parts, frames):
            part.start, part.length = place, len(frame)
            place += len(frame)
        while True:
            sent = self._send(self._socket.fileno(), self._messages, len(frames), 0)
            if sent >= 0:
                return sent
            error = ctypes.get_errno()
            if error != errno.EINTR:
                raise OSError(error, os.strerror(error))


def tx_line(iface):
    """None where there is no such call (a Mac). Then sendp() has to do it."""
    return TxLine(iface) if hasattr(socket, "AF_PACKET") else None
