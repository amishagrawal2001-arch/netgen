"""resources/dpdk/dpdk_bind.sh on a pretend Linux: what it looks at before it
takes a card, and that a bind that does not work leaves the card as it was."""
import re
import subprocess
from pathlib import Path

import pytest

from tests.test_card_by_address import (  # noqa: F401
    SCRIPTS, VM, linux, script)
from utils.dpdk_bind_safety import script_errors

OTHER = "0000:00:04.0"

# `ip`: what the files in $ROOT say, and a note of every change.
IP = r"""
ip() {
    case "$*" in
        "-o addr show dev "*) grep " ${*: -1} " "$ROOT/addresses" ;;
        "-o route show default") grep "^default" "$ROOT/routes" ;;
        "-6 -o route show default") grep "^default" "$ROOT/routes6" ;;
        "-o route show") cat "$ROOT/routes" ;;
        "-6 -o route show") cat "$ROOT/routes6" ;;
        "-o route get "*) grep "^${*: -1} " "$ROOT/ways" 2>/dev/null ;;
        "-o route show dev "*) grep " dev ${*: -1} " "$ROOT/routes" | sed "s/ dev ${*: -1}//" ;;
        "-6 -o route show dev "*) grep " dev ${*: -1} " "$ROOT/routes6" | sed "s/ dev ${*: -1}//" ;;
        *show*) : ;;
        # Linux makes the card anew after this, with the usual MTU.
        "link set ens3 down") log "ip $*"
            [[ ! -e "$ROOT/sys/class/net/ens3/mtu" ]] || echo 1500 > "$ROOT/sys/class/net/ens3/mtu" ;;
        *) log "ip $*" ;;
    esac
    return 0
}
ss() { cat "$ROOT/ss" 2>/dev/null; }
unset SSH_CLIENT
"""


@pytest.fixture
def card(linux):  # noqa: F811
    """ens3 in an IOMMU group, and the way to the server over eth9."""
    group = linux / "sys/kernel/iommu_groups/7"
    (group / "devices").mkdir(parents=True)
    device = linux / "sys/bus/pci/devices" / VM
    (device / "iommu_group").symlink_to(group)
    (group / "devices" / VM).symlink_to(device.resolve())
    (linux / "addresses").write_text("2: ens3    inet6 fe80::1/64 scope link\n")
    (linux / "routes").write_text("default via 192.0.2.1 dev eth9 proto static \n")
    (linux / "routes6").write_text("fe80::/64 dev ens3 proto kernel metric 256 \n")
    (linux / "proc/net").mkdir(parents=True)
    (linux / "proc/net/if_inet6").write_text("")
    return linux


def bind(linux, *more):  # noqa: F811
    r, commands = script(linux, f"{IP}bind_to_dpdk {VM} {' '.join(more)}")
    return r, [c for c in commands if not c.startswith("modprobe")]


def driver(linux):  # noqa: F811
    link = linux / "sys/bus/pci/devices" / VM / "driver"
    return link.resolve().name if link.is_symlink() else ""


def refuses(linux):  # noqa: F811
    """vfio-pci is there, but writing to its "bind" fails."""
    path = linux / "sys/bus/pci/drivers/vfio-pci/bind"
    path.unlink()
    path.mkdir()


def on_top(linux, name, *below):  # noqa: F811
    folder = linux / "sys/class/net" / name
    folder.mkdir()
    for lower in below:
        (linux / "sys/class/net" / lower / f"upper_{name}").symlink_to(folder)


# ---- before the card is touched ----

def test_a_free_card_is_taken(card):
    r, _ = bind(card)
    assert (r.returncode, driver(card)) == (0, "vfio-pci"), r.stdout


@pytest.mark.parametrize("used", [
    "address 2001:db8::5/64", "address 10.5.0.5/24", "vlan104",
    "route 10.7.0.0/16"])
def test_a_card_in_use_needs_force(card, used):
    if used == "vlan104":
        on_top(card, used, "ens3")
    elif used.startswith("route"):
        with (card / "routes").open("a") as f:
            f.write("10.7.0.0/16 via 10.5.0.1 dev ens3 \n")
    else:
        family = "inet6" if ":" in used else "inet"
        with (card / "addresses").open("a") as f:
            f.write(f"2: ens3    {family} {used.split()[1]} scope global ens3\n")
    r, commands = bind(card)
    assert (r.returncode, commands, driver(card)) == (1, [], "virtio-pci")
    assert f"ens3 is in use: {used}." in script_errors(r.stdout)
    assert bind(card, "--force")[0].returncode == 0
    assert driver(card) == "vfio-pci"


@pytest.mark.parametrize("over", ["ens3", "br0"])
def test_the_way_to_the_server_is_never_taken_by_hand(card, over):
    """Many routes: `ip | grep -q` said "not found" for them."""
    on_top(card, "vlan5", "ens3")
    on_top(card, "br0", "vlan5")
    (card / "routes").write_text(
        f"default via 192.0.2.1 dev {over} proto static \n" + "".join(
            f"default via 192.0.2.1 dev eth9 metric {n} \n"
            for n in range(9000)))
    r, commands = bind(card, "--force")
    assert (r.returncode, commands, driver(card)) == (1, [], "virtio-pci")
    assert "The way to this server goes over ens3" in script_errors(r.stdout)
    # The server checks that itself and asks for the name of the card.
    assert bind(card, "--force", "1")[0].returncode == 0


ANNOUNCED = "default via fe80::99 dev ens3 proto ra metric 1024 pref medium\n"
OF_A_DEVICE = "default via 10.9.0.254 dev ens3 metric 4242000 \n"


@pytest.mark.parametrize("routes, routes6, taken", [
    ("", ANNOUNCED, True), (OF_A_DEVICE, "", True),
    (OF_A_DEVICE, ANNOUNCED, True),
    # These are its way.
    ("default via 10.9.0.254 dev ens3 metric 4242100 \n", "", False),
    ("", "default via fe80::99 dev ens3 proto static metric 9 \n", False)])
def test_a_default_route_that_is_not_the_servers_own(
        card, routes, routes6, taken):
    """As in collect_default_route_ifaces()."""
    for name, more in (("routes", routes), ("routes6", routes6)):
        with (card / name).open("a") as f:
            f.write(more)
    r, _ = bind(card, "--force")
    assert (driver(card) == "vfio-pci") == taken, r.stdout


@pytest.mark.parametrize("routes, routes6, taken", [
    ("", ANNOUNCED, False), (OF_A_DEVICE, ANNOUNCED, False),
    (OF_A_DEVICE, "", True)])
def test_an_announced_route_counts_when_the_server_has_no_other(
        card, routes, routes6, taken):
    (card / "routes").write_text(routes)
    (card / "routes6").write_text(routes6)
    r, _ = bind(card, "--force")
    assert (driver(card) == "vfio-pci") == taken, r.stdout


def test_an_announced_route_needs_no_force(card):
    """Every card on a network with an IPv6 router has one."""
    (card / "routes6").write_text(ANNOUNCED)
    assert bind(card)[0].returncode == 0


@pytest.mark.parametrize("peer, over, taken", [
    ("172.30.0.5:40022", "ens3", False),
    ("[::ffff:172.30.0.5]:40022", "ens3", False),
    ("[2001:db8::5]:40022", "ens3", False),
    ("[fe80::5]%ens3:40022", "", False),
    ("[fe80::5]%eth9:40022", "", True),
    ("172.30.0.5:40022", "eth9", True)])
@pytest.mark.parametrize("program", ["sshd", "sshd-session"])
def test_an_ssh_session_is_a_way_to_the_server(
        card, peer, over, taken, program):
    """The default route goes over another card, and sudo has taken
    $SSH_CLIENT away."""
    (card / "ss").write_text(
        f'0 0 10.0.0.1:22 {peer} users:(("{program}",pid=9,fd=4))\n'
        '0 0 10.0.0.1:80 172.30.0.6:4711 users:(("nginx",pid=8,fd=4))\n')
    (card / "ways").write_text(
        f"172.30.0.5 dev {over} src 10.0.0.1 uid 0 \n"
        f"2001:db8::5 from :: dev {over} src 2001:db8::1 metric 256 \n"
        "172.30.0.6 dev ens3 src 10.0.0.1 uid 0 \n")
    r, _ = bind(card, "--force")
    assert (driver(card) == "vfio-pci") == taken, r.stdout
    assert taken or "The way to this server goes over ens3" in r.stdout


def test_a_route_over_several_cards_is_seen(card):
    with (card / "routes").open("a") as f:
        f.write("10.7.0.0/16 proto static \\\tnexthop via 192.0.2.1 dev eth9 "
                "weight 1 \\\tnexthop via 10.5.0.1 dev ens3 weight 1 \n")
    r, commands = bind(card)
    assert (r.returncode, commands) == (1, [])
    assert "ens3 is in use: route 10.7.0.0/16." in script_errors(r.stdout)
    refuses(card)
    r, _ = bind(card, "--force")
    assert "not what was on it: 10.7.0.0/16." in script_errors(r.stdout)


def test_many_routes_on_a_card_are_seen(card):
    (card / "routes").write_text("".join(
        f"10.{n // 250}.{n % 250}.0/24 via 192.0.2.1 dev ens3 \n"
        for n in range(9000)))
    r, commands = bind(card)
    assert (r.returncode, commands) == (1, [])
    assert "ens3 is in use: 9000 routes." in script_errors(r.stdout)


def test_without_the_driver_for_dpdk_nothing_is_touched(card):
    for name in ("bind", "unbind"):
        (card / "sys/bus/pci/drivers/vfio-pci" / name).unlink()
    (card / "sys/bus/pci/drivers/vfio-pci").rmdir()
    r, commands = bind(card)
    assert (r.returncode, commands, driver(card)) == (1, [], "virtio-pci")
    assert "could not load the driver vfio-pci" in script_errors(r.stdout)


@pytest.mark.parametrize("kind, uses, named", [
    ("0x020000", "ice", True), ("0x020000", "vfio-pci", False),
    ("0x060400", "pcieport", False)])
def test_the_other_cards_of_the_group_are_named(card, kind, uses, named):
    other = card / "sys/bus/pci/devices" / OTHER
    (other / "net/ens4").mkdir(parents=True)
    (card / "sys/class/net/ens4").mkdir()
    (card / "sys/class/net/ens4/device").symlink_to(other)
    (other / "class").write_text(kind + "\n")
    (card / "sys/bus/pci/drivers" / uses).mkdir(exist_ok=True)
    (other / "driver").symlink_to(card / "sys/bus/pci/drivers" / uses)
    (card / "sys/kernel/iommu_groups/7/devices" / OTHER).symlink_to(other)
    r, _ = bind(card)
    assert r.returncode == 0
    warned = [line for line in r.stdout.splitlines() if "IOMMU group and" in line]
    assert len(warned) == named and (not named or "ens4 (ice)" in warned[0])


# ---- a bind that does not work ----

def test_a_failed_bind_leaves_everything_on_the_card(card):
    (card / "sys/class/net/bond1").mkdir()
    (card / "sys/class/net/ens3/master").symlink_to(card / "sys/class/net/bond1")
    (card / "sys/class/net/ens3/upper_bond1").symlink_to(
        card / "sys/class/net/bond1")
    on_top(card, "vlan104", "ens3")
    (card / "addresses").write_text(
        "2: ens3    inet 10.5.0.5/24 brd 10.5.0.255 scope global ens3\\"
        "       valid_lft forever preferred_lft forever\n"
        "2: ens3    inet 10.5.0.9/24 metric 100 brd 10.5.0.255 scope global "
        "dynamic ens3\\       valid_lft 86300sec preferred_lft 86300sec\n")
    with (card / "routes").open("a") as f:
        f.write("10.5.0.0/24 dev ens3 proto kernel scope link \n"
                "10.7.0.0/16 via 10.5.0.1 dev ens3 linkdown \n")
    refuses(card)
    r, commands = bind(card, "--force")
    assert (r.returncode, driver(card)) == (1, "virtio-pci")
    assert not [c for c in commands if "flush" in c]
    assert commands[-3:] == [
        "ip addr replace 10.5.0.5/24 brd 10.5.0.255 scope global valid_lft "
        "forever preferred_lft forever dev ens3",
        "ip addr replace 10.5.0.9/24 metric 100 brd 10.5.0.255 scope global "
        "valid_lft 86300 preferred_lft 86300 dev ens3",
        "ip -4 route replace 10.7.0.0/16 via 10.5.0.1 dev ens3"]
    assert "ip link set ens3 master bond1" in commands
    assert "not what was on it: vlan104." in script_errors(r.stdout)


def test_a_failed_bind_gives_the_mtu_back(card):
    (card / "sys/class/net/ens3/mtu").write_text("9000\n")
    (card / "addresses").write_text(
        "2: ens3    inet 10.5.0.5/24 scope global ens3\n")
    refuses(card)
    r, commands = bind(card, "--force")
    assert commands[-2:] == ["ip link set ens3 mtu 9000",
                             "ip addr replace 10.5.0.5/24 scope global dev ens3"]
    assert "back with Linux as it was" in r.stdout


def test_a_route_that_needs_a_later_one_is_put_back(card):
    """The router of the first is behind the second."""
    with (card / "routes").open("a") as f:
        f.write("10.50.0.0/16 via 10.99.0.1 dev ens3 \n"
                "10.60.0.0/16 via 10.98.0.1 dev ens3 \n"
                "10.99.0.1 dev ens3 scope link \n")
    refuses(card)
    r, commands = script(card, IP.replace('*) log "ip $*" ;;', """
        "-4 route replace 10.60."*) return 2 ;;
        "-4 route replace 10.50."*) grep -q "replace 10.99" "$ROOT/commands" || return 2
            log "ip $*" ;;
        *) log "ip $*" ;;""") + f"bind_to_dpdk {VM} --force")
    assert commands[-2:] == [
        "ip -4 route replace 10.99.0.1 scope link dev ens3",
        "ip -4 route replace 10.50.0.0/16 via 10.99.0.1 dev ens3"]
    assert "not what was on it: 10.60.0.0/16." in script_errors(r.stdout)


def test_a_bind_that_is_stopped_gives_the_card_back(card):
    """A time limit, or somebody who presses Ctrl-C."""
    r, _ = script(card, IP + r"""
stop=1
real=$(declare -f sleep); eval "wait_${real}"
sleep() {
    wait_sleep "$@"
    [[ -n "$(get_kernel_driver %s)" || -z "$stop" ]] || { stop=""; kill -TERM $$; }
}
bind_to_dpdk %s
""" % (VM, VM))
    assert (r.returncode, driver(card)) == (1, "virtio-pci"), r.stdout + r.stderr


def test_the_kernel_log_is_not_emptied(card):
    """Others read it too. Lines from before are not about this bind."""
    refuses(card)
    r, commands = script(card, IP + r"""
dmesg() {
    [[ "$*" == "" ]] || { log "dmesg $*"; return; }
    echo "[ 1.0] vfio-pci: an old line"
    [[ "$(cat "$ROOT/sys/bus/pci/devices/%s/driver_override")" != vfio-pci ]] || [[ -e "$ROOT/first" ]] || { touch "$ROOT/first"; return; }
    [[ ! -e "$ROOT/first" ]] || echo "[ 2.0] vfio-pci: group 7 is not viable"
}
bind_to_dpdk %s
""" % (VM, VM))
    assert r.returncode == 1
    assert not [c for c in commands if c.startswith("dmesg")]
    assert "group 7 is not viable" in r.stdout
    assert "an old line" not in r.stdout


# ---- unbind ----

@pytest.mark.parametrize("name", ["i40e", "e1000e", "mlx5_core", "r8169"])
def test_the_driver_from_the_list_of_dpdk_is_read_whole(card, name):
    folder = card / "sys/bus/pci/drivers" / name
    folder.mkdir()
    for file in ("bind", "unbind"):
        (folder / file).write_text("")
    link = card / "sys/bus/pci/devices" / VM / "driver"
    link.unlink()
    link.symlink_to("../../../bus/pci/drivers/vfio-pci")
    r, commands = script(card, IP + r"""
dpdk-devbind.py() { echo "%s 'A card 1572' drv=vfio-pci unused=%s,other *Active*"; }
unbind_from_dpdk %s
""" % (VM, name, VM))
    assert (r.returncode, driver(card)) == (0, name), r.stdout


def test_an_unbind_without_a_driver_is_not_a_success(card):
    link = card / "sys/bus/pci/devices" / VM / "driver"
    link.unlink()
    link.symlink_to("../../../bus/pci/drivers/vfio-pci")
    r, _ = script(card, IP + f"let_linux_choose() {{ :; }}\n"
                  f"unbind_from_dpdk {VM} ice")
    assert (r.returncode, driver(card)) == (1, "")
    assert "it has no driver now" in script_errors(r.stdout)


# ─────────────────────────────── the scripts as a whole

# A name with "_" where a command starts.
CALL = re.compile(
    r"(?:^|&&|\|\||;|\$\((?!\()|\b(?:if|then|else|do|elif|while|until)\b)[ \t]*"
    r"(?:!\s*)?([a-z][a-z0-9]*(?:_[a-z0-9]+)+)(?=[\s;)&|]|$)", re.M)


SOURCED = re.compile(r'^source "\$SCRIPT_DIR/([\w.]+)"$', re.M)


@pytest.mark.parametrize("name", sorted(
    p.name for p in Path(SCRIPTS).glob("*.sh")
    if p.name != "apt_wait.sh"))        # part of the scripts that source it
def test_a_script_calls_only_what_it_has(name):
    """dpdk_start.sh bound the card and then stopped at a missing function."""
    text = SOURCED.sub(
        lambda m: (Path(SCRIPTS) / m[1]).read_text(encoding="utf-8"),
        (Path(SCRIPTS) / name).read_text(encoding="utf-8"))
    text = re.sub(r"<<-?\s*(['\"]?)(\w+)\1.*?^\s*\2$", "", text,
                  flags=re.S | re.M)
    text = re.sub(r"(?:^|\s)#.*$", "", text, flags=re.M)
    has = set(re.findall(r"^\s*(?:function\s+)?([\w-]+)\s*\(\)", text, re.M))
    text = re.sub(r"'[^'\n]*'", "''", text)
    called = set(CALL.findall(text))
    assert called & has or not has
    assert not called - has - {"ibv_devices", "tx_worker",      # programs
                                 "x86_64"}      # a label of a "case"


def test_the_shared_part_is_used_by_all_that_install_packages():
    users = {p.name for p in Path(SCRIPTS).glob("*.sh")
             if "apt_wait.sh" in SOURCED.findall(p.read_text("utf-8"))}
    assert users == {"install_dpdk.sh", "install_rdma.sh", "install_tool.sh"}
    for p in Path(SCRIPTS).glob("*.sh"):
        # Only apt_run changes packages: it waits for other installs. The
        # exception is a helper that a person runs with --install-deps.
        if p.name == "dpdk_tx_worker.sh":
            continue
        for line in p.read_text("utf-8").splitlines():
            if re.match(r"\s*(if !? ?)?(sudo )?apt(-get)? (-\S+ )*(install|update)", line):
                pytest.fail(f"{p.name}: {line}")


@pytest.mark.parametrize("count, says", [
    ("2", "✅ 2 device(s) bound to DPDK"), ("0", "No devices bound to DPDK"),
    ("", "No devices bound to DPDK")])
def test_the_check_script_counts_in_its_summary(count, says):
    text = (Path(SCRIPTS) / "verify_dpdk.sh").read_text(encoding="utf-8")
    part = re.search(r"^# Check if devices are bound\n.*?^fi$", text,
                     re.S | re.M)[0]
    r = subprocess.run(
        ["bash", "-ec", (f"DPDK_BOUND_COUNT={count}\n" if count else "") + part],
        capture_output=True, text=True, timeout=20)
    assert r.returncode == 0 and says in r.stdout
