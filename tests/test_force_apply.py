"""Force Apply puts a device in the place of another one. Only the row of that
one went: its container kept running, with the same address and router-id."""
import pytest

from tests.test_same_vlan_on_two_cards import CARDS, D1, D2, OWN, body, lab, post   # noqa: F401


def apply(lab, device_id, **more):
    return post(lab, "/api/device/apply", body(device_id, interface=CARDS[D1], **more))


@pytest.mark.parametrize("vlan,name", [("30", "vlan30"), ("0", CARDS[D1])])
def test_nothing_of_the_replaced_device_runs_on(lab, vlan, name):
    apply(lab, D1, vlan=vlan)
    refused = lab.srv.app.test_client().post(
        "/api/device/apply", json=body(D2, interface=CARDS[D1], vlan=vlan))
    assert refused.status_code == 409 and refused.get_json()["force_supported"]
    assert set(lab.docker) == {f"ostg-frr-{D1}"}
    apply(lab, D2, vlan=vlan, force=True)
    assert set(lab.docker) == {f"ostg-frr-{D2}"}
    assert lab.db.get_device(D1) is None and f"vrf-{D1}" not in lab.kernel.links
    link = lab.kernel.links[name]
    assert (link["master"], link["addresses"]) == (f"vrf-{D2}", [f"{OWN[D2]}/24"])


def test_the_dhcp_containers_go_too(lab, monkeypatch):
    stopped = []
    monkeypatch.setattr("utils.dhcp._stop_dhcp_container",
                        lambda device_id, mode, remove: stopped.append((device_id, mode, remove)))
    apply(lab, D1)
    apply(lab, D2, force=True)
    assert stopped == [(D1, "client", True), (D1, "server", True)]


def test_without_docker_the_place_is_free_all_the_same(lab, monkeypatch):
    apply(lab, D1)
    monkeypatch.setattr("utils.frr_docker.stop_frr_container", lambda *_a, **_k: False)
    apply(lab, D2, force=True)
    assert lab.db.get_device(D1) is None and lab.db.get_device(D2)
