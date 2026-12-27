"""install_rdma.sh, and the DPDK install that starts it, on make-believe
servers.

It said "RDMA install complete" with exit code 0 on a server where 11 packages,
among them the test tools, could not be downloaded. The admin console showed
"finished" next to "not installed", and DPDK could still not be installed.

What stays from v0.5.369: one broken package source or one lost file must not
stop the install. What is new: the end tells the truth.
"""
from __future__ import annotations

import re

import pytest

from tests.test_install_dpdk_unattended import (  # noqa: F401  (fixtures)
    assert_ready, builds, pytestmark, server, stubs,
)

TOOLS = ["rdma-core", "ibverbs-utils", "perftest"]
FOR_DPDK = ["libibverbs-dev", "librdmacm-dev"]
EXTRAS = ["rdmacm-utils", "numactl", "infiniband-diags", "libibumad-dev",
          "libibmad-dev", "libibnetdisc-dev", "python3-pyverbs", "opensm",
          "mstflint"]
MODULES = ["ib_uverbs", "rdma_cm", "rdma_ucm", "ib_umad", "iw_cm"]


@pytest.fixture
def rdma(server):  # noqa: F811
    server.script = server.rdma_script
    return server


def installs(run):
    return [c for c in run.called("apt-get install")]


def packages(call):
    """The packages of an apt call, without its options."""
    words, out = call.split()[2:], []
    while words:
        word = words.pop(0)
        if word == "-o":
            words.pop(0)
        elif not word.startswith("-"):
            out.append(word)
    return out


def installed(server):  # noqa: F811
    return {p.name for p in (server.state / "installed").iterdir()}


# ─── what is installed ───────────────────────────────────────────────────────

def test_a_fresh_server_gets_all_of_it(rdma):
    run = rdma.run("--auto")
    assert run.rc == 0 and run.last == "RDMA-RESULT ok reason=", run
    assert installed(rdma) >= {*TOOLS, *FOR_DPDK, *EXTRAS}
    assert len(installs(run)) == 1, run
    assert "\x1b" not in run.out, "no colour codes in a log file"


def test_packages_are_installed_without_dialogs_and_take_nothing_away(rdma):
    rdma._tool(rdma.bin / "apt-get", '''
echo "ENV $DEBIAN_FRONTEND $NEEDRESTART_MODE $NEEDRESTART_SUSPEND" >> "$CALLS"
''' + _apt())
    run = rdma.run("--auto")
    assert run.rc == 0, run
    assert set(run.called("ENV")) == {"ENV noninteractive l 1"}
    for call in installs(run):
        for option in ("--force-confdef", "--force-confold", "--no-remove",
                       "--fix-missing", "APT::Sandbox::User=root",
                       "DPkg::Lock::Timeout="):
            assert option in call, call


def _apt():
    from tests.test_install_dpdk_unattended import STUBS
    return STUBS["apt-get"]


def test_only_what_is_missing_is_asked_for(rdma):
    rdma.set("checks_packages", "INSTALL perftest numactl\n"
                                "LEAVE opensm no package source has it\n")
    rdma.have("ibverbs-utils")
    run = rdma.run("--auto")
    assert [packages(c) for c in installs(run)] == [["perftest", "numactl"]]
    assert "opensm can't be installed: no package source has it" in run.out


def test_nothing_is_missing(rdma):
    rdma.set("checks_packages", "INSTALL \n")
    rdma.have("perftest", "ibverbs-utils")
    for name in ("infiniband/verbs.h", "infiniband/mlx5dv.h", "rdma/rdma_cma.h"):
        rdma.write(f"usr/include/{name}", "")
    run = rdma.run("--auto")
    assert run.rc == 0 and installs(run) == [], run
    assert "Nothing to install" in run.out


def test_the_package_folder_that_fits_is_used(rdma):
    """NVIDIA's "latest" is another version than the one installed here."""
    rdma.set("checks_sources", "SAY Using NVIDIA's folder for 3.3.0.\n"
                               "OPTIONS -o Dir::Etc::sourceparts=/x/parts\n")
    run = rdma.run("--auto")
    assert "Using NVIDIA's folder for 3.3.0." in run.out
    for call in run.called("apt-get update") + installs(run):
        assert "-o Dir::Etc::sourceparts=/x/parts" in call, call


def test_it_works_without_the_checks(rdma):
    """No answer of install_checks.py: all packages are asked for."""
    rdma._tool(rdma.bin / "python3", "exit 1")
    run = rdma.run("--auto")
    assert run.rc == 0, run
    assert set(packages(installs(run)[0])) == {*TOOLS, *FOR_DPDK, *EXTRAS}


@pytest.mark.parametrize("offered, header, asked", [
    (True, False, True), (False, False, False), (True, True, False)])
def test_the_old_package_for_nvidia_cards(rdma, offered, header, asked):
    """libmlx5-dev is gone since rdma-core 15. Only old sources have it."""
    rdma._tool(rdma.bin / "apt-cache",
               f"echo '  Candidate: {'41mlnx1' if offered else '(none)'}'")
    if not header:
        (rdma.state / "files/libibverbs-dev/usr/include/infiniband/mlx5dv.h"
         ).unlink()
    run = rdma.run("--auto")
    assert run.rc == 0, run
    assert any("libmlx5-dev" in c for c in installs(run)) is asked


# ─── once more ───────────────────────────────────────────────────────────────

def all_here(rdma):
    rdma.have("perftest", "ibverbs-utils")
    for name in ("infiniband/verbs.h", "infiniband/mlx5dv.h", "rdma/rdma_cma.h"):
        rdma.write(f"usr/include/{name}", "")


def test_the_packages_are_installed_again(rdma):
    all_here(rdma)
    rdma.set("checks_packages",
             "INSTALL \nAGAIN rdma-core=50.0-2 perftest=24.01 numactl=2.0\n"
             "KEEP mstflint no package source has this version\n")
    run = rdma.run("--auto", "--reinstall")
    assert run.rc == 0 and run.last == "RDMA-RESULT ok reason=", run
    assert len(installs(run)) == 1, run
    call = installs(run)[0]
    assert packages(call) == ["rdma-core=50.0-2", "perftest=24.01", "numactl=2.0"]
    # The same versions, nothing removed, a deleted settings file comes back,
    # and a file that can't be had is an error.
    for option in ("--reinstall", "--no-remove", "--force-confmiss",
                   "--force-confold"):
        assert option in call, call
    assert "--fix-missing" not in call
    assert "mstflint stays as it is: no package source has this version" in run.out
    assert run.called("python3")[-1].endswith("--again")


def test_only_when_it_was_asked_for(rdma):
    all_here(rdma)
    rdma.set("checks_packages", "INSTALL \nAGAIN perftest=24.01\n")
    run = rdma.run("--auto")
    assert run.rc == 0 and not any("--again" in c for c in run.called("python3"))


def test_an_opensm_at_work_is_left_alone(rdma):
    """It runs the InfiniBand network of this server."""
    all_here(rdma)
    rdma._tool(rdma.bin / "opensm", "")
    rdma.set("checks_packages", "INSTALL \nAGAIN opensm=3.3 perftest=24.01\n")
    run = rdma.run("--auto", "--reinstall")     # systemctl says "active"
    assert [packages(c) for c in installs(run)] == [["perftest=24.01"]], run
    rdma._tool(rdma.bin / "systemctl", '[ "$1" != is-active ]')
    run = rdma.run("--auto", "--reinstall")
    assert packages(installs(run)[-1]) == ["opensm=3.3", "perftest=24.01"]


def test_one_that_can_not_be_installed_again_is_named(rdma):
    all_here(rdma)
    rdma.set("checks_packages", "INSTALL \nAGAIN rdma-core=50 perftest=24 numactl=2\n")
    for name in ("perftest=24", "numactl=2"):
        (rdma.state / "unavailable" / name).write_text("")
    run = rdma.run("--auto", "--reinstall")
    assert run.rc == 0, run
    assert run.last == ("RDMA-RESULT ok reason=The RDMA tools work. Not "
                        "installed again: perftest, numactl.")


def test_no_package_can_be_installed_again(rdma):
    all_here(rdma)
    rdma.set("checks_packages", "INSTALL \nAGAIN \nKEEP perftest it is gone\n")
    run = rdma.run("--auto", "--reinstall")
    assert run.rc == 0 and installs(run) == [], run
    assert "no package could be installed again. The log says why" in run.last
    assert len(run.called("modprobe")) == len(MODULES)


# ─── something goes wrong ────────────────────────────────────────────────────

def test_one_package_that_is_gone_does_not_stop_the_others(rdma):
    (rdma.state / "unavailable/mstflint").write_text("")
    run = rdma.run("--auto")
    assert run.rc == 0 and run.last == "RDMA-RESULT ok reason=", run
    assert installed(rdma) >= {*TOOLS, *FOR_DPDK}
    assert "mstflint could not be installed" in run.out


def test_a_broken_package_source_does_not_stop_the_install(rdma):
    rdma._tool(rdma.bin / "apt-get", '''
case "$*" in update*) echo "W: GPG error: https://a.example: NO_PUBKEY 0123"
  echo "E: The repository 'https://a.example' is not signed."; exit 100;; esac
''' + _apt())
    run = rdma.run("--auto")
    assert run.rc == 0, run
    assert "Not every package source of this server works" in run.out
    assert run.out.count("NO_PUBKEY 0123") >= 1


def test_without_the_test_tools_it_is_not_complete(rdma):
    """The report: "finished", and next to it "not installed"."""
    rdma.set("checks_packages",
             "INSTALL rdma-core ibverbs-utils\nLEAVE perftest "
             "linux.mellanox.com no longer has this file\n")
    run = rdma.run("--auto")
    assert run.rc == 1, run
    assert run.last == (
        "RDMA-RESULT failed reason=Not installed: perftest (linux.mellanox.com "
        "no longer has this file). RDMA tests can't run without it.")
    assert "RDMA Is Not Ready" in run.out and "complete" not in run.out
    # The kernel part does not need the packages.
    assert len(run.called("modprobe")) == len(MODULES)
    assert rdma.read("etc/modules-load.d/netgen-rdma.conf").split()[-5:] == \
        MODULES


def test_apt_lost_a_package_that_the_checks_promised(rdma):
    (rdma.state / "unavailable/perftest").write_text("")
    run = rdma.run("--auto")
    assert run.rc == 1 and "perftest (see the apt log " in run.last, run


def test_it_waits_for_another_install(rdma):
    """A server with an NVIDIA card, netgen 0.5.430: netgen itself installed
    packages right after its first start. apt gave up at the lock of its
    folder for downloads, and ibverbs-utils was lost."""
    rdma.set("lock", "/var/cache/apt/archives/lock")
    rdma.set("lock_count", "4")
    run = rdma.run("--auto")
    assert run.rc == 0 and run.last == "RDMA-RESULT ok reason=", run
    assert installed(rdma) >= {*TOOLS, *FOR_DPDK, *EXTRAS}
    assert run.out.count("Waiting for it to finish") == 4
    assert "one by one" not in run.out


def test_it_does_not_wait_for_ever(rdma):
    rdma.set("lock_count", "1000000")
    run = rdma.run("--auto", env={"APT_LOCK_WAIT": "1"})
    assert run.rc == 1, run
    assert run.last == (
        "RDMA-RESULT failed reason=Not installed: ibverbs-utils (another "
        "program was installing packages on this server all the time, try again "
        "when it has finished), perftest (another program was installing "
        "packages on this server all the time, try again when it has "
        "finished). RDMA tests can't run without it."), run
    assert len(installs(run)) == 1      # not once more for every package


def test_only_the_list_of_cards_is_missing(rdma):
    (rdma.state / "unavailable/ibverbs-utils").write_text("")
    run = rdma.run("--auto")
    assert run.rc == 1 and run.last.endswith(
        "RDMA tests can run, but netgen can't show what the cards can do."), run


def test_the_tools_are_there_but_not_the_files_for_dpdk(rdma):
    for name in FOR_DPDK:
        (rdma.state / "unavailable" / name).write_text("")
    run = rdma.run("--auto")
    assert run.rc == 0, run
    assert run.last.startswith("RDMA-RESULT ok reason=RDMA tests can run. DPDK "
                               "can't be built for NVIDIA cards yet")


def test_a_kernel_without_the_modules(rdma):
    rdma.set("no_vfio")         # modprobe finds no module
    run = rdma.run("--auto")
    assert run.rc == 0, run
    assert "0 of 5" in run.last and "linux-modules-extra-6.8.0-1" in run.last


def test_modules_that_are_loaded_count(rdma):
    rdma.set("no_vfio")
    rdma.set("lsmod", "".join(f"{m} 1 0\n" for m in MODULES))
    run = rdma.run("--auto")
    assert run.last == "RDMA-RESULT ok reason=" and "5/5 loaded" in run.out


def test_an_old_list_of_modules_is_renewed(rdma):
    """v0.5.62: an upgrade kept the list without rdma_ucm."""
    rdma.write("etc/modules-load.d/netgen-rdma.conf", "ib_uverbs\nrdma_cm\n")
    rdma.run("--auto")
    text = rdma.read("etc/modules-load.d/netgen-rdma.conf")
    assert "rdma_ucm" in text and text.count("rdma_cm\n") == 1


def test_the_list_of_modules_can_not_be_written(rdma):
    """That is no reason to stop."""
    rdma.write("etc/modules-load.d", "a file, not a folder")
    run = rdma.run("--auto")
    assert run.rc == 0 and run.last == "RDMA-RESULT ok reason=", run
    assert "Could not write" in run.out


# ─── the last line ───────────────────────────────────────────────────────────

def test_not_root(rdma):
    run = rdma.run("--auto", env={"FAKE_UID": "1000"})
    assert run.rc == 1 and "must be run as root" in run.last, run
    assert run.last.startswith("RDMA-RESULT failed reason=")


def test_no_apt(rdma):
    (rdma.bin / "apt-get").unlink()
    run = rdma.run("--auto")
    assert run.rc == 1 and "only on Ubuntu and Debian" in run.last, run


def test_stopped_in_the_middle(rdma):
    rdma._tool(rdma.bin / "apt-get", "kill -TERM $PPID; exec /bin/sleep 1")
    run = rdma.run("--auto")
    assert run.rc != 0 and run.last.startswith("RDMA-RESULT failed "), run


def test_help_has_no_result(rdma):
    run = rdma.run("--help")
    assert run.rc == 0 and "RDMA-RESULT" not in run.out


def test_nothing_is_left_in_the_temporary_folder(rdma):
    rdma.run("--auto")
    left = {p.name for p in (rdma.root / "tmp").iterdir()}
    assert left == {"rdma_deps_install.log", "rdma_apt_update.log"}


def test_it_does_not_look_like_a_dpdk_step(rdma):
    """The DPDK install runs it inside its step 1. Its headings must not
    move the progress of the DPDK install."""
    import run_tgen_server
    run = rdma.run("--auto")
    headings = re.findall(r"^  RDMA, part \d of 4: .*$", run.out, re.M)
    assert len(headings) == 4
    for line in run.out.splitlines():
        assert not run_tgen_server._STEP_RX.search(line), line


# ─── the DPDK install sets up RDMA first ─────────────────────────────────────

@pytest.fixture
def nvidia(server):  # noqa: F811
    server.card("0x15b3")
    return server


def test_one_click_is_enough_with_an_nvidia_card(nvidia):
    run = nvidia.run("--auto", "--with-rdma")
    assert_ready(nvidia, run)
    assert installed(nvidia) >= {*TOOLS, *FOR_DPDK}
    first = run.out.index("RDMA, part 1 of 4")
    assert first < run.out.index("RDMA is set up. Going on with DPDK.")
    assert builds(run)
    assert "RDMA-RESULT ok" in run.out


def test_dpdk_says_why_rdma_could_not_be_set_up(nvidia):
    nvidia.set("checks_packages",
               "INSTALL rdma-core\nLEAVE perftest it is gone\n"
               "LEAVE libibverbs-dev it is gone\n")
    run = nvidia.run("--auto", "--with-rdma")
    assert run.rc == 1 and not builds(run), run
    assert run.last.startswith("DPDK-RESULT failed reason=DPDK needs the RDMA "
                               "files (libibverbs-dev)"), run
    assert "Not installed:" in run.last and "it is gone" in run.last


def test_dpdk_goes_on_when_only_the_rdma_tests_are_missing(nvidia):
    """It said "RDMA is set up" right below the error."""
    (nvidia.state / "unavailable/perftest").write_text("")
    run = nvidia.run("--auto", "--with-rdma")
    assert run.rc == 0 and builds(run), run
    assert "RDMA is set up" not in run.out
    assert run.last.startswith(
        "DPDK-RESULT ok reason=Not all of the RDMA tools could be installed. "
        "Not installed: perftest"), run
    assert "'Setup RDMA' in the client" in run.last


def test_without_an_nvidia_card_rdma_is_left_alone(server):  # noqa: F811
    server.card("0x8086")
    run = server.run("--auto", "--with-rdma")
    assert_ready(server, run)
    assert "RDMA, part" not in run.out and "perftest" not in installed(server)


def test_a_person_is_asked(nvidia):
    run = nvidia.by_hand()
    assert run.rc == 0 and builds(run), run
    assert "Set up RDMA now?" in run.out and "RDMA-RESULT ok" in run.out


def test_the_dpdk_build_tools_come_from_the_folder_that_fits(nvidia):
    """NVIDIA's package source has meson and ninja-build too."""
    nvidia.set("checks_sources", "OPTIONS -o Dir::Etc::sourceparts=/x/parts\n")
    run = nvidia.run("--auto", "--with-rdma")
    assert_ready(nvidia, run)
    tools = [c for c in installs(run) if "meson" in c and " -s " not in c]
    assert tools
    for call in tools:
        assert "-o Dir::Etc::sourceparts=/x/parts" in call, call
