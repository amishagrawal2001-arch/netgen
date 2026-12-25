"""A card that DPDK has stays in the lists of the server under the name it
had in Linux, and a client can be told what a reboot would end."""
import sys

import pytest

from tests.admin_console_host import saved_binds, server  # noqa: F401
from tests.test_admin_console_answers import report  # noqa: F401

CARD, MGMT = "0000:2b:00.0", "0000:01:00.0"
CALLER = {"REMOTE_ADDR": "10.9.9.9"}


def post(server, path, **body):
    r = server.client.post(path, json=body, environ_base=CALLER)
    return r.status_code, r.get_json()


def noted_name(server, pci=CARD):
    return (server.srv._load_bind_history().get(pci) or {}).get("name")


def ports(server, monkeypatch):
    """/api/interfaces, on a computer without Docker."""
    monkeypatch.setitem(sys.modules, "docker", None)
    rows = server.client.get("/api/interfaces").get_json()
    return {row["name"]: row for row in rows}


def cards(server):
    rows = server.client.get("/api/dpdk/interfaces").get_json()["interfaces"]
    return {row["pci"]: row for row in rows}


# ---- the name of the card ----

def test_a_bind_notes_the_name_in_both_records(server):
    assert post(server, "/api/dpdk/bind", interface="ens2f0")[0] == 200
    assert [b["iface_name"] for b in saved_binds(server)] == ["ens2f0"]
    assert noted_name(server) == "ens2f0"


def given_back_to(server):
    """The driver that unbind asks for."""
    assert post(server, "/api/dpdk/unbind", pci=CARD)[0] == 200
    command = server.host.ran("unbind")[-1]
    return command[command.index("--kernel-driver") + 1]


def test_another_card_at_the_same_address_is_noted_anew(server):
    """The driver of the card before it was kept for ever: Unbind gave it to
    the new card, which then had none."""
    server.srv._save_bind_history({CARD: {"name": "old0",
                                          "kernel_driver": "i40e"}})
    assert post(server, "/api/dpdk/bind", pci=CARD)[0] == 200
    row = server.srv._load_bind_history()[CARD]
    assert (row["name"], row["kernel_driver"]) == ("ens2f0", "ice")
    assert saved_binds(server)[0]["original_driver"] == "ice"
    assert given_back_to(server) == "ice"


def test_a_second_bind_keeps_the_driver_from_before(server):
    post(server, "/api/dpdk/bind", interface="ens2f0")
    server.host.bind_to_dpdk("ens2f0", CARD)
    assert post(server, "/api/dpdk/bind", pci=CARD, interface="ens2f0")[0] == 200
    assert given_back_to(server) == "ice"


def without_a_driver(server):
    """Linux has no name for the card then, and the lists say so."""
    server.host.give(CARD, "")
    row = cards(server)[CARD]
    assert row["status"] == "unbound" and "(no interface)" in row["name"]
    assert row["former_name"] == "ens2f0"
    return row


def is_a_port_by_its_name(server, monkeypatch):
    assert noted_name(server) == "ens2f0"
    assert [(b["iface_name"], b["original_driver"])
            for b in saved_binds(server)] == [("ens2f0", "ice")]
    assert cards(server)[CARD]["former_name"] == "ens2f0"
    return [name for name, row in ports(server, monkeypatch).items()
            if row.get("dpdk")] == ["ens2f0"]


@pytest.mark.parametrize("sent", ["listed", "address", "nothing"])
def test_the_name_outlives_an_unbind_that_leaves_no_driver(
        server, monkeypatch, sent):
    post(server, "/api/dpdk/bind", interface="ens2f0")
    server.host.bind_to_dpdk("ens2f0", CARD)
    server.host.answer(server.script, "unbind",
                       out="[!] A server reboot is needed")
    assert post(server, "/api/dpdk/unbind", pci=CARD)[1]["reboot_needed"]
    row = without_a_driver(server)
    # A client that does not know better sends the text of the list.
    name = {"listed": row["name"], "address": CARD, "nothing": None}[sent]
    assert post(server, "/api/dpdk/bind", interface=name, pci=CARD)[0] == 200
    assert is_a_port_by_its_name(server, monkeypatch)


def test_the_name_outlives_a_bind_that_fails(server, monkeypatch):
    server.host.answer(server.script, "bind", code=1, out="[✗] no")
    assert post(server, "/api/dpdk/bind", interface="ens2f0")[0] == 500
    server.host.bind_to_dpdk("ens2f0", CARD)    # its name is gone
    row = without_a_driver(server)
    server.host.answer(server.script, "bind", out="done")
    assert post(server, "/api/dpdk/bind", interface=row["name"], pci=CARD)[0] == 200
    assert is_a_port_by_its_name(server, monkeypatch)


def test_a_text_in_an_older_record_is_no_port(server, monkeypatch):
    text = f"{CARD} (no interface)"
    server.srv._save_bind_history({CARD: {"name": text}})
    server.srv._dpdk_persist_bind(CARD, "vfio-pci", text)
    server.host.bind_to_dpdk("ens2f0", CARD)
    assert not [r for r in ports(server, monkeypatch).values()
                if r.get("dpdk")]
    assert cards(server)[CARD]["former_name"] == ""


# ---- the lists ----

def test_a_card_that_dpdk_has_stays_in_the_list_of_ports(server, monkeypatch):
    assert "ens2f0" not in ports(server, monkeypatch)
    post(server, "/api/dpdk/bind", interface="ens2f0")
    server.host.bind_to_dpdk("ens2f0", CARD)
    row = ports(server, monkeypatch)["ens2f0"]
    assert (row["status"], row["dpdk"], row["pci"]) == ("DPDK", True, CARD)
    # The other ports have the same fields, so no reader misses one.
    other = next(r for r in ports(server, monkeypatch).values()
                 if not r.get("dpdk"))
    assert set(other) <= set(row)


def test_only_a_card_with_a_known_name_is_a_port(server, monkeypatch):
    server.host.bind_to_dpdk("ens2f0", CARD)        # not by this server
    server.host.pci_device("0000:c1:00.0", "vfio-pci")
    (server.host.pci / "0000:c1:00.0" / "class").write_text("0x010802\n")
    server.srv._save_bind_history({"0000:c1:00.0": {"name": "disk0"}})
    assert not [r for r in ports(server, monkeypatch).values()
                if r.get("dpdk")]


def test_the_list_of_cards_has_the_former_name_and_the_addresses(
        server, monkeypatch):
    import socket
    from types import SimpleNamespace as Address
    monkeypatch.setattr(server.srv.psutil, "net_if_addrs", lambda: {
        "eno1": [Address(family=socket.AF_INET, address="10.0.0.5"),
                 Address(family=socket.AF_INET6, address="fe80::1%eno1"),
                 Address(family=socket.AF_INET6, address="2001:db8::5")]})
    post(server, "/api/dpdk/bind", interface="ens2f0")
    server.host.bind_to_dpdk("ens2f0", CARD)
    found = cards(server)
    assert found[CARD]["former_name"] == "ens2f0"
    assert found[CARD]["ipv4"] == []
    assert found[MGMT]["former_name"] == ""
    assert found[MGMT]["ipv4"] == ["10.0.0.5"]
    assert found[MGMT]["ipv6"] == ["2001:db8::5"]


def test_the_report_lists_such_a_card_once(server, report):  # noqa: F811
    report["/api/interfaces"].append({"name": "ens9", "status": "DPDK",
                                      "dpdk": True, "ip_addresses": []})
    html = server.client.get("/api/admin/report.html").get_data(as_text=True)
    assert "10.0.0.6" in html and "ens9" not in html


# ---- a reboot that is asked about ----

@pytest.mark.parametrize("body, code", [
    ({}, 200),                      # an older client can not send force
    ({"ask": True}, 409),
    ({"ask": True, "force": True}, 200),
])
def test_a_client_that_asks_is_told_what_a_reboot_ends(server, body, code):
    server.streams.rows = [{"stream_id": "a"}]
    status, answer = post(server, "/api/system/reboot", delay_s=1, **body)
    assert status == code, answer
    assert bool(server.host.commands) == (code == 200)
    if code == 409:
        assert answer["code"] == "STREAMS_RUNNING" and answer["can_force"]
        assert (answer["streams"], answer["devices"]) == (1, 0)


def test_nothing_is_in_the_way_of_a_server_where_nothing_runs(server):
    assert post(server, "/api/system/reboot", ask=True)[0] == 200
