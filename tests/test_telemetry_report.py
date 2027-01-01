"""Where the packets of a test were lost, from counters in a pretend database.

tgen-a -- switch-a -- switch-b -- tgen-b, one test of 100 seconds.
"""
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from utils import telemetry_report  # noqa: E402
from utils.telemetry_gnmi import Wrong  # noqa: E402

BEGAN, ENDED, NOW = 100000.0, 100100.0, 100200.0
SENT = 10_000_000


class Database:
    """The few forms of queries that the report uses. A series is a function
    of the time; one that gives None is not there then."""
    SCRAPE = 5

    def __init__(self, *switches):
        self.series = []
        self.switches = [{"id": n, "name": n, "address": f"192.0.2.{i}", "hostname": n, "every": 5}
                         for i, n in enumerate(switches, 1)]
        self.asked = []

    def settings(self):
        return {"switches": self.switches}

    def add(self, name, how, **labels):
        # The newest one with these labels counts.
        key = {"__name__": name, **labels}
        self.series = [s for s in self.series if s[0] != key] + [
            (key, how if callable(how) else lambda t: how)]

    def _find(self, text):
        name, inside = re.fullmatch(r"(\w*)(?:\{(.*)\})?", text).groups()
        wanted = [("__name__", "=", name)] if name else []
        wanted += re.findall(r'(\w+)(=~?)"((?:[^"\\]|\\.)*)"', inside or "")
        for labels, how in self.series:
            if all(re.fullmatch(v.replace("\\\\", "\\"), labels.get(k, "")) if op == "=~"
                   else labels.get(k, "") == v for k, op, v in wanted):
                yield labels, how

    def query(self, text, at=None):
        self.asked.append(text)
        over = re.fullmatch(r"(\w+)\((.*)\[(\d+)([smhd])\]\)", text)
        if not over:
            return [(la, how(at)) for la, how in self._find(text) if how(at) is not None]
        what, which, count, unit = over.groups()
        length = min(1000, int(count) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit])
        out = []
        for labels, how in self._find(which):
            values = [v for v in (how(at - s) for s in range(length, -1, -1)) if v is not None]
            if values:
                out.append((labels, {
                    "last_over_time": values[-1], "min_over_time": min(values),
                    "max_over_time": max(values),
                    "resets": sum(b < a for a, b in zip(values, values[1:]))}[what]))
        if what in ("resets", "min_over_time"):
            assert len({la["__name__"] for la, _v in out}) <= 1, "Prometheus refuses that"
        return out

    def query_range(self, text, start, end, step):
        times = [start + step * n for n in range(int((end - start) / step) + 1)]
        return [(la, [(t, how(t)) for t in times if how(t) is not None])
                for la, how in self._find(text)]

    # what a switch says
    def port(self, switch, port, into=0, out=0, drops=None, queue="3", when=(BEGAN, ENDED),
             **more):
        self.add("switch_port_in_packets_total", rising(into), switch=switch, port=port)
        self.add("switch_port_out_packets_total", rising(out), switch=switch, port=port)
        self.add("switch_port_up", 1, switch=switch, port=port)
        self.add("switch_port_in_errors_total", rising(more.get("errors", 0)),
                 switch=switch, port=port)
        self.add("switch_port_in_pause_frames_total", 0, switch=switch, port=port)
        if drops is not None:
            self.add("switch_queue_dropped_packets_total", rising(drops, when), switch=switch,
                     port=port, queue=queue)
            self.add("switch_port_out_discards_total", rising(drops, when), switch=switch,
                     port=port)

    def beside(self, switch, port, neighbor):
        self.add("switch_neighbor_info", 1, switch=switch, port=port, neighbor=neighbor)


def rising(much, when=(BEGAN, ENDED), before=12345):
    one, other = when
    return lambda t: before + round(much * min(1, max(0, (t - one) / (other - one))))


def two_switches(in_a=SENT, out_a=SENT, in_b=SENT, out_b=SENT, drops_a=0, drops_b=0, **more):
    db = Database("switch-a", "switch-b")
    db.port("switch-a", "p1", into=in_a, drops=0)
    db.port("switch-a", "p2", out=out_a, drops=drops_a, **more)
    db.port("switch-b", "p7", into=in_b, drops=0)
    db.port("switch-b", "p8", out=out_b, drops=drops_b)
    db.beside("switch-a", "p2", "switch-b")
    db.beside("switch-b", "p7", "switch-a.example")
    db.add("switch_session_up", 1, switch="switch-a", protocol="BGP", neighbor="192.0.2.9")
    return db


def asked(received=SENT, sent=SENT, now=NOW, ended=ENDED, near="switch-a", far="switch-b",
          **more):
    stream = {"name": "storage", "sent": sent, "received": received, "began_ago": now - BEGAN,
              "ended_ago": None if ended is None else now - ended}
    end = {"p1": near, "p8": far}
    body = {"streams": [stream], **{
        key: {"server": server, "port": "ens5",
              "neighbors": [{"sys_name": end[port], "port_id": port, "port_descr": "uplink"}]
              if end[port] else []}
        for key, server, port in (("from", "tgen-a", "p1"), ("to", "tgen-b", "p8"))}}
    body["streams"][0].update(more.pop("stream", {}))
    body.update(more)
    return body


def ask(db, now=NOW, **more):
    return telemetry_report.report(asked(now=now, **more), db, now)


def fact(said, name):
    return next(f["text"] for f in said["facts"] if f["name"] == name)


def counts(said):
    return {s["name"]: s["count"] for s in said["steps"]}


def test_all_lost_in_one_queue():
    left = SENT - 57000
    said = ask(two_switches(out_a=left, in_b=left, out_b=left, drops_a=57000,
                            when=(BEGAN + 30, BEGAN + 60)), received=left)
    assert said["verdict"] == ("57,000 packets lost, all of them in switch-a. "
                               "Queue 3 of its port to switch-b was full.")
    assert said["level"] == "bad"
    assert counts(said) == {
        "Sent by tgen-a": SENT, "Into switch-a": SENT, "Out of switch-a": left,
        "Into switch-b": left, "Out of switch-b": left, "Received by tgen-b": left}
    assert [(s["fewer"], s["why"]) for s in said["steps"] if s["fewer"]] == [
        (57000, "dropped in queue 3")]
    assert fact(said, "Lost") == "57,000 of 10,000,000 packets (0.57%)"
    assert re.fullmatch(r"from about (2\d|3\d) s to (1 min|5\d s)( \d s)?", fact(said, "Drops"))
    assert fact(said, "Pause frames (PFC)") == "none"
    assert fact(said, "Errors on the links") == "none"
    assert fact(said, "Links and neighbours") == "the links and BGP stayed up"


def test_nothing_lost():
    said = ask(two_switches())
    assert (said["verdict"], said["level"]) == ("No packet was lost.", "ok")
    assert not any(s["fewer"] for s in said["steps"])
    assert fact(said, "Lost") == "0 of 10,000,000 packets"
    assert not any(f["name"] == "Drops" for f in said["facts"])


def test_a_receiver_that_is_too_slow():
    said = ask(two_switches(), received=SENT - 400000)
    assert said["verdict"] == (
        "400,000 packets lost, all of them between switch-b and tgen-b. switch-b sent them, and "
        "tgen-b did not count them. It may be too slow for this rate.")
    assert said["steps"][-1]["why"] == "lost between switch-b and tgen-b"


def test_a_bad_cable():
    left = SENT - 20000
    db = two_switches(in_b=left, out_b=left)
    db.add("switch_port_in_errors_total", rising(20000), switch="switch-b", port="p7")
    said = ask(db, received=left)
    assert said["verdict"] == (
        "20,000 packets lost, all of them between switch-a and switch-b. switch-b counted 20,000 "
        "damaged packets there: look at the cable and the optics.")
    assert fact(said, "Errors on the links") == "20,000 on port p7 of switch-b"


def test_two_places():
    said = ask(two_switches(out_a=SENT - 300000, in_b=SENT - 300000, out_b=SENT - 400000,
                            drops_a=300000, drops_b=100000), received=SENT - 400000)
    assert said["verdict"].startswith(
        "400,000 packets lost. 300,000 in switch-a: Queue 3 of its port to switch-b was full. "
        "100,000 in switch-b: Queue 3 of its port to tgen-b was full.")


def test_a_few_lost_packets_are_found_by_the_drop_counter():
    """The other packets on the ports hide a gap of 7."""
    said = ask(two_switches(in_a=SENT + 40, out_a=SENT + 12, in_b=SENT + 12, out_b=SENT + 30,
                            drops_a=7), received=SENT - 7)
    assert said["verdict"].startswith("7 packets lost, all of them in switch-a.")


def test_drop_counters_that_are_not_there():
    """Do not say that a queue was full when nobody measured it."""
    left = SENT - 57000
    db = two_switches(out_a=left, in_b=left, out_b=left)
    db.series = [s for s in db.series if "drop" not in s[0]["__name__"]
                 and "discards" not in s[0]["__name__"]]
    said = ask(db, received=left)
    assert said["verdict"] == ("57,000 packets lost, all of them in switch-a. "
                               "Its drop counters are not measured.")


def test_a_counter_that_appears_with_the_first_drop():
    """Some switches send no counter that is zero."""
    left = SENT - 57000
    db = two_switches(out_a=left, in_b=left, out_b=left)
    late = rising(57000, (BEGAN + 30, BEGAN + 60), before=0)
    for name, more in (("switch_queue_dropped_packets_total", {"queue": "3"}),
                       ("switch_port_out_discards_total", {})):
        db.add(name, lambda t: late(t) or None, switch="switch-a", port="p2", **more)
    assert "Queue 3 of its port to switch-b was full." in ask(db, received=left)["verdict"]


def test_a_switch_between_that_is_not_in_the_list():
    left = SENT - 57000
    db = two_switches(in_b=left, out_b=left)
    db.series = [s for s in db.series if s[0]["__name__"] != "switch_neighbor_info"]
    db.beside("switch-a", "p2", "spine-1")
    db.beside("switch-b", "p7", "spine-1")
    said = ask(db, received=left)
    assert said["verdict"] == ("57,000 packets lost, all of them between switch-a and switch-b. "
                               "spine-1 is not measured.")
    assert counts(said)["Into spine-1"] is None
    assert "Not measured, because not in the Telemetry tab: spine-1." in said["notes"]


def test_two_ways_are_added_up():
    """A fabric spreads the packets over its spines."""
    db = Database("leaf-1", "spine-1", "spine-2", "leaf-2")
    half = SENT // 2
    db.port("leaf-1", "p1", into=SENT, drops=0)
    db.port("leaf-2", "p8", out=SENT - 9000, drops=0)
    for number, lost in ((1, 0), (2, 9000)):
        spine = f"spine-{number}"
        db.port("leaf-1", f"up{number}", out=half, drops=0)
        db.port(spine, "a", into=half, drops=0)
        db.port(spine, "b", out=half - lost, drops=lost, queue="4")
        db.port("leaf-2", f"up{number}", into=half - lost, drops=0)
        db.beside("leaf-1", f"up{number}", spine)
        db.beside(spine, "a", "leaf-1")
        db.beside(spine, "b", "leaf-2")
        db.beside("leaf-2", f"up{number}", spine)
    said = ask(db, received=SENT - 9000, near="leaf-1", far="leaf-2")
    assert said["verdict"] == ("9,000 packets lost, all of them in spine-2. "
                               "Queue 4 of its port to leaf-2 was full.")
    assert [(s["name"], s["port"]) for s in said["steps"]][2:4] == [
        ("Out of leaf-1", "2 ports"), ("Into spine-1 and spine-2", "2 ports")]


def test_what_the_receiver_missed_was_not_lost_in_the_network():
    """At 393 Gbit/s its card had got 9240 packets more than it could count.
    The report blamed the way there."""
    left = SENT - 57000
    said = ask(two_switches(out_a=left, in_b=left, out_b=left, drops_a=57000),
               received=left - 9240, stream={"too_slow": 9240})
    assert said["verdict"] == (
        "66,240 packets lost. 57,000 in switch-a: Queue 3 of its port to switch-b was full. "
        "9,240 in tgen-b: They came in there, and its receiver was too slow for this rate.")
    assert list(counts(said).items())[-2:] == [("Into tgen-b", left), ("Received by tgen-b", left - 9240)]
    assert (said["steps"][-1]["fewer"], said["steps"][-1]["why"]) == (9240, "lost in tgen-b")
    said = ask(two_switches(), received=SENT - 7, stream={"too_slow": 7})
    assert said["verdict"] == ("7 packets lost, all of them in tgen-b. They came in there, and its "
                               "receiver was too slow for this rate."), "however few"
    # Without any switch on the way
    said = ask(Database(), received=SENT - 7000, stream={"too_slow": 7000}, near="", far="")
    assert "all of them in tgen-b" in said["verdict"]
    # Not known, or it says more than there can be
    for says in (None, 0):
        assert "Into tgen-b" not in counts(ask(two_switches(), received=SENT - 7, stream={"too_slow": says}))
    assert counts(ask(two_switches(), stream={"too_slow": 40})) == counts(ask(two_switches()))


def one_switch(out=SENT, drops=0, into=SENT):
    """tgen-a -- switch-a == spine (not in the list) == leaf (neither) -- tgen-b"""
    db = Database("switch-a.lab.example")
    name = "switch-a.lab.example"
    db.port(name, "p1", into=into, drops=0)
    db.port(name, "p2", out=out // 2, drops=drops)
    db.port(name, "p3", out=out - out // 2, drops=0)
    db.port(name, "p4", out=777, drops=0)
    db.beside(name, "p2", "spine.lab.example")
    db.beside(name, "p3", "spine.lab.example")
    db.beside(name, "re0:mgmt-0", "office.lab.example")
    db.add("switch_neighbor_info", 1, switch=name, port="p4", neighbor="other-server",
           neighbor_about="Ubuntu 24.04 LTS")
    return db


def test_one_switch_says_already_whether_it_was_there():
    """The way behind it is not known, but its ports to that are."""
    left = SENT - 40000
    said = ask(one_switch(out=left, drops=40000), received=left, near="switch-a", far="leaf")
    assert said["verdict"] == ("40,000 packets lost, all of them in switch-a. "
                               "Queue 3 of its port to spine was full.")
    assert counts(said)["Into switch-a"] == SENT and counts(said)["Out of switch-a"] == left
    assert next(s["port"] for s in said["steps"] if s["name"].startswith("Out of")) == "2 ports"
    assert "So all ports to spine are counted together." in said["notes"][0]
    assert "Not measured, because not in the Telemetry tab: leaf and spine." in said["notes"]
    # Lost behind it
    said = ask(one_switch(), received=left, near="switch-a", far="leaf")
    assert said["verdict"].startswith("40,000 packets lost, all of them between switch-a and tgen-b.")
    # The other way round it is the last one.
    db = one_switch()
    db.port("switch-a.lab.example", "p1", out=left, drops=40000)
    db.port("switch-a.lab.example", "p2", into=SENT)
    db.port("switch-a.lab.example", "p3", into=0)
    said = ask(db, received=left, near="leaf", far="switch-a", to={
        "server": "tgen-b", "port": "ens5", "neighbors": [{"sys_name": "switch-a", "port_id": "p1"}]})
    assert said["verdict"] == ("40,000 packets lost, all of them in switch-a. "
                               "Queue 3 of its port to tgen-b was full.")


def test_a_count_that_cannot_be_right_is_no_loss():
    """It said that no packet was lost, and drew millions as lost on the way."""
    said = ask(two_switches(in_a=1))
    assert said["verdict"] == "No packet was lost."
    assert [s["name"] for s in said["steps"] if s["short"]] == ["Into switch-a"]
    assert not any(s["fewer"] for s in said["steps"])
    assert any(n.startswith("More packets have arrived than were counted into switch-a")
               for n in said["notes"])


def test_a_switch_that_sends_its_values_late():
    """What it had at the end of the test comes a minute after that."""
    left = SENT - 57000

    def seen(late):
        db = two_switches(out_a=left, in_b=left, out_b=left, drops_a=57000)
        for labels, how in list(db.series):
            if labels.get("switch") == "switch-a" and labels["__name__"].endswith("_total"):
                db.add(labels["__name__"], lambda t, how=how: how(t - late),
                       **{k: v for k, v in labels.items() if k != "__name__"})
        for switch, less in (("switch-a", late), ("switch-b", 1)):
            db.add("switch_seen_time_seconds", lambda t, less=less: t - less, switch=switch,
                   part="counts")
        return db
    said = ask(seen(60), received=left, now=ENDED + 50)
    assert said["state"] == "waiting" and 10 <= said["seconds"] <= 30
    assert re.fullmatch("Waits for the last counts of switch-a, which sends its values "
                        r"1 min( [1-5] s)? late\.", said["text"])
    said = ask(seen(60), received=left, now=ENDED + 90)
    assert said["verdict"] == ("57,000 packets lost, all of them in switch-a. "
                               "Queue 3 of its port to switch-b was full.")
    assert counts(said)["Into switch-a"] == SENT and fact(said, "Drops") == "all the time"
    # Its values have ended: nobody waits for ever.
    db = seen(60)
    db.add("switch_seen_time_seconds", lambda t: ENDED - 60 if t < ENDED else None,
           switch="switch-a", part="counts")
    assert ask(db, received=left, now=ENDED + 200)["state"] == "ready"


def in_rounds(db, every, scrape, sent, late=1.0):
    """As a real database has it: the switch sends its counters now and then
    (`sent`: its phase), and the database looks every 5 s (`scrape`)."""
    def of(t):
        looked = (t - scrape) // 5 * 5 + scrape
        return (looked - late - sent) // every * every + sent      # when they were counted
    for labels, how in list(db.series):
        if labels["__name__"].endswith("_total"):
            db.add(labels["__name__"], lambda t, how=how: how(of(t)),
                   **{k: v for k, v in labels.items() if k != "__name__"})
    for switch in db.switches:
        switch["every"] = every
        db.add("switch_seen_time_seconds", lambda t: of(t), switch=switch["name"], part="counts")
    return db


@pytest.mark.parametrize("every", [1, 2, 5, 10, 30])
@pytest.mark.parametrize("late", [1.0, 60.0])
def test_no_packet_of_the_test_is_in_the_counts_from_before(every, late):
    """The first counts that it took could be up to 7 s after the start, so the
    switch seemed to have counted fewer packets than were sent."""
    left = SENT - 57000
    for scrape in (0.0, 1.5, 3.0, 4.5):
        for part in range(0, 10):
            db = in_rounds(two_switches(out_a=left, in_b=left, out_b=left, drops_a=57000),
                           every, scrape, every * part / 10, late)
            said = ask(db, received=left, now=ENDED + late + 2 * every + 20)
            assert said["state"] == "ready", said
            assert counts(said)["Into switch-a"] == SENT, (scrape, part)
            assert said["verdict"].startswith("57,000 packets lost, all of them in switch-a.")


def test_a_switch_that_was_added_during_the_test():
    """What it had counted before is not known, and nothing is made up."""
    db = two_switches()
    for labels, how in list(db.series):
        if labels.get("switch") == "switch-a":
            db.add(labels["__name__"], lambda t, how=how: how(t) if t > BEGAN + 40 else None,
                   **{k: v for k, v in labels.items() if k != "__name__"})
    db.add("switch_seen_time_seconds", lambda t: t - 1 if t > BEGAN + 40 else None,
           switch="switch-a", part="counts")
    said = ask(db)
    assert counts(said)["Into switch-a"] is None, said
    assert "No values of switch-a from before the test are stored, so it can't be compared." in \
        said["notes"]


def test_other_traffic_is_not_mistaken_for_the_stream():
    left = SENT - 57000
    said = ask(two_switches(out_a=3 * SENT, in_b=3 * SENT, out_b=left, drops_b=57000),
               received=left, beside=["backup"])
    assert said["verdict"].startswith("57,000 packets lost, all of them in switch-b.")
    assert "Other streams used the same ports: backup. The switches count them too." \
        in said["notes"]
    assert any("Other traffic is in the count out of switch-a and into switch-b" in n
               for n in said["notes"])


def test_counters_that_were_cleared():
    db = two_switches()
    db.add("switch_port_in_packets_total", lambda t: 9_000_000 if t < BEGAN + 50 else 10,
           switch="switch-a", port="p1")
    said = ask(db)
    assert counts(said)["Into switch-a"] is None
    assert any("port p1 of switch-a were cleared" in n for n in said["notes"])


@pytest.mark.parametrize("near, far, word", [
    ("", "", "no LLDP comes in there"),
    ("", "other-1", "no LLDP comes in there"),
    ("other-1", "", "no LLDP comes in there"),
    ("other-1", "other-1", "other-1 is not measured. Add it in the Telemetry tab."),
])
def test_a_way_that_is_not_known(near, far, word):
    said = ask(two_switches(), received=SENT - 5000, near=near, far=far)
    assert said["verdict"] == "5,000 packets lost. Where is not known."
    assert [s["name"] for s in said["steps"]] == ["Sent by tgen-a", "Received by tgen-b"]
    assert word in said["notes"][0]


@pytest.mark.parametrize("near, far, steps, verdict, note", [
    ("switch-a", "", ["Sent by tgen-a", "Into switch-a", "Received by tgen-b"],
     "5,000 packets lost, all of them between switch-a and tgen-b. The way between them is not "
     "known.", "What is on the other side of ens5 of tgen-b is not known: no LLDP comes in there. "
     "So only the way into switch-a is measured."),
    ("", "switch-b", ["Sent by tgen-a", "Out of switch-b", "Received by tgen-b"],
     "5,000 packets lost, all of them between switch-b and tgen-b. switch-b sent them, and tgen-b "
     "did not count them. It may be too slow for this rate.",
     "What is on the other side of ens5 of tgen-a is not known: no LLDP comes in there. "
     "So only the way out of switch-b is measured."),
])
def test_only_the_switch_at_one_end_is_known(near, far, steps, verdict, note):
    said = ask(two_switches(), received=SENT - 5000, near=near, far=far)
    assert [s["name"] for s in said["steps"]] == steps
    assert said["verdict"] == verdict and said["notes"][0] == note


def no_receiver(**more):
    body = asked(far="", received=None, **more)
    body["to"] = {"server": "", "port": "", "neighbors": []}
    return body


def test_a_stream_that_nobody_receives():
    """The switch behind the port that sends is known all the same."""
    said = telemetry_report.report(no_receiver(), two_switches(), NOW)
    assert [(s["name"], s["port"], s["count"]) for s in said["steps"]] == [
        ("Sent by tgen-a", "ens5", SENT), ("Into switch-a", "p1", SENT)]
    assert (said["verdict"], said["level"]) == (
        "The stream has no port that receives, so the loss is not known. All packets came into "
        "switch-a.", "warn")
    assert said["notes"] == ["The port that receives is not known. So only the way into switch-a "
                             "is measured."]
    assert fact(said, "Errors on the links") == "none"
    said = telemetry_report.report(no_receiver(), two_switches(in_a=SENT - 5000), NOW)
    assert said["verdict"] == ("5,000 packets lost, all of them between tgen-a and switch-a. "
                               "tgen-a sent them, and they did not come in there.")
    said = telemetry_report.report(no_receiver(now=BEGAN + 60, ended=None), two_switches(),
                                   BEGAN + 60)
    assert said["verdict"] == "The test still runs."
    said = telemetry_report.report(no_receiver(near="other-1"), two_switches(), NOW)
    assert said["notes"] == ["The port that receives is not known."] and len(said["steps"]) == 1


def test_only_one_side_is_measured():
    said = ask(two_switches(), received=SENT - 5000, far="other-1")
    print(said)
    assert said["verdict"] == ("5,000 packets lost, all of them between switch-a and tgen-b. "
                               "other-1 is not measured.")
    assert "How switch-a and other-1 are connected is not known" in said["notes"][0]
    # Before the first switch nothing is unknown.
    left = SENT - 5000
    said = ask(two_switches(in_a=left, out_a=left), received=left, far="other-1")
    assert said["verdict"] == ("5,000 packets lost, all of them between tgen-a and switch-a. "
                               "tgen-a sent them, and they did not come in there.")


def test_lost_before_the_first_switch():
    left = SENT - 5000
    said = ask(two_switches(in_a=left, out_a=left, in_b=left, out_b=left), received=left)
    assert said["verdict"] == ("5,000 packets lost, all of them between tgen-a and switch-a. "
                               "tgen-a sent them, and they did not come in there.")


def test_no_switch_in_the_list():
    said = ask(Database(), received=SENT - 5000)
    assert said["notes"][0] == "No switch is in the Telemetry tab yet."
    assert said["verdict"] == "5,000 packets lost. Where is not known."


@pytest.mark.parametrize("db", [Database(), two_switches()])
def test_ports_that_are_connected_directly(db):
    """The neighbour is the other server: that is no switch to add."""
    here = {"server": "tgen-a", "port": "ens5", "neighbors": [
        {"sys_name": "tgen-a.example", "port_descr": "ens6", "port_id": "aa:bb"}]}
    body = {"streams": [{"name": "s", "sent": SENT, "received": SENT - 5000, "began_ago": 200,
                         "ended_ago": 100}],
            "from": here, "to": {"server": "tgen-a", "port": "ens6", "neighbors": []}}
    said = telemetry_report.report(body, db, NOW)
    assert said["state"] == "ready" and len(said["steps"]) == 2
    assert said["verdict"].startswith("5,000 packets lost. The two ports are connected directly")
    assert said["notes"] == ["The two ports are connected directly: no switch is between them."]
    # Another port of that server is a different way.
    body["to"]["port"] = "ens7"
    assert "directly" not in telemetry_report.report(body, db, NOW)["verdict"]


def test_waits_for_the_last_counts():
    said = ask(two_switches(), now=ENDED + 3)
    assert said["state"] == "waiting" and 5 <= said["seconds"] <= 15


def test_while_it_runs():
    said = ask(two_switches(drops_a=57000), now=BEGAN + 60, ended=None)
    assert said["runs"] is True and not any(f["name"] == "Lost" for f in said["facts"])
    assert re.fullmatch(r"The test still runs\. So far switch-a has dropped 3\d,\d{3} packets\. "
                        r"Queue 3 of its port to switch-b was full\.", said["verdict"])
    assert not any(s["fewer"] for s in said["steps"])
    assert "can't be compared yet" in said["notes"][0]


def test_nobody_counted_at_the_receiver():
    said = ask(two_switches(out_a=SENT - 57000, in_b=SENT - 57000, out_b=SENT - 57000,
                            drops_a=57000), received=None)
    assert said["verdict"].startswith("57,000 packets lost, all of them in switch-a.")
    said = ask(two_switches(), received=None)
    assert said["verdict"] == ("tgen-b did not count what came in, so the loss is not known. "
                               "The switches lost nothing.")


def test_rdma_counts_messages():
    said = ask(two_switches(drops_a=300), sent=5000, received=5000, stream={"unit": "messages"})
    assert said["verdict"] == ("No message was lost. But switch-a dropped 300 packets, which the "
                               "sender had to send again.")
    assert not any(s["other"] or s["fewer"] for s in said["steps"])


def test_what_else_happened():
    db = two_switches()
    db.add("switch_pfc_out_frames_total", rising(1200), switch="switch-a", port="p1", priority="3")
    db.add("switch_queue_ecn_marked_packets_total", rising(88), switch="switch-a", port="p2",
           queue="3")
    db.add("switch_session_up", lambda t: 0 if BEGAN + 20 < t < BEGAN + 40 else 1,
           switch="switch-b", protocol="BGP", neighbor="192.0.2.1")
    db.add("switch_session_up", 0, switch="switch-b", protocol="OSPF", neighbor="192.0.2.7")
    db.add("switch_port_up", lambda t: 0 if BEGAN + 20 < t < BEGAN + 40 else 1,
           switch="switch-b", port="p7")
    said = ask(db)
    assert fact(said, "Pause frames (PFC)") == \
        "switch-a sent 1,200, most on port p1 with priority 3"
    assert fact(said, "Marked for congestion (ECN)") == "88 packets by switch-a"
    assert fact(said, "Links and neighbours") == \
        "BGP to 192.0.2.1 on switch-b was down; port p7 of switch-b was down"


def test_the_port_by_its_number():
    """The card says "531", which is the number of the port in the switch."""
    db = two_switches()
    db.add("switch_port_ifindex", 531, switch="switch-a", port="p1")
    body_port = {"sys_name": "", "mgmt_ips": ["192.0.2.1"], "port_id": "531", "port_descr": "x"}
    said = telemetry_report.report({
        "streams": [{"name": "s", "sent": SENT, "received": SENT, "began_ago": NOW - BEGAN,
                     "ended_ago": NOW - ENDED}],
        "from": {"server": "tgen-a", "port": "ens5", "neighbors": [body_port]},
        "to": {"server": "tgen-b", "port": "ens5",
               "neighbors": [{"sys_name": "switch-b", "port_id": "p8"}]}}, db, NOW)
    assert [s["port"] for s in said["steps"]] == ["ens5", "p1", "p2", "p7", "p8", "ens5"]


@pytest.mark.parametrize("body", [
    {}, {"streams": []}, {"streams": [{}], "from": {}, "to": {}},
    {"streams": [{"sent": 1, "began_ago": 2}], "from": {}},
])
def test_a_request_that_says_too_little(body):
    with pytest.raises(Wrong):
        telemetry_report.report(body, Database("switch-a"), NOW)


# ─── what the sending server says ────────────────────────────────────────────

def test_the_facts_of_a_stream():
    row = {"stream_id": "1", "stream_name": "storage", "interface": "ens5", "status": "Stopped",
           "rx_interface": "ens6 on TG 1", "tx_count": 10, "rx_count": 9,
           "started_at": "2026-12-30T04:00:00+00:00", "stopped_at": "2026-12-30T04:01:00+00:00",
           "updated_at": "2026-12-30T05:00:00+00:00", "flow_tracking_enabled": True}
    config = {"received_on": {"url": "http://b:5050", "interface": "ens6"}, "ticket": "s3cret",
              "protocol_selection": {"name": "storage", "frame_size": "1500", "empty": ""},
              "ipv4": {"tos": 26}}
    from datetime import datetime, timezone
    now = datetime(2026, 12, 30, 4, 2, tzinfo=timezone.utc).timestamp()
    (said,) = telemetry_report.facts_of([(row, config)], now)
    assert (said["began_ago"], said["ended_ago"], said["runs"]) == (120, 60, False)
    assert (said["to_port"], said["to_url"], said["received"]) == ("ens6", "http://b:5050", 9)
    assert said["settings"] == {"protocol_selection.name": "storage", "ipv4.tos": 26,
                                "protocol_selection.frame_size": "1500"}
    # A stamp without a zone is UTC as well.
    row["started_at"] = "2026-12-30 04:00:00"
    assert telemetry_report.facts_of([(row, config)], now)[0]["began_ago"] == 120


def test_a_stream_that_nobody_counts():
    row = {"stream_id": "1", "interface": "ens5", "status": "Running", "rx_interface": "ens5",
           "tx_count": 10, "rx_count": 0, "started_at": "2026-12-30T04:00:00+00:00"}
    (said,) = telemetry_report.facts_of([(row, None), ({**row, "started_at": None}, None)])
    assert said["received"] is None and said["to_port"] == "" and said["ended_ago"] is None
    (said,) = telemetry_report.facts_of([({**row, "engine": "rdma", "rx_count": 7}, {})])
    assert (said["unit"], said["received"]) == ("messages", 7)
