"""The client sends a server's login token with every request to that server,
and to nobody else. Two small servers on this computer stand for two hosts."""
import http.server
import logging
import threading
from types import SimpleNamespace

import pytest
import requests

from tests.install_window_helpers import run as run_window
from traffic_client import menu_actions
from traffic_client.server_retry_workers import ConnectionManager
from utils import server_login
from utils.server_manager import ServerManager


class _Host:
    """Notes the login of each request. /away redirects to `target`."""

    def __init__(self, name="127.0.0.1"):
        host = self
        self.seen, self.target = [], ""

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                host.seen.append(self.headers.get("Authorization"))
                away = self.path == "/away"
                self.send_response(302 if away else 200)
                if away:
                    self.send_header("Location", host.target)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            do_POST = do_GET

            def log_message(self, *_):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://{name}:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def hosts(monkeypatch):
    monkeypatch.setattr(requests.Session, "prepare_request",
                        requests.Session.prepare_request)
    monkeypatch.setattr(server_login, "_servers", {})
    monkeypatch.setattr(server_login, "_removed", {}, raising=False)
    monkeypatch.setenv("NETGEN_AUTH_TOKEN", "everyone")
    monkeypatch.setenv("NETRC", "/dev/null")
    monkeypatch.setenv("NO_PROXY", "*")
    server_login.install()
    server_login.install()      # a second time changes nothing
    pair = [_Host(), _Host("localhost")]
    yield pair
    for host in pair:
        host.close()


def _session_get(url):
    with requests.Session() as session:
        return session.get(url, timeout=5)


WAYS = {
    "requests.get": lambda url: requests.get(url, timeout=5),
    "requests.post": lambda url: requests.post(url, json={}, timeout=5),
    "a session": _session_get,
    "pooled get": lambda url: ConnectionManager().get(url),
    "pooled post": lambda url: ConnectionManager().post(url, json={}),
    "poller": lambda url: ConnectionManager().quick_get(url),
}


@pytest.mark.parametrize("way", WAYS)
def test_every_way_to_ask_a_server_carries_its_token(hosts, way):
    """Pooled sessions sent none, so a server with a login answered 401 to
    the statistics."""
    server_login.add(hosts[0].url, token="own")
    WAYS[way](hosts[0].url + "/api/interfaces")
    assert hosts[0].seen == ["Bearer own"]


@pytest.mark.parametrize("way", WAYS)
def test_nobody_else_gets_a_token(hosts, way):
    """Also not another program on the same computer, such as an AI service:
    all of localhost was trusted before."""
    server_login.add(hosts[0].url, token="own")
    WAYS[way](hosts[1].url + "/v1/models")
    WAYS[way](hosts[1].url.replace("localhost", "127.0.0.1") + "/v1/models")
    assert hosts[1].seen == [None, None]


@pytest.mark.parametrize("way", WAYS)
def test_a_redirect_does_not_take_the_token_along(hosts, way):
    hosts[0].target = hosts[1].url + "/collect"
    server_login.add(hosts[0].url, token="own")
    WAYS[way](hosts[0].url + "/away")
    assert hosts[0].seen == ["Bearer own"] and hosts[1].seen == [None]


def test_a_redirect_to_a_server_does_not_get_its_token(hosts):
    hosts[1].target = hosts[0].url + "/api/system/reboot"
    server_login.add(hosts[0].url, token="own")
    requests.get(hosts[1].url + "/away", timeout=5)
    assert hosts[0].seen == [None]


def test_each_server_gets_its_own_token(hosts):
    server_login.add(hosts[0].url, token="own")
    server_login.add(hosts[1].url)
    for host in hosts:
        requests.get(host.url, timeout=5)
    assert [h.seen for h in hosts] == [["Bearer own"], ["Bearer everyone"]]


def test_a_tab_that_adds_the_common_token_does_not_hide_the_own_one(hosts):
    """Some tabs add NETGEN_AUTH_TOKEN themselves."""
    server_login.add(hosts[0].url, token="own")
    requests.get(hosts[0].url, timeout=5, headers={"authorization": "Bearer everyone"})
    requests.get(hosts[0].url, timeout=5, headers={"Authorization": "Bearer typed"})
    assert hosts[0].seen == ["Bearer own", "Bearer typed"]


def test_the_headers_of_the_caller_stay_as_they_are(hosts):
    server_login.add(hosts[0].url, token="own")
    mine = {"Accept": "text/event-stream"}
    requests.get(hosts[0].url, headers=mine, timeout=5)
    assert mine == {"Accept": "text/event-stream"}


def test_no_token_at_all_sends_no_header(hosts, monkeypatch):
    monkeypatch.delenv("NETGEN_AUTH_TOKEN")
    server_login.add(hosts[0].url)
    requests.get(hosts[0].url, timeout=5)
    assert hosts[0].seen == [None]


# ---- which servers are known ----

A, B = "http://10.0.0.5:5050", "https://srv.example:5050"


@pytest.mark.parametrize("url, known", [
    (A + "/api/x", True), ("http://10.0.0.5:11434/", False),
    ("https://10.0.0.5:5050/", False), ("http://10.0.0.6:5050/", False),
    ("http://10.0.0.5:5050@evil.example/", False),
    ("http://evil.example\\@10.0.0.5:5050/", False),
    ("https://SRV.example:5050/", True), ("ftp://10.0.0.5:5050/", False),
    ("", False), (None, False),
])
def test_scheme_host_and_port_decide(hosts, url, known):
    for server in (A, B):
        server_login.add(server)
    assert server_login.token_for(url) == ("everyone" if known else "")


def test_servers_of_a_saved_session_are_known_too(hosts):
    """Only servers from the Add dialog and an old text file were."""
    manager = ServerManager()
    manager.register_server("a", A + "/", 0)
    server_login.add(A, token="own")
    manager.initialize_from_server_interfaces([{"address": A, "tg_id": 0},
                                               {"address": B, "tg_id": 1}])
    assert server_login.token_for(A) == "own"       # its own one stays
    assert server_login.token_for(B) == "everyone"


class Client:
    """The parts of the main window that add and remove servers."""
    add_server_interface = menu_actions.TrafficGenClientMenuAction.add_server_interface
    remove_selected_server = menu_actions.TrafficGenClientMenuAction.remove_selected_server
    readd_servers = menu_actions.TrafficGenClientMenuAction.readd_servers
    _servers_not_shown = menu_actions.TrafficGenClientMenuAction._servers_not_shown
    _tg_id_for = menu_actions.TrafficGenClientMenuAction._tg_id_for

    def __init__(self, monkeypatch, *addresses):
        self.server_interfaces = [{"tg_id": i, "address": a, "online": True}
                                  for i, a in enumerate(addresses)]
        self.server_manager = ServerManager()
        self.server_manager.initialize_from_server_interfaces(self.server_interfaces)
        self.removed_servers, self.removed_interfaces = set(), set()
        self.selected_servers, self.said, self.asked_again = [], [], []
        self.server_tree = SimpleNamespace(
            selectedItems=lambda: self.selected, indexOfTopLevelItem=lambda _i: 0,
            takeTopLevelItem=lambda _i: None)
        box = menu_actions.QMessageBox
        monkeypatch.setattr(box, "question", lambda *a, **k: box.Yes)
        monkeypatch.setattr(box, "information",
                            lambda _w, title, text, *a: self.said.append((title, text)))

    def save_server_interfaces(self):
        pass

    update_server_tree = save_session = save_server_interfaces

    def _check_dpdk_and_suggest_setup(self, _url):
        pass

    def retry_server_connection(self, server):
        self.asked_again.append((server["address"], server_login.token_for(server["address"])))

    def remove(self, address):
        tg = [s["tg_id"] for s in self.server_interfaces if s["address"] == address][0]
        self.selected = [SimpleNamespace(parent=lambda: None,
                                         text=lambda column: (f"TG {tg}", address)[column])]
        self.remove_selected_server()

    def add_again(self, address):
        item = SimpleNamespace(checkState=lambda: menu_actions.Qt.Checked, text=lambda: address)
        self.readd_servers(SimpleNamespace(count=lambda: 1, item=lambda _i: item),
                           SimpleNamespace(accept=lambda: None))

    def add(self, monkeypatch, *entries):
        import widgets.add_tgen_dialog as window
        signal = SimpleNamespace(connect=lambda _f: None)
        monkeypatch.setattr(window, "AddTGenDialog", lambda _parent: SimpleNamespace(
            server_rebooted=signal, exec_=lambda: 1, chosen_connections=list(entries)))
        monkeypatch.setattr(self, "_on_server_rebooted", None, raising=False)
        self.add_server_interface()


def test_a_removed_server_gets_nothing_any_more(hosts, monkeypatch):
    client = Client(monkeypatch, A, B)
    client.remove(A)
    assert (server_login.token_for(A), server_login.token_for(B)) == ("", "everyone")
    client.server_manager.initialize_from_server_interfaces([])
    assert server_login.token_for(B) == ""


@pytest.mark.parametrize("gone, stays", [
    ("http://localhost:5050", "http://localhost:5051"),
    ("http://[2001:db8::1]:5050", "http://[2001:db8::2]:5050"),
])
def test_removing_a_server_leaves_the_others_on_its_host_alone(hosts, monkeypatch, gone, stays):
    """The server that lost its token was the last one with this host name."""
    server_login.add(gone, token="one")
    server_login.add(stays, token="two")
    client = Client(monkeypatch, gone, stays)
    client.remove(gone)
    assert (server_login.token_for(gone), server_login.token_for(stays)) == ("", "two")
    client.server_manager.initialize_from_server_interfaces(client.server_interfaces)
    assert (server_login.token_for(gone), server_login.token_for(stays)) == ("", "two")


def test_a_server_that_is_in_the_list_twice_keeps_its_token(hosts, monkeypatch):
    client = Client(monkeypatch, "http://LAB1:5050", "http://lab1:5050")
    client.remove("http://LAB1:5050")
    assert server_login.token_for("http://lab1:5050") == "everyone"
    client.server_manager.initialize_from_server_interfaces(client.server_interfaces)
    assert server_login.token_for("http://lab1:5050") == "everyone"


def test_a_server_that_is_added_again_has_its_token_back(hosts, monkeypatch):
    server_login.add(A, token="own")
    client = Client(monkeypatch, A)
    client.remove(A)
    assert server_login.token_for(A) == ""
    client.add_again(A)
    assert server_login.token_for(A) == "own"


def test_a_token_for_a_server_in_the_list_is_taken_over(hosts, monkeypatch):
    """Tokens are not saved: after a start of the client the servers are in
    the list without them, and Add Server said "skipped"."""
    client = Client(monkeypatch, A, B)
    client.add(monkeypatch, {"url": A, "auth_token": "typed"}, {"url": B, "auth_token": ""})
    assert server_login.token_for(A) == "typed"
    assert client.asked_again == [(A, "typed")]
    (title, text), (other, skipped) = client.said
    assert title == "Login updated" and A in text and "typed" not in text
    assert other == "Already connected" and B in skipped and A not in skipped


WINDOW = """
from utils import server_login
import widgets.add_tgen_dialog as window
window.record_connection = lambda *a, **k: None
said = []
window.QMessageBox.warning = lambda _w, title, text, *a: said.append(text)
dlg = window.AddTGenDialog()
def fill(token):
    dlg.address_in.setText('10.0.0.5')
    dlg.auth_in.setText(token)
"""


def test_the_second_entry_of_a_server_brings_its_token():
    run_window(WINDOW + """
fill(''); dlg._add_to_tree_only()
fill('typed'); dlg._do_connect()
(entry,) = dlg.chosen_connections
assert entry['auth_token'] == 'typed' and entry['connect_now'] is True, entry
fill(''); dlg._add_to_tree_only()
(entry,) = dlg.chosen_connections
assert entry['auth_token'] == 'typed' and entry['connect_now'] is True, entry
""")


HISTORY = WINDOW + """
from PyQt5.QtCore import QItemSelectionModel as Pick
from PyQt5.QtTest import QTest
dlg._entries = [{'address': a, 'port': 5050, 'scheme': 'http'}
                for a in ('10.0.0.5', '10.0.0.6')]
dlg._populate_history_table()
def pick(row, how=Pick.ClearAndSelect):
    dlg.table.selectionModel().select(dlg.table.model().index(row, 0), how | Pick.Rows)
def result():
    return [(c['address'], c['auth_token'], c['connect_now']) for c in dlg.chosen_connections]
"""


@pytest.mark.parametrize("steps, connected", [
    ("pick(0); dlg.auth_in.setText('tokA')", [("10.0.0.5", "tokA", True)]),
    ("pick(0); dlg.auth_in.setText('tokA'); pick(1, Pick.Select)",
     [("10.0.0.5", "tokA", True), ("10.0.0.6", "", True)]),
    ("fill('tokA'); dlg._add_to_tree_only(); dlg._populate_history_table(); pick(0)",
     [("10.0.0.5", "tokA", True)]),
])
def test_connect_selected_takes_the_token_and_the_server_of_the_form(steps, connected):
    """The token was dropped without a word, and a server that was added to the
    list just before was not connected."""
    run_window(HISTORY.replace("dlg._entries =", "ROWS = dlg._entries =") + f"""
window._load_history = lambda: ROWS
{steps}
dlg.connect_selected_btn.click()
assert result() == {connected!r}, result()
assert said == []
""")


def test_connect_selected_refuses_a_token_with_a_line_break():
    run_window(HISTORY + r"""
pick(0); dlg.auth_in.setText('abc12\ndef34'); dlg.connect_selected_btn.click()
assert result() == [] and 'line break' in said[0]
""")


@pytest.mark.parametrize("steps, connected", [
    ("pick(0); dlg.auth_in.setText('tokA'); pick(1)", ("10.0.0.6", "", True)),
    ("pick(1); dlg.auth_in.setText('tokB'); pick(0); pick(1)", ("10.0.0.6", "", True)),
    ("pick(1); dlg.auth_in.setText('tokB')", ("10.0.0.6", "tokB", True)),
    ("dlg.auth_in.setText('tokB'); pick(1)", ("10.0.0.6", "tokB", True)),
])
def test_a_typed_token_does_not_go_to_another_row(steps, connected):
    """A double click selects the row and connects to it."""
    run_window(HISTORY + f"""
{steps}
dlg._on_row_double_clicked(None)
assert result() == [{connected!r}], result()
""")


def test_the_windows_refuse_a_token_with_a_line_break():
    run_window(WINDOW + r"""
fill('abc12\ndef34'); dlg._do_connect()
assert dlg.chosen_connections == []
assert 'line break' in said[0] and 'abc12' not in said[0] and 'def34' not in said[0]
fill('my lab secret'); dlg._do_connect()
assert dlg.chosen_connections[0]['auth_token'] == 'my lab secret'

isd.QMessageBox.warning = window.QMessageBox.warning
isd.WheelUploadWorker = None
up = open_window()
up.up_wheel.setText(sys.executable)
up.up_token.setText('abc12\ndef34')
up._start_upgrade()
assert 'line break' in said[-1] and len(said) == 2, said
""")


@pytest.mark.parametrize("way", WAYS)
def test_a_token_with_a_line_break_reaches_no_log(hosts, way, monkeypatch):
    """`requests` refuses such a header, and its error text has all of it."""
    server_login.add(hosts[0].url, token="tok-one\ntok-two")
    monkeypatch.setenv("NETGEN_AUTH_TOKEN", "tok-one\ntok-two")
    WAYS[way](hosts[0].url)
    requests.get(hosts[0].url, headers={"Authorization": "Bearer tok-one\ntok-two"}, timeout=5)
    assert hosts[0].seen == [None, None]


def test_the_common_token_with_a_line_break_is_reported_once(hosts, monkeypatch, caplog):
    monkeypatch.setenv("NETGEN_AUTH_TOKEN", "tok-one\ntok-two")
    monkeypatch.setattr(requests.Session, "prepare_request", lambda *_: None)
    with caplog.at_level(logging.WARNING):
        server_login.install()
        server_login.install()
    (record,) = caplog.records
    assert "NETGEN_AUTH_TOKEN" in record.getMessage() and "tok-" not in record.getMessage()


# ---- the window for an upgrade ----


def test_the_upgrade_sends_the_token_of_its_window(hosts, tmp_path):
    from widgets.install_server_dialog import WheelUploadWorker
    server_login.add(hosts[0].url, token="viewer")
    wheel = tmp_path / "x-1-py3-none-any.whl"
    wheel.write_bytes(b"x")
    for typed in ("everyone", ""):
        requests.post(hosts[0].url, auth=WheelUploadWorker(hosts[0].url, str(wheel), typed)._auth,
                      timeout=5)
    assert hosts[0].seen == ["Bearer everyone", "Bearer viewer"]


def test_the_upgrade_window_offers_the_token_of_the_server():
    run_window("""
from utils import server_login
os.environ['NETGEN_AUTH_TOKEN'] = 'everyone'
server_login.add('http://srv:5050', token='own')
dlg = open_window()
assert dlg.up_token.text() == 'own'
dlg.up_server.setCurrentText('http://other:5050')
assert dlg.up_token.text() == 'everyone'
dlg.up_server.setCurrentText('http://srv:5050')
assert dlg.up_token.text() == 'own'
dlg.hide()
server_login.add('http://srv:5050', token='newer')
dlg.update_defaults('http://srv:5050')
assert dlg.up_token.text() == 'newer'
dlg.up_token.setText('typed')
dlg.up_server.setCurrentText('http://other:5050')
assert dlg.up_token.text() == 'typed'
""")


@pytest.mark.parametrize("worked", [True, False])
def test_the_token_of_an_upgrade_is_not_sent_to_the_next_server(worked):
    """After a failed one the user corrects the address: the token stays."""
    run_window(f"""
from utils import server_login
from PyQt5.QtCore import QObject, pyqtSignal
os.environ.pop('NETGEN_AUTH_TOKEN', None)
server_login.add('http://srvb:5050', token='tokB')
sent = []
class Upload(QObject):
    log_chunk = status = http_endpoint_broken = None
    log_chunk, status = pyqtSignal(str), pyqtSignal(str)
    http_endpoint_broken, finished_ok = pyqtSignal(str), pyqtSignal(bool)
    finished = pyqtSignal()
    def __init__(self, url, wheel, token):
        super().__init__(); sent.append((url, token))
    def start(self): pass
    def isRunning(self): return False
isd.WheelUploadWorker = Upload
isd._keep_thread = lambda w: None
dlg = open_window()
dlg._tell_result = dlg._show_failure_dialog = lambda *a: None
dlg.up_wheel.setText(sys.executable)
def upgrade(url):
    dlg.up_server.setCurrentText(url); dlg._start_upgrade()
    dlg._worker.finished_ok.emit({worked})
dlg.up_server.setCurrentText('http://srva:5050')
dlg.up_token.setText('tokA')
upgrade('http://srva:5050')
upgrade('http://SRVA:5050/')
upgrade('http://srvb:5050')
assert [t for _u, t in sent] == ['tokA', 'tokA', {'tokB' if worked else 'tokA'!r}], sent
if {worked}:
    upgrade('http://srvc:5050')
    assert sent[-1][1] == '', sent
""")
