"""A card is found by its PCI address however Linux arranges it.

In a virtual machine the name of a card is one level below its address.
The management card of a test machine was unbound by address, because the
server looked only at the address itself and saw no card there.
"""
import os
import re
import subprocess

import pytest

from tests.admin_console_host import saved_binds, server  # noqa: F401
from utils import dpdk_bind_safety as cards
from utils import dpdk_tx_worker, nic_counters

CALLER = {"REMOTE_ADDR": "10.9.9.9"}
VM, TWO, BRIDGE = "0000:00:03.0", "0000:05:00.0", "0000:00:01.0"
BEHIND, OTHER = "0000:07:00.0", "0000:07:00.1"


@pytest.fixture
def host(server):
    h = server.host
    h.card("ens3", VM, "virtio-pci", below="virtio0")
    h.card("ens3x", "0000:00:03.1", "virtio-pci", below="virtio1")
    h.card("p1", TWO, "mlx4_core")
    h.card("p1d1", TWO, "mlx4_core")
    h.pci_device(BRIDGE, "pcieport")
    (h.pci / BRIDGE / "class").write_text("0x060400\n")
    h.card("ens7", BEHIND, "ice", behind=BRIDGE)
    h.card("ens7v0", OTHER, "iavf", behind=BRIDGE)
    h.on_top("br0", "ens7")
    return h


def post(server, path, **body):
    r = server.client.post(path, json=body, environ_base=CALLER)
    return r.status_code, r.get_json()


# ---- names and addresses ----

def test_the_names_at_an_address(host):
    for pci, names in ((VM, {"ens3"}), ("0000:2b:00.0", {"ens2f0"}),
                       (TWO, {"p1", "p1d1"}), (BRIDGE, set()),
                       (BEHIND, {"ens7"}), (OTHER, {"ens7v0"}),
                       ("0000:00:03", set()), ("0000:99:00.0", set()),
                       ("", set()), (None, set())):
        assert cards.ifaces_for_pci(pci) == names, pci


def test_the_address_of_a_name(host, server):
    for name, pci in (("ens3", VM), ("ens2f0", "0000:2b:00.0"),
                      ("p1d1", TWO), ("ens7v0", OTHER), ("br0", None),
                      ("nosuch0", None)):
        assert server.srv._get_pci_from_interface(name) == pci
        assert nic_counters.iface_to_pci_bdf(name) == pci
        assert dpdk_tx_worker._iface_to_bdf(name) == pci


def test_a_part_of_a_device_is_not_a_card_that_dpdk_can_take(host, server):
    """A USB port, and a slice of a card: binding takes the whole device."""
    host.card("usb0", "0000:00:14.0", "xhci_hcd", below="usb1/1-3/1-3:1.0")
    host.card("ens2f0s1", "0000:2b:00.0", "ice", below="ice.sf.2")
    for name in ("usb0", "ens2f0s1"):
        assert server.srv._get_pci_from_interface(name) is None
    # Still, they are gone when the device is.
    assert cards.ifaces_for_pci("0000:00:14.0") == {"usb0"}
    assert cards.ifaces_for_pci("0000:2b:00.0") == {"ens2f0", "ens2f0s1"}
    assert [r["name"] for r in server.srv._get_interfaces_from_sys()
            if r["pci"] == "0000:2b:00.0"] == ["ens2f0"]


def test_a_card_that_dpdk_owns_has_no_name(host):
    host.bind_to_dpdk("ens3x", "0000:00:03.1")
    assert cards.ifaces_for_pci("0000:00:03.1") == set()
    # No driver at all is what a bind that broke off leaves behind.
    host.give("0000:00:03.1", "")
    assert cards.ifaces_for_pci("0000:00:03.1") == set()


def test_a_card_in_use_without_a_name_is_not_no_card(host):
    host.pci_device("0000:08:00.0", "bnxt_en")
    with pytest.raises(cards.SafetyCheckError):
        cards.ifaces_for_pci("0000:08:00.0")
    # A disk is no card.
    (host.pci / "0000:08:00.0" / "class").write_text("0x010802\n")
    assert cards.ifaces_for_pci("0000:08:00.0") == set()


# ---- bind and unbind ----

@pytest.fixture
def vm(host):
    """ens3 is the way to the server, ens3x is for tests."""
    host.default4 = "default via 10.0.0.1 dev ens3 proto dhcp metric 100\n"
    host.routes["10.9.9.9"] = "ens3"
    return host


@pytest.mark.parametrize("path", ["/api/dpdk/bind", "/api/dpdk/unbind"])
def test_the_management_card_of_a_virtual_machine_by_address(
        server, vm, path):
    for body in ({"pci": VM}, {"interface": "ens3"},
                 {"interface": "ens3x", "pci": VM}):
        for more in ({}, {"force": True}, {"force": True, "confirm": VM}):
            code, answer = post(server, path, **body, driver="vfio-pci",
                                **more)
            assert (code, answer["code"]) == (409, "MANAGEMENT_CARD")
            assert answer["type_to_confirm"] == "ens3"
    assert not vm.ran(server.script)


@pytest.mark.parametrize("path", ["/api/dpdk/bind", "/api/dpdk/unbind"])
def test_a_card_whose_name_is_not_found_is_refused(server, vm, path):
    vm.pci_device("0000:08:00.0", "bnxt_en")
    code, answer = post(server, path, pci="0000:08:00.0", force=True)
    assert (code, answer["type_to_confirm"]) == (409, "0000:08:00.0")
    assert "could not check" in answer["error"]
    assert not vm.ran(server.script)
    assert post(server, path, pci="0000:08:00.0", force=True,
                confirm="0000:08:00.0")[0] == 200


def test_a_test_card_of_a_virtual_machine_by_address(server, vm):
    assert post(server, "/api/dpdk/bind", pci="0000:00:03.1")[0] == 200
    # Unbind and the streams on the card go by its name and its driver.
    saved, = saved_binds(server)
    assert (saved["iface_name"], saved["original_driver"]) == (
        "ens3x", "virtio-pci")


def test_the_note_before_a_bind_takes_the_driver_of_a_virtual_machine(server):
    note = {"pci": VM, "name": "ens3", "kernel_driver": "virtio-pci"}
    assert post(server, "/api/admin/bind_history", **note)[0] == 200
    history = server.client.get("/api/admin/bind_history").get_json()
    assert history["history"][VM]["kernel_driver"] == "virtio-pci"
    note["kernel_driver"] = "-r"        # an option for modprobe
    assert post(server, "/api/admin/bind_history", **note)[0] == 400


def test_the_card_list_marks_the_card_of_a_virtual_machine(server, vm):
    found = {row["name"]: row for row in server.srv._mark_cards(
        server.srv._get_interfaces_from_sys())}
    assert found["ens3"]["pci"] == VM and found["ens3"]["management"]
    assert not found["ens3x"]["management"]
    assert {"p1", "p1d1", "ens7", "ens7v0"} <= set(found)


# ---- dpdk_bind.sh ----

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                       "resources", "dpdk")
# The kernel, as far as the script can see it: each sleep of the script gives
# it time to do what was written to bind and unbind.
KERNEL = r"""
log() { echo "$*" >> "$ROOT/commands"; }
ip() { [[ "$*" == *show* ]] || log "ip $*"; }
modprobe() { log "modprobe $*"; }
lspci() { echo "00:03.0 0200: 1af4:1000"; }
lsmod() { echo "vfio_pci 1 0"; echo "vfio_iommu_type1 1 0"; }
dmesg() { :; }
readlink() { if [[ "$1" == -f ]]; then command realpath "$2"; else command readlink "$@"; fi; }
check_root() { :; }
sleep() {
    local d pci
    for d in "$ROOT"/sys/bus/pci/drivers/*; do
        if [[ -f "$d/unbind" && -s "$d/unbind" ]]; then
            pci=$(cat "$d/unbind"); : > "$d/unbind"
            log "unbind $pci ${d##*/}"
            rm -f "$ROOT/sys/bus/pci/devices/$pci/driver"
        fi
        if [[ -f "$d/bind" && -s "$d/bind" ]]; then
            pci=$(cat "$d/bind"); : > "$d/bind"
            log "bind $pci ${d##*/}"
            ln -s "../../../bus/pci/drivers/${d##*/}" "$ROOT/sys/bus/pci/devices/$pci/driver"
        fi
    done
    d="$ROOT/sys/bus/pci/drivers_probe"
    if [[ -s "$d" ]]; then
        pci=$(cat "$d"); : > "$d"
        log "probe $pci"
        d=$(cat "$ROOT/sys/bus/pci/devices/$pci/driver_override")
        ln -s "../../../bus/pci/drivers/${d:-nvme}" "$ROOT/sys/bus/pci/devices/$pci/driver"
    fi
}
"""


@pytest.fixture
def linux(tmp_path):
    """sys/ of a virtual machine with ens3 at 0000:00:03.0."""
    device = tmp_path / "sys/devices/pci0000:00" / VM
    net = device / "virtio0/net/ens3"
    net.mkdir(parents=True)
    (net / "device").symlink_to(device / "virtio0")
    for folder in ("class/net", "bus/pci/devices"):
        (tmp_path / "sys" / folder).mkdir(parents=True)
    (tmp_path / "sys/class/net/ens3").symlink_to(net)
    (tmp_path / "sys/bus/pci/devices" / VM).symlink_to(device)
    for driver in ("virtio-pci", "vfio-pci"):
        folder = tmp_path / "sys/bus/pci/drivers" / driver
        folder.mkdir(parents=True)
        for name in ("bind", "unbind"):
            (folder / name).write_text("")
    (device / "driver").symlink_to("../../../bus/pci/drivers/virtio-pci")
    (device / "class").write_text("0x020000\n")
    (tmp_path / "commands").write_text("")
    return tmp_path


def script(linux, call, name="dpdk_bind.sh"):
    with open(os.path.join(SCRIPTS, name)) as f:
        text = f.read()
    # Everything up to the part that reads the arguments, on this sys/.
    text = "".join(re.findall(r"^[a-z_]+\(\) \{(?:.*\}\n|\n.*?^\}\n)", text,
                              re.S | re.M))
    text = text.replace("/sys/", f"{linux}/sys/")
    r = subprocess.run(
        ["bash", "-c", f"set -uo pipefail\nROOT={linux}\n"
         "RED= GREEN= YELLOW= BLUE= NC=\n" + text + KERNEL + call],
        capture_output=True, text=True)
    return r, (linux / "commands").read_text().splitlines()


def test_a_card_that_vfio_does_not_take_is_not_touched(linux):
    """A virtual machine without an IOMMU. The card used to be unbound first
    and came back without its addresses."""
    r, commands = script(linux, f"bind_to_dpdk {VM} --force")
    assert cards.script_errors(r.stdout) == (
        f"DPDK cannot take {VM} yet: it is not in an IOMMU group, because "
        f"IOMMU is off on this server. Turn IOMMU on, reboot the server and "
        f"bind the card again. Nothing was changed.")
    assert r.returncode == 1
    assert [c for c in commands if not c.startswith("modprobe")] == []


def test_a_card_that_vfio_refuses_goes_back_to_its_driver(linux):
    (linux / "sys/kernel/iommu_groups/7").mkdir(parents=True)
    (linux / "sys/bus/pci/devices" / VM / "iommu_group").symlink_to(
        linux / "sys/kernel/iommu_groups/7")
    bind = linux / "sys/bus/pci/drivers/vfio-pci/bind"
    bind.unlink()
    bind.mkdir()        # writing to it fails, as the kernel lets it fail
    r, commands = script(linux, f"bind_to_dpdk {VM} --force")
    assert r.returncode == 1
    assert commands == [
        "modprobe vfio_iommu_type1", "ip link set ens3 down",
        f"unbind {VM} virtio-pci", f"bind {VM} virtio-pci",
        "ip link set ens3 up"]


def test_the_scripts_know_the_card_of_a_virtual_machine(linux):
    r, _ = script(linux, f"get_ifaces_from_pci {VM}; "
                         f"get_ifaces_from_pci 0000:00:03")
    assert r.stdout.split() == ["ens3"], r.stderr
    r, _ = script(linux, f"iface_to_bdf ens3; bdf_to_iface {VM}; "
                         "bdf_to_iface 0000:00:04.0", "dpdk_start.sh")
    assert r.stdout.split() == [VM, "ens3"], r.stderr
