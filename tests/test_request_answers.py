"""What the server answers to a request that it can't use. 4,900 broken ones to
all routes ended 173 times in a fault or an answer that nobody could read."""
import pytest

import run_tgen_server as server


@pytest.fixture
def client(tmp_path, monkeypatch):
    from utils.device_database import DeviceDatabase
    monkeypatch.setattr(server, "device_db", DeviceDatabase(str(tmp_path / "n.db")))
    return server.app.test_client()


@pytest.mark.parametrize("body", ["[1]", '"text"', "5", "null", "{"])
def test_a_body_that_is_no_object(client, body):
    for path in ("/api/capture/start", "/api/device/apply", "/api/streams/update", "/api/admin/install_dpdk"):
        answer = client.post(path, data=body, content_type="application/json")
        assert answer.status_code == 400 and "JSON object" in answer.json["error"], path


def test_without_a_body_the_route_says_what_it_needs(client):
    answer = client.post("/api/device/bgp/start")
    assert answer.status_code == 400 and "error" in answer.json


@pytest.mark.parametrize("path, body, why", [
    ("/api/device/dhcp/restart", {"device_id": 5}, "device_id must be text"),
    ("/api/device/apply", {"device_id": ["a"]}, "device_id must be text"),
    ("/api/bgp/status/batch", {"device_ids": "abc"}, "device_ids must be a list"),
    ("/api/device/apply", {"device_id": "d", "mac": 5}, "mac must be text"),
    ("/api/device/apply", {"device_id": "d", "protocols": 5}, "protocols must be a list or text"),
    ("/api/device/apply", {"device_id": "d", "vxlan_config": {"tunnels": 5}}, "vxlan_config: tunnels must be a list"),
    ("/api/device/bgp/configure", {"device_id": "d", "bgp_config": 5}, "bgp_config must be an object"),
    ("/api/device/bgp/configure", {"device_id": "d", "bgp_config": {"bgp_keepalive": "3' -c 'end"}}, "must not have a quote"),
    ("/api/l2/stop", {"session_id": 5}, "session_id must be text"),
    ("/api/traffic/start", {"streams": [1]}, "a list of streams for each port"),
    ("/api/traffic/start", {"streams": {"ens1f0": ["x"]}}, "a list of streams for each port")])
def test_a_value_of_another_kind(client, path, body, why):
    answer = client.post(path, json=body)
    assert answer.status_code == 400 and why in answer.json["error"]


@pytest.mark.parametrize("path, body", [
    ("bgp/configure", {"bgp_config": {"bgp_asn": "65001", "bgp_keepalive": "30\nEOF\ntouch /tmp/x"}}),
    ("ospf/configure", {"ospf_config": {"route_pools": {"IPv4": ["p\nEOF"]}}}),
    ("isis/start", {"isis_config": {"hello_interval": "10\r\nEOF"}}), ("dhcp/restart", {"device_name": "a\nb"})])
def test_a_value_can_not_add_lines_to_a_configuration(client, path, body):
    """What came after "EOF" ran as a command in the container of the device."""
    answer = client.post(f"/api/device/{path}", json={"device_id": "d", **body})
    assert answer.status_code == 400 and "line break" in answer.json["error"]


def test_a_start_that_starts_nothing_says_so(client):
    answer = client.post("/api/traffic/start", json={"streams": {"ens1f0": [{"name": "a"}]}})
    assert answer.status_code == 200 and answer.json["started_streams"] == []
    assert answer.json["message"].startswith("No stream was started")


def test_null_and_numbers_mean_what_a_script_expects():
    from utils import request_answers
    data = {"vlan": 10, "mtu": None, "protocols": None, "ipv4_mask": 24, "device_name": None, "force": True,
            "isis_config": None, "bgp_config": {"route_pools": {}, "bgp_asn": 65001}}
    request_answers._tidy(data)
    assert data == {"vlan": "10", "mtu": None, "ipv4_mask": "24", "device_name": None, "force": True,
                    "isis_config": None, "bgp_config": {"route_pools": {}, "bgp_asn": 65001}}
    with server.app.test_request_context("/api/device/remove", method="POST", json={"vlan": 10, "protocols": None}):
        server.app.preprocess_request()
        assert server.request.get_json() == {"vlan": "10"}


def test_why_frr_refused_bgp(monkeypatch):
    """The client got "Failed to configure BGP" and nothing else."""
    from utils import bgp
    monkeypatch.setattr(bgp, "DOCKER_FRR_AVAILABLE", False)
    assert bgp.configure_bgp_for_device("d", {}) is False
    assert "Docker is not available" in bgp.pop_bgp_error() and bgp.pop_bgp_error() == ""
    bgp._note_bgp_error("vtysh reported error markers: line 9:\n% AS specified for local as is the same as the remote as")
    assert bgp.pop_bgp_error().startswith("FRR refused the configuration: % AS specified for local as")


def test_nothing_after_the_end_of_a_script_goes_to_a_container():
    """For what the database has from before, too"""
    from utils import container_exec
    for shell in ("bash", "/bin/sh"):
        for start in ("vtysh << 'EOF'", "cat <<'EOF' > /etc/x"):
            container_exec._refuse_a_second_script([shell, "-c", f"{start}\nconfigure terminal\nend\nEOF\n"])
            with pytest.raises(ValueError, match="line break"):
                container_exec._refuse_a_second_script([shell, "-c", f"{start}\ntimers 30\nEOF\ntouch /tmp/x\nEOF"])
    container_exec._refuse_a_second_script("vtysh -c 'show version'")
    container_exec._refuse_a_second_script(["bash", "-c", "pgrep -f mgmtd"])


def test_a_count_that_no_memory_can_hold():
    """The server made a list of so many addresses, and did not answer."""
    from multithreaded_traffic_gen import check_packets
    stream = {"L3": "IPv4", "L4": "UDP", "frame_size": "128", "protocol_data": {"mac": {
        "mac_destination_mode": "Increment", "mac_destination_address": "02:00:00:00:00:02",
        "mac_destination_step": "1", "mac_destination_count": "9" * 12}}}
    with pytest.raises(ValueError, match="the most is 1,000,000"):
        check_packets(stream)
    stream["protocol_data"]["mac"]["mac_destination_count"] = "65536"
    check_packets(stream)


def test_a_fault_is_told_in_json(client, monkeypatch):
    monkeypatch.setattr(server.packet_captures, "stop", lambda port: 1 / 0)
    answer = client.post("/api/capture/stop", json={"interface": "ens1f0"})
    assert answer.status_code == 500 and "ZeroDivisionError: division by zero" in answer.json["error"]
    answer = client.get("/api/no/such/route")
    assert answer.status_code == 404 and answer.json["ok"] is False
    assert client.get("/no/such/page").mimetype == "text/html"
    assert client.get("/api/capture/start").status_code == 405


@pytest.mark.parametrize("protocol", ["bgp", "ospf"])
def test_route_pools(client, protocol):
    """Those of OSPF could be neither created nor deleted, and a new count left
    the last host as it was."""
    pools = f"/api/{protocol}/pools"
    made = client.post(pools, json={"name": "p1", "subnet": "192.0.2.0/24", "count": 10})
    assert made.status_code == 201, made.json
    of = lambda: {one["name"]: one for one in client.get(pools).json["pools"]}["p1"]
    assert (of()["first_host"], of()["last_host"], of()["count"]) == ("192.0.2.1", "192.0.2.10", 10)
    assert client.put(pools + "/p1", json={"count": 20}).status_code == 200
    assert (of()["last_host"], of()["count"], of()["subnet"]) == ("192.0.2.20", 20, "192.0.2.0/24")
    assert client.put(pools + "/p1", json={"increment_type": "network"}).status_code == 200
    assert of()["last_host"] == "192.0.21.0/24"
    for wrong, why in (({"count": 0}, "1 to 1,000,000"), ({"count": None}, "1 to"), ({"subnet": "x"}, "subnet"),
                       ({"increment_type": "host", "count": 255}, "fewer than 255"), ({"increment_type": 1}, "host or network")):
        answer = client.put(pools + "/p1", json=wrong)
        assert answer.status_code == 400 and why in answer.json["error"], wrong
    assert client.put(pools + "/none", json={"count": 2}).status_code == 404
    assert client.post(pools, json={"subnet": "192.0.2.0/24", "count": 1}).status_code == 400
    assert client.delete(pools + "/p1").status_code == 200 and client.get(pools).json["pools"] == []


def test_the_bgp_neighbours_of_all_devices(client, monkeypatch):
    """The route called a function that does not exist."""
    from utils import frr_docker
    monkeypatch.setattr(frr_docker, "list_all_containers", lambda strict: [
        {"device_id": "d1", "status": "running"}, {"device_id": "d2", "status": "exited"}])
    monkeypatch.setattr(frr_docker, "get_bgp_status_json", lambda device: {
        "raw_v4": {"ipv4Unicast": {"as": 65001, "vrfName": "vrf-d1"}}, "raw_v6": {}, "peers": {
            "192.0.2.2": {"state": "Established", "remoteAs": 65002, "pfxRcd": 7, "family": "ipv4"},
            "2001:db8::2": {"state": "Active", "remoteAs": 65002, "family": "ipv6"}}})
    first, second = client.get("/api/bgp/neighbors").json["neighbors"]
    assert first == {"device": "d1", "neighbor_ip": "192.0.2.2", "neighbor_type": "IPv4", "vrf": "vrf-d1",
                     "local_as": 65001, "remote_as": 65002, "state": "Established", "routes": 7}
    assert (second["neighbor_type"], second["state"], second["local_as"]) == ("IPv6", "Active", None)

    def gone(strict):
        raise OSError("no socket")
    monkeypatch.setattr(frr_docker, "list_all_containers", gone)
    answer = client.get("/api/bgp/neighbors")
    assert answer.status_code == 503 and "Docker does not answer" in answer.json["error"]
