"""v0.5.428: FRR gets the device's own prefix length.

Device Start hands the bare address to `_configure_interfaces`, which took it
for a /24. A device on 198.18.2.1/30 then had both addresses, seen live on
FRR 8.5.2 after every Device Start:

    interface ngt0 vrf vrf-9885f1ca7e8
     ip address 198.18.2.1/24
     ip address 198.18.2.1/30
"""
import re
from unittest.mock import MagicMock, patch

import pytest

from utils.frr_docker import FRRDockerManager

DEVICE = "9885f1ca-7e85-4223-90db-3ca5604638e9"
ROW = {"device_id": DEVICE, "ipv4_address": "198.18.2.1", "ipv4_mask": "30",
       "ipv6_address": "2001:db8:77::1", "ipv6_mask": "126"}


def _addresses(row, config):
    """The ip / ipv6 address lines that reach vtysh for the data interface."""
    manager = FRRDockerManager.__new__(FRRDockerManager)
    container = MagicMock()
    container.exec_run.return_value = MagicMock(exit_code=0, output=b"")
    manager.client = MagicMock()
    manager.client.containers.get.return_value = container
    db = MagicMock()
    db.get_device.return_value = row
    with patch("utils.device_database.DeviceDatabase", return_value=db), patch("time.sleep"):
        manager._configure_interfaces("ostg-frr-x", DEVICE, {"interface": "ngt0", "vlan": "0", **config})
    sent = "\n".join(str(call) for call in container.exec_run.call_args_list).replace("\\n", "\n")
    data_interface = "".join(re.findall(r"(?s)interface ngt0.*?(?=interface lo|$)", sent))
    return set(re.findall(r"ip(?:v6)? address (\S+/\d+)", data_interface))


@pytest.mark.parametrize("config, expected", [
    # Device Start, and a container made by BGP / OSPF / IS-IS configure
    ({"ipv4": "198.18.2.1", "ipv6": "2001:db8:77::1"}, {"198.18.2.1/30", "2001:db8:77::1/126"}),
    # what the caller says wins over the row
    ({"ipv4": "198.18.2.1", "ipv4_mask": "29"}, {"198.18.2.1/29"}),
    ({"ipv4": "198.18.2.1/28", "ipv6": "2001:db8:77::1/120"}, {"198.18.2.1/28", "2001:db8:77::1/120"}),
    # the row's mask belongs to the row's address only
    ({"ipv4": "10.0.0.1", "ipv6": "2001:db8:78::1"}, {"10.0.0.1/24", "2001:db8:78::1/64"}),
], ids=["bare", "caller-mask", "with-prefix", "other-address"])
def test_interface_gets_the_devices_own_mask(config, expected):
    assert _addresses(dict(ROW), config) == expected


@pytest.mark.parametrize("row", [None, {}, {"ipv4_address": "198.18.2.1", "ipv4_mask": None}])
def test_default_mask_without_a_stored_one(row):
    assert _addresses(row, {"ipv4": "198.18.2.1"}) == {"198.18.2.1/24"}


def test_row_with_a_prefix_in_the_address_column():
    row = dict(ROW, ipv4_address="198.18.2.1/30")
    assert _addresses(row, {"ipv4": "198.18.2.1"}) == {"198.18.2.1/30"}
