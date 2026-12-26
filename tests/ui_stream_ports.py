"""For the tests of Add, Edit and Paste of streams on ports: two servers with
the same port names, each port with a MAC of its own."""
from tests.client_window import run_client

BEFORE = r'''
SERVERS.append(Server())
PORTS = ["ens1f0np0", "ens1f1np1", "ens2f0np0", "ens3f0"]
def mac(server, port):
    return f"02:00:00:00:0{'ab'[server]}:0{PORTS.index(port)}"
def cards(server, gone=()):
    return [port(p, up=p != "ens3f0", mac_address=mac(server, p)) for p in PORTS if p not in gone]
def started(request):
    return {"started_streams": [{"stream_id": s["stream_id"], "stream_name": s["name"]}
                                for l in request.body["streams"].values() for s in l]}
for n, s in enumerate(SERVERS):
    s.answers["/api/interfaces"] = cards(n)
    s.answers["/api/traffic/start"] = started
    s.answers["/api/traffic/stop"] = {"stopped": []}
    s.answers["/api/traffic/restart"] = {"status": "restarted"}
    s.answers["/api/admin/health"] = {"degraded": False}
def stream(sid, name, rx="Same as TX Port", **more):
    ps = {"name": name, "enabled": True, "frame_type": "Fixed", "frame_size": "128",
          "VLAN": "Untagged", "L2": "Ethernet II", "L3": "IPv4", "L4": "UDP"}
    macs = {"mac_source_mode": "Fixed", "mac_source_address": more.pop("src", "00:00:00:00:00:00"),
            "mac_destination_mode": "Fixed", "mac_destination_address": more.pop("dst", "00:00:00:00:00:00")}
    return dict({"stream_id": sid, "name": name, "enabled": True, "status": "stopped",
                 "rx_port": rx, "protocol_selection": ps, "protocol_data": {"mac": macs},
                 "stream_rate_type": "Packets Per Second (PPS)", "stream_pps_rate": "1000"}, **more)
STREAMS, ONLINE, ARGS = {}, [True, True], {}
def write_session():
    json.dump({"servers": [{"tg_id": n, "address": s.url, "online": ONLINE[n],
                            "interfaces": cards(n)} for n, s in enumerate(SERVERS)],
               "selected_servers": [s.url for s in SERVERS],
               "streams": STREAMS, "devices": {}}, open(TMP + "/session.json", "w"))
write_session()
'''

HELPERS = r'''
T, tree = w.stream_table, w.server_tree
wait(lambda: tree.topLevelItemCount() == 2 and tree.topLevelItem(1).childCount()); pump(.4)
def left(*names):
    """Select these on the left: "TG 1", or "TG 0 - ens1f0np0" """
    tree.clearSelection()
    for n in range(tree.topLevelItemCount()):
        server = tree.topLevelItem(n)
        for item, name in [(server, f"TG {n}")] + [
                (server.child(i), f"TG {n} - {server.child(i).text(0)}")
                for i in range(server.childCount())]:
            item.setSelected(name in names)
    pump(.6)
def dialog(open_it, *steps):
    """Open a dialog. The first step gets it, each other one the next dialog
    that opens. What is still open after its step is closed. What they return."""
    got, last = [], []
    def go():
        d = app.activeModalWidget()
        if d is None or type(d).__name__ == "Waiting" or d in last and not d.isVisible():
            return QTimer.singleShot(15, go)
        last[:] = [d]
        try: got.append(steps[len(got)](d))
        except Exception as problem: got.append(f"{type(problem).__name__}: {problem}")
        if len(got) < len(steps): QTimer.singleShot(15, go)
        if d.isVisible(): d.reject()
    QTimer.singleShot(0, go); open_it(); pump(.1)
    return got
def ok(d): d.buttons.button(QDialogButtonBox.Ok).click(); return not d.isVisible()
def ipv4(d):
    for one in (d.l2_ethernet, d.l3_ipv4, d.l4_udp): one.setChecked(True)
def add(change):
    def todo(d):
        change(d); return ok(d)
    BOXES.clear(); return dialog(w.open_add_stream_dialog, todo)[0]
def edit(sid, change=lambda d: None):
    def todo(d):
        change(d); return ok(d)
    BOXES.clear(); select(sid); return dialog(w.edit_selected_stream, todo)[0]
def row(sid): return next(r for r in range(T.rowCount()) if T.item(r, 2).data(Qt.UserRole) == sid)
def select(*sids):
    T.clearSelection()
    for sid in sids:
        T.selectionModel().select(T.model().index(row(sid), 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
def chosen(): return sorted(T.item(i.row(), 2).text() for i in T.selectionModel().selectedRows())
def everything(): return [s for l in w.streams.values() for s in l]
def model(sid): return next(s for s in everything() if s["stream_id"] == sid)
def macs(s): return [s["protocol_data"]["mac"][f"mac_{side}_address"] for side in ("source", "destination")]
def state():
    """{port: [[name, RX port, is the loss measured, source MAC, destination MAC]]}"""
    return {key.replace("Port: ", ""): [[s["name"], s["rx_port"].replace("Port: ", ""), bool(s.get("flow_tracking_enabled"))] + macs(s) for s in l]
            for key, l in w.streams.items()}
def asked(*what):
    """[(server number, the last word of the path, its streams)] in the order of time"""
    return [(n, path.split("/")[-1], body) for n, path, body in LOG if path.split("/")[-1] in what]
def marked(): return "unapplied" in w.apply_stream_button.toolTip()
LOG = []
for n, s in enumerate(SERVERS):
    class Kept(list):
        n = n
        def append(self, one): super().append(one); LOG.append((self.n, one[1], one[2]))
    s.asked = Kept()
ASKED, ANSWERS = [], []
def _ask(title, text, buttons): ASKED.append([text, buttons]); return ANSWERS.pop(0)
w._ask = _ask
'''


def run(code, more=""):
    """``more`` changes the session: STREAMS, then write_session()."""
    return run_client(HELPERS + code, before=BEFORE + more)
