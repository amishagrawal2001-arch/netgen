"""What the client makes of the answers about telemetry: the table, what was
found, the values, and the request for a report."""
import time

import pytest

from utils import telemetry_client as tc

A, B = "http://tgen-a:5050", "http://tgen-b:5050"
NAMES = {A: "TG 0", B: "TG 1"}


def seen(own="", ports=None, switches=None, servers=(), installed=False, **more):
    return {"status": {"installed": installed, "switches": switches or [], "servers": list(servers),
                       "port": 9090, "server": own,
                       "state": "ready" if installed else "not_installed"}, "ports": ports or {}, "own_name": own,
            "older": False, "error": "", "code": 200, "at": time.monotonic(), **more}


def switch(name, n, state="receiving", **more):
    return {"id": f"s{n}", "name": name, "address": f"198.51.100.{n}", "port": 32767, "every": 10,
            "data": ["ports", "drops"], "own_paths": [], "state": state, "label": state.title(),
            "text": "", "ago": 2.2, "hostname": "", "beside": [], "started": True, **more}


def lldp(name, address="", about="A switch", port=6030):
    return {"sys_name": name, "mgmt_ips": [address] if address else [], "sys_descr": about,
            "gnmi_port": port, "port_id": "7", "port_descr": ""}


def rows(looks):
    return {r.name: r for r in tc.rows_of(A, looks, NAMES)}


def test_the_table_of_the_plan():
    looks = {
        A: seen("tgen-a", {"ens5f0np0": [lldp("switch-a.lab.example", "198.51.100.11")]}, [
            switch("switch-a", 11), switch("switch-b", 12, data=["ports", "queues", "sessions"]),
            switch("switch-c", 13, "login_refused", ago=None,
                   text="The switch refused the user name or the password.",
                   beside=[{"port": "e1", "name": "switch-a"}, {"port": "e2", "name": "switch-b"}]),
        ], installed=True),
        B: seen("tgen-b", {"ens5f0np0": [lldp("SWITCH-B", "198.51.100.12")],
                           "ens22f0": [lldp("switch-d", "198.51.100.14")]})}
    said = rows(looks)
    assert said["switch-a"][2:4] == ("Receiving", "good")
    assert said["switch-a"].beside == "TG 0, ens5f0np0" and said["switch-a"].last == "2 s ago"
    assert said["switch-b"].beside == "TG 1, ens5f0np0"
    assert said["switch-b"].data == "Ports, queues, BGP, OSPF, IS-IS"
    assert (said["switch-c"].beside, said["switch-c"].last) == ("switch-a · switch-b", "never")
    assert said["switch-d"].kind == "found" and said["switch-d"].about["port"] == 6030
    assert said["TG 1 · tgen-b"].kind == "found_server"
    everything = list(said.values())
    assert tc.summary(everything) == ("2 of 3 receiving, 1 more found", "bad")
    text, fault = tc.why_line(everything, [])
    assert fault and text == ("switch-c: The switch refused the user name or the password. "
                              "Select it and press Edit… to change them.")
    assert tc.why_line(everything, [said["switch-a"].key])[0] == text


def test_computers_and_own_servers_are_no_switches():
    looks = {A: seen("tgen-a", {"e1": [
        lldp("tgen-b", "198.51.100.2", "Ubuntu 24.04.1 LTS Linux 6.8.0"),
        lldp("some-host", about="Ubuntu 24.04.1 LTS Linux 6.8.0"),
        lldp("tgen-z", about="netgen traffic generator"),
        lldp("sonic-1", about="SONiC Software Version: 4 - Debian GNU/Linux 12"),
        lldp("", "198.51.100.77")]}, installed=True),
        B: seen("tgen-b", {"e1": [lldp("tgen-a", about="")]})}
    assert sorted(n for n, r in rows(looks).items() if r.kind == "found") == ["sonic-1"]


def test_a_switch_behind_another_one_is_found():
    beside = [{"port": "e1", "name": "tgen-a", "address": "", "about": "", "gnmi_port": 32767},
              {"port": "e2", "name": "switch-z", "address": "198.51.100.9", "about": "arista",
               "gnmi_port": 6030}]
    looks = {A: seen("tgen-a", switches=[switch("switch-a", 11, beside=beside)], installed=True)}
    found = rows(looks)["switch-z"]
    assert (found.kind, found.beside, found.address) == ("found", "switch-a", "198.51.100.9")
    # Once it is in the list, under another name, it is not found again.
    looks[A]["status"]["switches"].append(switch("spine", 9))
    assert "switch-z" not in rows(looks)


def test_the_other_netgen_servers():
    looks = {A: seen("tgen-a", installed=True, servers=[
        {"name": "tgen-b", "address": "http://198.51.100.2:5050", "up": True, "started": True},
        {"name": "tgen-x", "address": "http://198.51.100.3:5050", "up": False, "started": True},
        {"name": "tgen-y", "address": "http://198.51.100.4:5050", "up": False}]), B: seen("tgen-b")}
    said = rows(looks)
    assert said["TG 1 · tgen-b"][1:4] == ("server", "Receiving", "good")
    assert said["tgen-x"].level == "bad" and "no answer" in said["tgen-x"].text
    assert (said["tgen-y"].label, said["tgen-y"].level) == ("Stopped", "off")
    assert tc.summary(said.values()) == ("no switch yet", "off")


def test_the_telemetry_server_has_a_row():
    def look(state, text="", switches=()):
        made = {A: seen("tgen-a", installed=True, switches=list(switches),
                        servers=[{"name": "tgen-b", "address": B, "up": False, "started": True}]),
                B: seen("tgen-b")}
        made[A]["status"].update(state=state, text=text)
        return tc.rows_of(A, made, NAMES)
    first, other = look("stopped")
    assert first[:6] == ("collector", "collector", "Stopped", "off", "TG 0 · tgen-a", "tgen-a:9090")
    assert not first.started and other.started and other.label == "Waiting"
    assert tc.why_line([first, other], []) == (
        "TG 0 · tgen-a: Nothing is read or stored. Select it and press Start.", False)
    first, *_rest = look("ready")
    assert (first.label, first.level, first.started) == ("Running", "good", True)
    assert "Press Add Switch…" in tc.why_line([first], [])[0]
    assert look("ready", switches=[switch("switch-a", 11)])[0].text == ""
    assert "press Start" in look("ready", switches=[switch("switch-a", 11, started=False)])[0].text
    rows_ = look("problem", "The database does not run: disk full.")
    assert (rows_[0].label, rows_[0].level) == ("Does not run", "bad")
    assert tc.why_line(rows_, [])[0].endswith("disk full.") and tc.summary(rows_[:1])[1] == "bad"


def test_what_is_stopped_is_no_fault():
    looks = {A: seen("tgen-a", switches=[
        switch("switch-a", 11), switch("switch-b", 12, "off", started=False, label="Stopped", ago=None,
                                       text="Nothing is read from it.")], installed=True)}
    said = rows(looks)
    assert tc.summary(said.values()) == ("1 of 1 receiving", "good")
    assert (said["switch-a"].last, said["switch-b"].last) == ("2 s ago", "")
    assert tc.why_line(list(said.values()), [said["switch-b"].key]) == (
        "switch-b: Nothing is read from it. Press Start.", False)
    looks[A]["status"]["switches"].pop(0)
    assert tc.summary(rows(looks).values()) == ("no switch started", "off")


def test_which_server_collects():
    looks = {A: seen(installed=True), B: seen(installed=True, switches=[switch("x", 1)]),
             "http://c": {**seen(), "status": None, "older": True}}
    assert tc.collectors(looks) == [B, A]
    assert tc.query_address(B, {"port": 9091}) == "http://tgen-b:9091"
    assert tc.query_address("http://[2001:db8::1]:5050", {}) == "http://[2001:db8::1]:9090"


@pytest.mark.parametrize("data, older", [
    (None, True), ({"ok": False, "error": "The requested URL was not found on the server. If you "
                    "entered the URL manually please check your spelling and try again."}, True),
    ({"error": "This switch is not in the list any more."}, False)])
def test_an_older_server_is_known_by_its_answer(data, older):
    assert tc.Answer(data, "x", 404).older is older


def test_reading_another_server(monkeypatch):
    asked = []

    def ask(server, path, body=None, method="", seconds=8, **more):
        asked.append((server, path, body))
        if path.endswith("status"):
            return tc.Answer({"servers": [{"name": "old", "address": "http://198.51.100.8:5050",
                                           "started": True},
                                          {"name": "gone", "address": "http://198.51.100.9:5050"}]}, "", 200)
        if path.endswith("metrics_token"):
            return tc.Answer({"token": "t0ken", "server": "tgen-b", "at": "198.51.100.2:5050"}, "", 200)
        return tc.Answer({"servers": []}, "", 200)
    monkeypatch.setattr(tc, "ask", ask)
    assert tc.read_servers(A, [B], ["http://198.51.100.9:5050"]) == ""
    assert asked[-1] == (A, "/api/telemetry/servers", {"servers": [
        {"name": "old", "address": "http://198.51.100.8:5050", "started": True},
        {"name": "tgen-b", "address": B, "addresses": ["http://198.51.100.2:5050"],
         "token": "t0ken"}]})
    assert tc.read_servers(A, started={"http://198.51.100.8:5050": False}) == ""
    assert [(s["name"], s["started"]) for s in asked[-1][2]["servers"]] == [("old", False), ("gone", False)]
    monkeypatch.setattr(tc, "ask", lambda server, path, *a, **k: tc.Answer(
        {"servers": []}, "", 200) if "status" in path else tc.Answer(None, "HTTP 404", 404))
    assert tc.read_servers(A, [B]) == "tgen-b runs an older netgen without telemetry."


def test_the_data_of_a_switch_is_what_comes():
    one = switch("switch-a", 11, data=["ports", "drops", "queues", "sessions"])
    assert tc.data_text(one) == "Ports, drops, queues, BGP, OSPF, IS-IS"
    assert tc.data_text({**one, "comes": ["ports", "drops", "sessions"], "protocols": ["BGP"]}) == \
        "Ports, drops, BGP"
    assert tc.data_text({**one, "comes": [], "protocols": []}) == tc.data_text(one), "not known yet"


@pytest.mark.parametrize("value, text", [
    (None, "—"), (0, "0"), (0.4, "0"), (131, "131 bit/s"), (999.6, "1 kbit/s"), (12345, "12.3 kbit/s"),
    (3.982e11, "398 Gbit/s"), (9.996e10, "100 Gbit/s"), (1e12, "1 Tbit/s"), (2.5e15, "2.5 Pbit/s")])
def test_three_digits_are_enough(value, text):
    assert tc.scaled(value, "bit/s") == text


def test_ports_inside_of_the_switch_are_left_out():
    """They send zeros for a while after the collector was started."""
    def of(port, *counts):
        return [{"name": "switch_port_up", "labels": {"port": port}, "value": 1}] + [
            {"name": "switch_port_in_packets_total", "labels": {"port": port}, "value": n} for n in counts]
    said = {"values": of("irb", 0) + of("gr-0/0/0", 0) + of("lo0") + of("et-0/0/1", 0) + of("mgmt-0", 5)
            + of("vlan100", 7)}
    assert [p.port for p in tc.overview(said).ports if p.busy] == ["et-0/0/1", "mgmt-0", "vlan100"]
    assert tc.overview(said).text == "3 of 3 ports up"


def test_an_overview_of_nothing():
    assert tc.overview({}) == tc.Overview([], [], [], "", "good")


def test_values_in_words():
    said = {"values": [
        {"name": "switch_port_in_packets_total", "labels": {"port": "e1"}, "value": 1234567, "rate": 10.5},
        {"name": "switch_port_up", "labels": {"port": "e1"}, "value": 0, "rate": None},
        {"name": "switch_optic_in_power_dbm", "labels": {"component": "e1", "channel": "0"},
         "value": -1.234, "rate": None},
        {"name": "switch_neighbor_info", "labels": {"neighbor": "switch-b"}, "value": 1, "rate": None},
        {"name": "switch_port_speed_bits_per_second", "labels": {"port": "e1"}, "value": 4e11,
         "rate": None, "time": 1_800_000_000}]}
    assert [r[:4] for r in tc.value_rows(said)] == [
        ("Port in, packets", "e1", "1,234,567 packets", "10.5"),
        ("Port up", "e1", "down", ""),
        ("Optic in power", "e1, channel 0", "-1.23 dBm", ""),
        ("Neighbour", "switch-b", "connected", ""),
        ("Port speed", "e1", "400 Gbit/s", "")]
    # Its time is shown on the clock of this computer, 60 seconds ahead of the server's.
    assert [r[4] for r in tc.value_rows(said, 60)] == ["—"] * 4 + [tc.clock(1_800_000_060)]


@pytest.mark.parametrize("name, labels, text", [
    ("switch_neighbor_info", {"port": "et-0/0/6:0", "neighbor": "spine-1.lab.example", "neighbor_port": "824",
                              "neighbor_port_name": "et-0/0/1", "neighbor_address": "192.0.2.1",
                              "neighbor_about": "Networks, Inc. a very long text " * 9},
     "et-0/0/6:0 to spine-1, et-0/0/1"),
    ("switch_queue_used_bytes", {"queue": "3", "port": "e1"}, "e1, queue 3"),
    ("switch_session_up", {"neighbor": "10.0.0.2", "protocol": "BGP"}, "BGP 10.0.0.2"),
    ("switch_cpu_percent", {"cpu": "RE0:CPU0"}, "cpu RE0:CPU0"),
    ("switch_memory_used_bytes", {}, ""),
    ("switch_own_x", {"path": "/a", "name": "e1", "unit_name": "b"}, "name e1, unit name b")])
def test_where_a_value_is_from_in_few_words(name, labels, text):
    assert tc.where_text(name, labels) == text


def test_the_names_of_memory():
    assert [tc.value_name(f"switch_memory_{n}_bytes") for n in ("all", "used")] == [
        "Memory total", "Memory used"]


def test_a_time_with_its_day_when_that_is_not_clear():
    now = time.time()
    assert tc.clock(now) == time.strftime("%H:%M:%S", time.localtime(now))
    assert tc.clock(now, 86400).endswith(tc.clock(now)) and tc.clock(now, 86400) != tc.clock(now)
    assert tc.clock(now - 3 * 86400).split(" ")[0].isdigit()
    assert tc.clock(None) == tc.clock(0) == "—"


# ─── tests and their report ──────────────────────────────────────────────────

def one(name, began, ended, port="ens5", to="ens6", url=B, **more):
    return {"id": name, "name": name, "port": port, "to_port": to, "to_url": url, "sent": 100,
            "received": 90, "unit": "packets", "began_ago": began, "ended_ago": ended,
            "settings": {"frame_size": 1500}, **more}


@pytest.fixture
def answers():
    now = time.monotonic()
    return {A: (now, {"server": "tgen-a", "neighbors": {"ens5": [lldp("switch-a")]}, "tests": [
        one("storage", 700, 100), one("storage-2", 650, 90), one("before", 5000, 4000),
        one("other", 300, 200, to="ens9"), one("later", 80, None)]}),
        B: (now, {"server": "tgen-b", "neighbors": {"ens6": [lldp("switch-b")]}, "tests": []})}


def test_streams_that_ran_together_are_one_test(answers):
    tests = tc.tests_of(answers)
    assert [[s["name"] for s in t.streams] for t in tests] == [
        ["later"], ["other"], ["storage", "storage-2"], ["before"]]
    assert tests[0].ends_at is None and tc.ended_text(tests[0]) == "runs now"
    assert tc.test_title(tests[3]) == 'Stream "before", 16 min 40 s'
    assert tests[2].title == "2 streams: storage, storage-2"
    assert "ended 90 s ago" == tc.ended_text(tests[2])


def test_the_request_for_a_report(answers):
    tests = tc.tests_of(answers)
    body = tc.report_body(tests[2], answers, NAMES, tests)
    assert body["from"] == {"server": "tgen-a", "port": "ens5", "neighbors": [lldp("switch-a")]}
    assert body["to"] == {"server": "tgen-b", "port": "ens6", "neighbors": [lldp("switch-b")]}
    assert body["beside"] == ["other"]      # it was sent from the same port meanwhile
    assert [round(s["began_ago"]) for s in body["streams"]] == [700, 650]
    assert tc.report_body(tests[0], answers, NAMES, tests)["streams"][0]["ended_ago"] is None


def test_a_receiver_that_is_not_in_the_client(answers):
    answers.pop(B)
    tests = tc.tests_of(answers)
    assert tc.report_body(tests[0], answers, NAMES, tests)["to"] == {
        "server": "tgen-b", "port": "ens6", "neighbors": []}


REPORT = {"verdict": "10 packets lost, all of them in <switch-a>.", "level": "bad", "steps": [
    {"name": "Sent by tgen-a", "port": "ens5", "count": 100, "unit": "packets"},
    {"name": "Into switch-a", "port": "", "count": None, "unit": "packets"},
    {"name": "Out of switch-a", "port": "e2", "count": 90, "unit": "packets", "fewer": 10,
     "why": "Queue 3 was full."}],
    "facts": [{"name": "Lost", "text": "10 of 100 packets (10.00%)", "level": ""}],
    "notes": ["A note."]}


def test_the_report_as_text_and_as_a_file(answers):
    test = tc.tests_of(answers)[2]
    text = tc.report_text("Stream", "ended now", REPORT)
    assert "Into switch-a: not measured\n" in text
    assert "Out of switch-a: 90 packets (e2), 10 fewer: Queue 3 was full." in text
    body = tc.report_body(test, answers, NAMES)
    page = tc.report_file("Stream", "ended now", REPORT, body, test.streams, "Made by netgen")
    for part in ("&lt;switch-a&gt;", "not measured", "Queue 3 was full.", "frame size", "1500",
                 "10 minutes", "A note."):
        assert part in page, part
    assert "<switch-a>" not in page
    assert tc.file_name(test).startswith("netgen-report-storage-2")
    odd = tc.file_name(test._replace(streams=[{"name": "../a b"}]))
    assert odd.startswith("netgen-report-a-b-")


def test_no_answer_of_a_server():
    said = tc.ask("http://127.0.0.1:9", "/x", seconds=2)
    assert said.data is None and said.code == 0 and said.error == "could not reach the server"
    assert tc.sentence(said.error) == "Could not reach the server."
