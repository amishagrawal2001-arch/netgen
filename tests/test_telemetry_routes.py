"""/api/telemetry/* and /metrics of the real server: who may do what, and what
an error looks like. How the collector works is in test_telemetry.py."""
import gzip
import json

import pytest

from tests.admin_console_host import PAGE  # sets the database before the server's import
from tests.test_admin_console_login import (  # noqa: F401
    ADMIN, OPERATOR, VIEWER, locked, server,
)
from tests.test_telemetry import PASSWORD, SWITCH, server as collector  # noqa: F401

import run_tgen_server as srv  # noqa: E402
from utils import telemetry, telemetry_metrics  # noqa: E402


@pytest.fixture
def client():
    return srv.app.test_client()


def test_add_look_stop_and_remove(collector, client):  # noqa: F811
    made = client.post("/api/telemetry/switches", json=SWITCH, headers=PAGE)
    assert made.status_code == 200 and PASSWORD not in made.get_data(as_text=True)
    path = f"/api/telemetry/switches/{made.get_json()['id']}"
    stopped = client.put(path, json={"started": False}, headers=PAGE).get_json()
    assert stopped["started"] is False and stopped["name"] == "switch-a"
    said = client.get("/api/telemetry/status", headers=PAGE)
    assert PASSWORD not in said.get_data(as_text=True)
    assert said.get_json()["switches"][0]["label"] == "Stopped"
    assert client.delete(path, headers=PAGE).status_code == 200
    gone = client.delete(path, headers=PAGE)
    assert gone.status_code == 404 and "not in the list any more" in gone.get_json()["error"]


def test_a_device_that_was_found_is_taken_out_of_the_list(collector, client):  # noqa: F811
    said = client.put("/api/telemetry/found", headers=PAGE,
                      json={"found": [{"key": "mgmt-1", "hidden": True}]})
    assert said.get_json() == {"found": {"mgmt-1": {"hidden": True}}}
    assert client.get("/api/telemetry/status", headers=PAGE).get_json()["found"] == \
        said.get_json()["found"]


def test_the_password_is_not_in_the_list_of_changes(collector, client, monkeypatch):  # noqa: F811
    told = []
    import server.telemetry_routes as routes
    monkeypatch.setattr(routes, "_audit", lambda *a, **k: told.append((a, k)))
    made = client.post("/api/telemetry/switches", json=SWITCH, headers=PAGE).get_json()
    client.put(f"/api/telemetry/switches/{made['id']}", json={"password": "n3w"}, headers=PAGE)
    assert [a[0] for a, _k in told] == ["telemetry_add_switch", "telemetry_edit_switch"]
    assert PASSWORD not in repr(told) and "n3w" not in repr(told)


def test_a_telemetry_server_elsewhere(collector, client, monkeypatch):  # noqa: F811
    told = []
    import server.telemetry_routes as routes
    monkeypatch.setattr(routes, "_audit", lambda *a, **k: told.append(a))
    made = client.post("/api/telemetry/destinations", headers=PAGE, json={
        "name": "central", "address": "metrics.example:9090", "login": "token", "secret": PASSWORD})
    assert made.status_code == 200 and made.get_json()["has_secret"]
    path = f"/api/telemetry/destinations/{made.get_json()['id']}"
    assert made.get_json()["started"] is False
    assert client.put(path, json={"started": True}, headers=PAGE).get_json()["started"]
    said = client.get("/api/telemetry/status", headers=PAGE)
    assert said.get_json()["destinations"][0]["label"] == "Connecting"
    moved = client.put(path, json={"address": "elsewhere.example"}, headers=PAGE)
    assert moved.status_code == 400 and "again" in moved.get_json()["error"]
    assert client.delete(path, headers=PAGE).status_code == 200
    assert [t[0] for t in told] == ["telemetry_add_destination", "telemetry_edit_destination",
                                    "telemetry_remove_destination"]
    for text in (made.get_data(as_text=True), said.get_data(as_text=True), repr(told)):
        assert PASSWORD not in text and json.dumps(PASSWORD)[1:-1] not in text


@pytest.mark.parametrize("method, path, body, code, word", [
    ("post", "/api/telemetry/switches", {"name": ""}, 400, "Give the switch a name"),
    ("post", "/api/telemetry/switches", None, 400, "no settings"),
    ("post", "/api/telemetry/storage", {"days": 0, "gb": 1}, 400, "1 to 3650 days"),
    ("post", "/api/telemetry/run", {"do": "delete_data"}, 400, "There is no 'delete_data'"),
    ("put", "/api/telemetry/servers", {"servers": "x"}, 400, "no list of servers"),
    ("put", "/api/telemetry/switches/nope", {"started": True}, 404, "not in the list"),
    ("get", "/api/telemetry/switches/nope/values", None, 404, "not in the list"),
    ("get", "/api/telemetry/switches/nope/history?names=switch_port_up", None, 404, "not in the list"),
    ("get", "/api/telemetry/switches/nope/history?where={", None, 400, "where has to be JSON"),
    ("post", "/api/telemetry/destinations", {"name": "x"}, 400, "address of the telemetry server"),
    ("put", "/api/telemetry/found", {"found": "x"}, 400, "no list of devices"),
    ("put", "/api/telemetry/found", {"found": [{"key": "collector", "hidden": True}]}, 400,
     "Stop the telemetry server first"),
    ("post", "/api/telemetry/destinations/test", {"address": "ftp://x"}, 400, "not an address"),
    ("get", "/api/telemetry/switches/nope/check", None, 404, "This switch is not in the list"),
    ("post", "/api/telemetry/switches/nope/check", {"streams": []}, 404, "This switch is not in"),
    ("post", "/api/telemetry/switches/nope/watches", {"neighbor": "192.0.2.9"}, 404, "This switch"),
    ("get", "/api/telemetry/watches/nope", None, 404, "This test is not in the list"),
    ("post", "/api/telemetry/watches/nope/result", {}, 404, "This test is not in the list"),
    ("post", "/api/telemetry/sessions/break", {"device_id": "nope"}, 404, "This device is not in"),
    ("put", "/api/telemetry/destinations/nope", {}, 404, "This telemetry server is not in the list"),
    ("post", "/api/telemetry/report", {"streams": []}, 400, "names no stream"),
])
def test_an_error_is_a_sentence(collector, client, method, path, body, code, word):  # noqa: F811
    said = getattr(client, method)(path, json=body, headers=PAGE)
    assert said.status_code == code and word in said.get_json()["error"]


def test_many_values_are_packed(collector, client, monkeypatch):  # noqa: F811
    asked, many = [], {"series": [{"points": [[n, 1.5] for n in range(5000)]}]}
    monkeypatch.setattr(telemetry, "history", lambda *a: asked.append(a) or many)
    monkeypatch.setattr(telemetry, "values", lambda *a: many)
    for path in ("values", "history?names=switch_port_up,&where={\"port\":\"e1\"}&minutes=5&points=9"):
        path = f"/api/telemetry/switches/s1/{path}"
        plain = client.get(path, headers=PAGE)
        packed = client.get(path, headers={**PAGE, "Accept-Encoding": "gzip, deflate"})
        assert plain.get_json() == many and packed.headers["Content-Encoding"] == "gzip"
        assert json.loads(gzip.decompress(packed.data)) == many and len(packed.data) < len(plain.data) / 3
    assert [(a[0], a[1], list(a[2]), a[3], a[4]) for a in asked[:1]] == [
        ("s1", "5", ["switch_port_up"], {"port": "e1"}, "9")]


def test_the_login_for_other_clients(collector, client):  # noqa: F811
    one = client.get("/api/telemetry/login", headers=PAGE).get_json()
    assert one == {"user": "netgen", "password": telemetry.settings()["password"],
                   "port": telemetry.settings()["port"]}
    two = client.post("/api/telemetry/login/new", json={}, headers=PAGE).get_json()
    assert two["password"] not in ("", one["password"])


def test_nothing_is_there_before_the_install(client, tmp_path, monkeypatch):
    monkeypatch.setattr(telemetry, "ROOT", str(tmp_path))
    assert client.get("/api/telemetry/status", headers=PAGE).get_json()["installed"] is False
    assert client.get("/api/telemetry/choices", headers=PAGE).get_json()["kinds"]
    for path in ("/api/telemetry/login",):
        said = client.get(path, headers=PAGE)
        assert said.status_code == 400 and "not installed" in said.get_json()["error"]


def test_neighbors_come_with_the_usual_port(client, monkeypatch):
    import server.telemetry_routes as routes
    monkeypatch.setattr(routes, "_neighbors", lambda: {"ens5": [
        {"sys_name": "switch-a", "sys_descr": "Arista Networks EOS", "mgmt_ips": ["192.0.2.1"]},
        {"sys_name": "switch-b", "sys_descr": None}]})
    said = client.get("/api/telemetry/neighbors", headers=PAGE).get_json()["ports"]["ens5"]
    assert [n["gnmi_port"] for n in said] == [6030, 32767]


def test_the_tests_of_a_day(client, monkeypatch):
    import server.telemetry_routes as routes
    monkeypatch.setattr(routes, "_neighbors", lambda: {"ens5": [{"sys_name": "switch-a"}]})
    # Other tests load the server a second time, and the calls then have its streams.
    monkeypatch.setattr(routes, "_streams", srv._streams_of_a_day)
    srv.stream_db.register_stream("tele-1", "storage", "ens5", rx_interface="ens6",
                                  flow_tracking_enabled=True,
                                  stream_config={"protocol_selection": {"frame_size": "900"}})
    srv.stream_db.set_last_counts("tele-1", 1000, 990)
    try:
        said = client.get("/api/telemetry/tests", headers=PAGE).get_json()
    finally:
        srv.stream_db.delete_stream("tele-1")
    (one,) = [t for t in said["tests"] if t["id"] == "tele-1"]
    assert (one["sent"], one["received"], one["to_port"]) == (1000, 990, "ens6")
    assert one["ended_ago"] is not None and one["ended_ago"] <= one["began_ago"] < 30
    assert one["settings"] == {"protocol_selection.frame_size": "900"}
    assert said["neighbors"]["ens5"][0]["sys_name"] == "switch-a"


# ─── /metrics ────────────────────────────────────────────────────────────────

def bearer(token):
    return {**PAGE, "Authorization": f"Bearer {token}"}


def test_the_token_for_metrics_opens_only_metrics(collector, locked):  # noqa: F811
    client, token = locked.client, telemetry.metrics_token()
    for wrong in (PAGE, bearer("x"), bearer(token + "x")):
        assert client.get("/metrics", headers=wrong).status_code == 401
    for good in (bearer(token), bearer(VIEWER)):
        said = client.get("/metrics", headers=good)
        assert said.status_code == 200 and "netgen_info{" in said.get_data(as_text=True)
    for path in ("/api/telemetry/status", "/api/telemetry/login", "/api/streams/stats"):
        assert client.get(path, headers=bearer(token)).status_code == 401, path


@pytest.mark.parametrize("method, path, lowest", [
    ("get", "/api/telemetry/status", "viewer"),
    ("get", "/api/telemetry/login", "operator"),
    ("get", "/api/telemetry/metrics_token", "operator"),
    ("post", "/api/telemetry/switches", "operator"),
    ("post", "/api/telemetry/switches/test", "operator"),
    ("get", "/api/telemetry/switches/test/abc", "operator"),
    ("post", "/api/telemetry/destinations", "operator"),
    ("put", "/api/telemetry/found", "operator"),
    ("post", "/api/telemetry/destinations/test", "operator"),
    ("post", "/api/telemetry/login/new", "admin"),
    ("post", "/api/telemetry/run", "operator"),
    ("post", "/api/telemetry/delete_data", "admin"),
    ("post", "/api/telemetry/storage", "admin"),
    ("put", "/api/telemetry/files/x", "admin"),
    ("get", "/api/telemetry/switches/x/check", "viewer"),
    ("post", "/api/telemetry/switches/x/check", "viewer"),
    ("get", "/api/telemetry/clock", "viewer"),
    ("get", "/api/telemetry/sessions", "viewer"),
    ("post", "/api/telemetry/sessions/break", "operator"),
    ("post", "/api/telemetry/switches/x/watches", "operator"),
    ("get", "/api/telemetry/watches/x", "viewer"),
    ("delete", "/api/telemetry/watches/x", "operator"),
    ("post", "/api/telemetry/watches/x/result", "operator"),
])
def test_who_may_do_what(collector, locked, method, path, lowest):  # noqa: F811
    order = ("viewer", "operator", "admin")
    for role, token in zip(order, (VIEWER, OPERATOR, ADMIN)):
        code = getattr(locked.client, method)(
            path, json=None if method == "get" else {}, headers=bearer(token)).status_code
        assert (code == 403) == (order.index(role) < order.index(lowest)), (role, code)


def test_a_page_that_prometheus_can_read():
    streams = [
        {"stream_id": "1", "stream_name": 'a "b"\\c\n', "interface": "ens5",
         "rx_interface": "ens5 on TG 1", "tx_count": 1000, "rx_count": 990, "status": "Running",
         "frame_size": 1500, "started_at": "2026-12-30T04:00:00+00:00",
         "flow_tracking_enabled": True},
        {"stream_id": "2", "stream_name": "r", "interface": "ens5", "tx_count": 5, "rx_count": 5,
         "engine": "rdma", "status": "Stopped"},
        {"stream_id": "3", "stream_name": "n", "interface": "ens5", "tx_count": 7, "rx_count": 0,
         "status": "Stopped"},
    ]
    ports = [{"name": "ens5", "status": "up", "speed": 400000, "tx": 5, "rx": 6},
             {"name": "lo"}, {"name": "ens5", "status": "up"}]

    def broken():
        raise RuntimeError("the database is locked")
    told = []
    page = telemetry_metrics.page(
        "tgen-a", "1.2.3", lambda: streams, lambda: ports,
        lambda: {"ens5": [{"sys_name": "switch-a", "port_id": "531", "port_descr": "up"}]},
        broken, told.append)
    assert page.endswith("\n") and "database is locked" in told[0]
    lines = page.splitlines()
    assert 'netgen_stream_lost_packets{server="tgen-a",stream="a \\"b\\"\\\\c\\n",stream_id="1",' \
        'port="ens5",rx_port="ens5 on TG 1"} 10' in lines
    assert not any("lost_packets{" in x and 'stream="n"' in x for x in lines)
    assert any(x.startswith("netgen_stream_sent_messages_total{") and x.endswith(" 5")
               for x in lines)
    assert any(x.startswith("netgen_port_speed_bits_per_second{") and x.endswith(" 400000000000")
               for x in lines)
    series = [x.rpartition(" ")[0] for x in lines if not x.startswith("#")]
    assert len(series) == len(set(series))
    json.dumps(series)
