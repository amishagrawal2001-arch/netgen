"""What the client shows about servers, ports and streams follows the server."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_streams import LIVE, run  # noqa: E402


def test_the_row_says_which_server_it_is_on():
    out = run("""
say(tips=[T.item(row(s), 1).toolTip() for s in ("a1", "b1")],
    texts=[T.item(row(s), 1).text() for s in ("a1", "b1")],
    urls=[s.url for s in SERVERS])
""")
    assert out["tips"] == [f"TG {n} - ens1f0np0  ({out['urls'][n]})"
                           for n in (0, 1)]
    assert out["texts"] == ["TG 0 - ens1f0np0", "TG 1 - ens1f0np0"]


def test_a_stream_that_the_server_did_not_stop_is_shown_as_running():
    """Its row turned red and stayed so while the stream kept sending."""
    out = run("""
SERVERS[1].answers["/api/streams/stats"] = live("b1", "b2")
T.selectRow(row("b1")); w.start_stream()
T.selectRow(row("b2")); w.start_stream(); pump(.3)
SERVERS[1].answers["/api/traffic/stop"] = (500, {"error": "no"})
T.selectRow(row("b1")); w.stop_stream(); pump(.8)
say(failed=[model("b1")["status"], dot("b1")], boxes=len(BOXES),
    any=w._any_stream_running())
SERVERS[1].answers["/api/traffic/stop"] = {"stopped": []}
T.selectRow(row("b1")); w.stop_stream(); pump(.8)
say(stopped=[model("b1")["status"], dot("b1")], other=model("b2")["status"])
""", LIVE)
    assert out["failed"] == ["running", "Running"] and out["boxes"] == 1
    assert out["any"]
    assert out["stopped"] == ["stopped", "Stopped"]
    assert out["other"] == "running"


def test_the_light_stays_yellow_until_the_server_has_stopped_a_stream():
    """It turned green again for two seconds: the last packets came with a poll
    before the answer to Stop."""
    out = run("""
SERVERS[1].answers["/api/streams/stats"] = live("b1")
T.selectRow(row("b1")); w.start_stream(); wait(lambda: dot("b1") == "Running", 6)
state = {"n": 90000}
def last_packets(request):
    state["n"] += 1000
    return {"active_streams": [{"stream_id": "b1", "stream_name": "b1", "interface": "ens1f0np0",
            "status": "stopped", "tx_count": state["n"], "rx_count": 0, "tx_rate": 0.0, "rx_rate": 0.0}]}
def slow_stop(request):
    SERVERS[1].answers["/api/streams/stats"] = last_packets
    time.sleep(4); return {"stopped": [{"stream_id": "b1"}]}
SERVERS[1].answers["/api/traffic/stop"] = slow_stop
seen = []
look = QTimer(); look.timeout.connect(lambda: seen.append(dot("b1")) if seen[-1:] != [dot("b1")] else None); look.start(20)
def rebuild(): w.update_stream_table()
QTimer.singleShot(1500, rebuild); QTimer.singleShot(2500, w._refresh_stream_status_in_place)
T.selectRow(row("b1")); w.stop_stream(); pump(2.5); look.stop()
say(seen=seen, polls=state["n"] > 90000, left=sorted(w._in_flight_stream_ids))
""", LIVE)
    assert out["polls"] and out["left"] == []
    assert out["seen"] == ["Waiting for the server", "Stopped"]


def test_the_tree_shows_a_link_that_goes_down():
    out = run("""
t = w.server_tree
t.topLevelItem(1).setExpanded(True); pick((1, 1))
item = t.topLevelItem(1).child(0)
SERVERS[1].answers["/api/interfaces"] = [
    port("ens1f0np0", up=False), port("ens2f0np0"), port("ens3f0np0")]
say(down=wait(lambda: ports(1)["ens1f0np0"] == "Down", 6), other=ports(0),
    kept=t.topLevelItem(1).child(0) is item, open=t.topLevelItem(1).isExpanded(),
    chosen=[i.text(0) for i in t.selectedItems()])
w.update_server_tree(); pump(.2)
say(rebuilt=ports(1))
SERVERS[1].answers["/api/interfaces"] = [port(p) for p in PORTS]
say(up=wait(lambda: ports(1)["ens1f0np0"] == "Up", 6))
""")
    assert out["down"] and out["up"]
    assert set(out["other"].values()) == {"Up"}
    assert out["kept"] and out["open"] and out["chosen"] == ["ens2f0np0"]
    assert out["rebuilt"]["ens1f0np0"] == "Down"


def test_streams_of_a_server_that_is_away_stay_and_come_back():
    """They left the table, and after that the ports stayed red."""
    out = run("""
SERVERS[1].answers["/api/streams/stats"] = live("b1")
T.selectRow(row("b1")); w.start_stream(); pump(.3)
srv = w.server_interfaces[1]
away(SERVERS[1])
w.poll_server_health(); pump(.4); w.poll_server_health()
say(gone=wait(lambda: not srv["online"]), gray=wait(lambda: "offline" in dot("b1")))
pump(4.5)            # two polls, which bring nothing about this server
w._do_update_stream_table()
say(rows=sids(False), shown=sids(), dots=[dot(s) for s in ("a1", "b1", "b3")], red=ports(1),
    status=model("b1")["status"])
away(SERVERS[1], False)
w.poll_server_health()
say(back=wait(lambda: dot("b1") == "Running"), up=wait(
    lambda: set(ports(1).values()) == {"Up"}))
wait(lambda: dot("b3") == "Stopped"); say(after=[dot("a1"), dot("b3")], again=sids())
""", LIVE)
    assert out["gone"] and out["gray"]
    assert out["rows"] == ["a1", "a2", "b1", "b2", "b3"] and out["shown"] == ["a1", "a2"]
    assert out["dots"] == ["Stopped", "Server offline", "Server offline"]
    assert "Up" not in out["red"].values() and out["status"] == "running"
    assert out["back"] and out["up"] and out["again"] == out["rows"]
    assert out["after"] == ["Stopped", "Stopped"]


ADD = """
import widgets.add_tgen_dialog as add
class Dialog(QObject):
    server_rebooted = pyqtSignal(str)
    chosen_connections = [{"url": SERVERS[2].url, "connect_now": NOW}]
    def exec_(self):
        return 1
add.AddTGenDialog = Dialog
pump(3.5)            # the check after the start is over
w.server_health_timer.stop(); w.offline_check_timer.stop()
w.add_server_interface()
"""


def test_a_server_that_comes_up_later_gets_its_ports():
    """'Add to TGen List' puts it in the tree as offline. It turned green, but
    had no ports."""
    out = run("NOW = False\n" + ADD + """
pick((1, 1)); before = w.server_tree.topLevelItem(2).childCount()
w.poll_server_health()
say(before=before, ports=wait(
    lambda: w.server_tree.topLevelItem(2).childCount() == 3),
    chosen=[i.text(0) for i in w.server_tree.selectedItems()])
""", "SERVERS.append(Server()); SERVERS[2].answers = dict(SERVERS[1].answers)\n")
    assert out["before"] == 0 and out["ports"]
    assert out["chosen"] == ["ens2f0np0"]


LOGIN = """
def locked(request):
    ok = request.headers.get("Authorization") == "Bearer right"
    return (200, {}) if ok else (401, {"error": "login"})
for path in ("/api/interfaces", "/api/admin/health", "/api/streams/stats"):
    SERVERS[1].answers[path] = locked
"""


def test_a_server_that_needs_a_login_says_so():
    """It was shown like a dead server."""
    out = run("""
srv = w.server_interfaces[1]
box = w.server_tree.itemWidget(w.server_tree.topLevelItem(1), 2)
said = []
w.statusBar().messageChanged.connect(said.append)
say(led=wait(lambda: "Login needed" in srv["status_label_widget"].toolTip()))
w.poll_server_health(); pump(.5); w.poll_server_health(); pump(.5)
box.setChecked(True); pump(.2)
say(tip=srv["status_label_widget"].toolTip(), online=srv["online"],
    menu=w.make_server_online_action.isEnabled(),
    other=w.server_interfaces[0]["status_label_widget"].toolTip(),
    said=[s for s in said if "login" in s])
w.failed_servers.clear()
w.make_failed_servers_online(); wait(lambda: BOXES)
say(boxes=BOXES, url=SERVERS[1].url)
SERVERS[1].answers.update({"/api/admin/health": {"degraded": False},
                           "/api/interfaces": [port(p) for p in PORTS]})
w.poll_server_health()
say(back=wait(lambda: srv["status_label_widget"].toolTip() == "Online"))
""", LOGIN)
    assert out["led"] and not out["online"] and out["menu"]
    assert out["tip"] == "Login needed: Server > Add TGEN Chassis, enter the token"
    assert out["other"] == "Online" and len(out["said"]) <= 1
    assert "need a login" in out["boxes"][0][2]
    assert out["url"] in out["boxes"][0][2]
    assert out["back"]


def test_a_server_that_is_added_without_its_token_says_so_at_once():
    out = run("NOW = True\n" + ADD + """
say(tip=wait(lambda: w.server_interfaces[2]["status_label_widget"].toolTip()
             .startswith("Login needed")), boxes=[b[2] for b in BOXES])
""", "SERVERS.append(Server())\n" + LOGIN.replace("[1]", "[2]"))
    assert out["tip"]


def test_the_token_brings_the_ports_back():
    """The next redraw of the tree took them away again."""
    out = run("NOW = True\n" + ADD.replace(
        "NOW}", 'NOW, "auth_token": "right"}').replace("[2]", "[1]") + """
say(ports=wait(lambda: set(ports(1).values()) == {"Up"}), number=len(ports(1)))
w.update_server_tree(); pump(.2)
say(again=len(ports(1)), servers=len(w.server_interfaces))
""", LOGIN.replace("(200, {}) if ok", "(200, [port(p) for p in PORTS] if "
                   "'interfaces' in request.path else {}) if ok") + """
STREAMS.clear(); write_session(ports_of_1=[])
from utils import server_login
server_login.install()
""", rows=0)
    assert out["ports"] and out["number"] == 3
    assert out["again"] == 3 and out["servers"] == 2


def test_many_streams_do_not_freeze_the_window():
    """Each new light made Qt measure all rows again: a minute for 600
    streams, and four seconds for these."""
    out = run("""
import time as clock
from PyQt5.QtWidgets import QHeaderView
w.streams = {f"TG 0 - Port: {p}": [stream(f"{p}-{i}", f"s {i}") for i in range(100)] for p in PORTS}
begin = clock.monotonic(); w._do_update_stream_table(); pump(.01); table = clock.monotonic() - begin
ids = sids(False); begin = clock.monotonic()
for r, sid in enumerate(ids): w.update_stream_status(r, "green", stream_id=sid)
pump(.01); lights = clock.monotonic() - begin
head = T.horizontalHeader(); modes = [head.sectionResizeMode(c) == QHeaderView.ResizeToContents for c in range(head.count())]
model(ids[0])["name"] = model(ids[0])["protocol_selection"]["name"] = "a name that is much longer than all others"
narrow = T.columnWidth(2); w._do_update_stream_table(); pump(.2)
say(rows=len(ids), table=table, lights=lights, last=dot(ids[-1]), modes=modes, wider=T.columnWidth(2) > narrow + 50, title=T.columnWidth(0) >= head.fontMetrics().width("Status"))
""")
    assert out["rows"] == 300 and out["last"] == "Stopped"
    assert out["lights"] < 1 and out["table"] < 2, (out["lights"], out["table"])
    assert out["modes"] == [False] + [True] * 16 and out["wider"] and out["title"]
