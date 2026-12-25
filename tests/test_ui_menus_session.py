"""The session file: nothing that the user made is lost without a word."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

ASKED = "You have unsaved edits in this session."
FILES = r"""
import copy
SESSION = os.path.join(TMP, "session.json")
ARGS = {}
QMessageBox.exec_ = lambda box: (BOXES.append(("ask", box.text(),
                                 box.informativeText())), ANSWER[0])[1]
ANSWER = [QMessageBox.Cancel]
PORTS = [port("ens1f0np0"), port("enp160s0f0np0")]

def stream(name, **more):
    return dict({"name": name, "enabled": False, "stream_id": "id-" + name,
                 "protocol_selection": {"name": name, "L4": "UDP"}}, **more)

def device(name, port, id_, **more):
    return dict({"Device Name": name, "Interface": port, "device_id": id_,
                 "Status": "Stopped", "IPv4": "192.0.2.9", "VLAN": "0",
                 "MAC Address": "02:00:00:00:00:09"}, **more)

def write(path=SESSION, servers=1, **more):
    data = dict({"servers": [{"tg_id": n, "address": s.url, "online": True,
                              "interfaces": PORTS}
                             for n, s in enumerate(SERVERS[:servers])],
                 "streams": {}, "devices": {}}, **more)
    with open(path, "w") as f:
        json.dump(data, f)
    return path

def read(path=SESSION):
    with open(path) as f:
        return json.load(f)

def names(streams):
    return {port: [s["name"] for s in on] for port, on in streams.items() if on}

def load(path):
    QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (path, ""))
    w.load_session_from()

# Whether closing asks about unsaved work. Cancel keeps the client open.
def asks_at_the_end():
    n = len(BOXES); ANSWER[0] = QMessageBox.Cancel; w.close()
    return [b[1] for b in BOXES[n:]] == ["You have unsaved edits in this session."]

def on_screen():
    return sorted((iface, d["Device Name"]) for iface, on in
                  w.devices_tab.all_devices.items() for d in on)
"""


def client(code, before=""):
    return run_client(code, before=FILES + before)


# ── what is loaded ──────────────────────────────────────────────────

def test_the_streams_of_a_server_without_known_ports_are_kept():
    out = client("""
    was = names(w.streams)
    w.save_session(blocking=True, manual=True)
    say(shown=was, file=names(read()["streams"]), boxes=BOXES,
        table=wait(lambda: w.stream_table.rowCount() == 3, 3))
    """, """
SERVERS.append(Server())
write(servers=2, streams={"TG 0 - Port: ens1f0np0": [stream("a1")],
                          "TG 1 - Port: ens1f0np0": [stream("b1"), stream("b2")]})
data = read(); del data["servers"][1]["interfaces"]
json.dump(data, open(SESSION, "w"))
""")
    want = {"TG 0 - Port: ens1f0np0": ["a1"], "TG 1 - Port: ens1f0np0": ["b1", "b2"]}
    assert out["shown"] == want and out["file"] == want
    assert out["boxes"] == [] and out["table"]


def test_streams_on_a_port_that_the_server_does_not_list_are_kept_and_named():
    """The port can come back, and a card that DPDK has is not in the list."""
    out = client("""
    told = []; w.statusBar().messageChanged.connect(told.append)
    wait(lambda: any("kept" in t for t in told), 3); pump(.2)
    say(shown=names(w.streams), boxes=BOXES, table=w.stream_table.rowCount(),
        told=[t for t in told if "kept" in t],
        saved=w.save_session(blocking=True, manual=True)[0],
        file=names(read()["streams"]), asks=asks_at_the_end())
    """, """
write(streams={"TG 0 - Port: ens1f0np0": [stream("a1")],
               "TG 0 - Port: gone0": [stream("first one"), stream("second")]})
""")
    want = {"TG 0 - Port: ens1f0np0": ["a1"],
            "TG 0 - Port: gone0": ["first one", "second"]}
    assert out["shown"] == want and out["saved"] and out["file"] == want
    assert out["table"] == 3 and not out["asks"]
    assert out["boxes"] == [], "it would open at every start"
    told, = out["told"]
    assert "gone0" in told and "2 stream(s)" in told and "ens1f0np0" not in told


@pytest.mark.parametrize("auto_save", [False, True])
def test_a_port_that_was_away_at_the_last_save_keeps_its_streams(auto_save):
    """The ports in the file are those of the last save."""
    out = client("""
    w.fetched = []; tell = w._tell_missing_ports
    w._tell_missing_ports = lambda s: (w.fetched.append(1), tell(s))
    wait(lambda: w.fetched, 3); pump(.2)
    top = w.server_tree.topLevelItem(0)
    ports = [top.child(i).text(0) for i in range(top.childCount())]
    was = names(w.streams)
    w.close()
    say(ports=ports, was=was, boxes=BOXES, file=names(read()["streams"]),
        written=len(read()["servers"][0]["interfaces"]))
    """, f"""
write(streams={{"TG 0 - Port: ens1f0np0": [stream("a1")],
               "TG 0 - Port: enp160s0f0np0": [stream("b1"), stream("b2")]}})
data = read(); data["servers"][0]["interfaces"].pop()
json.dump(data, open(SESSION, "w"))
QSettings().setValue("auto_save_enabled", {auto_save})
""")
    want = {"TG 0 - Port: ens1f0np0": ["a1"], "TG 0 - Port: enp160s0f0np0": ["b1", "b2"]}
    assert out["ports"] == ["ens1f0np0", "enp160s0f0np0"]
    assert out["was"] == want and out["file"] == want and out["boxes"] == []
    assert out["written"] == (2 if auto_save else 1)


def test_ports_of_a_server_that_does_not_answer_are_not_called_missing():
    out = client("""
    wait(lambda: not w.server_interfaces[0]["online"], 5); pump(.2)
    say(shown=names(w.streams), boxes=BOXES)
    """, """
write(streams={"TG 0 - Port: gone0": [stream("a1")]})
SERVERS[0].answers["/api/interfaces"] = (500, {"error": "not now"})
""")
    assert out["shown"] == {"TG 0 - Port: gone0": ["a1"]} and out["boxes"] == []


def test_streams_on_deleted_ports_and_of_removed_servers_are_left_out():
    out = client("""
    pump(.5)
    say(shown=names(w.streams), file=names(read()["streams"]), boxes=BOXES)
    """, """
write(streams={"TG 0 - Port: ens1f0np0": [stream("a1")],
               "TG 0 - Port: enp160s0f0np0": [stream("b1")],
               "TG 7 - ens1f0np0": [stream("c1")]},
      removed_interfaces=["TG 0 - enp160s0f0np0"])
""")
    assert out["shown"] == {"TG 0 - Port: ens1f0np0": ["a1"]}
    assert len(out["file"]) == 3
    (kind, title, text), = out["boxes"]
    assert title == "Streams Left Out" and "a1" not in text
    assert "enp160s0f0np0: b1" in text and "TG 7 - ens1f0np0: c1" in text


def test_devices_with_the_same_name_on_two_servers_are_all_saved():
    out = client("""
    d = w.devices_tab
    for tg in (0, 1):       # the same name, and once the same id as well
        d.all_devices[f"TG {tg} - ens1f0np0"] = [
            device("device1", f"TG {tg} - ens1f0np0", f"id-{tg}"),
            device("device2", f"TG {tg} - ens1f0np0", "id-same")]
    was = on_screen()
    w.save_session(blocking=True, manual=True)
    keys = list(read()["devices"])
    w.load_session(session_file_path=SESSION)
    say(was=was, now=on_screen(), keys=keys)
    """, """
SERVERS.append(Server())
write(servers=2)
""")
    assert len(out["was"]) == 4 and out["now"] == out["was"]
    assert {"device1", "device2"} <= set(out["keys"])   # as in older files


def test_an_older_file_with_the_name_as_the_key_still_loads():
    out = client("say(now=on_screen())", """
old = device("x", "TG 0 - ens1f0np0", "id-1"); del old["Device Name"]
write(devices={"device1": old,
               "device2": device("device2", "TG 0 - ens1f0np0", "id-2")})
""")
    assert out["now"] == [["TG 0 - ens1f0np0", "device1"], ["TG 0 - ens1f0np0", "device2"]]


# ── files that can't be read ────────────────────────────────────────

BROKEN = {
    "cut off": '{"servers": [{"tg_id": 0, "addr',
    "a list": '[1, 2]',
    "another json": '{"name": "netgen", "version": 3}',
    "servers that are none": '{"servers": ["TG 0"], "streams": {}}',
    # Gets through the check and fails on the way.
    "odd streams": '{"servers": [], "streams": {"TG 0 - a": [{"protocol_selection": [1]}]}}',
}


@pytest.mark.parametrize("content", BROKEN.values(), ids=BROKEN)
def test_a_broken_file_does_not_touch_the_open_session(content):
    out = client("""
    def state():
        return [[s["address"] for s in w.server_interfaces], names(w.streams),
                on_screen(), w._current_session_path, w._base_window_title,
                QSettings().value("current_session_path"),
                w.server_tree.topLevelItemCount(), w.stream_table.rowCount()]
    was = state(); del BOXES[:]
    load(BAD)
    say(was=was, now=state(), boxes=BOXES)
    """, f"""
write(streams={{"TG 0 - Port: ens1f0np0": [stream("a1")]}},
      devices={{"d1": device("d1", "TG 0 - ens1f0np0", "id-1")}})
BAD = os.path.join(TMP, "bad.json")
open(BAD, "w").write({content!r})
""")
    assert out["was"][0] and out["was"][2] and out["now"] == out["was"]
    (kind, title, text), = out["boxes"]
    assert title == "Session Not Loaded" and "bad.json" in text


def test_a_recent_session_that_was_deleted_says_so_and_changes_nothing():
    out = client("""
    from utils.recent_sessions import add_recent
    other = write(os.path.join(TMP, "other.json"))
    add_recent(other); w._rebuild_recent_sessions_menu()
    entry = [a for a in w.recent_sessions_menu.actions() if "other" in a.text()][0]
    os.remove(other)
    entry.trigger(); pump(.1)
    say(servers=len(w.server_interfaces), streams=names(w.streams),
        path=os.path.basename(w._current_session_path), boxes=BOXES)
    """, """
write(streams={"TG 0 - Port: ens1f0np0": [stream("a1")]})
""")
    assert out["servers"] == 1 and out["path"] == "session.json"
    assert out["streams"] == {"TG 0 - Port: ens1f0np0": ["a1"]}
    assert "not there any more" in out["boxes"][0][2]


@pytest.mark.parametrize("content", BROKEN.values(), ids=BROKEN)
def test_the_client_starts_with_a_broken_file_and_keeps_it(content):
    out = client("""
    pump(.2)
    say(visible=w.isVisible(), files=sorted(f for f in os.listdir(TMP)
        if f.startswith("session.json")), kept=open(SESSION + ".broken-2").read(),
        older=open(SESSION + ".broken").read(), boxes=BOXES,
        saved=w.save_session(blocking=True, manual=True)[0],
        good=isinstance(read(), dict), asks=asks_at_the_end())
    """, f"""
open(SESSION, "w").write({content!r})
open(SESSION + ".broken", "w").write("an older one")
""")
    assert out["visible"] and out["saved"] and out["good"] and not out["asks"]
    assert out["kept"] == content and out["older"] == "an older one"
    assert out["files"] == ["session.json.broken", "session.json.broken-2"]
    assert "session.json.broken-2" in out["boxes"][0][2]


def test_a_file_without_the_right_to_read_it_is_not_replaced():
    out = client("""
    pump(.2)
    saved = w.save_session(blocking=True, manual=True)
    os.chmod(SESSION, 0o600)
    say(saved=saved, boxes=BOXES, streams=names(read()["streams"]))
    """, """
write(streams={"TG 0 - Port: ens1f0np0": [stream("a1")]})
os.chmod(SESSION, 0o200)
if os.access(SESSION, os.R_OK):     # root reads everything
    say(root=True); os._exit(0)
""")
    if out.get("root"):
        pytest.skip("runs as root")
    assert out["saved"][0] is False and "could not be read" in out["saved"][1]
    assert out["streams"] == {"TG 0 - Port: ens1f0np0": ["a1"]}
    assert "Permission denied" in out["boxes"][0][2]


# ── the question about unsaved work ─────────────────────────────────

EDITS = {
    "stream setting": 'w.streams["TG 0 - Port: ens1f0np0"][0]["stream_pps_rate"] = "77"',
    "new setting": 'w.streams["TG 0 - Port: ens1f0np0"][0]["rdma"] = {"verb": "write"}',
    "frame size": 'w.streams["TG 0 - Port: ens1f0np0"][1]["protocol_selection"]["frame_size"] = "900"',
    "stream switched on": 'w.streams["TG 0 - Port: ens1f0np0"][0]["enabled"] = True',
    "new stream": 'w.streams.setdefault("TG 0 - ens1f0np0", []).append(stream("new"))',
    "stream deleted": 'w.streams["TG 0 - Port: ens1f0np0"].pop()',
    "hidden port": 'w.removed_interfaces.add("TG 0 - enp160s0f0np0")',
    "device": "w.save_session()",
}
WORK = """
write(streams={"TG 0 - Port: ens1f0np0": [
    stream("a1", stream_pps_rate="10"),
    stream("a2", protocol_selection={"name": "a2", "frame_type": "Fixed",
                                     "frame_size": "64"})]})
OTHER = write(os.path.join(TMP, "other.json"),
              streams={"TG 0 - Port: ens1f0np0": [stream("c1")]})
"""


@pytest.mark.parametrize("edit", EDITS.values(), ids=EDITS)
def test_loading_another_session_asks_about_unsaved_work(edit):
    out = client(f"""
    pump(.3)
    {edit}
    load(OTHER)
    first = names(w.streams), len(BOXES)
    ANSWER[0] = QMessageBox.Save
    load(OTHER)
    say(stayed="a1" in str(first[0]), asked=first[1], boxes=BOXES,
        file=read(), now=names(w.streams), title=w._base_window_title)
    load(SESSION)      # nothing to ask about
    say(asked_at_the_end=len(BOXES))
    """, WORK)
    assert out["stayed"] and out["asked"] == 1
    assert out["boxes"][0][1] == ASKED
    assert out["now"] == {"TG 0 - Port: ens1f0np0": ["c1"]}
    assert not out["title"].endswith("*")
    assert out["asked_at_the_end"] == 2
    if "77" in edit:
        assert out["file"]["streams"]["TG 0 - Port: ens1f0np0"][0]["stream_pps_rate"] == "77"


def test_nothing_is_asked_when_only_the_client_changed_something():
    """The state and counters of a run, the usual frame sizes and new
    columns of the table are no edits."""
    out = client("""
    pump(.3)
    a1 = w.streams["TG 0 - Port: ens1f0np0"][0]
    a1.update(status="running", tx_count=5, rx_rate=3, tx_rate={"mode": "pps"},
              _latency={}, duration_mode="Continuous", tx_duration={},
              interface="ens1f0np0", port="TG 0 - Port: ens1f0np0")
    a1["protocol_selection"].update(frame_type="Fixed", frame_size="64")
    w.update_server_tree(); w.update_stream_table(); pump(.3)
    a1["pcap_stream"] = None
    load(OTHER)
    say(boxes=BOXES, now=names(w.streams)); del BOXES[:]
    w.close(); say(closed=w._is_closing, at_the_end=BOXES)
    """, WORK)
    assert out["boxes"] == [] and out["at_the_end"] == [] and out["closed"]
    assert out["now"] == {"TG 0 - Port: ens1f0np0": ["c1"]}


@pytest.mark.parametrize("top", ["", "900"])
def test_a_frame_size_in_a_stream_that_had_none_is_an_edit(top):
    """Files of older clients have none, or have it beside the selection. The
    table fills in the usual ones, which is no edit: here after the load, when
    the server has answered."""
    out = client("""
    wait(lambda: w.stream_table.rowCount() == 1, 3)
    cell = w.stream_table.item(0, 8)
    was = cell.text(), w._has_unsaved_work()
    cell.setText("1400"); pump(.1)
    load(OTHER)
    say(was=was, now=names(w.streams), asked=[b[1] for b in BOXES])
    """, f"""
old = stream("a1"{", frame_size='900'" if top else ""})
write(streams={{"TG 0 - Port: ens1f0np0": [old]}})
data = read(); del data["servers"][0]["interfaces"]
json.dump(data, open(SESSION, "w"))
OTHER = write(os.path.join(TMP, "other.json"))
""")
    assert out["was"] == [top or "64", False]
    assert out["asked"] == [ASKED] and out["now"] == {"TG 0 - Port: ens1f0np0": ["a1"]}


def test_another_pcap_file_is_an_edit_and_a_start_is_none():
    out = client("""
    from widgets.stream_dialog import AddStreamDialog
    def choose(name):
        def fill(dialog):
            dialog.enable_pcap_checkbox.setChecked(True)
            dialog.pcap_file_path.setText(os.path.join(TMP, name))
            return QDialog.Accepted
        AddStreamDialog.exec = AddStreamDialog.exec_ = fill
    def save():
        return w.save_session(blocking=True, manual=True)[0]
    top = w.server_tree.topLevelItem(0); top.setExpanded(True)
    w.server_tree.setCurrentItem(top.child(0)); pump(.6)
    choose("a.pcap"); w.open_add_stream_dialog(); pump(.6)
    on_port, = w.streams.values(); on_port[0]["enabled"] = True
    on_port[0]["protocol_selection"]["enabled"] = True
    say(saved=save(), after_save=w._has_unsaved_work())
    w._do_update_stream_table(); w.start_all_streams()
    wait(lambda: any(a[1] == "/api/traffic/start" for a in SERVERS[0].asked))
    pump(.3)
    say(asked=[a[1] for a in SERVERS[0].asked], after_start=w._has_unsaved_work())
    w.stream_table.selectRow(0); choose("a.pcap"); w.edit_selected_stream()
    pump(.6); save(); before = w._has_unsaved_work()
    w.stream_table.selectRow(0); choose("b.pcap"); w.edit_selected_stream()
    say(before=before, after_edit=w._has_unsaved_work())
    """, """
for name in ("a.pcap", "b.pcap"):
    open(os.path.join(TMP, name), "wb").write(b"\\0" * 24)
write()
SERVERS[0].answers.update({
    "/api/pcap/upload": {"filepath": "/srv/pcaps/a.pcap"},
    "/api/traffic/start": {"started": []}})
""")
    assert out["saved"] and out["after_save"] is False
    assert {"/api/pcap/upload", "/api/traffic/start"} <= set(out["asked"])
    assert out["after_start"] is False      # the path there is not the user's
    assert out["before"] is False and out["after_edit"] is True


def test_a_new_client_without_a_file_does_not_ask():
    out = client("""
    pump(.5); w.close(); say(boxes=BOXES, closed=w._is_closing)
    """, "ARGS = dict(server_url=SERVERS[0].url, server_explicitly_provided=True)\n")
    assert out["boxes"] == [] and out["closed"]


ADD = """
import widgets.add_tgen_dialog as dialogs
def add(address):
    class Chosen:
        chosen_connections = [{"url": address, "connect_now": False}]
        def __init__(self, _parent): pass
        def exec_(self): pass
    dialogs.AddTGenDialog = Chosen
    w.add_server_interface()

def remove(row=0):
    w.server_tree.clearSelection()
    w.server_tree.topLevelItem(row).setSelected(True)
    w.remove_selected_server()
SERVERS.append(Server())
"""


@pytest.mark.parametrize("change", ["add(SERVERS[1].url)", "remove()"])
def test_an_added_or_removed_server_is_unsaved_work(change):
    out = client(f"""
    before = w._base_window_title[-1]
    {change}
    say(before=before, title=w._base_window_title[-1], asks=asks_at_the_end(),
        open=not w._is_closing)
    """, ADD + WORK)
    assert out["before"] != "*" and out["title"] == "*"
    assert out["asks"] and out["open"]


def test_a_new_server_does_not_get_the_hidden_ports_of_a_removed_one():
    out = client("""
    w.removed_interfaces = {"TG 0 - ens1f0np0", "TG 10 - ens1f0np0"}
    remove(); add(SERVERS[1].url)
    say(tg=[s["tg_id"] for s in w.server_interfaces], hidden=list(w.removed_interfaces))
    """, ADD + WORK)
    assert out["tg"] == [0] and out["hidden"] == ["TG 10 - ens1f0np0"]


# ── a save that does not work ───────────────────────────────────────

NO_ROOM = """
import errno, builtins
FULL = [False]
_fdopen, _open = os.fdopen, builtins.open
class _Full:
    def __init__(self, f): self.f = f
    def write(self, text):
        self.f.write(text[:20]); self.f.flush()
        raise OSError(errno.ENOSPC, "No space left on device")
    def __enter__(self): return self
    def __exit__(self, *a): self.f.close()
    def __getattr__(self, name): return getattr(self.f, name)
def _maybe(f, mode):
    return _Full(f) if FULL[0] and "w" in mode else f
os.fdopen = lambda fd, mode="r", *a, **k: _maybe(_fdopen(fd, mode, *a, **k), mode)
builtins.open = lambda p, mode="r", *a, **k: _maybe(_open(p, mode, *a, **k), mode)
"""


def test_a_full_disk_leaves_the_file_as_it_was_and_is_told():
    out = client("""
    before = open(SESSION).read()
    w.streams["TG 0 - Port: ens1f0np0"].pop()
    FULL[0] = True
    w.save_session(manual=True)
    wait(lambda: not w._save_in_progress and BOXES, 3)
    first = list(BOXES)
    ANSWER[0] = QMessageBox.Save
    w.close()
    say(same=open(SESSION).read() == before, first=first, open=not w._is_closing,
        last=BOXES[-1], files=[f for f in os.listdir(TMP) if "tmp" in f],
        title=w._base_window_title[-1])
    """, WORK + NO_ROOM)
    assert out["same"] and out["files"] == []
    (kind, title, text), = out["first"]
    assert title == "Session Not Saved" and "No space left on device" in text
    assert "Errno" not in text and "[" not in text
    assert out["last"][1] == "Session Not Saved" and out["open"]
    assert out["title"] == "*"


def test_an_auto_save_that_fails_opens_no_window():
    out = client("""
    w._auto_save_enabled = True
    FULL[0] = True
    w.save_session()
    wait(lambda: "not be saved" in w.statusBar().currentMessage(), 3)
    say(boxes=BOXES, bar=w.statusBar().currentMessage())
    """, WORK + NO_ROOM)
    assert out["boxes"] == [] and "No space left" in out["bar"]


def test_save_as_to_a_place_that_does_not_work_keeps_the_open_file():
    out = client("""
    QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (PLACE[0], ""))
    def state():
        return (w._current_session_path, w._base_window_title,
                QSettings().value("current_session_path"))
    PLACE = [os.path.join(TMP, "second.json")]
    w.save_session_as(); good = state()
    PLACE[0] = os.path.join(SESSION, "no", "folder.json")   # below a file
    w.save_session_as()
    say(good=good, after=state(), boxes=BOXES)
    """, WORK)
    assert out["good"][0].endswith("second.json") and out["after"] == out["good"]
    (kind, title, text), = out["boxes"]
    assert title == "Session Not Saved" and "folder.json" in text


def test_a_second_save_within_two_seconds_is_written():
    out = client("""
    on_port = w.streams["TG 0 - Port: ens1f0np0"]
    on_port[0]["stream_pps_rate"] = "11"; w.save_session(manual=True)
    wait(lambda: not w._save_in_progress)
    on_port[0]["stream_pps_rate"] = "22"; w.save_session(manual=True)
    ok = wait(lambda: read()["streams"]["TG 0 - Port: ens1f0np0"][0]
              ["stream_pps_rate"] == "22", 4)
    pump(.3); title = w._base_window_title[-1]
    on_port[0]["stream_pps_rate"] = "33"; w.save_session(manual=True)
    w.close()       # does not wait for the timer
    say(ok=ok, title=title, boxes=BOXES,
        last=read()["streams"]["TG 0 - Port: ens1f0np0"][0]["stream_pps_rate"])
    """, WORK)
    assert out["ok"] and out["title"] != "*"
    assert out["last"] == "33" and out["boxes"] == []


# ── a client that was started for one server (-s) ───────────────────

def test_a_save_with_dash_s_keeps_the_other_servers():
    out = client("""
    say(own=[(s["tg_id"], s["address"]) for s in w.server_interfaces])
    w.save_session(blocking=True, manual=True)
    say(first=[(s["tg_id"], s["address"]) for s in read()["servers"]],
        streams=names(read()["streams"]), urls=[s.url for s in SERVERS])
    add(SERVERS[1].url)             # one that is in the file
    add("http://192.0.2.77:5050")   # a new one
    w.save_session(blocking=True, manual=True)
    say(second=sorted((s["tg_id"], s["address"]) for s in read()["servers"]))
    """, ADD + """
SERVERS.append(Server())
write(servers=2, streams={"TG 0 - Port: ens1f0np0": [stream("a1")],
                          "TG 1 - Port: ens1f0np0": [stream("b1")]})
ARGS = dict(server_url=SERVERS[2].url, server_explicitly_provided=True)
""")
    a, b, c = out["urls"]
    assert out["own"] == [[2, c]]       # not the number of another server
    assert sorted(out["first"]) == [[0, a], [1, b], [2, c]]
    assert out["streams"] == {"TG 0 - Port: ens1f0np0": ["a1"],
                              "TG 1 - Port: ens1f0np0": ["b1"]}
    assert out["second"] == [[0, a], [1, b], [2, c], [3, "http://192.0.2.77:5050"]]


def test_a_server_of_the_file_has_its_own_number_with_dash_s():
    out = client("""
    wait(w.stream_table.rowCount, 2)
    say(own=[s["tg_id"] for s in w.server_interfaces],
        shown=w.stream_table.rowCount())
    """, ADD + """
write(servers=2, streams={"TG 0 - Port: ens1f0np0": [stream("a1"), stream("a2")],
                          "TG 1 - Port: ens1f0np0": [stream("b1")]})
ARGS = dict(server_url=SERVERS[1].url, server_explicitly_provided=True)
""")
    assert out["own"] == [1] and out["shown"] == 1


@pytest.mark.parametrize("second", [
    "SERVERS[1].http.shutdown(); SERVERS[1].http.server_close()",
    'SERVERS[1].answers[DEVICES] = (500, {"error": "database is locked"})',
    'SERVERS[1].answers[DEVICES] = (401, {"error": "login needed"})',
], ids=["down", "500", "401"])
def test_a_reload_keeps_the_devices_of_a_server_that_does_not_list_them(second):
    """Also the import of devices ends with this reload."""
    out = client("""
    w.devices_tab.reload_devices_from_server(); pump(.3)
    w.save_session(blocking=True, manual=True)
    say(table=[r[0] for r in rows(w.devices_tab.devices_table)],
        file=sorted(read()["devices"]))
    """, f"""
SERVERS.append(Server())
write(servers=2, devices={{"kept": device("kept", "TG 1 - ens1f0np0", "id-2"),
                          "gone": device("gone", "TG 0 - ens1f0np0", "id-1")}})
DEVICES = "/api/device/database/devices"
{second}
""")
    assert out["table"] == ["kept"] and out["file"] == ["kept"]
