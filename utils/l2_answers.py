"""What an emulation answers to the device on the cable: the state of a BFD
session (RFC 5880 6.8.6) and the partner of a LACP port (IEEE 802.1AX).

The generators sent the same frame for ever. BFD said "Up" to a neighbor that it
had never heard, which has to ignore that, and LACP never named its partner, so
no switch took the port into a LAG. No I/O here: `heard()` takes what
`l2_peers.parse_frame` made of a frame.
"""
import threading
import time

ADMIN_DOWN, DOWN, INIT, UP = range(4)
_TIMED_OUT, _SAID_DOWN = 1, 3           # diagnostics


class BfdAnswer:
    """The state that the next frame of a BFD session carries."""

    def __init__(self, discriminator, required_min_rx_us, clock=time.monotonic,
                 desired_min_tx_us=1_000_000):
        self._mine, self._rx = int(discriminator), int(required_min_rx_us)
        self._tx, self._peer_rx = int(desired_min_tx_us), 0
        self._clock, self._lock = clock, threading.Lock()
        self._state, self._diag, self._peer, self._until = DOWN, 0, 0, 0.0
        self._final = False

    def heard(self, peer):
        """True when the answer has to go out at once."""
        info = peer["info"]
        yours, theirs = info["your_discriminator"], info["state"]
        if yours not in (0, self._mine) or (not yours and theirs in ("Init", "Up")):
            return False                # of another session, or from before a restart
        with self._lock:
            before = self._state, self._peer
            self._look()
            self._peer, self._peer_rx = info["discriminator"], info.get("rx_us", 0)
            self._until = self._clock() + max(
                1.0, info["detect_mult"] * max(self._rx, info["tx_us"]) / 1e6)
            if theirs == "AdminDown" or (theirs == "Down" and self._state == UP):
                if self._state != DOWN:
                    self._state, self._diag = DOWN, _SAID_DOWN
            elif theirs == "Down":
                self._state = INIT
            elif theirs == "Init" or self._state == INIT:
                self._state, self._diag = UP, 0
            self._final = self._final or bool(info.get("poll"))
            return self._final or before != (self._state, self._peer)

    def _look(self):
        """The neighbor went silent."""
        if self._peer and self._clock() > self._until:
            if self._state != DOWN:
                self._diag = _TIMED_OUT
            self._state, self._peer = DOWN, 0

    def now(self):
        """(state, diagnostic, their discriminator, answer to a poll)"""
        with self._lock:
            self._look()
            final, self._final = self._final, False
            return self._state, self._diag, self._peer, final

    def every(self, chosen):
        """Seconds to the next frame. The peer counts on the time that both
        declared: with a longer one the session goes down again."""
        if not self._peer:
            return chosen
        return min(chosen, max(.02, self._tx / 1e6, self._peer_rx / 1e6))

    def text(self):
        return ("AdminDown", "Down", "Init", "Up")[self._state]


_NOBODY = {"system_priority": 0, "system": "00:00:00:00:00:00", "key": 0,
           "port_priority": 0, "port": 0, "state": 0}
_LAG, _SYNC, _TRAFFIC = 0x04, 0x08, 0x30


class LacpAnswer:
    """The partner that a LACP port names, and how far it is with it."""

    def __init__(self, system, port_number, state, join=True, clock=time.monotonic):
        self._us, self._own, self._join = (system.lower(), int(port_number)), int(state), join
        # We asked for a frame each second, or for one each 30 seconds.
        self._life = 3.5 if self._own & 0x02 else 95.0
        self._clock, self._lock = clock, threading.Lock()
        self._partner, self._bits, self._until = _NOBODY, 0, 0.0

    def heard(self, peer):
        """True when the answer has to go out at once."""
        actor, partner = peer["info"]["actor"], peer["info"]["partner"]
        with self._lock:
            before = self._partner, self._bits
            self._partner, self._until, self._bits = dict(actor), self._clock() + self._life, 0
            if self._join and self._own & _LAG and actor["state"] & _LAG:
                self._bits = _SYNC
                if actor["state"] & _SYNC and (partner["system"], partner["port"]) == self._us:
                    self._bits |= _TRAFFIC
            return before != (self._partner, self._bits)

    def now(self):
        """(partner, our state)"""
        with self._lock:
            if self._until and self._clock() > self._until:
                self._partner, self._bits, self._until = _NOBODY, 0, 0.0
            return self._partner, self._own | self._bits

    def every(self, chosen):
        """Seconds to the next frame. The partner's Timeout flag asks for one
        each second; it gives up after three without."""
        return min(chosen, 1.0) if self.now()[0]["state"] & 0x02 else chosen

    def text(self):
        state = self.now()[1]
        return "Up" if state & 0x38 == 0x38 else "In sync" if state & _SYNC else "Negotiating"
