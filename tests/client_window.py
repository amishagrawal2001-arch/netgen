"""Run the whole client window in its own process, for the tests.

    out = run_client('''
    w.resize(1280, 720); pump(.3)
    say(width=w.width())
    ''')
    assert out["width"] == 1280

The snippet runs beside the real window (``w``), offscreen, with a small
made-up server (``SERVERS[0]``) in the same process. Its own home folder,
settings and session folder keep it away from those of the person who runs the
tests, and a message box that would wait for a click is written to ``BOXES``.
``IN_WINDOW`` has the requests that the window's own thread waited for.
"""
import json
import os
import subprocess
import sys
import tempfile
import textwrap

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_START = r'''
import json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

TMP, ROOT = sys.argv[1], sys.argv[2]
sys.path.insert(0, ROOT)
os.chdir(TMP)
import PyQt5.QtCore as _core
_Real = _core.QSettings
class _Settings(_Real):
    def __init__(self, *_a, **_k):
        super().__init__(os.path.join(TMP, "settings.ini"), _Real.IniFormat)
_core.QSettings = _Settings
from PyQt5.QtCore import *
from PyQt5.QtGui import *
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import *


def port(name, up=True, speed=100000, tx=0, rx=0, **more):
    return dict({"name": name, "status": "up" if up else "down",
                 "operstate": "up" if up else "down", "speed": speed,
                 "mtu": 9000, "errors": 0, "mac_address": "02:00:00:00:00:01",
                 "tx": tx, "rx": rx, "sent_bytes": tx * 100,
                 "received_bytes": rx * 100, "ip_addresses": []}, **more)


class Server:
    """A made-up server. ``answers`` is {path: a JSON value, (code, value) or
    a function of the request}; what it was asked is in ``asked``."""
    def __init__(self):
        self.answers = {
            "/api/health": {"status": "ok", "version": 1,
                            "auth_required": False,
                            "netgen_version": "0", "running_version": "0"},
            "/api/ping": {"status": "ok"},
            "/api/interfaces": [port("ens1f0np0"), port("enp160s0f0np0")],
            "/api/device/database/devices": {"count": 0, "devices": []},
            "/api/streams/stats": {"active_streams": []},
            "/api/streams/orphans": {"orphans": [], "count": 0},
            "/api/l2/sessions": {"sessions": []},
            "/api/l2/peers": {"supported": True, "management_known": True,
                              "reason": "", "ports": [], "peers": [],
                              "sessions": []},
        }
        self.asked = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _any(self):
                url = urlsplit(self.path)
                size = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(size) if size else b""
                try:
                    body = json.loads(body) if body else None
                except ValueError:
                    pass
                self.query, self.body = parse_qs(url.query), body
                outer.asked.append((self.command, url.path, body))
                said = outer.answers.get(
                    (self.command, url.path), outer.answers.get(url.path))
                if callable(said):
                    said = said(self)
                code, said = (said if isinstance(said, tuple) else
                              (404, {"error": "not in this test"})
                              if said is None else (200, said))
                lines = isinstance(said, bytes)     # of JSON, as the chat gets them
                data = said if lines else json.dumps(said).encode()
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/x-ndjson" if lines else "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass
            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _any

            def log_message(self, *_a):
                pass
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


BOXES = []
def _box(kind, answer):
    def shown(_parent=None, title="", text="", *_a, **_k):
        BOXES.append((kind, title, text))
        return answer
    return staticmethod(shown)
for _kind, _answer in (("information", QMessageBox.Ok),
                       ("warning", QMessageBox.Ok),
                       ("critical", QMessageBox.Ok),
                       ("question", QMessageBox.Yes)):
    setattr(QMessageBox, _kind, _box(_kind, _answer))


# Requests that the window itself waited for: it freezes when a server is slow.
IN_WINDOW = []
import requests as _requests
_request = _requests.Session.request
def _recorded(self, method, url, *a, **k):
    if threading.current_thread() is threading.main_thread():
        IN_WINDOW.append(f"{method.upper()} {urlsplit(url).path}")
    return _request(self, method, url, *a, **k)
_requests.Session.request = _recorded


def pump(seconds=.2):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents(QEventLoop.AllEvents, 20)
        time.sleep(.005)


def wait(cond, seconds=8):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not cond():
        pump(.05)
    return bool(cond())


def say(**values):
    print("SAID " + json.dumps(values, default=str), flush=True)


def tab(name):
    """Show the tab of this name, and return its page."""
    for tabs in w.findChildren(QTabWidget):
        for i in range(tabs.count()):
            if tabs.tabText(i) == name:
                tabs.setCurrentIndex(i)
                return tabs.widget(i)
    raise LookupError(name)


def rows(table):
    return [[table.item(r, c).text() if table.item(r, c) else ""
             for c in range(table.columnCount())]
            for r in range(table.rowCount())]


app = QApplication(["netgen-client-test"])
app.setQuitOnLastWindowClosed(False)
from utils.qthread_keepalive import install as _keep
_keep()
import utils.path_utils as _paths
_paths.get_ostg_data_directory = lambda: TMP
from utils import uncaught
uncaught.install()
from utils import license as _license
_license.start_trial()          # as a new user has it: DPDK and Netgen AI need a license
from traffic_client.main import TrafficGeneratorClient
SERVERS = [Server()]
'''

_WINDOW = r'''
w = TrafficGeneratorClient(**globals().get("ARGS", dict(
    server_url=SERVERS[0].url, server_explicitly_provided=True)))
w.resize(1440, 900)
w.show()
wait(lambda: w.server_tree.topLevelItemCount()
     and w.server_tree.topLevelItem(0).childCount())
'''


def run_client(code: str, before: str = "", timeout: float = 60) -> dict:
    """Run ``code`` beside the window; what it says with say() comes back.
    ``before`` runs before the window is made, to change SERVERS or files, or
    to set ARGS: {} opens the session file of the folder TMP."""
    with tempfile.TemporaryDirectory(prefix="ngwin") as tmp:
        path = os.path.join(tmp, "run.py")
        with open(path, "w") as f:
            f.write("\n".join((_START, textwrap.dedent(before), _WINDOW,
                               textwrap.dedent(code),
                               "sys.stdout.flush()\nos._exit(0)\n")))
        env = dict(os.environ, HOME=tmp, CFFIXED_USER_HOME=tmp,
                   QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1",
                   PYTHONWARNINGS="ignore")
        env.pop("OSTG_SERVER_URL", None)
        done = subprocess.run([sys.executable, path, tmp, ROOT], env=env,
                              capture_output=True, text=True, timeout=timeout)
    said = {}
    for line in done.stdout.splitlines():
        if line.startswith("SAID "):
            said.update(json.loads(line[5:]))
    if done.returncode:
        raise AssertionError(f"the client ended with {done.returncode}\n"
                             + done.stderr[-4000:])
    said["stderr"] = done.stderr
    return said
