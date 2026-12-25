"""IOMMU in the boot settings: only whole words change, and what is called
done is in the start menu afterwards."""
import shlex

import pytest

from tests.admin_console_host import server  # noqa: F401
from tests.test_admin_console_status import cpu, grub, iommu, put  # noqa: F401
from tests.test_install_dpdk_unattended import (  # noqa: F401
    server as installer, stubs)
from utils import admin_status, grub_iommu

INTEL = "GenuineIntel"
L, D = "GRUB_CMDLINE_LINUX=", "GRUB_CMDLINE_LINUX_DEFAULT="
ON = "intel_iommu=on iommu=pt"


@pytest.fixture(autouse=True)
def start_menu(tmp_path, monkeypatch):
    menu = tmp_path / "grub.cfg"
    monkeypatch.setattr(grub_iommu, "START_MENU", str(menu))
    return menu


@pytest.mark.parametrize("before, on, off", [
    (f'{L}""', f'{L}"{ON}"', f'{L}""'),
    # A person or the DPDK install wrote them into the other line.
    (f'{D}"quiet {ON}"\n{L}""', f'{D}"quiet {ON}"\n{L}""',
     f'{D}"quiet"\n{L}""'),
    (f'{D}"quiet"', f'{D}"quiet {ON}"', f'{D}"quiet"'),
    (f'{L}"intel_iommu=on,sm_on"', f'{L}"intel_iommu=on,sm_on iommu=pt"',
     f'{L}""'),
    (f'{L}"intel_iommu=off quiet iommu=off"', f'{L}"quiet {ON}"', None),
    (f'{D}"intel_iommu=off"\n{L}"{ON}"', f'{D}""\n{L}"{ON}"', None),
    (f"{L}'dyndbg=\"file a.c +p\" console=ttyS0'",
     f"{L}'dyndbg=\"file a.c +p\" console=ttyS0 {ON}'", None),
    (f'{L}"quiet" # was "splash"', f'{L}"quiet {ON}" # was "splash"',
     f'{L}"quiet" # was "splash"'),
    (f'{L}"a"\n{L}"${L[:-1]} b"', f'{L}"a"\n{L}"${L[:-1]} b {ON}"',
     f'{L}"a"\n{L}"${L[:-1]} b"'),
    (f"{L}quiet", f'{L}"quiet {ON}"', f"{L}quiet"),
    # The kernel reads each of these words.
    (f'{L}"intel_iommu=igfx_off intel_iommu=on"',
     f'{L}"intel_iommu=igfx_off intel_iommu=on iommu=pt"',
     f'{L}"intel_iommu=igfx_off"'),
    (f'{L}"intel_iommu=off,sm_on iommu=soft iommu=nopt,merge"',
     f'{L}"intel_iommu=sm_on iommu=merge {ON}"', None),
    (f'{D}"intel_iommu=sm_on"\n{L}"iommu"',
     f'{D}"intel_iommu=sm_on"\n{L}"iommu {ON}"', None),
])
def test_only_whole_words_change(server, grub, before, on, off):  # noqa: F811
    cpu(INTEL)
    for enable, after in ((True, on), (False, off)):
        if after is None:
            continue
        grub.write_text(f"GRUB_DEFAULT=0\n{before}\n")
        for _again in range(2):
            code, answer = iommu(server, enable=enable)
            assert (code, answer["success"]) == (200, True), answer
            assert grub.read_text() == f"GRUB_DEFAULT=0\n{after}\n"
        for line in after.splitlines():
            assert len(shlex.split(line, comments=True)) == 1


@pytest.mark.parametrize("line", [
    f"{L}quiet splash", f'{L}"quiet"$MORE', f'{L}"quiet \\', "GRUB_TIMEOUT=0",
    f'#{L}""'])
def test_what_can_not_be_changed_safely_stays(server, grub, line):  # noqa: F811
    cpu(INTEL)
    grub.write_text(f"{line}\n")
    code, answer = iommu(server, enable=True, reboot=True, confirm="REBOOT",
                         force=True)
    assert (code, answer["success"]) == (400, False)
    assert f"Write {ON} into GRUB_CMDLINE_LINUX" in answer["error"]
    assert grub.read_text() == f"{line}\n"
    assert not server.host.ran("update-grub") and not server.host.ran("cp")
    assert "reboot" not in str(server.host.commands)


@pytest.mark.parametrize("wrong", ["false", "true", 0, 1, None])
def test_enable_is_true_or_false(server, grub, wrong):  # noqa: F811
    cpu(INTEL)
    before = grub.read_text()
    code, answer = iommu(server, enable=wrong)
    assert code == 400 and "must be true or false" in answer["error"]
    assert grub.read_text() == before and not server.host.ran("update-grub")


def menu_with(options):
    """The normal entry, and the one for a rescue. That one gets only the
    options of GRUB_CMDLINE_LINUX."""
    return "".join(f"menuentry 'Linux' {{\n\tlinux\t/vmlinuz "
                   f"root=/dev/sda1 ro {words}\n\tinitrd\t/initrd.img\n}}\n"
                   for words in (options, f"recovery nomodeset {ON}"))


@pytest.mark.parametrize("options, right", [
    ("console=ttyS0", False), (f"{ON} console=ttyS0", True),
    # The last word counts.
    (f"{ON} console=ttyS0 intel_iommu=off", False),
    (f"intel_iommu=off {ON}", True), (f"{ON} intel_iommu=igfx_off", True),
    (f"{ON} iommu=nopt", False),
    # This one has no way back.
    (f"iommu=off {ON}", False)])
def test_the_start_menu_has_the_options(
        server, grub, start_menu, options, right):  # noqa: F811
    """A file in /etc/default/grub.d can replace the line, or add to it."""
    cpu(INTEL)
    start_menu.write_text(menu_with(options))
    code, answer = iommu(server, enable=True)
    assert (code, answer["success"]) == ((200, True) if right else (500, False))
    if not right:
        assert "have no effect" in answer["error"] and "grub.d" in answer["error"]
        assert [c[:1] for c in server.host.commands
                if c[0] in ("cp", "update-grub")] == [
            ["cp"], ["update-grub"], ["cp"], ["update-grub"]]
        assert not admin_status.reboot_reasons()


@pytest.mark.parametrize("options, right", [
    ("console=ttyS0", True), (f"console=ttyS0 {ON}", False),
    ("intel_iommu=on intel_iommu=off", True), ("iommu=pt", True)])
def test_what_is_called_off_is_off_in_the_start_menu(
        server, grub, start_menu, options, right):  # noqa: F811
    cpu(INTEL)
    grub.write_text(f'{L}"{ON}"\n')
    start_menu.write_text(menu_with(options))
    code, answer = iommu(server, enable=False)
    assert (code, answer["success"]) == ((200, True) if right else (500, False))
    if not right:
        assert "would still be switched on" in answer["error"]
        assert "grub.d" in answer["error"] and "by hand" in answer["error"]
        assert not admin_status.reboot_reasons()


@pytest.mark.parametrize("name, words, does", [
    ("amd_iommu=on", "amd_iommu=off amd_iommu=on", False),
    ("amd_iommu=on", "amd_iommu=on amd_iommu=fullflush", True),
    ("intel_iommu=on", "intel_iommu=off intel_iommu=on", True),
    ("intel_iommu=on", "my_intel_iommu=on", False)])
def test_what_the_kernel_makes_of_the_options(name, words, does):
    assert grub_iommu.in_effect(words.split(), name) == does


def test_what_a_later_word_switched_off_is_not_the_fault_of_the_bios(
        server, grub):  # noqa: F811
    cpu(INTEL)
    put(admin_status.PROC_CMDLINE, f"ro {ON} console=ttyS0 intel_iommu=off\n")
    state = admin_status.iommu_state()
    assert not state["requested"] and "BIOS" not in state["details"]
    # The options in the file are right now, but they need a reboot.
    grub.write_text(f'{L}"{ON}"\n')
    answer = iommu(server, enable=True)[1]
    assert (answer["success"], answer["reboot_needed"]) == (True, True)


def test_options_with_more_behind_them_are_running(server, grub):  # noqa: F811
    cpu(INTEL)
    put(admin_status.PROC_CMDLINE, "ro intel_iommu=on,sm_on iommu=pt\n")
    put(f"{admin_status.SYS_IOMMU}/dmar0")
    assert iommu(server, enable=True)[1]["reboot_needed"] is False
    assert iommu(server, enable=False)[1]["reboot_needed"] is True


# ─────────────────────────────── the installer, run by hand

YES = {"Change the boot settings": "y"}


@pytest.mark.parametrize("before, after", [
    (f"{L}''", f"{L}'{ON}'"), (f'{L}""', f'{L}"{ON}"'),
    (f"{D}'quiet splash'", f"{D}'quiet splash {ON}'"),
    (f"{D}quiet", f'{D}"quiet {ON}"'), (L, f'{L}"{ON}"'),
    (f'{D}"quiet intel_iommu=on"', f'{D}"quiet {ON}"'),
    # As the admin console does.
    (f'{D}"quiet"\n{L}"a" # "b"', f'{D}"quiet"\n{L}"a {ON}" # "b"'),
])
def test_the_installer_writes_into_every_kind_of_line(
        installer, before, after):  # noqa: F811
    installer.write("etc/default/grub", before + "\n")
    run = installer.by_hand(answers=YES)
    assert installer.read("etc/default/grub") == after + "\n", run
    assert run.rc == 75 and run.called("update-grub")
    # The second run finds them.
    run = installer.by_hand(answers=YES)
    assert "GRUB already has IOMMU params" in run.out
    assert installer.read("etc/default/grub") == after + "\n"


@pytest.mark.parametrize("line, more", [
    (f'{L}"x=\\"b c\\" d"', ""), ("GRUB_TIMEOUT=0", ""),
    (f'{D}"quiet"', f'{D}"console=ttyS0"'),
    (f'{D}"intel_iommu=off"\n{L}""', "")])
def test_the_installer_does_not_say_added_when_nothing_was(
        installer, line, more):  # noqa: F811
    installer.write("etc/default/grub", line + "\n")
    installer.write("etc/default/grub.d/50-cloud.cfg", more + "\n")
    run = installer.by_hand(answers=YES)
    assert installer.read("etc/default/grub") == line + "\n"
    assert "Added '" not in run.out and not run.called("update-grub")
    assert not (installer.root / "run/netgen-reboot-required").exists()
    todo = run.out[run.out.index("Still to do"):]
    assert f"Write {ON} into GRUB_CMDLINE_LINUX there by hand" in todo
