"""The disks of the server for the console: what fills one, and when and how the
main disk may get bigger. No drive is touched here: lsblk, lvs and wipefs are
made up. It was done for real on virtual servers with LVM."""
import json
import os
import re
import shutil
import subprocess
import time
import types

import pytest

import tests.admin_console_host  # noqa: F401  sets the database before the server's import
import run_tgen_server as srv
from tests._admin_page import health, run_page
from utils import server_disks as sd

GB = 1024 ** 3
ROOT = "/dev/mapper/vg-root"
VOLUME = ["vg", "root", ROOT, "ext4"]


# ─── What fills a disk ───

def test_the_folder_that_has_it_all_is_named_and_not_the_one_above():
    sizes = {"/": 380e6, "/root": 230e6, "/root/models": 62e6, "/root/models/a": 62e6,
             "/root/runs": 85e6, **{f"/root/runs/{n}": 3e6 for n in range(25)},
             "/root/.cache": 54e6, "/root/.cache/hub": 53e6, "/swap.img": 64e6,
             "/var": 40e6, "/var/lib": 38e6, "/var/lib/docker": 36e6, "/var/lib/docker/overlay2": 35e6}
    folders = lambda p: p != "/swap.img"
    assert sd.pick_largest(sizes, "/", folders) == [
        "/root/runs", "/swap.img", "/root/models/a", "/root/.cache/hub", "/var/lib/docker"]


def test_never_more_than_asked_for():
    sizes = {"/d": 1000, **{f"/d/{n}": 100 - n for n in range(40)}}
    assert sd.pick_largest(sizes, "/d", most=5) == [f"/d/{n}" for n in range(5)]
    assert sd.pick_largest({"/d": 10}, "/d") == []


def du_works():
    try:
        return subprocess.run(["du", "--threshold=1M", "--null", "--all", "."], capture_output=True).returncode == 0
    except OSError:
        return False


def looked(path):
    sd.largest_start(path)
    for _ in range(200):
        state = sd.largest_state()
        if not state["running"]:
            return state
        time.sleep(.05)
    raise AssertionError("it did not end")


@pytest.fixture
def disk(tmp_path, monkeypatch):
    """A folder that counts as a disk, with a small du in the place of the real one"""
    top = os.path.realpath(tmp_path)
    mounts = [["/dev/x", top, "ext4", "rw"]]
    monkeypatch.setattr(sd, "_mounts", lambda: mounts)
    monkeypatch.setattr(sd, "_largest", {"path": "", "running": False, "folders": [], "error": "", "when": ""})
    return types.SimpleNamespace(top=top, mounts=mounts, say=lambda *lines, code=0: monkeypatch.setattr(
        sd, "_du", lambda _top: ["sh", "-c", f"printf '{''.join(f'{kb}\\t{path}\\000' for kb, path in lines)}'; exit {code}"]))


def test_largest(disk):
    os.makedirs(f"{disk.top}/my models/a")
    disk.say((3000000, disk.top), (2500000, f"{disk.top}/my models"), (2400000, f"{disk.top}/my models/a"), code=1)
    state = looked(disk.top)
    assert state["error"] == "" and state["when"] and state["hidden_mb"] >= 0
    assert state["folders"] == [
        {"path": f"{disk.top}/my models/a", "size_mb": 2343, "folder": True, "note": ""}]


def test_it_says_when_nothing_could_be_read(disk, monkeypatch):
    disk.say(code=1)
    monkeypatch.setattr(sd.shutil, "disk_usage", lambda _p: types.SimpleNamespace(total=9 * GB, used=8 * GB, free=GB))
    assert looked(disk.top)["error"] == "The folders could not be read."


def test_space_that_no_folder_shows(disk, monkeypatch):
    disk.say((10 * 1024 ** 2, disk.top), (9 * 1024 ** 2, f"{disk.top}/a"))
    monkeypatch.setattr(sd.shutil, "disk_usage", lambda _p: types.SimpleNamespace(total=99 * GB, used=60 * GB, free=GB))
    assert looked(disk.top)["hidden_mb"] == 50 * 1024


def test_one_at_a_time_and_it_can_be_stopped(disk, monkeypatch):
    disk.mounts.append(["/dev/y", "/other", "ext4", "rw"])
    monkeypatch.setattr(sd, "_du", lambda _top: ["sleep", "30"])
    sd.largest_start(disk.top)
    assert sd.largest_start(disk.top)["running"]            # a second click
    with pytest.raises(sd.Wrong, match="still looks at"):
        sd.largest_start("/other")
    sd.largest_stop()
    for _ in range(100):
        if not sd.largest_state()["running"]:
            break
        time.sleep(.05)
    state = sd.largest_state()
    assert not state["running"] and state["stopped"] and state["error"] == ""


def test_a_slow_disk_is_given_up(disk, monkeypatch):
    monkeypatch.setattr(sd, "_du", lambda _top: ["sleep", "30"])
    monkeypatch.setattr(sd, "LARGEST_LIMIT", .2)
    assert "slow" in looked(disk.top)["error"]


def test_only_a_disk_can_be_looked_at(disk):
    for path in ("", "/etc", disk.top + "/", "--files0-from=/etc/shadow"):
        with pytest.raises(sd.Wrong):
            sd.largest_start(path)


def test_du_leaves_other_disks_out(disk):
    disk.mounts += [["/dev/y", f"{disk.top}/a[1] b", "ext4", "rw"], ["/dev/z", disk.top + "2", "ext4", "rw"]]
    command = sd._du(disk.top)
    assert f"--exclude={disk.top}/a\\[1\\] b" in command and not any(disk.top + "2" in c for c in command)
    assert command[-2:] == ["--", disk.top] and "--one-file-system" in command


@pytest.mark.skipif(not du_works(), reason="needs the du of Linux")
def test_with_the_real_du(disk, monkeypatch):
    monkeypatch.setattr(sd, "SMALLEST_MB", 1)
    os.makedirs(f"{disk.top}/big")
    with open(f"{disk.top}/big/file", "wb") as file:
        file.write(b"x" * 5 * 1024 ** 2)
    assert [f["path"] for f in looked(disk.top)["folders"]] == [f"{disk.top}/big/file"]


# ─── A bigger main disk ───

def drive(name, size=2000 * GB, **more):
    return {"name": name, "path": f"/dev/{name}", "type": "disk", "size": size, "fstype": None, "mountpoint": None,
            "model": "Fast Disk ", "serial": f"S-{name}", "ro": False, "rm": False, "tran": "nvme", "log-sec": 512, **more}


def part(name, **more):
    return drive(name, type="part", model=None, serial=None, **more)


def with_root(**more):
    return drive("nvme0n1", 480 * GB, children=[
        part("nvme0n1p1", fstype="vfat", mountpoint="/boot/efi"), part("nvme0n1p2", fstype="ext4", mountpoint="/boot"),
        part("nvme0n1p3", fstype="LVM2_member", children=[
            {"name": "vg-root", "path": ROOT, "type": "lvm", "size": 440 * GB, "fstype": "ext4", "mountpoint": "/"}])], **more)


@pytest.fixture
def server(monkeypatch, tmp_path):
    """A server with its main disk on LVM and one empty drive, sdb"""
    it = types.SimpleNamespace(
        mounts=[["/dev/nvme0n1p2", "/boot", "ext4", "rw"], [ROOT, "/", "ext4", "rw"]],
        drives=[with_root(), drive("sdb", tran="sata")], signs={}, blank=True, boot=True, runs=[], lister="lsinitramfs",
        files={"initrd.img-6.8": "kernel/drivers/ata/ahci.ko.zst\nkernel/drivers/scsi/sd_mod.ko.zst\n"},
        volume={"lv_name": "root", "vg_name": "vg", "lv_size": str(440 * GB), "lv_layout": "linear",
                "vg_free": "0", "vg_missing_pv_count": "0"}, total=433 * GB)

    def ask(*command, limit=15):
        if command[0] == "lsblk":
            return json.dumps({"blockdevices": it.drives})
        if command[0] == "lvs":
            return json.dumps({"report": [{"lv": [it.volume]}]})
        if command[0] in ("lsinitramfs", "lsinitrd"):
            if command[0] != it.lister:
                raise FileNotFoundError(2, "", command[0])
            return it.files.get(os.path.basename(command[1]), "")
        assert command[:2] == ("wipefs", "--no-act")
        found = it.signs.get(command[2], "")
        if isinstance(found, Exception):
            raise found
        return found

    real = os.stat
    monkeypatch.setattr(sd, "_ask", ask)
    monkeypatch.setattr(sd, "_mounts", lambda: it.mounts)
    monkeypatch.setattr(sd, "_is_blank", lambda path, size: it.blank)
    (tmp_path / "boot").mkdir()
    (tmp_path / "boot" / "initrd.img-6.8").write_text("")
    monkeypatch.setattr(sd, "BOOT", str(tmp_path / "boot"))
    monkeypatch.setattr(sd.os, "uname", lambda: types.SimpleNamespace(release="6.8"))
    monkeypatch.setattr(sd.os, "stat", lambda path, *a, **k: types.SimpleNamespace(st_dev=-1 if it.boot else real("/").st_dev)
                        if path == str(tmp_path / "boot") else real(path, *a, **k))
    monkeypatch.setattr(sd.shutil, "disk_usage", lambda _p: types.SimpleNamespace(total=it.total, used=1, free=1))
    (tmp_path / "initramfs.conf").write_text("# MODULES=dep\nMODULES=most\n")
    monkeypatch.setattr(sd, "INITRAMFS", str(tmp_path))
    sd._drivers_in.cache_clear()
    monkeypatch.setattr(sd, "LVM_DEVICES", str(tmp_path / "system.devices"))
    monkeypatch.setattr(sd, "SYS", str(tmp_path / "sys"))
    it.grows = False
    monkeypatch.setattr(sd, "GROW_LOG", str(tmp_path / "log"))
    monkeypatch.setattr(sd, "_grows", lambda: it.grows)

    def grow_now(volume, drive, more, before_mb):
        assert before_mb == it.total // 1024 ** 2
        it.runs.append((volume, drive, more))
        it.grows = True
        (tmp_path / "log").write_text(json.dumps({"drive": drive, "before_mb": before_mb, "started_at": "x"}) + "\n")
    monkeypatch.setattr(sd, "_grow_now", grow_now)
    it.tmp = tmp_path
    for name in ("sdb", "sdc", "nvme1n1"):
        on_a_card(tmp_path, name)
    return it


def on_a_card(tmp, name, card="0000:01:00.0", driver="sd", loaded=False):
    """A drive below a card whose driver is part of the kernel, or is loaded"""
    top = tmp / "sys"
    folder, module = top / "devices" / card, top / "module" / driver
    (folder / "block" / name).mkdir(parents=True, exist_ok=True)
    module.mkdir(parents=True, exist_ok=True)
    if loaded:
        (module / "initstate").write_text("live")
    (folder / "driver").mkdir(exist_ok=True)
    for link, to in ((folder / "driver" / "module", module), (top / "block" / name, folder / "block" / name)):
        link.parent.mkdir(exist_ok=True)
        if link.is_symlink():
            link.unlink()
        link.symlink_to(to)
    return folder


def test_an_empty_drive_can_be_added(server):
    found = sd.growth()
    assert found["can"] and not found["why"] and not found["drives_why"] and found["unused_mb"] == 0
    assert found["drives"] == [{"id": f"sdb:{2000 * GB}:S-sdb", "name": "sdb", "path": "/dev/sdb",
                                "size_mb": 2000 * 1024, "model": "Fast Disk", "why": ""}]


@pytest.mark.parametrize("change, why", [
    ({"mountpoint": "/data1", "fstype": "xfs"}, "In use: /data1."),
    ({"mountpoint": "[SWAP]", "fstype": "swap"}, r"In use: \[SWAP\]"),
    ({"children": [part("sdb1", fstype="xfs", mountpoint="/data1")]}, "In use: /data1."),
    ({"children": [part("sdb1", fstype="ntfs")]}, r"It has partitions \(ntfs\)"),
    ({"children": [part("sdb1")]}, "It has partitions, so"),
    ({"children": [{**part("md0"), "type": "raid1"}], "fstype": "linux_raid_member"}, "It has RAID, LVM"),
    ({"fstype": "xfs"}, "not empty: xfs"),
    ({"fstype": "ceph_bluestore"}, "not empty: ceph_bluestore"),
    ({"fstype": "LVM2_member"}, "not empty: LVM2_member"),
    ({"ro": True}, "only be read"),
    ({"ro": "1"}, "only be read"),
    ({"rm": True}, "unplugged"),
    ({"tran": "usb"}, "unplugged"),
    ({"tran": "iscsi"}, "network"),
    ({"tran": "fc"}, "network"),
    ({"size": 4 * GB}, "too small"),
    ({"log-sec": 4096}, "another size"),
])
def test_drives_that_are_never_offered(server, change, why):
    server.drives[1].update(change)
    found = sd.growth()
    assert found["drives"][0]["why"] and re.search(why, found["drives"][0]["why"])
    with pytest.raises(sd.Wrong, match="can't be added"):
        sd.grow_start(found["drives"][0]["id"], "sdb")
    assert server.runs == []


def test_a_drive_that_is_reached_over_a_network(server):
    server.drives[1] = drive("nvme1n1")
    folder = server.tmp / "sys" / "block" / "nvme1n1" / "device"
    folder.mkdir(parents=True)
    for place in (folder, folder / "nvme1"):        # with several cards it is below none
        place.mkdir(exist_ok=True)
        (place / "transport").write_text("pcie\n")
        assert sd.growth()["drives"][0]["why"] == ""
        (place / "transport").write_text("tcp\n")
        assert "network" in sd.growth()["drives"][0]["why"]
        (place / "transport").unlink()


def test_one_drive_with_two_cables(server):
    server.drives.append(drive("sdc", tran="sas", serial="S-sdb"))
    assert ["more than once" in d["why"] for d in sd.growth()["drives"]] == [True, True]
    server.drives[1:] = [drive("sdb", serial=None), drive("sdc", serial="")]         # a virtual server has none
    assert [d["why"] for d in sd.growth()["drives"]] == ["", ""]


def test_signs_of_data(server):
    server.signs["/dev/sdb"] = "DEVICE OFFSET TYPE UUID LABEL\nsdb 0x1fe gpt"
    assert "partition table" in sd.growth()["drives"][0]["why"]
    server.signs["/dev/sdb"] = subprocess.CalledProcessError(1, "wipefs")
    assert "Another part of the system" in sd.growth()["drives"][0]["why"]
    server.signs.clear()
    server.blank = False
    assert "There is data on it" in sd.growth()["drives"][0]["why"]


def test_is_blank_looks_all_over_the_drive(tmp_path):
    path, size = str(tmp_path / "drive"), 600 * 1024 ** 2
    with open(path, "wb") as file:
        file.truncate(size)
    assert sd._is_blank(path, size)
    for place in (0, 4097, 3 * 1024 ** 2, 100 * (size // 256), size - 1, size - 2 * 1024 ** 2):
        with open(path, "r+b") as file:
            file.seek(place)
            file.write(b"x")
        assert not sd._is_blank(path, size), place
        with open(path, "r+b") as file:
            file.seek(place)
            file.write(b"\0")
    assert sd._is_blank(path, size)


@pytest.mark.parametrize("change, why", [
    (lambda s: s.mounts.append(["/dev/nvme0n1p1", "/", "ext4", "rw"]), "not set up with LVM"),
    (lambda s: s.mounts.append(["rpool/ROOT", "/", "zfs", "rw"]), "not set up with LVM"),
    (lambda s: s.mounts.append([ROOT, "/", "btrfs", "rw"]), "btrfs"),
    (lambda s: s.volume.update(lv_layout="raid,raid1"), "special way"),
    (lambda s: s.volume.update(vg_missing_pv_count="1"), "missing"),
])
def test_main_disks_that_are_left_alone(server, change, why):
    change(server)
    found = sd.growth()
    assert not found["can"] and why in found["why"]
    for id_ in ("", found["drives"][0]["id"]):
        with pytest.raises(sd.Wrong, match=why):
            sd.grow_start(id_, "sdb")
    assert server.runs == []


@pytest.mark.parametrize("change, why", [
    (lambda s: setattr(s, "boot", False), "boot partition"),
    (lambda s: (s.tmp / "initramfs.conf").write_text("MODULES=dep\n"), "not certain"),
    (lambda s: (s.tmp / "system.devices").write_text(""), "not certain"),
    (lambda s: s.drives[0]["children"][2].update(type="crypt"), "encrypted"),
])
def test_no_second_drive_where_the_server_might_not_start(server, change, why):
    change(server)
    server.volume["vg_free"] = str(300 * GB)
    found = sd.growth()
    assert found["can"] and why in found["drives_why"] and found["unused_mb"] == 300 * 1024
    with pytest.raises(sd.Wrong, match=why):
        sd.grow_start(found["drives"][0]["id"], "sdb")
    sd.grow_start()                     # its own space is no such danger
    assert server.runs == [(VOLUME, "", "-l +100%FREE")]


def test_the_driver_of_the_drive_has_to_be_in_the_start_files(server):
    on_a_card(server.tmp, "sdb", "0000:3b:00.0", "megaraid_sas", loaded=True)
    found = sd.growth()
    assert "don't have the driver megaraid_sas. Write them again" in found["drives"][0]["why"] and not found["drives_why"]
    with pytest.raises(sd.Wrong, match="megaraid_sas"):
        sd.grow_start(found["drives"][0]["id"], "sdb")
    server.files["initrd.img-6.8"] += "kernel/drivers/scsi/megaraid/megaraid_sas.ko\n"
    os.utime(server.tmp / "boot" / "initrd.img-6.8", (1, 1))        # written again
    assert sd.growth()["drives"][0]["why"] == ""
    sd._drivers_in.cache_clear()
    server.lister = "lsinitrd"                          # Ubuntu 26.04
    assert sd.growth()["drives"][0]["why"] == ""
    # A newer kernel is there, which the next start takes.
    (server.tmp / "boot" / "initrd.img-7.0").write_text("")
    (server.tmp / "boot" / "initrd.img").symlink_to("initrd.img-7.0")
    server.files["initrd.img-7.0"] = "kernel/drivers/scsi/sd_mod.ko.zst\n"
    assert "megaraid_sas" in sd.growth()["drives"][0]["why"]


def test_a_driver_that_is_part_of_the_kernel(server):
    server.files["initrd.img-6.8"] = "kernel/fs/xfs.ko\n"
    assert sd.growth()["drives"][0]["why"] == ""


def test_the_driver_of_a_drive_that_could_have_several_cards(server):
    """As an HPE boot controller: /sys/devices/virtual/nvme-subsystem/..."""
    server.drives[1] = drive("nvme1n1")
    top = server.tmp / "sys"
    card = on_a_card(server.tmp, "x", "0000:5d:00.0", "nvme", loaded=True)
    (card / "nvme" / "nvme1").mkdir(parents=True)
    subsystem = top / "devices" / "virtual" / "nvme-subsys1"
    (subsystem / "nvme1n1").mkdir(parents=True)
    (subsystem / "nvme1n1" / "device").symlink_to(subsystem)
    (top / "block" / "nvme1n1").unlink()
    (top / "block" / "nvme1n1").symlink_to(subsystem / "nvme1n1")
    assert sd.growth()["drives"][0]["why"] == "It is empty, but the server might not find it when it starts."
    (subsystem / "nvme1").symlink_to(card / "nvme" / "nvme1")
    assert "don't have the driver nvme." in sd.growth()["drives"][0]["why"]
    server.files["initrd.img-6.8"] += "kernel/drivers/nvme/host/nvme.ko.zst\n"
    os.utime(server.tmp / "boot" / "initrd.img-6.8", (1, 1))
    assert sd.growth()["drives"][0]["why"] == ""


def test_start_files_that_can_not_be_read(server):
    server.lister = ""
    assert sd.growth()["drives"][0]["why"] == "It is empty, but the server might not find it when it starts."


def test_a_later_setting_of_the_start_files_counts(server):
    (server.tmp / "conf.d").mkdir()
    (server.tmp / "conf.d" / "driver-policy").write_text("MODULES=dep\n")
    assert "not certain" in sd.growth()["drives_why"]


def test_a_resize_that_stopped_half_way_can_go_on(server):
    server.volume["lv_size"] = str(2440 * GB)
    assert sd.growth()["unused_mb"] == (2440 - 433) * 1024
    sd.grow_start()
    assert server.runs == [(VOLUME, "", "")]        # only the file system is left
    server.volume["lv_size"] = str(441 * GB)        # what the file system needs for itself
    assert sd.growth()["unused_mb"] == 0


@pytest.mark.parametrize("size, left, more", [
    (None, 0, "-l +100%FREE"), (300 * 1024, 0, "-l +100%FREE"), (300 * 1024 - 3, 0, "-l +100%FREE"),
    (100 * 1024, 0, "-L +102400m"), (1024, 0, "-L +1024m"),
    (None, 50, "-l +100%FREE"), (100 * 1024, 50, "-L +51200m"), (40 * 1024, 50, ""),
])
def test_a_part_of_the_unused_space(server, size, left, more):
    server.volume.update(vg_free=str(300 * GB), lv_size=str((433 + left) * GB))
    sd.grow_start(size_mb=size)
    assert server.runs == [(VOLUME, "", more)]


@pytest.mark.parametrize("size", [0, -5, 1023, 301 * 1024])
def test_not_more_than_there_is(server, size):
    server.volume["vg_free"] = str(300 * GB)
    with pytest.raises(sd.Wrong, match="1 GB to 300 GB"):
        sd.grow_start(size_mb=size)
    assert server.runs == []


def test_the_name_has_to_be_typed_and_the_drive_must_be_the_same(server):
    id_ = sd.growth()["drives"][0]["id"]
    for typed in ("", "/dev/sdb", "sdc", "SDB"):
        with pytest.raises(sd.Wrong, match="Type sdb"):
            sd.grow_start(id_, typed)
    server.drives[1]["serial"] = "another one"
    with pytest.raises(sd.Wrong, match="not there any more"):
        sd.grow_start(id_, "sdb")
    with pytest.raises(sd.Wrong, match="no unused space"):
        sd.grow_start()
    assert server.runs == []
    state = sd.grow_start(sd.growth()["drives"][0]["id"], "sdb")
    assert state["running"] and state["drive"] == "/dev/sdb"
    with pytest.raises(sd.Wrong, match="getting bigger now"):
        sd.grow_start(id_, "sdb")


# ─── The script, with made-up programs ───

@pytest.fixture
def script(tmp_path, monkeypatch):
    """run(answers) -> (state, [programs that ran])"""
    bin_, log, says = tmp_path / "bin", tmp_path / "ran", tmp_path / "says"
    bin_.mkdir()
    says.mkdir()
    # One program with many names: macOS checks each new one, which takes time.
    (bin_ / "any").write_text(f'''#!/bin/sh
name=$(basename "$0")
echo "$name" "$@" >>"{log}"
cat "{says}/$name" 2>/dev/null
exit "$(cat "{says}/$name.code" 2>/dev/null || echo 0)"
''')
    (bin_ / "any").chmod(0o755)
    for name in ("wipefs", "pvcreate", "vgextend", "lvextend", "resize2fs", "xfs_growfs", "pvs", "vgreduce", "pvremove"):
        (bin_ / name).symlink_to("any")
    grow = sd._GROW.replace("PATH=/usr/sbin:/usr/bin:/sbin:/bin", f"PATH={bin_}:/usr/bin:/bin")
    assert grow != sd._GROW
    monkeypatch.setattr(sd, "_GROW", grow)
    monkeypatch.setattr(sd.systemd_scope, "outside_of_the_service", lambda *a, **k: [])
    monkeypatch.setattr(sd, "GROW_LOG", str(tmp_path / "log of it"))

    def run(drive="/dev/sdb", fs="ext4", more="", **answers):
        log.write_text("")
        for name, (said, code) in answers.items():
            (says / name).write_text(said and said + "\n")
            (says / f"{name}.code").write_text(str(code))
        sd._grow_now(["vg", "root", ROOT, fs], drive, more, 1000)
        assert sd.grow_state()["running"] or sd._grow_process.returncode is not None
        sd._grow_process.wait(20)
        return sd.grow_state(), log.read_text().splitlines()
    yield run
    sd._grow_process = None


def test_the_steps_for_a_drive(script):
    state, ran = script()
    assert not state["running"] and not state["error"] and state["after_mb"] and state["ended_at"]
    assert state["before_mb"] == 1000 and state["drive"] == "/dev/sdb" and state["started_at"]
    assert ran == ["wipefs --no-act /dev/sdb", "pvcreate /dev/sdb", "vgextend vg /dev/sdb",
                   "lvextend -l +100%PVS vg/root /dev/sdb", f"resize2fs {ROOT}"]
    assert script(fs="xfs")[1][-1] == "xfs_growfs /"


def test_the_steps_for_unused_space(script):
    for more in ("-l +100%FREE", "-L +2048m"):
        assert script("", more=more)[1] == [f"lvextend {more} vg/root", f"resize2fs {ROOT}"]
    assert script("")[1] == [f"resize2fs {ROOT}"]       # only the file system is left


@pytest.mark.parametrize("answers, says, last", [
    ({"wipefs": ("sdb 0x1fe gpt", 0)}, "not empty any more. Nothing was changed.", "wipefs --no-act /dev/sdb"),
    ({"wipefs": ("", 1)}, "could not be read. Nothing was changed.", "wipefs --no-act /dev/sdb"),
    ({"pvcreate": ("Cannot use /dev/sdb: device is rejected by filter config", 5)},
     "could not be prepared. The main disk is as it was. The system said: Cannot use /dev/sdb", "pvcreate /dev/sdb"),
    ({"vgextend": ("no", 5)}, "could not be added. The main disk is as it was.", "pvremove /dev/sdb"),
    ({"lvextend": ("no", 5), "pvs": ("  0", 0)}, "could not be made bigger. It is as it was.", "pvremove /dev/sdb"),
    ({"lvextend": ("no", 5), "pvs": ("  4096", 0)}, "could not be made bigger",
     "pvs --noheadings --nosuffix --units b -o pv_used /dev/sdb"),
    ({"resize2fs": ("no", 1)}, "Nothing is lost: take the unused space", f"resize2fs {ROOT}"),
])
def test_a_step_that_fails(script, answers, says, last):
    state, ran = script(**answers)
    assert says in state["error"] and not state["running"] and ran[-1] == last


def test_netgen_was_started_again_meanwhile(monkeypatch, tmp_path):
    """The log and systemd know how far it is, not this process."""
    monkeypatch.setattr(sd, "GROW_LOG", str(tmp_path / "log"))
    monkeypatch.setattr(sd, "_grow_process", None)
    unit = {"says": "inactive\n"}
    asked = []

    def run(command, **_):
        asked.append(command)
        return types.SimpleNamespace(stdout=unit["says"])
    monkeypatch.setattr(sd.subprocess, "run", run)
    assert sd.grow_state() == {"running": False, "error": ""}           # never
    (tmp_path / "log").write_text('{"drive": "/dev/sdb", "before_mb": 5, "started_at": "x"}\nresizing\n')
    for says in ("active\n", "activating\n"):
        unit["says"] = says
        state = sd.grow_state()
        assert state["running"] and not state["error"] and state["drive"] == "/dev/sdb" and state["after_mb"]
        with pytest.raises(sd.Wrong, match="getting bigger now"):
            sd.grow_start()
    assert asked[-1] == ["systemctl", "is-active", "netgen-main-disk.service"]
    unit["says"] = "inactive\n"
    assert sd.grow_state()["error"] == "It stopped before its end. The system said: resizing"
    with open(tmp_path / "log", "a") as file:
        file.write("DONE\n")
    state = sd.grow_state()
    assert not state["running"] and not state["error"] and state["ended_at"]


def test_it_runs_as_a_unit_with_one_name(monkeypatch, tmp_path):
    monkeypatch.setattr(sd.systemd_scope, "has_systemd_run", lambda: True)
    monkeypatch.setattr(sd.systemd_scope.os, "geteuid", lambda: 0)
    monkeypatch.setattr(sd.systemd_scope.os.path, "isdir", lambda _p: True)
    assert "--unit=netgen-main-disk" in sd.systemd_scope.outside_of_the_service("x", unit=sd.GROW_UNIT)
    assert not any("--unit" in word for word in sd.systemd_scope.outside_of_the_service("x"))


def test_nothing_in_the_script_is_replaced_by_systemd():
    assert "${" not in sd._GROW and "$$" not in sd._GROW and "--yes" not in sd._GROW.replace("with --yes", "")


# ─── The calls ───

@pytest.fixture
def web(server, monkeypatch):
    monkeypatch.setattr(srv, "_busy_refusal", lambda *a, **k: None)
    return srv.app.test_client()


def test_growth_and_grow(web, server):
    found = web.get("/api/admin/disks/growth").get_json()
    assert found["can"] and "_volume" not in found and found["now"]["running"] is False
    refused = web.post("/api/admin/disks/grow", json={"drive": found["drives"][0]["id"]})
    assert refused.status_code == 400 and refused.get_json()["error"] == "Type sdb to confirm."
    done = web.post("/api/admin/disks/grow", json={"drive": found["drives"][0]["id"], "confirm": "sdb"})
    assert done.status_code == 200 and server.runs == [(VOLUME, "/dev/sdb", "")]
    assert web.get("/api/admin/disks/grow").get_json()["running"] is True


def test_the_size_in_the_call(web, server):
    server.volume["vg_free"] = str(300 * GB)
    for size in ("20", 20.5, True, [1]):
        assert web.post("/api/admin/disks/grow", json={"size_mb": size}).status_code == 400
    assert web.post("/api/admin/disks/grow", json={"size_mb": 20480}).status_code == 200
    assert server.runs == [(VOLUME, "", "-L +20480m")]


def test_not_while_something_is_installed(web, server, monkeypatch):
    monkeypatch.setattr(srv, "_busy_refusal", lambda *a, **k: {"error": "An install runs.", "code": "BUSY", "can_force": False})
    server.volume["vg_free"] = str(300 * GB)
    assert web.post("/api/admin/disks/grow", json={}).status_code == 409 and server.runs == []


def test_who_may(web):
    roles = {(rule.rule, method): srv.app.view_functions[rule.endpoint].required_role
             for rule in srv.app.url_map.iter_rules() if rule.rule.startswith("/api/admin/disks/")
             for method in rule.methods & {"GET", "POST"}}
    assert roles == {("/api/admin/disks/largest", "GET"): "operator", ("/api/admin/disks/largest", "POST"): "operator",
                     ("/api/admin/disks/growth", "GET"): "operator", ("/api/admin/disks/grow", "GET"): "operator",
                     ("/api/admin/disks/grow", "POST"): "admin"}


def test_a_server_without_lvm_programs(web, monkeypatch):
    def gone(*_a, **_k):
        raise FileNotFoundError(2, "No such file", "lvs")
    monkeypatch.setattr(sd, "_report", gone)
    answer = web.get("/api/admin/disks/growth")
    assert answer.status_code == 500 and "the program for it: lvs" in answer.get_json()["error"]


def test_all_mounted_disks_are_in_the_answer(monkeypatch, tmp_path):
    lines = "".join(f"/dev/sd{n} /data{n} xfs rw 0 0\n" for n in range(30))
    (tmp_path / "mounts").write_text("/dev/root / ext4 rw 0 0\n/dev/root /again ext4 rw 0 0\n" + lines
                                     + "/dev/sr0 /cd iso9660 ro 0 0\n/dev/sdz /my\\040disk ext4 rw 0 0\ntmpfs /run tmpfs rw 0 0\n")
    real = open
    monkeypatch.setattr("builtins.open", lambda path, *a, **k: real(tmp_path / "mounts" if path == "/proc/mounts" else path, *a, **k))
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: types.SimpleNamespace(total=100 * GB, used=GB, free=99 * GB))
    found = {m["mountpoint"]: m for m in srv._mounted_disks()}
    assert len(found) == 33 and "/again" not in found and "/run" not in found
    assert found["/my disk"]["read_only"] is False and found["/cd"]["read_only"] is True


# ─── The page ───

def mount(path, free, total, device="/dev/sdx", **more):
    return {"mountpoint": path, "device": device, "fstype": "xfs", "total_mb": total * 1024, "free_mb": free * 1024,
            "used_pct": 100 - 100 * free // total, **more}


FULL = {"name": "Main disk", "path": "/", "free_mb": 30 * 1024, "total_mb": 437 * 1024, "free_percent": 6.9, "level": "bad"}
MOUNTS = [mount("/data1", 1600, 1800), mount("/data2", 875, 894), mount("/", 30, 437), mount("/boot", 1, 2)]
LOW = health(disks=[FULL], disk={"mounts": MOUNTS})


def console(test, answer=LOW, **extra):
    return run_page(test, health_answer=answer, extra=extra)


def test_every_disk_is_on_the_card():
    text, rows, options = console("""return [t.text('#disk-rows'), t.all('#disk-rows .meter').length,
                                            t.all('#disk-pick option').map(o => o.textContent)];""")
    assert rows == 4 and "/data1: 1.6 TB free of 1.8 TB (89% free)" in text and "/boot: 1 GB free" in text
    assert "There is room on /data1 (1.6 TB free) and /data2 (875 GB free): large folders can go there." in text
    assert options == ["Main disk (/)", "/data1", "/data2", "/boot"]


def test_the_card_says_what_a_percentage_is_and_what_a_bar(tmp_path):
    """11% beside a bar that is almost full, and 94% beside an empty one."""
    tmp = {"name": "Temporary files", "path": "/tmp", "free_mb": 138 * 1024, "total_mb": 147 * 1024, "free_percent": 94.0,
           "level": "ok", "file": "/data2/<tmp>.img"}
    text, widths = console("""return [t.text('#disk-rows'), t.all('#disk-rows .meter div').map(x => x.attr('style'))];""",
                           health(disks=[FULL, tmp], disk={"mounts": [mount("/iso", 1, 2, "/dev/loop7", file="/data1/iso.img")]}))
    assert text.startswith("The filled part of a bar is taken. The percentage is what is free.")
    assert "Main disk (/): 30 GB free of 437 GB (7% free)" in text and widths == ["width: 93.1%;", "width: 6.0%;", "width: 50.0%;"]
    # A /tmp of its own takes nothing from the main disk.
    assert "Temporary files (/tmp): 138 GB free of 147 GB (94% free) a disk of its own, in the file /data2/<tmp>.img" in text
    assert "/iso: 1 GB free of 2 GB (50% free) a disk of its own, in the file /data1/iso.img" in text


def test_the_file_behind_a_disk(monkeypatch, tmp_path):
    from utils import admin_status
    real, asked = open, []
    (tmp_path / "backing_file").write_text("/data2/tmp-150g.img\n")
    monkeypatch.setattr(admin_status.os, "stat", lambda _p: types.SimpleNamespace(st_dev=os.makedev(7, 0)))
    monkeypatch.setattr("builtins.open", lambda path, *a, **k: asked.append(path) or real(tmp_path / "backing_file", *a, **k))
    assert admin_status.file_behind("/tmp") == "/data2/tmp-150g.img"
    assert asked == [f"/sys/dev/block/{os.major(os.makedev(7, 0))}:{os.minor(os.makedev(7, 0))}/loop/backing_file"]
    monkeypatch.undo()
    assert admin_status.file_behind(str(tmp_path)) is None and admin_status.file_behind("/is/not/there") is None


def test_no_hint_without_need_or_room():
    fine = health(disks=[{**FULL, "free_mb": 300 * 1024, "free_percent": 69, "level": "ok"}], disk={"mounts": MOUNTS})
    assert "There is room" not in console("return t.text('#disk-rows');", fine)
    away = health(disks=[FULL], disk={"mounts": [mount("/nfs", 900, 1000, "srv:/x"), mount("/cd", 0, 1, read_only=True),
                                                 mount("/old", 2, 100), mount("/ro", 50, 100, read_only=True)]})
    text, bad, options = console("""return [t.text('#disk-rows'), t.all('#disk-rows .t-bad').map(e => e.textContent),
                                            t.all('#disk-pick option').map(o => o.textContent)];""", away)
    assert "There is room" not in text and "over the network" in text and "read only" in text
    assert len(bad) == 2 and bad[1].startswith("/old")          # a CD is always full
    assert options == ["Main disk (/)", "/old"]


def test_very_many_disks():
    many = health(disks=[FULL], disk={"mounts": [mount(f"/d{n}", 500, 1000) for n in range(20)] + [mount("/full", 1, 100)]})
    text = console("return t.text('#disk-rows');", many)
    assert "/d11" in text and "/d12" not in text and "/full" in text
    assert "And 8 more, all with enough space" in text


FOUND = {"path": "/", "running": False, "error": "", "when": "2027-01-01T01:00:00-08:00", "hidden_mb": 20480, "folders": [
    {"path": "/root/<b>runs", "size_mb": 87040, "folder": True, "note": ""},
    {"path": "/swap.img", "size_mb": 65536, "folder": False, "note": "Swap file: memory of the system. Don't delete it."}]}


def test_the_largest_folders_on_the_page():
    out = console("""t.$('#disk-pick').value = '/data1'; await t.click('#btn-disk-largest');
        return [t.calls.filter(c => c.method === 'POST').map(c => [c.path, c.body]), t.text('#disk-largest')];""",
                  **{"POST /api/admin/disks/largest": {"json": FOUND}})
    assert out[0] == [["/api/admin/disks/largest", {"path": "/data1"}]]
    for word in ("Largest folders of the main disk", "/root/<b>runs/", "85 GB", "Don't delete it", "About 20 GB more", "Nothing was changed"):
        assert word in out[1], word


def test_a_running_search_can_be_stopped():
    out = console("""const was = t.text('#disk-largest'); await t.click('#btn-largest-stop');
        return [was, t.calls.filter(c => c.method === 'POST').map(c => c.body), t.$('#disk-largest').hidden];""",
                  **{"GET /api/admin/disks/largest": {"json": {"path": "/", "running": True, "seconds": 65, "folders": []}},
                     "POST /api/admin/disks/largest": {"json": {"path": "/", "running": False, "stopped": True, "folders": []}}})
    assert "Looking for 1 min 5 s" in out[0] and out[1] == [{"stop": True}] and out[2] is True


GROWTH = {"can": True, "why": "", "size_mb": 437 * 1024, "unused_mb": 0, "drives_why": "", "now": {"running": False, "error": ""},
          "drives": [{"id": "sdb:1:S", "name": "sdb", "path": "/dev/sdb", "size_mb": 1800 * 1024, "model": "Fast Disk", "why": ""},
                     {"id": "sdc:1:S", "name": "sdc", "path": "/dev/sdc", "size_mb": 900 * 1024, "model": "", "why": "In use: /data2."}]}


def test_adding_a_drive_needs_its_name():
    out = console("""await t.click('#btn-disk-grow'); const shown = t.text('#disk-grow');
        const buttons = t.all('#disk-grow button').map(b => b.textContent);
        await t.click('#disk-grow button');
        const asked = t.question(), off = t.$('#ask-ok').disabled;
        t.$('#ask-input').value = 'sdb'; t.$('#ask-input').oninput(); const on = !t.$('#ask-ok').disabled;
        await t.click('#ask-ok');
        return [shown, buttons, asked, off, on, t.calls.filter(c => c.method === 'POST').map(c => [c.path, c.body]), t.text('#disk-grow')];""",
                  **{"GET /api/admin/disks/growth": {"json": GROWTH},
                     "POST /api/admin/disks/grow": {"json": {"running": True, "error": "", "before_mb": 437 * 1024}}})
    assert "In use: /data2." in out[0] and out[1] == ["Add to the main disk…"]
    for word in ("Add /dev/sdb to the main disk?", "about 2.2 TB then", "can't be taken out again", "all of it is lost", "sdb"):
        assert word in out[2], word
    assert out[3] and out[4]
    assert out[5] == [["/api/admin/disks/grow", {"drive": "sdb:1:S", "confirm": "sdb"}]]
    assert "is getting bigger" in out[6]


@pytest.mark.parametrize("answer, words, buttons", [
    ({"can": False, "why": "Not with LVM."}, ["Not with LVM."], 0),
    ({"unused_mb": 337 * 1024, "drives": []}, ["337 GB belongs to the main disk already", "no other drive"], 1),
    ({"drives_why": "No boot partition."}, ["No drive can be added here. No boot partition.", "Empty"], 0),
    ({"now": {"running": False, "error": "It stopped."}}, ["It stopped."], 1),
    ({"now": {"running": False, "error": "", "ended_at": "x", "before_mb": 102400, "after_mb": 204800}},
     ["has 200 GB now, before it had 100 GB"], 1),
])
def test_what_the_page_says_about_growing(answer, words, buttons):
    text, count = console("await t.click('#btn-disk-grow'); return [t.text('#disk-grow'), t.all('#disk-grow button').length];",
                          **{"GET /api/admin/disks/growth": {"json": {**GROWTH, **answer}}})
    for word in words:
        assert word in text, word
    assert count == buttons


def test_the_search_is_followed_through_a_lost_answer():
    running = {"json": {"path": "/", "running": True, "seconds": 1, "folders": []}}
    text = console("await t.advance(2100); await t.advance(5100); return t.text('#disk-largest');",
                   **{"GET /api/admin/disks/largest": [running, "down", {"json": FOUND}]})
    assert "/swap.img" in text


@pytest.mark.parametrize("end, says", [
    ({"running": False, "error": "", "after_mb": 774 * 1024, "ended_at": "x"}, "The main disk has 774 GB now."),
    ({"running": False, "error": "No."}, "No.")])
def test_the_end_is_told(end, says):
    run = {"json": {"running": True, "error": "", "after_mb": 500 * 1024}}
    during, toasts, text = console("""await t.click('#btn-disk-grow'); await t.click('#disk-grow button'); await t.click('#ask-ok');
        await t.advance(2100); const during = t.text('#disk-grow'); await t.advance(2100);
        return [during, t.toasts(), t.text('#disk-grow')];""",
                           **{"GET /api/admin/disks/growth": {"json": {**GROWTH, "unused_mb": 337 * 1024}},
                              "POST /api/admin/disks/grow": run, "GET /api/admin/disks/grow": [run, {"json": end}]})
    assert "it has 500 GB so far" in during and says in toasts[-1] and "337 GB belongs" in text


LAST = {"running": False, "error": "", "ended_at": "x", "before_mb": 102400, "after_mb": 204800}


@pytest.mark.parametrize("answer, says", [
    ({"json": {"running": True, "error": ""}}, "is getting bigger"),
    ({"status": 400, "json": {"error": "It is not empty any more."}}, "before it had 100 GB"),
    ({"status": 401, "json": {"error": "Sign in."}}, "before it had 100 GB")])
def test_the_last_end_does_not_stand_there_while_the_next_one_starts(answer, says):
    out = console("""await t.click('#btn-disk-grow'); const last = t.text('#disk-grow');
        await t.click('#disk-grow button'); t.$('#ask-input').value = 'sdb'; t.$('#ask-input').oninput(); await t.click('#ask-ok');
        const starts = t.text('#disk-grow'); await t.advance(3100); return [last, starts, t.text('#disk-grow')];""",
                  **{"GET /api/admin/disks/growth": {"json": {**GROWTH, "now": LAST}}, "GET /api/admin/disks/grow": {"json": {"running": True}},
                     "POST /api/admin/disks/grow": {**answer, "delay": 3000}})
    assert "before it had 100 GB" in out[0]
    assert "is getting bigger" in out[1] and "100 GB" not in out[1] and "/dev/sdb" not in out[1]
    assert says in out[2]


def test_a_new_look_says_so():
    """Reading the start files of a server can take 20 seconds."""
    out = console("""await t.click('#btn-disk-grow'); await t.advance(3100); const first = t.text('#disk-grow');
        await t.click('#btn-disk-grow'); const looks = t.text('#disk-grow'); await t.advance(3100); return [first, looks, t.text('#disk-grow')];""",
                  **{"GET /api/admin/disks/growth": {"json": GROWTH, "delay": 3000}})
    assert "/dev/sdb" in out[0] and out[0] == out[2]
    assert "Looking at the drives" in out[1] and "/dev/sdb" not in out[1]


@pytest.mark.parametrize("typed, sent, says", [
    ("337", {}, "about 774 GB then"), ("100", {"size_mb": 102400}, "about 537 GB then"),
    ("338", None, ""), ("0", None, ""), ("1.5", None, ""), ("", None, "")])
def test_how_much_of_the_unused_space(typed, sent, says):
    out = console(f"""await t.click('#btn-disk-grow'); const most = t.$('#disk-gb').value; t.$('#disk-gb').value = '{typed}';
        await t.click('#disk-grow button'); const asked = t.question(); if (asked) await t.click('#ask-ok');
        return [most, asked, t.posts('/api/admin/disks/grow').map(c => c.body), t.toasts()];""",
                  **{"GET /api/admin/disks/growth": {"json": {**GROWTH, "unused_mb": 337 * 1024 + 5}},
                     "POST /api/admin/disks/grow": {"json": {"running": True, "error": ""}}})
    assert out[0] == "337" and says in out[1] and out[2] == ([] if sent is None else [sent])
    assert (sent is None) == any("whole number from 1 to 337" in text for text in out[3])


def test_a_failed_look_is_told():
    text = console("await t.click('#btn-disk-grow'); return t.text('#disk-grow');",
                   **{"GET /api/admin/disks/growth": {"status": 500, "json": {"error": "No lsblk."}}})
    assert "The drives could not be read. No lsblk." in text
