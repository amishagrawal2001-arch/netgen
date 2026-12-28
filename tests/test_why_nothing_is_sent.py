"""v0.5.432: a stream whose frames are larger than the MTU of its port sent
nothing and said nothing; only the server's log had the reason."""
import errno
import os
import sys

import pytest

pytest.importorskip("scapy")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import multithreaded_traffic_gen as gen     # noqa: E402
from tests.test_rx_counts_its_own_stream import receiver        # noqa: E402,F401
from tests.test_ui_exact_numbers import numbers, sender     # noqa: E402,F401

TOO_LONG = OSError(errno.EMSGSIZE, "Message too long")
DOWN = OSError(errno.ENETDOWN, "Network is down")


@pytest.fixture
def port(sender, monkeypatch, caplog):        # noqa: F811
    """port(errors, **stream): the row at the end, and the lines of the log.
    ``errors``: what the port answers to its first batches."""
    cable, runs = sender
    good = gen.sendp
    monkeypatch.setattr(gen.pcap, "mtu_of", lambda name: 1500)

    def make(errors, **more):
        left = list(errors)

        def sendp(packets, **kw):
            error = left.pop(0) if left else None
            if error:
                raise error
            good(packets, **kw)
        monkeypatch.setattr(gen, "sendp", sendp)
        _, row = runs(tx_duration={"mode": "Seconds", "seconds": 1}, **more)
        return row, [r.getMessage() for r in caplog.records if "send failed" in r.getMessage()]
    return make


@pytest.mark.parametrize("more", [
    {}, {"L4": "RoCEv2"}, {"L4": "UEC"}, {"L4": "None", "L3": "ARP"}], ids=["udp", "rocev2", "uec", "arp"])
def test_too_large_for_the_port(port, more):
    row, lines = port([TOO_LONG] * 1000, **more)
    assert row["tx_count"] == 0
    assert row["last_error"] == ("Frames larger than the MTU of ngt0 (1500) are not sent. "
                                 "Choose smaller frames, or raise its MTU: right-click the port in the server list.")
    assert len(lines) == 1, "not one line for each batch"


def test_some_frames_are_too_large(port):
    row, _ = port([None, TOO_LONG, None, None])
    assert row["tx_count"] > 0 and "MTU of ngt0" in row["last_error"]


def test_the_port_was_down_for_a_while(port):
    row, lines = port([DOWN, DOWN])
    assert row["tx_count"] > 0 and not row["last_error"]
    assert len(lines) == 1 and lines[0].endswith("Nothing is sent: ngt0 is down.")


@pytest.mark.parametrize("error, text", [
    (OSError(errno.ENODEV, "No such device"), "Nothing is sent: ngt0 is not there."),
    (OSError(errno.ENOBUFS, "No buffer space available"),
     "ngt0 did not take all frames: [Errno 55] No buffer space available"
     if errno.ENOBUFS == 55 else "ngt0 did not take all frames: [Errno 105] No buffer space available"),
    (ValueError("odd"), "ngt0 did not take all frames: odd")])
def test_other_reasons(error, text):
    assert gen._why_not_sent(error, "ngt0") == text


def test_an_mtu_that_is_not_known(monkeypatch):
    assert gen.pcap.mtu_of("no-such-port") == 0
    assert "MTU of no-such-port are not sent" in gen._why_not_sent(TOO_LONG, "no-such-port")
