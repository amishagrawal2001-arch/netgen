"""After a reboot the saved cards go back to DPDK, but only the same cards:
PCI numbers move when a card is added or taken out."""
import json
import os
import re
import subprocess

import pytest

from tests.admin_console_host import saved_binds, server  # noqa: F401
from utils import dpdk_bind_safety

CARD = "0000:2b:00.0"        # ens2f0
MAC, OTHER = "02:00:00:00:00:01", "02:00:00:00:00:02"


def test_the_card_is_saved_with_what_tells_it_from_others(server, monkeypatch):
    monkeypatch.setattr(dpdk_bind_safety, "permanent_mac",
                        lambda name: MAC if name == "ens2f0" else OTHER)
    (server.host.pci / CARD / "device").write_text("0x1572\n")

    def bind():
        r = server.client.post("/api/dpdk/bind", json={"pci": CARD},
                               environ_base={"REMOTE_ADDR": "10.9.9.9"})
        assert r.status_code == 200
        saved, = saved_binds(server)
        return saved["mac"], saved["vendor"], saved["device"]
    assert bind() == (MAC, "0x8086", "0x1572")
    # DPDK has the card now, so nobody can read its address.
    server.host.bind_to_dpdk("ens2f0", CARD)
    server.srv._dpdk_unpersist_bind(CARD)
    assert bind() == (MAC, "0x8086", "0x1572")


@pytest.fixture
def boot(monkeypatch, tmp_path):
    """The program that the server installs, on a pretend /sys. The address
    that is built into a card is in its folder, in the file "mac"."""
    import run_tgen_server as srv
    program = tmp_path / "netgen-dpdk-rebind"
    monkeypatch.setattr(srv, "_DPDK_REBIND_SCRIPT_PATH", str(program))
    monkeypatch.setattr(srv, "_DPDK_REBIND_UNIT_PATH", str(tmp_path / "unit"))
    with monkeypatch.context() as patch:
        patch.setattr(srv.subprocess, "run", lambda *a, **k: None)
        assert srv._ensure_dpdk_rebind_unit_installed()
    registry, bound = tmp_path / "registry.json", tmp_path / "bound"
    devbind = tmp_path / "dpdk-devbind.py"
    device = tmp_path / "devices" / CARD
    # As the real one: without --force it leaves a card with routes alone, and
    # ends with 0.
    devbind.write_text(f'''#!/bin/sh
echo "$@" >> "{bound}"
[ "$1" = --force ] || [ ! -e "{tmp_path}/routes" ] || exit 0
ln -sfn "{tmp_path}/$(cat "{tmp_path}/gets")" "{device}/driver"
''')
    devbind.chmod(0o755)
    (tmp_path / "gets").write_text("vfio-pci")
    (device / "net/eth0").mkdir(parents=True)
    for name, text in (("class", "0x020000"), ("vendor", "0x8086"),
                       ("device", "0x1572"), ("mac", MAC)):
        (device / name).write_text(text + "\n")

    def run(**saved):
        registry.write_text(json.dumps({"binds": [
            {"pci": CARD, "driver": "vfio-pci", **saved}]}))
        text = program.read_text()
        for old, new in (("/etc/netgen/dpdk-interfaces.json", registry),
                         ("/opt/dpdk-build/usertools/dpdk-devbind.py", devbind),
                         ("/sys/bus/pci/devices", device.parent),
                         ("time.monotonic() + 15", "time.monotonic() + 1")):
            assert old in text or "monotonic" in old
            text = text.replace(old, str(new))
        text = text.replace('if __name__ == "__main__":', f'''
def permanent_mac(name):
    with open("{device}/mac") as f:
        return f.read().strip()


if __name__ == "__main__":''')
        # `ip` says what is in the file "defaults", and nothing without it.
        (tmp_path / "bin").mkdir(exist_ok=True)
        ip = tmp_path / "bin/ip"
        ip.write_text(f'#!/bin/sh\n[ "$1" = -6 ] || cat "{tmp_path}/defaults"\n')
        ip.chmod(0o755)
        r = subprocess.run(
            ["python3", "-c", text], capture_output=True, text=True,
            timeout=30, env={**os.environ, "PATH": (
                f"{tmp_path}/bin:{os.environ['PATH']}")})
        assert "Traceback" not in r.stderr, r.stderr
        return (bound.read_text().split() if bound.exists() else [],
                [b["pci"] for b in json.loads(registry.read_text())["binds"]],
                r.stdout + r.stderr)
    run.device, run.program = device, program
    return run


SAME = {"mac": MAC, "vendor": "0x8086", "device": "0x1572"}


@pytest.mark.parametrize("saved", [SAME, {}, {"mac": MAC}])
def test_the_same_card_goes_back_to_dpdk(boot, saved):
    """{} is what older versions saved."""
    assert boot(**saved)[:2] == (["--force", "--bind=vfio-pci", CARD], [CARD])


def test_a_card_that_linux_has_set_up_goes_back_to_dpdk_too(boot, tmp_path):
    """The network settings of the server have an address for it."""
    (tmp_path / "routes").write_text("")
    _args, kept, said = boot(**SAME)
    assert (boot.device / "driver").resolve().name == "vfio-pci"
    assert kept == [CARD] and "ok=1 failed=0" in said


@pytest.mark.parametrize("driver", ["igb", ""])
def test_a_card_that_dpdk_did_not_get_is_no_success(boot, tmp_path, driver):
    (tmp_path / "gets").write_text("igb")
    if not driver:
        os.remove(tmp_path / "gets")
        text = (tmp_path / "dpdk-devbind.py").read_text()
        (tmp_path / "dpdk-devbind.py").write_text(
            "\n".join(text.splitlines()[:2]))
    _args, kept, said = boot(**SAME)
    assert kept == [CARD] and "ok=0 failed=1" in said
    assert f"FAILED {CARD}" in said
    assert f"its driver is {driver or 'none'}" in said


@pytest.mark.parametrize("route, taken", [
    ("default via 192.0.2.1 dev eth0 proto static metric 500", False),
    ("default via 192.0.2.1 dev eth9 proto static", True),
    ("default via fe80::9 dev eth0 proto ra metric 100", True)])
def test_the_way_to_the_server_stays_with_linux(boot, tmp_path, route, taken):
    """The network settings changed after the bind."""
    (tmp_path / "defaults").write_text(route + "\n")
    args, kept, said = boot(**SAME)
    assert (args != [], kept) == (taken, [CARD])
    assert ("default route goes over it now" in said) != taken


def test_a_card_of_a_virtual_machine_is_found(boot):
    (boot.device / "virtio0").mkdir()
    os.rename(boot.device / "net", boot.device / "virtio0/net")
    assert boot(**SAME)[0] == ["--force", "--bind=vfio-pci", CARD]


@pytest.mark.parametrize("now, why", [
    ({"mac": OTHER}, f"another card is at this address now, {OTHER}"),
    ({"device": "0x1533"}, "another model of card is at this address now"),
    ({"vendor": "0x14e4"}, "another model of card is at this address now")])
def test_another_card_at_the_address_is_left_alone(boot, now, why):
    for name, text in now.items():
        (boot.device / name).write_text(text + "\n")
    bound, kept, said = boot(**SAME)
    assert (bound, kept) == ([], [])
    assert why in said and CARD in said


def test_a_card_that_nobody_can_tell_is_left_alone_and_kept(boot):
    """It has no name in time, so its address can't be read."""
    os.rmdir(boot.device / "net/eth0")
    bound, kept, said = boot(**SAME)
    assert (bound, kept) == ([], [CARD])
    assert "could not check whether it is the card that was bound" in said


def test_a_card_that_dpdk_has_already_is_not_waited_for(boot, tmp_path):
    os.rmdir(boot.device / "net/eth0")
    (tmp_path / "vfio-pci").mkdir()
    (boot.device / "driver").symlink_to(tmp_path / "vfio-pci")
    bound, kept, said = boot(**SAME)
    assert (bound, kept) == ([], [CARD])
    assert "has vfio-pci already" in said and "SKIP" not in said


def test_the_program_reads_the_address_as_the_server_does(boot):
    text = boot.program.read_text()
    assert "@PERMANENT_MAC@" not in text
    names = {}
    exec(re.search(r"^def permanent_mac.*?(?=^\S)", text, re.S | re.M)[0], names)
    assert names["permanent_mac"]("nosuch0") == ""
    assert dpdk_bind_safety.permanent_mac("nosuch0") == ""
