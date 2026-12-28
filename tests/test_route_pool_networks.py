"""16 networks from 198.51.100.0/28 were one: the server added 1 to the address
instead of going to the next network."""
import ipaddress

import pytest

from utils.route_pool_networks import networks_of_pool


@pytest.mark.parametrize("first, second, third", [
    ("198.51.100.0/28", "198.51.100.16/28", "198.51.100.32/28"), ("10.0.0.0/16", "10.1.0.0/16", "10.2.0.0/16"),
    ("10.0.0.0/8", "11.0.0.0/8", "12.0.0.0/8"), ("10.1.254.0/24", "10.1.255.0/24", "10.2.0.0/24"),
    ("192.0.2.1/32", "192.0.2.2/32", "192.0.2.3/32"), ("172.16.0.0/22", "172.16.4.0/22", "172.16.8.0/22"),
    ("2001:db8:aa::/64", "2001:db8:aa:1::/64", "2001:db8:aa:2::/64"), ("2001:db8:1::/48", "2001:db8:2::/48", "2001:db8:3::/48"),
    ("2001:db8::/96", "2001:db8::1:0:0/96", "2001:db8::2:0:0/96"), ("2001:db8::/120", "2001:db8::100/120", "2001:db8::200/120"),
    ("2001:db8::1/128", "2001:db8::2/128", "2001:db8::3/128")])
def test_each_network_follows_the_one_before(first, second, third):
    assert networks_of_pool(ipaddress.ip_network(first), 3) == [first, second, third]


@pytest.mark.parametrize("subnet", ["198.51.100.0/28", "10.0.0.0/24", "10.0.0.0/20", "2001:db8::/64", "2001:db8::/56"])
def test_as_many_different_networks_as_asked_for(subnet):
    networks = networks_of_pool(ipaddress.ip_network(subnet), 1000)
    assert len({ipaddress.ip_network(one) for one in networks}) == 1000


def test_it_ends_with_the_address_space():
    assert networks_of_pool(ipaddress.ip_network("255.255.254.0/24"), 5) == ["255.255.254.0/24", "255.255.255.0/24"]
    assert networks_of_pool(ipaddress.ip_network("0.0.0.0/0"), 3) == ["0.0.0.0/0"]


def test_the_window_shows_what_the_server_announces():
    pytest.importorskip("PyQt5")
    from tests.client_window import run_client
    out = run_client('''
from widgets.add_bgp_route_dialog import ManageRoutePoolsDialog
d = ManageRoutePoolsDialog(w, [], SERVERS[0].url); d.show(); pump(.2)
for name, subnet, count in (("small", "198.51.100.0/28", 16), ("many", "10.0.0.0/24", 1000)):
    d.pool_name_input.setText(name); d.subnet_input.setText(subnet); d.route_count_input.setValue(count); d.add_pool_button.click(); pump(.1)
say(pools=[[p["name"], p["count"], p["first_host"], p["last_host"]] for p in d.route_pools])
''')
    assert out["pools"] == [["small", 16, "198.51.100.0/28", "198.51.100.240/28"], ["many", 1000, "10.0.0.0/24", "10.3.231.0/24"]]
