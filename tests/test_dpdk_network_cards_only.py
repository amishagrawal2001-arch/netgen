"""What can be given to DPDK, and what is saved for the next reboot.

Bind took the PCI address of any device. With the one of the disk controller
the server lost its disk. And it saved an NVIDIA card, which it had left as it
was: the next reboot took that card away from Linux.
"""
import json
import os
import re
import subprocess
from types import SimpleNamespace

import pytest

from tests.admin_console_host import saved_binds, server  # noqa: F401
from tests.test_card_by_address import linux, script  # noqa: F401

DISK, CARD = "0000:c1:00.0", "0000:2b:00.0"
NVME = "0x010802\n"
FORCE = {"force": True}
TYPED = {"force": True, "confirm": DISK}


def post(server, action, **body):
    r = server.client.post(f"/api/dpdk/{action}", json=body)
    return r.status_code, r.get_json()


def script_calls(server):
    return [c for c in server.host.commands if server.script in c]


@pytest.fixture
def disk(server):
    file = server.host.pci_device(DISK, "nvme") / "class"
    file.write_text(NVME)
    return file


# ---- the server ----

@pytest.mark.parametrize("more", [{}, FORCE, TYPED])
@pytest.mark.parametrize("action", ["bind", "unbind"])
@pytest.mark.parametrize("kind", [NVME, "0x010601\n", "0x030000\n"])
def test_anything_but_a_network_card_is_refused(server, disk, kind, action,
                                                more):
    disk.write_text(kind)
    status, answer = post(server, action, pci=DISK, interface=None, **more)
    assert (status, answer["code"]) == (400, "NOT_A_NETWORK_CARD"), answer
    assert answer["can_force"] is False and answer["success"] is False
    assert answer["error"] == (
        f"The device at {DISK} is not a network card. Nothing was changed.")
    assert script_calls(server) == [] and saved_binds(server) == []


@pytest.mark.parametrize("more", [{}, FORCE, TYPED])
@pytest.mark.parametrize("action", ["bind", "unbind"])
@pytest.mark.parametrize("state", ["no file", "empty", "no device"])
def test_a_device_that_nobody_can_check_is_refused(server, disk, state,
                                                   action, more):
    pci = DISK
    if state == "no file":
        disk.unlink()
    elif state == "empty":
        disk.write_text("")
    else:
        pci = "0000:c2:00.0"
    status, answer = post(server, action, pci=pci, **more)
    assert (status, answer["code"]) == (400, "DEVICE_UNKNOWN"), answer
    assert "could not check" in answer["error"]
    assert script_calls(server) == []


def test_the_name_of_a_card_does_not_cover_for_the_address(server, disk):
    status, _ = post(server, "bind", interface="ens2f0", pci=DISK, **FORCE)
    assert status == 400 and script_calls(server) == []


def test_a_device_that_dpdk_has_already_can_go_back(server, disk):
    server.host.give(DISK, "vfio-pci")
    assert post(server, "bind", pci=DISK, **FORCE)[0] == 400
    status, answer = post(server, "unbind", pci=DISK)
    assert (status, answer["success"]) == (200, True)
    assert script_calls(server)[0][1:3] == ["unbind", DISK]


@pytest.mark.parametrize("kind", ["0x020000\n", "0x020700\n"])
def test_a_network_card_works_as_before(server, kind):
    (server.host.pci / CARD / "class").write_text(kind)
    assert post(server, "bind", interface="ens2f0", pci=CARD)[0] == 200
    server.host.give(CARD, "vfio-pci")
    assert post(server, "unbind", pci=CARD)[0] == 200
    assert [c[1] for c in script_calls(server)] == ["bind", "unbind"]


# ---- a bind that did not happen ----

MLX = "0000:41:00.0"


@pytest.fixture
def nvidia(server):
    server.host.card("ens9", MLX, "mlx5_core")
    (server.host.pci / MLX / "vendor").write_text("0x15b3\n")
    return server


@pytest.mark.parametrize("body", [
    {"interface": "ens9"}, {"pci": MLX}, {"interface": "ens9", "pci": MLX, **FORCE}])
def test_an_nvidia_card_is_left_as_it_is_and_not_saved(nvidia, body):
    nvidia.srv._dpdk_persist_bind(MLX, "vfio-pci", "ens9")      # by an older version
    status, answer = post(nvidia, "bind", **body)
    assert (status, answer["success"], answer["bound"], answer["persisted"]) == (
        200, True, False, False)
    assert "needs no bind" in answer["message"]
    assert "Unbind it" not in answer["message"]
    assert script_calls(nvidia) == [] and saved_binds(nvidia) == []


def test_an_nvidia_card_that_a_reboot_took_can_be_given_back(nvidia):
    nvidia.host.bind_to_dpdk("ens9", MLX)
    assert "Unbind it to give it back" in post(nvidia, "bind", pci=MLX)[1]["message"]
    assert post(nvidia, "unbind", pci=MLX)[0] == 200
    assert script_calls(nvidia)[0][1:3] == ["unbind", MLX]


def test_a_card_that_dpdk_did_not_take_is_not_saved(server):
    server.host.vfio_works = False
    status, answer = post(server, "bind", interface="ens2f0")
    assert (status, answer["success"]) == (500, False)
    assert answer["message"] == "DPDK did not take the card. Its driver is ice."
    assert saved_binds(server) == []


# ---- the scripts, called by hand ----

@pytest.fixture
def machine(linux):  # noqa: F811
    """The machine of test_card_by_address with a disk."""
    device = linux / "sys/devices/pci0000:00" / DISK
    device.mkdir()
    (linux / "sys/bus/pci/devices" / DISK).symlink_to(device)
    folder = linux / "sys/bus/pci/drivers/nvme"
    folder.mkdir()
    for name in ("bind", "unbind"):
        (folder / name).write_text("")
    (linux / "sys/bus/pci/drivers_probe").write_text("")
    (device / "driver").symlink_to("../../../bus/pci/drivers/nvme")
    (device / "driver_override").write_text("")
    (device / "modalias").write_text("pci:v0000144Dbc01sc08i02\n")
    (device / "class").write_text(NVME)
    return linux


def driver(machine):
    return os.path.basename(os.readlink(
        machine / "sys/bus/pci/devices" / DISK / "driver"))


@pytest.mark.parametrize("call", [
    f"bind_to_dpdk {DISK} 1", f"unbind_from_dpdk {DISK} nvme 1"])
@pytest.mark.parametrize("kind", [NVME, "", None])
def test_the_script_touches_only_network_cards(machine, kind, call):
    file = machine / "sys/bus/pci/devices" / DISK / "class"
    file.unlink() if kind is None else file.write_text(kind)
    r, commands = script(machine, call)
    assert (r.returncode, commands) == (1, []), r.stdout + r.stderr
    assert ("is not a network card. Nothing" if kind else
            f"Could not check whether {DISK}") in r.stdout
    assert "✓" not in r.stdout, "the server takes that as done"
    assert driver(machine) == "nvme"


def test_the_kernel_chooses_the_driver_of_a_device_that_is_no_card(machine):
    device = machine / "sys/bus/pci/devices" / DISK
    (device / "driver").unlink()
    (device / "driver").symlink_to("../../../bus/pci/drivers/vfio-pci")
    (device / "driver_override").write_text("vfio-pci\n")
    r, commands = script(machine, f"unbind_from_dpdk {DISK} ice")
    assert r.returncode == 0, r.stdout + r.stderr
    assert commands == [f"unbind {DISK} vfio-pci",
                        "modprobe -b pci:v0000144Dbc01sc08i02",
                        f"probe {DISK}"]
    assert driver(machine) == "nvme"
    assert (device / "driver_override").read_text().strip() == ""
    assert "uses nvme again" in r.stdout


def test_a_device_that_a_program_holds_is_not_called_free(machine):
    device = machine / "sys/bus/pci/devices" / DISK
    (device / "driver").unlink()
    (device / "driver").symlink_to("../../../bus/pci/drivers/vfio-pci")
    held = machine / "sys/bus/pci/drivers/vfio-pci/unbind"
    held.unlink()
    held.mkdir()        # writing to it fails
    (machine / "sys/bus/pci/drivers_probe").unlink()
    (machine / "sys/bus/pci/drivers_probe").mkdir()
    r, _ = script(machine, f"unbind_from_dpdk {DISK}")
    assert r.returncode == 1 and "still uses vfio-pci" in r.stdout
    assert "✓" not in r.stdout


@pytest.mark.parametrize("call", ["bind_vfio", "revert_kernel"])
def test_the_start_script_touches_only_network_cards(machine, call):
    devbind = machine / "usertools/dpdk-devbind.py"
    devbind.parent.mkdir()
    devbind.write_text("")
    devbind.chmod(0o755)
    r, commands = script(
        machine, f"BDF={DISK} IFACE= KERNEL_DRIVER= DPDK_DIR={machine}; "
        f"{call}", "dpdk_start.sh")
    assert (r.returncode, commands) == (1, []), r.stdout + r.stderr
    assert "is not a network card" in r.stdout
    assert driver(machine) == "nvme"
    assert (machine / "sys/bus/pci/drivers/nvme/unbind").read_text() == ""


# ---- after a reboot ----

@pytest.fixture
def boot(monkeypatch, tmp_path):
    """The program that binds the cards again, as the server installs it."""
    import run_tgen_server as srv
    program, unit = tmp_path / "netgen-dpdk-rebind", tmp_path / "unit"
    monkeypatch.setattr(srv, "_DPDK_REBIND_SCRIPT_PATH", str(program))
    monkeypatch.setattr(srv, "_DPDK_REBIND_UNIT_PATH", str(unit))
    monkeypatch.setattr(srv.subprocess, "run", lambda *a, **k: None)
    install = srv._ensure_dpdk_rebind_unit_installed
    assert install()
    monkeypatch.undo()
    monkeypatch.setattr(srv, "_DPDK_REBIND_SCRIPT_PATH", str(program))
    monkeypatch.setattr(srv, "_DPDK_REBIND_UNIT_PATH", str(unit))

    registry, bound = tmp_path / "registry.json", tmp_path / "bound"
    devbind = tmp_path / "dpdk-devbind.py"
    devbind.write_text(f'#!/bin/sh\necho "$@" >> "{bound}"\n')
    devbind.chmod(0o755)
    devices = tmp_path / "devices"

    def run(vendor="0x8086\n", **kinds):
        """{address: class, or None when it can't be read}; `vendor` is the
        one of the first."""
        for pci, kind in kinds.items():
            (devices / pci).mkdir(parents=True)
            if kind is not None:
                (devices / pci / "class").write_text(kind)
            if vendor is not None:
                (devices / pci / "vendor").write_text(vendor)
            vendor = "0x8086\n"
        registry.write_text(json.dumps({"binds": [
            {"pci": pci, "driver": "vfio-pci"} for pci in kinds]}))
        text = program.read_text()
        for old, new in (("/etc/netgen/dpdk-interfaces.json", registry),
                         ("/opt/dpdk-build/usertools/dpdk-devbind.py", devbind),
                         ("/sys/bus/pci/devices", devices)):
            assert old in text
            text = text.replace(old, str(new))
        r = subprocess.run(["python3", "-c", text], capture_output=True,
                           text=True)
        return SimpleNamespace(
            code=r.returncode, said=r.stderr,
            bound=bound.read_text().split("\n")[:-1] if bound.exists() else [],
            kept=[b["pci"] for b in json.loads(registry.read_text())["binds"]])
    return SimpleNamespace(run=run, program=program, unit=unit, srv=srv,
                           install=install)


def test_a_saved_address_that_is_a_disk_now_is_left_alone(boot):
    r = boot.run(**{DISK: NVME, CARD: "0x020000\n"})
    assert r.bound == [f"--bind=vfio-pci {CARD}"]
    assert r.kept == [CARD] and r.code == 0
    assert f"{DISK} (not a network card)" in r.said


@pytest.mark.parametrize("kind", [None, ""])
def test_a_saved_address_that_can_not_be_checked_is_left_alone(boot, kind):
    r = boot.run(**{DISK: kind, CARD: "0x020000\n"})
    assert r.bound == [f"--bind=vfio-pci {CARD}"]
    assert r.kept == [DISK, CARD], "it can be a card at the next start"
    assert f"{DISK} (could not check" in r.said


@pytest.mark.parametrize("kind", ["0x020000\n", "0x020700\n"])
def test_a_saved_nvidia_card_stays_with_linux(boot, kind):
    r = boot.run(**{DISK: kind, CARD: "0x020000\n"}, vendor="0x15b3\n")
    assert r.bound == [f"--bind=vfio-pci {CARD}"]
    assert r.kept == [CARD] and r.code == 0
    assert f"{DISK} (DPDK uses NVIDIA cards with their Linux driver)" in r.said


def test_a_saved_card_whose_maker_is_not_known_is_left_alone(boot):
    r = boot.run(**{DISK: "0x020000\n", CARD: "0x020000\n"}, vendor=None)
    assert r.bound == [f"--bind=vfio-pci {CARD}"] and r.kept == [DISK, CARD]


def test_the_program_of_an_older_version_is_replaced(boot):
    new = boot.program.read_text()
    boot.program.write_text("# binds everything\n")
    assert boot.install()
    assert boot.program.read_text() == new
    assert os.access(boot.program, os.X_OK)
    assert sorted(p.name for p in boot.program.parent.glob("netgen-*")) == [
        "netgen-dpdk-rebind"]


def test_the_server_replaces_it_at_its_start(boot):
    """Only where it is in use: other servers do not get one."""
    import inspect
    start = inspect.getsource(boot.srv.main)
    step = re.search(r"    if os\.path\.isfile\(_DPDK_REBIND_SCRIPT_PATH\)"
                     r".*?_ensure_dpdk_rebind_unit_installed\(\)\n", start,
                     re.S)[0]
    step = "if True:\n" + step
    exec(step, vars(boot.srv))
    new = boot.program.read_text()
    boot.program.write_text("# binds everything\n")
    exec(step, vars(boot.srv))
    assert boot.program.read_text() == new
    boot.program.unlink()
    exec(step, vars(boot.srv))
    assert not boot.program.exists()
