"""The MTU of a port can be set in the client: "choose a larger MTU" was all it said."""
import types

import pytest

server = pytest.importorskip("run_tgen_server")
pytest.importorskip("PyQt5")
from traffic_client import port_mtu  # noqa: E402


@pytest.fixture
def port(monkeypatch, tmp_path):
    """A card that takes 68 to 9978, as Linux shows it"""
    card = types.SimpleNamespace(mtu=1500, asked=[], kept=[], management=None)
    real_open, real_isdir = open, server.os.path.isdir

    def fake_open(path, *a, **k):
        if str(path) == "/sys/class/net/ens1f0/mtu":
            file = tmp_path / "mtu"
            file.write_text(f"{card.mtu}\n")
            return real_open(file)
        return real_open(path, *a, **k)

    def run(cmd, **_k):
        card.asked.append(cmd)
        mtu = int(cmd[-1])
        if not 68 <= mtu <= 9978:
            return types.SimpleNamespace(returncode=2, stdout="", stderr="Error: mtu greater than device maximum.\n")
        card.mtu = mtu
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr("builtins.open", fake_open)
    monkeypatch.setattr(server.os.path, "isdir", lambda p: p == "/sys/class/net/ens1f0" or real_isdir(p))
    monkeypatch.setattr(server.subprocess, "run", run)
    monkeypatch.setattr(server.host_state, "mtu_limits", lambda name: (68, 9978))
    monkeypatch.setattr(server, "_management_card_refusal", lambda action, name: card.management)
    monkeypatch.setattr(server.host_state, "user_chose_mtu", lambda *what: card.kept.append(what))
    client = server.app.test_client()
    card.set = lambda mtu, name="ens1f0": client.post(f"/api/interfaces/{name}/mtu", json={"mtu": mtu})
    return card


def test_the_server_sets_it(port):
    answer = port.set(9000)
    assert (answer.status_code, answer.get_json()["mtu"], answer.get_json()["before"]) == (200, 9000, 1500)
    assert port.asked == [["ip", "link", "set", "dev", "ens1f0", "mtu", "9000"]]
    assert port.kept == [("ens1f0", 9000)]


@pytest.mark.parametrize("mtu, name, code, says", [
    (12000, "ens1f0", 400, "ens1f0 can't have an MTU of 12000: it takes 68 to 9978. It stays at 1500."),
    ("big", "ens1f0", 400, "has to be a number"), (None, "ens1f0", 400, "has to be a number"),
    (9000, "ens9", 400, "ens9 is no port of this server")])
def test_the_server_says_why_not(port, mtu, name, code, says):
    answer = port.set(mtu, name)
    assert answer.status_code == code and says in answer.get_json()["error"] and port.mtu == 1500 and not port.kept


def test_the_management_card_is_left_alone(port):
    port.management = {"error": "x"}
    assert port.set(9000).status_code == 409 and port.asked == []


@pytest.fixture
def window(monkeypatch):
    said = []
    w = types.SimpleNamespace(
        server_interfaces=[{"address": "http://tg:5050", "interfaces": [{"name": "ens1f0", "mtu": 1500}]}],
        sent=[], said=said, statusBar=lambda: types.SimpleNamespace(showMessage=lambda text, _ms: said.append(text)))
    monkeypatch.setattr(port_mtu.QMessageBox, "warning", lambda _w, _title, text: said.append(text))

    def click(typed, status=200, body=None, ok=True):
        monkeypatch.setattr(port_mtu.QInputDialog, "getInt", lambda _w, _t, _l, value, *_r: (typed or value, ok))
        w._post_off_window = lambda url, payload, timeout: (w.sent.append((url, payload)), types.SimpleNamespace(
            status_code=status, ok=status < 400, json=lambda: body or {}))[1]
        port_mtu.change(w, "http://tg:5050", "ens1f0")
        return said[-1] if said else None
    w.click = click
    return w


def test_the_menu_shows_and_changes_it(window):
    assert port_mtu.menu_text(window, "http://tg:5050", "ens1f0") == "MTU (1500)…"
    assert "MTU of 9000 now" in window.click(9000)
    assert window.sent == [("http://tg:5050/api/interfaces/ens1f0/mtu", {"mtu": 9000})]
    assert port_mtu.menu_text(window, "http://tg:5050", "ens1f0") == "MTU (9000)…"
    assert port_mtu.menu_text(window, "http://other:5050", "ens1f0") == "MTU…"


def test_nothing_is_sent_without_a_change(window):
    assert window.click(None) is None and window.click(9000, ok=False) is None and window.sent == []


def test_a_refusal_and_an_old_server_are_told(window):
    assert window.click(12000, 400, {"error": "it takes 68 to 9978"}) == "it takes 68 to 9978"
    assert "older netgen" in window.click(9000, 404)
    assert window.server_interfaces[0]["interfaces"][0]["mtu"] == 1500
