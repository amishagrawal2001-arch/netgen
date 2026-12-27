"""For the tests of the stream table: a session with two servers that have
the same port names, and streams of the same names on them."""
from tests.client_window import run_client

TWO_SERVERS = '''
def stream(sid, name, enabled=True, **more):
    ps = dict({"name": name, "enabled": enabled, "frame_type": "Fixed",
               "frame_size": "128", "L2": "Ethernet II", "L3": "IPv4",
               "L4": "UDP"}, **more.pop("ps", {}))
    return dict({"stream_id": sid, "name": name, "enabled": enabled,
                 "status": "stopped", "protocol_selection": ps,
                 "stream_rate_type": "Packets Per Second (PPS)",
                 "stream_pps_rate": "1000"}, **more)

def started(request):
    return {"started_streams": [
        {"stream_id": s["stream_id"], "stream_name": s["name"]}
        for l in request.body["streams"].values() for s in l]}

SERVERS.append(Server())
PORTS = ["ens1f0np0", "ens2f0np0", "ens3f0np0"]
for s in SERVERS:
    s.answers["/api/interfaces"] = [port(p) for p in PORTS]
    s.answers["/api/traffic/start"] = started
    s.answers["/api/traffic/stop"] = {"stopped": []}
    s.answers["/api/traffic/restart"] = {"status": "restarted"}
    s.answers["/api/admin/health"] = {"degraded": False}
STREAMS = {
    "TG 0 - Port: ens1f0np0": [stream("a1", "one"), stream("a2", "two")],
    "TG 1 - Port: ens1f0np0": [stream("b1", "one"), stream("b2", "two")],
    "TG 1 - Port: ens2f0np0": [stream("b3", "three")]}
TICKED = (0, 1, 2)      # the servers with a ticked Select box
def write_session(ports_of_1=PORTS):
    json.dump({"servers": [
        {"tg_id": n, "address": s.url, "online": True,
         "interfaces": [port(p) for p in (ports_of_1 if n == 1 else PORTS)]}
        for n, s in enumerate(SERVERS)],
        "selected_servers": [s.url for n, s in enumerate(SERVERS) if n in TICKED],
        "streams": STREAMS, "devices": {}}, open(TMP + "/session.json", "w"))
write_session()
ARGS = {}
'''

HELPERS = '''
T = w.stream_table
def sent(what):
    """[(server number, stream ids)] of each /api/traffic/... request."""
    found = []
    for n, s in enumerate(SERVERS):
        for method, path, body in s.asked:
            if path == "/api/traffic/" + what:
                streams = body["streams"]
                if isinstance(streams, dict):
                    streams = [x for l in streams.values() for x in l]
                found.append((n, sorted(x["stream_id"] for x in streams)))
    return found
def sids(shown=True):
    return [T.item(r, 2).data(Qt.UserRole) for r in range(T.rowCount())
            if not (shown and T.isRowHidden(r))]
def row(sid):
    return sids(False).index(sid)
def model(sid):
    return next(s for l in w.streams.values() for s in l if s["stream_id"] == sid)
def dot(sid):
    return T.item(row(sid), 0).toolTip()
def ports(n):
    top = w.server_tree.topLevelItem(n)
    return {top.child(i).text(0): top.child(i).toolTip(0).split(" - ")[-1]
            for i in range(top.childCount())}
def pick(*what):
    """Select ports in the tree: (server number, port number)."""
    w.server_tree.clearSelection()
    for n, i in what:
        w.server_tree.topLevelItem(n).child(i).setSelected(True)
    pump(.7)
wait(lambda: T.rowCount() == 5); pump(.6)
'''

LIVE = """
def live(*ids):
    '''The server says that these streams run, with rising counters.'''
    def stats(request):
        live.n += 1000
        return {"active_streams": [
            {"stream_id": i, "stream_name": i, "interface": "ens1f0np0",
             "status": "running", "tx_count": live.n, "rx_count": live.n,
             "tx_rate": 1000.0, "rx_rate": 1000.0} for i in ids]}
    return stats
live.n = 10000
AWAY = (503, {"error": "away"})
def away(server, on=True):
    if on:
        server.kept = dict(server.answers)
        server.answers = {k: AWAY for k in server.answers}
    else:
        server.answers = server.kept
"""


UNTICKED = "TICKED = (); write_session()\n"


def run(code, more="", rows=5):
    """run_client() with the session and the helpers from above. ``rows``:
    how many streams the table has at the start. ``more`` can begin with
    UNTICKED: then no server is selected, and it shows none of them."""
    return run_client(HELPERS.replace("== 5", f"== {rows}") + code,
                      before=TWO_SERVERS + more)
