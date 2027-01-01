"""Is the telemetry of a switch right? Made-up counters against what netgen has
sent and received: tgen-a -- switch-a -- switch-b -- tgen-b, 100 seconds."""
import json
import os

import pytest

from tests.test_telemetry_report import (
    BEGAN, ENDED, NOW, SENT, Database, asked, rising, two_switches,
)
from utils import telemetry_check as check
from utils.telemetry import NotThere

EVERY = 5


class Kept(Database):
    """With a place for the results"""
    NotThere = NotThere
    DATA = "/var/lib/x"

    def _path(self, *parts):
        return str(self.tmp / parts[-1])

    def _write(self, path, text, mode=0o640):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return True


@pytest.fixture
def db(tmp_path):
    def made(*args, came=True, **more):
        one = two_switches(*args, **more)
        one.__class__, one.tmp = Kept, tmp_path
        for name, ports in (("switch-a", ("p1", "p2")), ("switch-b", ("p7", "p8"))):
            one.add("switch_seen_late_seconds", 0.4, switch=name, part="counts")
            for port in ports if came else ():
                values(one, name, port)
        one.add("switch_port_in_bytes_total", rising(SENT * 1500), switch="switch-a", port="p1")
        return one
    return made


def values(db, switch, port, skip=(), again=None, every=EVERY, since=BEGAN - 300, until=NOW):
    """The collector has counted one value every so many seconds, without those
    at `skip` (seconds of the test). `again`: when it was started again."""
    times = [t for n in range(int((until - since) / every) + 1)
             for t in [since + 1.3 + n * every] if not any(abs(t - BEGAN - s) < every / 2 for s in skip)]

    def number(at):
        come = [t for t in times if t <= at and (again is None or at < BEGAN + again or t > BEGAN + again)]
        return len(come) or None
    db.add("switch_seen_updates_total", number, switch=switch, port=port)
    db.add("switch_seen_updated_time_seconds",
           lambda at: max((t for t in times if t <= at), default=None), switch=switch, port=port)


def look(db, switch="switch-a", now=NOW, keep=True, **more):
    more.setdefault("stream", {"frame_size": 1500, "same_size": True})
    which = next(s for s in db.switches if s["id"] == switch)
    return check.check(asked(now=now, **more), which, db, now, keep=keep)


def rows(said):
    return {r["name"]: (r["reported"], r["result"], r["level"]) for r in said["rows"]}


def one(said, name):
    return next(r for r in said["rows"] if r["name"] == name)


def test_all_is_right(db):
    said = look(db())
    assert rows(said) == {
        "Right count, in": ("10,000,000", "Same", "ok"),
        "Right count, out": ("10,000,000", "Same", "ok"),
        "Right bytes": ("1,500 bytes a packet", "Same", "ok"),
        "Right drops": ("0 dropped", "Same", "ok"),
        "Complete": ("20", "All came", "ok"),
        "In time": ("None was late", "In time", "ok")}
    assert (said["text"], said["level"]) == ("The telemetry of switch-a passed all 6 checks.", "ok")
    assert one(said, "Right count, in")["expected"] == "10,000,000 packets sent into port p1"
    assert one(said, "Complete")["expected"] == "20 values, one every 5 s"
    far = look(db(), "switch-b")
    assert far["level"] == "ok" and "Right bytes" not in rows(far)
    assert one(far, "Right count, out")["expected"] == \
        "10,000,000 packets received by tgen-b from port p8"


def test_drops_that_are_right(db):
    left = SENT - 57000
    made = db(out_a=left, in_b=left, out_b=left, drops_a=57000)
    said = look(made, received=left)
    assert rows(said)["Right drops"] == ("57,000 dropped in queue 3", "Same", "ok")
    assert one(said, "Right drops")["expected"] == "57,000 packets lost in it"
    assert said["level"] == "ok"
    assert rows(look(made, "switch-b", received=left))["Right drops"][1:] == ("Same", "ok")


@pytest.mark.parametrize("drops, result, level", [
    (0, "57,000 fewer", "bad"), (40000, "17,000 fewer", "bad"), (90000, "33,000 more", "warn")])
def test_drops_that_are_wrong(db, drops, result, level):
    left = SENT - 57000
    said = look(db(out_a=left, in_b=left, out_b=left, drops_a=drops), received=left)
    assert rows(said)["Right drops"][1:] == (result, level)
    if level == "bad":
        assert said["text"] == "1 of 6 checks failed: Right drops."
        assert "lost them without a word" in one(said, "Right drops")["note"]


def test_a_switch_that_counts_too_little(db):
    said = look(db(in_a=SENT // 2, out_a=SENT // 2))
    assert rows(said)["Right count, in"] == ("5,000,000", "5,000,000 fewer", "bad")
    assert rows(said)["Right count, out"][1:] == ("5,000,000 fewer", "bad")
    assert "More packets went through switch-a than it counted" in one(said, "Right count, in")["note"]
    assert said["level"] == "bad"


def test_what_was_lost_before_the_switch_is_not_its_fault(db):
    left = SENT - 20000
    said = look(db(in_a=left, out_a=left, in_b=left, out_b=left), received=left)
    assert rows(said)["Right count, in"][1:] == ("20,000 fewer", "warn")
    assert "lost on the way into switch-a" in one(said, "Right count, in")["note"]
    assert rows(said)["Right drops"][1:] == ("Same", "ok"), "it has not lost them"
    assert said["text"] == "No check failed. Right count, in can't be judged."


def test_other_traffic_on_the_port(db):
    said = look(db(in_a=SENT + 300000), beside=["storage-2"])
    assert rows(said)["Right count, in"] == ("10,300,000", "300,000 more", "warn")
    assert "Right bytes" not in rows(said)
    assert said["notes"] == ["Other streams used the same ports: storage-2. The switch counts them too."]


@pytest.mark.parametrize("each, size, same, result, level", [
    (1496, 1500, True, "Same", "ok"), (1504, 1500, True, "Same", "ok"),
    (1520, 1500, True, "20 more", "bad"), (750, 1500, True, "750 fewer", "bad"),
    (362, 366, False, "Same", "ok"), (64, 366, False, "302 fewer", "bad")])
def test_bytes(db, each, size, same, result, level):
    made = db()
    made.add("switch_port_in_bytes_total", rising(SENT * each), switch="switch-a", port="p1")
    said = look(made, stream={"frame_size": size, "same_size": same})
    assert rows(said)["Right bytes"][1:] == (result, level)
    assert ("on average" in one(said, "Right bytes")["expected"]) is not same


def test_an_older_server_does_not_say_the_size(db):
    assert "Right bytes" not in rows(look(db(), stream={"frame_size": None}))


def test_values_that_did_not_come(db):
    made = db()
    values(made, "switch-a", "p2", skip=(41, 46))
    said = look(made)
    row = one(said, "Complete")
    assert (row["expected"], row["reported"], row["level"]) == ("20 values, one every 5 s", "18", "bad")
    assert row["result"] == "2 missing, at 41 s and 46 s" and "port p2" in row["note"]
    assert said["text"] == "1 of 6 checks failed: Complete."
    values(made, "switch-a", "p2", skip=range(20, 62, 5))
    row = one(look(made), "Complete")
    assert row["result"].startswith("9 missing, between 2") or row["result"].startswith("8 missing")


@pytest.mark.parametrize("every", [1, 2, 5, 7, 10, 30])
def test_the_rounds_of_the_database_do_not_matter(db, every):
    """It looks every 5 s: in between more than one value can come, or none."""
    for shift in range(0, 100, 7):
        for skip in ((), (50,), (30, 70)):
            made = db()
            gaps = [s - s % every + 1.3 + shift * every / 100 for s in skip]
            values(made, "switch-a", "p1", gaps, every=every,
                   since=BEGAN - 20 * every + shift * every / 100, until=ENDED + 90)
            one = check.came(made, "switch-a", "p1", BEGAN, ENDED, every)
            assert len(one.missing) == len(skip), (shift, skip, one)
            assert abs(one.count + len(skip) - 100 / every) <= 1, (shift, skip, one)
            assert all(abs(m - BEGAN - s) <= max(5, every) / 2 for m, s in zip(one.missing, gaps))
            # And while it runs: what came last is not in the database yet.
            at = BEGAN + 61 + shift / 20
            whole = made.query_range
            made.query_range = lambda text, start, end, step: [
                (la, [p for p in pts if p[0] <= at]) for la, pts in whole(text, start, end, step)]
            assert len(check.came(made, "switch-a", "p1", BEGAN, at, every, at).missing) <= len(
                [s for s in gaps if s < at - BEGAN]), "the newest is not missing"


def test_the_time_of_a_missing_value_can_be_a_guess(db):
    for every, word in ((2, "1 missing, at about "), (5, "1 missing, at 5")):
        made = db()
        made.switches[0]["every"] = every
        for port in ("p1", "p2"):
            values(made, "switch-a", port, skip=(51,), every=every)
        assert one(look(made), "Complete")["result"].startswith(word)


def test_a_switch_that_sends_half_as_often_as_it_is_asked(db):
    made = db()
    for port in ("p1", "p2"):
        values(made, "switch-a", port, every=10)
    row = one(look(made), "Complete")
    assert row["level"] == "bad" and "about every 10 s" in row["note"]


def test_a_switch_that_says_nothing_any_more(db):
    made = db()
    values(made, "switch-a", "p1", until=BEGAN + 50)
    row = one(look(made), "Complete")
    assert (row["reported"], row["level"]) == ("11", "bad") and row["result"].startswith("9 missing")


def test_a_counter_that_is_sent_only_when_it_changes(db):
    made = db()
    values(made, "switch-a", "p1", since=BEGAN)
    assert rows(look(made))["Complete"] == ("20", "All came", "ok")


def test_the_collector_was_started_again(db):
    made = db()
    values(made, "switch-a", "p1", again=50)
    assert rows(look(made))["Complete"][1:] == ("Not known", "warn")


def test_a_test_from_before_this_version(db):
    said = look(db(came=False))
    assert rows(said)["Complete"][1:] == ("Not counted", "")
    assert said["level"] == "ok", "that is no fault"


def test_late_values(db):
    made = db()
    made.add("switch_seen_late_seconds", 75, switch="switch-a", part="counts")
    made.add("switch_seen_late_seconds", 500, switch="switch-a", part="rest")
    assert rows(look(made, now=NOW + 300))["In time"] == ("Up to 1 min 15 s late", "Too late", "bad")


def test_while_it_runs(db):
    now = BEGAN + 60
    made = db()
    said = look(made, now=now, ended=None)
    assert set(rows(said)) == {"Complete", "In time"}
    assert said["runs"] and "when it has ended" in said["text"]
    assert not check.kept(made, made.switches[0])["results"], "only a whole test is kept"


def test_a_test_that_went_elsewhere(db):
    said = look(db(), near="switch-b", far="switch-b")
    assert said["text"] == "This test did not go through switch-a, but through switch-b."
    assert not said["rows"] and said["elsewhere"]


def test_a_stream_that_nobody_receives(db):
    """The switch behind the port that sends counts it all the same."""
    def look_at(made, switch):
        body = asked(far="", received=None, stream={"frame_size": 1500, "same_size": True})
        body["to"] = {"server": "", "port": "", "neighbors": []}
        return check.check(body, next(s for s in made.switches if s["id"] == switch), made, NOW)
    said = look_at(db(), "switch-a")
    assert rows(said) == {
        "Right count, in": ("10,000,000", "Same", "ok"),
        "Right bytes": ("1,500 bytes a packet", "Same", "ok"),
        "Complete": ("20", "All came", "ok"),
        "In time": ("None was late", "In time", "ok")}
    assert said["notes"] == ["The port that receives is not known. So only the way into switch-a "
                             "is measured."]
    said = look_at(db(in_a=SENT - 5000), "switch-a")
    assert rows(said)["Right count, in"][1:] == ("5,000 fewer", "warn")
    assert one(said, "Right count, in")["note"] == \
        "They may be lost on the way there: the stream has no port that receives."
    said = look_at(db(), "switch-b")
    assert said["text"].startswith("It is not known whether this test went through switch-b. "
                                   "The port that receives is not known.") and not said["rows"]


def test_what_is_beside_the_receiver_is_not_known(db):
    said = look(db(), far="", received=SENT - 5000)
    assert set(rows(said)) == {"Right count, in", "Right bytes", "Complete", "In time"}
    assert said["level"] == "ok" and "no LLDP comes in there" in said["notes"][0]
    said = look(db(), "switch-b", near="")
    assert rows(said)["Right count, out"][1:] == ("Same", "ok") and \
        "Right count, in" not in rows(said)


def test_messages_can_not_be_compared(db):
    said = look(db(), stream={"unit": "messages"})
    assert rows(said)["Right count, in"][1:] == ("Not comparable", "") and said["level"] == "ok"
    assert "Right drops" not in rows(said) and "Right bytes" not in rows(said)


def test_counters_that_were_cleared(db):
    made = db()
    grow = rising(SENT)
    made.add("switch_port_in_packets_total",
             lambda t: grow(t) if t < BEGAN + 50 else grow(t) - grow(BEGAN + 50), switch="switch-a", port="p1")
    row = one(look(made), "Right count, in")
    assert row["level"] == "warn" and "cleared" in row["note"]


# ------------------------------------------------------------------ what is kept

def test_the_last_results_are_kept(db):
    made = db()
    made.add("switch_neighbor_info", 1, switch="switch-b", port="p7", neighbor="switch-a",
             neighbor_about="Some switch, version 7.1.2")
    first = look(made, title="storage, 1,500 bytes")
    assert first["software"] == "7.1.2"
    look(made, title="storage, 1,500 bytes", about="Some switch, version 7.2.0", now=NOW + 60)
    kept = check.kept(made, made.switches[0])["results"]
    assert [(r["test"], r["software"], r["at"]) for r in kept] == [
        ("storage, 1,500 bytes", "7.1.2", NOW + 60)], \
        "the same test again: the newer result counts, and what the switch ran then"
    look(made, title="other")
    kept = check.kept(made, made.switches[0])["results"]
    assert len(kept) == 2 and kept[0]["rows"][0]["name"] == "Right count, in"
    look(made, title="a viewer", keep=False)
    assert len(check.kept(made, made.switches[0])["results"]) == 2
    made.switches.pop(0)
    look(made, "switch-b", title="x")
    assert set(json.loads((made.tmp / "checks.json").read_text())) == {"switch-b"}, \
        "nothing is left of a switch that was removed"


def test_a_test_from_before_a_new_software(db):
    made = db()
    assert look(made, about="version 7.2.0", title="a")["software"] == "7.2.0"
    grow = rising(SENT)
    made.add("switch_port_in_packets_total", lambda t: grow(t) if t < NOW - 50 else 5,
             switch="switch-a", port="p1")
    assert look(made, about="version 7.2.0", title="b")["software"] == "", "it was started again"


def test_a_switch_that_was_added_during_the_test(db):
    made = db()
    for labels, how in list(made.series):
        if labels.get("switch") == "switch-a" and "_seen_" not in labels["__name__"]:
            made.add(labels["__name__"], lambda t, how=how: how(t) if t > BEGAN + 40 else None,
                     **{k: v for k, v in labels.items() if k != "__name__"})
    said = look(made)
    assert [(r["result"], r["note"]) for r in said["rows"] if r["key"] in (
        "count_in", "count_out", "drops")] == 3 * [
            ("Not known", "No values of switch-a from before the test are stored.")]
    assert said["level"] == "warn"


def test_a_short_test(db):
    made = db()
    made.switches[0]["every"] = 60
    assert rows(look(made))["Complete"][1:] == ("Test too short", "")


def test_not_more_than_twenty(db):
    made = db()
    for n in range(30):
        check.keep_result(made, "switch-a", {"test": f"t{n}", "ended": 1000.0 * n})
    kept = check.kept(made, made.switches[0])["results"]
    assert [r["test"] for r in kept] == [f"t{n}" for n in range(29, 9, -1)]


def test_a_broken_file_is_no_trouble(db):
    made = db()
    (made.tmp / "checks.json").write_text("{")
    assert check.kept(made, made.switches[0])["results"] == []
    look(made)
    assert len(check.kept(made, made.switches[0])["results"]) == 1


def test_the_speed_that_was_measured_goes_with_it(db):
    made = db()
    speed = {"at": NOW - 100, "software": "7.1.2",
             "row": check.row("fast", "Fast enough", "", "", "In time")}
    check.keep_speed(made, "switch-a", speed)
    assert "Fast enough" in rows(look(made, about="version 7.1.2"))
    assert "Fast enough" not in rows(look(made, about="version 8.0", title="b")), "of another software"
    assert "Fast enough" not in rows(look(made, now=NOW + 2 * 86400, about="version 7.1.2",
                                             title="c"))


@pytest.mark.parametrize("about, version", [
    ("Arista Networks EOS version 4.30.1F running on an X", "4.30.1F"),
    ("NX-OS(tm) Software (x), Version 10.3(3)F, RELEASE SOFTWARE", "10.3(3)F"),
    ("SONiC Software Version: SONiC.202305.1 - HwSku: x", "SONiC.202305.1"),
    ("SRLinux-v23.3.1-343-gab 7220", "23.3.1-343-gab"), ("A switch", ""), (None, "")])
def test_the_software(about, version):
    assert check.software_of(about) == version
