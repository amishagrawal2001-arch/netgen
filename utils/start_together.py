"""Streams that are started with one click, on one server or on several.

A DPDK program that starts on an NVIDIA card takes the packets of up to 30 ms
from all others there: the card's rules change. Streams that were started
together lost some because of each other. So first come all receivers, then all
senders, which wait on their cards, and when everybody is there they send."""
import logging
import threading

SENDERS_AT_MOST_S = 12.0    # a card that needs longer does not hold up the others


class StartTogether:
    def __init__(self):
        self._change = threading.Condition()
        self._on_their_way = set()
        self._at_go = []
        self.receivers_are_there = threading.Event()
        self._go = threading.Event()

    def expect(self, sender):
        with self._change:
            self._on_their_way.add(sender)

    def is_ready(self, sender, send=None):
        """It waits on its card, or it will not come. ``send`` is called when
        all may send."""
        with self._change:
            self._on_their_way.discard(sender)
            self._change.notify_all()
            if send and not self._go.is_set():
                self._at_go.append(send)
                return
        if send:
            send()

    def senders_are_there(self):
        """Waits for them."""
        self.receivers_are_there.set()
        with self._change:
            if not self._change.wait_for(lambda: not self._on_their_way, SENDERS_AT_MOST_S):
                logging.warning("[START] the others don't wait for %s", sorted(map(str, self._on_their_way)))

    def go(self):
        with self._change:
            self._go.set()
            at_go, self._at_go = self._at_go, []
        for send in at_go:
            send()

    def go_when_ready(self):
        """Without waiting for it"""
        threading.Thread(target=lambda: (self.senders_are_there(), self.go()), daemon=True).start()

    def wait(self, stop_event):
        """For a sender that needs no time on its card"""
        while not (self._go.wait(0.1) or stop_event.is_set()):
            pass
