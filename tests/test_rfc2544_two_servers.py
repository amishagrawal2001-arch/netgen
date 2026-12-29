"""RFC 2544 from a port of one server to a port of another. The test asked for
two ports of one server, and said "0 pps" for a stream that did not start or
that nobody counted."""
import pytest

pytest.importorskip("flask")
from tests.test_loss_between_servers import call, srv, there, wire       # noqa: E402,F401

BODY = {"tx_iface": "eth0", "rx_iface": "TG 1 - eth1", "mac_src": "02:00:00:00:00:01",
        "mac_dst": "02:00:00:00:00:02", "ip_src": "192.0.2.1", "ip_dst": "192.0.2.2",
        "skip_reachability_probe": True}


class Trials:
    """What the server answers for each trial"""
    def __init__(self, best=10**9, **more):
        self.sent, self.best, self.start, self.row = [], best, None, more

    def post(self, url, json, **_how):
        if url.endswith("/start"):
            self.sent += [one for some in json["streams"].values() for one in some]
            said = self.start or {"started_streams": [{"stream_id": self.sent[-1]["stream_id"]}]}
        else:
            said = {}
        return type("Answer", (), {"ok": True, "json": lambda _s: said})()

    def get(self, *_a, **_how):
        rate = self.sent[-1]["stream_pps_rate"]
        said = {"active_streams": [{"stream_id": self.sent[-1]["stream_id"], "status": "Stopped",
                                    "tx_count": rate * 10, "rx_count": min(rate, self.best) * 10,
                                    **{name: value(rate) if callable(value) else value
                                       for name, value in self.row.items()}}]}
        return type("Answer", (), {"ok": True, "json": lambda _s: said})()


@pytest.fixture
def test(monkeypatch):
    """Runs a test of one frame size and returns its state"""
    import time
    clock = [0.0]
    monkeypatch.setattr(time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def run(trials, **more):
        monkeypatch.setattr(srv, "own_calls", trials)
        srv._RFC2544_STATE.update(running=True, stop_requested=False, progress=[], error=None)
        srv._rfc2544_thread({**BODY, "rx_iface": "eth1", "frame_sizes": [512], "link_speed_mbps": 100,
                             "duration_per_step": 10, "resolution_pps": 1000, **more})
        return srv._RFC2544_STATE
    return run


def test_the_receiver_counts_as_the_sender_sends(test):
    trials = Trials()
    test(trials)
    assert trials.sent[0]["rx_engine"] == "dpdk" and trials.sent[0]["rx_port"] == "eth1"
    test(trials := Trials(), dpdk_enable=False)
    assert "rx_engine" not in trials.sent[0]
    test(trials := Trials(), rx_elsewhere={"ticket": "t"})
    assert trials.sent[0]["rx_elsewhere"] == {"ticket": "t"}


@pytest.mark.parametrize("answer, row, says", [
    ({"error": "x: no", "refused_streams": [{"error": "eth0 is in use."}]}, {}, "eth0 is in use."),
    ({"started_streams": [{"loss_not_measured": "TG 1 does not answer"}]}, {}, "TG 1 does not answer"),
    ({"error": "nobody here"}, {}, "nobody here"),
    (None, {"tx_count": 0, "rx_count": 0, "last_error": "No free hugepages"}, "No free hugepages")])
def test_a_trial_that_says_nothing_is_not_a_loss(test, answer, row, says):
    """It was "0 pps" after 13 trials for each of 7 frame sizes."""
    trials = Trials(**row)
    trials.start = answer
    state = test(trials)
    assert state["error"] == says and not state["progress"] and len(trials.sent) == 1


@pytest.mark.parametrize("row, limit", [
    ({}, None),                                             # lost on the way
    ({"rx_left_out": lambda rate: (rate - 9000) * 9}, "receiver_limited"),
    ({"rx_card": {"dropped": 10**7}}, "receiver_limited"),
    ({"rx_card": {"no_room": 10**7}, "rx_engine": "dpdk"}, None)])   # Linux had none, but DPDK took them
def test_it_says_when_the_receiver_was_the_limit(test, row, limit):
    row, = test(Trials(best=9000, **row))["progress"]
    assert 8000 < row["max_no_drop_pps"] <= 9000 and row["diagnosis"] == limit


def loses(at_try, packets=3, limit=10**9):
    """The rows of trials that lose packets inside the receiver, by the number of
    the try at one rate."""
    tries, lost = {}, {}

    def got(rate):
        tries[rate] = tries.get(rate, 0) + 1
        lost[rate] = packets if tries[rate] in at_try else 0
        return min(rate, limit) * 10 - lost[rate]
    seen = {}

    def rx(rate):       # one trial reads its row several times
        key = len(trials.sent)
        return seen[key] if key in seen else seen.setdefault(key, got(rate))
    trials = Trials(rx_count=rx, rx_left_out=lambda rate: rx(rate) and lost[rate])
    return trials


def test_a_trial_that_the_receiver_spoiled_is_done_again(test):
    """One moment without time for the receiver ended the search far too low."""
    trials = loses({1})
    row, = test(trials, resolution_pps=100)["progress"]
    rates = [one["stream_pps_rate"] for one in trials.sent]
    assert len(rates) == 2 and rates[0] == rates[1] == row["max_no_drop_pps"] == row["line_rate_pps"]
    assert [one.get("repeated") for one in row["attempts"]] == [True, None] and row["diagnosis"] is None
    trials = loses({1, 2})
    row, = test(trials)["progress"]
    assert len(trials.sent) == 3 and row["max_no_drop_pps"] == row["line_rate_pps"]


@pytest.mark.parametrize("seconds, tries", ((10, 3), (60, 2)))
def test_it_is_not_done_again_for_ever(test, seconds, tries):
    trials = loses({1, 2, 3})
    row, = test(trials, resolution_pps=5000, duration_per_step=seconds)["progress"]
    rates = [one["stream_pps_rate"] for one in trials.sent]
    assert row["max_no_drop_pps"] == 0 and row["diagnosis"] == "receiver_limited"
    assert rates[:tries] == [rates[0]] * tries and rates[tries] < rates[0]
    assert max(map(rates.count, rates)) == tries


@pytest.mark.parametrize("more, target", [
    ({"rx_count": lambda rate: rate * 10 - 3}, 0),                      # lost on the way
    ({"rx_count": lambda rate: rate * 9, "rx_left_out": lambda rate: rate}, 0),     # it is too slow
    ({"rx_count": lambda rate: rate * 10 - 3, "rx_left_out": 3}, 0.1)])             # which is allowed
def test_a_trial_with_a_result_is_not_done_again(test, more, target):
    trials = Trials(**more)
    row, = test(trials, target_loss_pct=target, resolution_pps=5000)["progress"]
    rates = [one["stream_pps_rate"] for one in trials.sent]
    assert len(set(rates)) == len(rates)
    assert not any(one.get("repeated") for one in row["attempts"])


@pytest.mark.parametrize("change, says", [
    ({"rx_iface": None}, "the port that receives"), ({"rx_iface": "eth0"}, "the port that receives"),
    ({"rx_elsewhere": {"url": "x"}}, "not named correctly"),
    ({"rx_elsewhere": {"not_counted": "TG 1 is gone"}}, "TG 1 is gone"),
    ({"rx_elsewhere": 0, "capture_latency": True}, "two clocks")])
def test_what_it_refuses(there, change, says):      # noqa: F811
    if change.get("rx_elsewhere") == 0:
        change = {**change, "rx_elsewhere": there}
    status, said = call("post", "/api/rfc2544/start", json={**BODY, **change})
    assert status == 400 and says in said["error"]


def test_a_real_one_between_two_servers(there, wire, monkeypatch):   # noqa: F811
    """One of 7 packets is lost, so no rate is good. The ticket is told to nobody."""
    monkeypatch.setattr(srv.own_calls, "post", lambda url, json, **_h: Said(*call("post", url[len(srv._SELF_URL):], json=json)))
    monkeypatch.setattr(srv.own_calls, "get", lambda url, params, **_h: Said(*call("get", url[len(srv._SELF_URL):], query_string=params)))
    status, said = call("post", "/api/rfc2544/start", json={
        **BODY, "rx_elsewhere": there, "dpdk_enable": False, "frame_sizes": [128],
        "duration_per_step": 1, "link_speed_mbps": 1, "resolution_pps": 700})
    assert status == 200 and said["rx_elsewhere"] is True
    import time
    end = time.monotonic() + 60
    while (state := call("get", "/api/rfc2544/progress")[1])["running"]:
        assert time.monotonic() < end
        time.sleep(0.2)
    assert state["error"] is None and "rx_elsewhere" not in state["params"]
    row, = state["progress"]
    assert row["max_no_drop_pps"] == 0
    for one in row["attempts"]:
        assert one["tx"] > 100 and 13 < one["loss_pct"] < 16, one


class Said:
    ok = True

    def __init__(self, status, said):
        self.status_code, self.said = status, said

    def json(self):
        return self.said


@pytest.mark.parametrize("speed, rate, says", [
    (400000, 93984962, None), (0, None, "The speed of eth0 is not known")])
def test_the_speed_of_a_card_that_dpdk_has(test, monkeypatch, speed, rate, says):
    """Linux doesn't say it any more; netgen noted it at the bind. The test
    ended at once, with a text about sysfs."""
    from utils import dpdk_tx_worker
    asked = []
    monkeypatch.setattr(dpdk_tx_worker, "_read_link_speed_mbps", lambda port: asked.append(port) or speed)
    trials = Trials()
    state = test(trials, link_speed_mbps=0)
    assert asked == ["eth0"] and says in str(state["error"]) if says else state["error"] is None
    assert [one["stream_pps_rate"] for one in trials.sent][:1] == ([rate] if rate else [])


def test_it_says_the_rate_that_the_sender_had(test):
    """It was the asked one, so 100 % of the line rate for any sender."""
    row, = test(Trials(best=10**9, tx_count=lambda _r: 20_000, rx_count=lambda _r: 20_000))["progress"]
    assert (row["max_no_drop_pps"], row["diagnosis"], len(row["attempts"])) == (2000, "sender_limited", 1)


def test_it_ends_soon_when_nothing_arrives(test):
    """The search went on for minutes and said "0" without a reason."""
    trials = Trials(best=0)
    row, = test(trials)["progress"]
    rates = [one["stream_pps_rate"] for one in trials.sent]
    assert len(rates) == 2 and rates[1] == rates[0] // 100
    assert (row["max_no_drop_pps"], row["diagnosis"]) == (0, "nothing_arrived")


def test_a_network_that_only_gives_up_under_load_is_measured(test):
    """At the full rate nothing arrives, at a low one all does."""
    limit = 9000
    trials = Trials(rx_count=lambda rate: rate * 10 if rate <= limit else 0)
    row, = test(trials)["progress"]
    assert limit - 1000 <= row["max_no_drop_pps"] <= limit and row["diagnosis"] is None
    assert [one["pps"] for one in row["attempts"]].count(row["attempts"][1]["pps"]) == 1


def test_the_trials_are_not_what_an_rdma_card_keeps(test):
    """They went to its port, and none was ever counted. One core sent them."""
    test(trials := Trials(), dpdk_enable=True)
    assert trials.sent[0]["protocol_data"]["udp"]["udp_destination_port"] == "5001"
    assert "dpdk_tx_cores" not in trials.sent[0] and trials.sent[0]["src_port_count"] == 64
    test(trials := Trials(), dpdk_enable=True, dpdk_tx_cores=3)
    assert trials.sent[0]["dpdk_tx_cores"] == 3


@pytest.mark.parametrize("ends", [{"status": "Stopped"}, {"status": "Running", "all_sent": True}])
def test_a_trial_ends_when_all_is_sent(test, monkeypatch, ends):
    """A card needs seconds to begin. It was stopped before it had sent all."""
    import time
    trials, stopped = Trials(), []
    began = []

    def row(what):
        def value(rate):
            late = time.monotonic() - began[-1] < 16
            return {"status": "Running", "all_sent": False}[what] if late else ends.get(what)
        return value
    trials.row = {"status": row("status"), "all_sent": row("all_sent")}
    post = trials.post

    def noted(url, json, **how):
        (began if url.endswith("/start") else stopped).append(time.monotonic())
        return post(url, json, **how)
    trials.post = noted
    got, = test(trials)["progress"]
    assert stopped[0] - began[0] >= 16 and got["diagnosis"] is None and got["pct_of_line_rate"] == 100
