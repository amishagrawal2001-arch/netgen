"""The RDMA windows beside two made-up servers, A and B, whose cards have the
same names. See client_window.py.

    out = run_rdma('''
    d = blast(); d._start_btn.click(); wait(lambda: d._run_log)
    say(bar=text(d._results_card))
    ''')
"""
from tests.client_window import run_client

_BEFORE = r'''
import re, html, itertools
from urllib.parse import parse_qs, urlsplit
from utils.rdma_perf import _format_rc_error
_NUMBERS = itertools.count(1)
RULER = "-" * 87
PRINTED = ["*" * 36, "* Waiting for client to connect... *", "*" * 36, RULER, "                    Send BW Test",
           " Number of qps   : 1\t\tTransport type : IB", " GID index       : 3", RULER,
           " local address: LID 0000 QPN 0x0109 PSN 0x1b1f4d", RULER,
           " #bytes     #iterations    BW peak[Gb/sec]    BW average[Gb/sec]   MsgRate[Mpps]"]


class Rdma(Server):
    """A server with RDMA cards and perftest.

    ``lasts`` seconds and ``result`` of a test can be functions of its job;
    ``result`` "text" is a failure. ``wrong`` {path: (code, answer)}.
    A path in ``hold`` is answered when it is taken out again. ``routes``,
    ``no_sysctl`` and ``no_removal``: what goes wrong with test addresses."""
    def __init__(self, number):
        super().__init__()
        self.plain, self.answers = self.answers, self
        self.jobs, self.states, self.wrong, self.hold = {}, {}, {}, set()
        self.lasts, self.result = .2, lambda job: {"final_bw_avg_gbps": 40.0, "final_msg_rate_mpps": .0763}
        self.routes, self.installed, self.gid_late = [], True, 0
        self.no_sysctl = self.no_removal = False
        self.cards = {f"mlx5_{n}": dict(iface=f"ens1f{n}np{n}", state="ACTIVE", rate="100 Gb/sec (4X EDR)",
                                        ip=[f"192.0.{2 + n}.{number}/24"]) for n in (0, 1)}
        for card in self.cards.values():
            card["gids"] = self.gids(card)

    @staticmethod
    def gids(card):
        "Index 2 is empty, as on real cards."
        return [("0", "fe80::1", "IB/RoCE v1"), ("1", "fe80::1", "RoCE v2")] + [
            (str(3 + 2 * n), "::ffff:" + a.split("/")[0], "RoCE v2") for n, a in enumerate(card["ip"])
            if ":" not in a]

    def get(self, key, default=None):
        if isinstance(key, tuple):
            return self.plain.get(key, default)
        path = "/api/rdma/perftest/job/" if key.startswith("/api/rdma/perftest/job/") else key
        what = getattr(self, "do_" + path.replace("/api/rdma/", "").strip("/").replace("/", "_"), None) \
            if key.startswith("/api/rdma/") else None
        if what is None:
            return self.plain.get(key, default)
        def answer(request):
            while key in self.hold:
                time.sleep(.01)
            return self.wrong.get(key) or what(request)
        return answer

    def do_devices(self, _r):
        return {"devices": [{
            "name": name, "vendor": "Mellanox", "fw_version": "28.40", "net_ifaces": [c["iface"]],
            "netdev_ips": [], "ports": [{"port": 1, "state": c["state"], "link_layer": "Ethernet",
                                         "rate": c["rate"], "mtu": 0, "gids": [g[1] for g in c["gids"]]}]}
            for name, c in self.cards.items()]}

    def do_probe(self, r):
        name, port = r.query["device"][0], int(r.query["port"][0])
        c = self.cards.get(name)
        if c is None:           # the real server says it in this way
            return {"hca": name, "ib_port": port, "kernel_iface": None, "state": "", "link_layer": "",
                    "rate": "", "ip_addresses": [], "rp_filter": None, "gids": []}
        return {"hca": name, "ib_port": port, "kernel_iface": c["iface"], "state": c["state"],
                "link_layer": "Ethernet", "rate": c["rate"], "ip_addresses": list(c["ip"]),
                **({"mtu": c["mtu"]} if c.get("mtu") else {}),
                "gids": [{"index": i, "gid": g, "type": t, "ndev": c["iface"]} for i, g, t in c["gids"]]}

    def do_perftest_installed(self, _r):
        return {"installed": self.installed, "version": None}

    def do_perftest_start(self, r):
        number = next(_NUMBERS)
        job = dict(r.body, job_id=f"job{number}", listen_port=r.body.get("listen_port") or 18500 + number,
                   cmd=["ib_" + r.body["test"], "-s", str(r.body.get("msg_size")), "-D", str(r.body.get("duration"))],
                   started_at=time.time(), t0=time.monotonic(), finished_at=None, returncode=None, running=True)
        self.jobs[job["job_id"]] = job
        return {"status": "started", "job_id": job["job_id"], "listen_port": job["listen_port"],
                "listen_addr": "0.0.0.0", "cmd": job["cmd"]}

    def look(self, job):
        lasts = self.lasts(job) if callable(self.lasts) else self.lasts
        if job["running"] and lasts is not None and time.monotonic() - job["t0"] >= lasts:
            said = self.result(job)
            job.update(running=False, finished_at=time.time(), returncode=int(isinstance(said, str)))
            job.update({"error": said} if isinstance(said, str) else said)
        return {k: v for k, v in job.items() if k != "t0"}

    def do_perftest_job(self, r):
        job = self.jobs.get(r.path.rsplit("/", 1)[1])
        return {"job": self.look(job)} if job else (404, {"error": "unknown job"})

    def do_perftest_jobs(self, _r):
        return {"jobs": [self.look(j) for j in self.jobs.values()]}

    def do_perftest_stop(self, r):
        job = self.jobs[r.body["job_id"]]
        if job["running"]:
            job.update(running=False, finished_at=time.time(), returncode=-15,
                       error=_format_rc_error(-15, PRINTED))
        return {"status": "stopped", "job": self.look(job)}

    def do_test_ifaces_validate(self, r):
        issues = []
        def say(i, message, severity="warning"):
            issues.append({"iface": i["name"], "cidr": i["cidr"], "severity": severity, "message": message})
        for i in r.body["ifaces"]:
            card = next((c for c in self.cards.values() if c["iface"] == i["name"]), None)
            if card is None:
                say(i, f"iface {i['name']!r} not present" if i["name"] else "missing iface name", "error")
                continue
            net, address = i["cidr"].rsplit(".", 1)[0], i["cidr"].split("/")[0]
            if any(ip.split("/")[0] == address for ip in card["ip"]):
                say(i, f"{address} already on {i['name']}; will be skipped")
            for route, on in [(x, "cni0") for x in self.routes] + [
                    (ip.rsplit(".", 1)[0], c["iface"]) for c in self.cards.values() if c is not card for ip in c["ip"]]:
                if route == net:
                    say(i, f"overlaps route {net}.0/24 on {on} — may steal traffic")
        return {"ok": all(x["severity"] != "error" for x in issues), "issues": issues}

    def do_test_ifaces_configure(self, r):
        checked = self.do_test_ifaces_validate(r)
        if not checked["ok"]:
            return 400, {**checked, "error": "validation failed; nothing applied"}
        state, applied, errors = f"state{next(_NUMBERS)}", [], []
        for i in r.body["ifaces"]:
            entry = {"iface": i["name"], "cidr": i["cidr"]}
            c = next(c for c in self.cards.values() if c["iface"] == i["name"])
            if i["cidr"] in c["ip"]:
                errors.append({**entry, "message": "RTNETLINK answers: File exists"})
                continue
            c["ip"].append(i["cidr"]); applied.append(entry)
            if self.no_sysctl and r.body["disable_rp_filter"]:
                errors.append({**entry, "message": "rp_filter: sysctl: Read-only file system"})
            def show(c=c):
                c["gids"] = self.gids(c)
            threading.Timer(self.gid_late, show).start() if self.gid_late else show()
        self.states[state] = [{"name": x["iface"], "cidr": x["cidr"]} for x in applied]
        return {"ok": True, "state_id": state, "applied": applied, "errors": errors}

    def do_test_ifaces_orphans(self, _r):
        return {"orphans": [], "addresses": [
            {"iface": i["name"], "cidr": i["cidr"], "state_id": state, "applied_at": state and time.time()}
            for state, addresses in self.states.items() for i in addresses]}

    def do_test_ifaces_cleanup(self, r):
        if self.no_removal:
            return {"ok": False, "removed": [], "errors": [
                {"iface": i["name"], "cidr": i["cidr"], "message": "RTNETLINK answers: Operation not permitted"}
                for i in self.states.get(r.body.get("state_id"), [])]}
        gone = self.states.pop(r.body.get("state_id"), [])
        for i in gone:
            for c in self.cards.values():
                if i["cidr"] in c["ip"]:
                    c["ip"].remove(i["cidr"]); c["gids"] = self.gids(c)
        return {"ok": True, "removed": [{"iface": i["name"], "cidr": i["cidr"]} for i in gone], "errors": []}

    def did(self, path):
        "The bodies of what was sent to this address."
        return [body for method, asked, body in self.asked if asked == "/api/rdma/" + path and method == "POST"]


SERVERS[0] = A = Rdma(10)
SERVERS.append(Rdma(20)); B = SERVERS[1]
'''

_HELP = r'''
ERRORS = []
def _error(kind, error, where):
    ERRORS.append(repr(error)); sys.__excepthook__(kind, error, where)
sys.excepthook = _error
from widgets import rdma_run
rdma_run.RdmaRunWindow.POLL_MS = 60
rdma_run.RdmaRunWindow.PAUSE_MS = 80
rdma_run.RdmaRunWindow.PAUSE_TEST_MS = 80


def text(label):
    shown = label.text().replace(chr(0x200b), "")      # where a long word may wrap
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", shown)).split())


def of_client(*servers):
    "The servers that are selected in the tree."
    w._get_selected_servers = lambda: [{"address": s.url, "tg_id": n} for n, s in enumerate(servers)]
    w.server_interfaces = w._get_selected_servers()


def blast(server=A, client=B):
    of_client(*dict.fromkeys((server, client)))
    w.show_rdma_blast_flow_dialog()
    d = w._rdma_blast_dialogs[-1]
    assert wait(lambda: all(d._card(side) in d._probes for side in ("server", "client")))
    return d


def topology(servers="", clients="", shape="mesh"):
    """Endpoints as "A mlx5_0, B mlx5_1"."""
    of_client(A, B)
    w.show_rdma_topology_dialog()
    d = w._rdma_topology_dialogs[-1]
    def lines(said):
        return "\n".join(x.strip().replace("A ", A.url + " ").replace("B ", B.url + " ") for x in said.split(","))
    if servers:
        d._server_edit.setPlainText(lines(servers)); d._client_edit.setPlainText(lines(clients))
        d._shape_buttons[shape].setChecked(True)
    pump(.05)
    return d


def running():
    return [j["job_id"] for s in (A, B) for j in s.jobs.values() if j["running"]]


def starts():
    return [dict(body, at=name) for name, s in (("A", A), ("B", B)) for body in s.did("perftest/start")]


def rate(value):
    "A result for each test on both servers."
    A.result = B.result = lambda job: {"final_bw_avg_gbps": value, "final_msg_rate_mpps": value / 500}


def modal(window, do):
    "Call do(dialog) in the next modal dialog of this class."
    def look():
        now = QApplication.activeModalWidget()
        if type(now).__name__ == window:
            timer.stop(); do(now)
    timer = QTimer(w); timer.timeout.connect(look); timer.start(20)


def table(t):
    return [r for r in rows(t)]
'''


def run_rdma(code: str, before: str = "", timeout: float = 60) -> dict:
    """run_client() with the servers A and B. Errors in slots are a failure."""
    import textwrap
    out = run_client(_HELP + textwrap.dedent(code) + "\nsay(errors=ERRORS)\n",
                     before=_BEFORE + textwrap.dedent(before), timeout=timeout)
    assert out["errors"] == []
    return out
