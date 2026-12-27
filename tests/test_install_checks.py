"""What a server needs before DPDK or the RDMA tools can be installed.

A user pressed "Install DPDK" on a server with NVIDIA cards and got "failed at
step 1", then "Install RDMA tools", which said "finished" although 11 packages
could not be downloaded. NVIDIA had put a new version, signed with a new key,
into the folder that the server's package source points to.

The checks run here against a pretend server: its files are in a temporary
folder, and apt answers from a table.
"""
import http.server
import json
import os
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from resources.dpdk import install_checks as ic

REPO = Path(__file__).resolve().parents[1]
UBUNTU = "http://archive.ubuntu.com/ubuntu"
DOCA = "https://linux.mellanox.com/public/repo/doca"
ARCH = "ubuntu24.04/x86_64"


class Server:
    """An Ubuntu server with internet and an empty package system."""

    def __init__(self, root):
        self.root = root
        self.installed = {}         # package: version
        self.offers = {}            # package: address of its source
        self.needs = {}             # package: other packages
        self.effects = {}           # package: what apt says it would do
        self.sources = {UBUNTU: ""}     # address: what apt says about it
        self.gone = set()           # addresses that give 404
        self.only_here = set()      # no source has the installed version
        self.in_cache = set()       # packages whose file is still here
        self.again_code = 0
        self.answers = {"archive.ubuntu.com:80", "dpdk.org:443",
                        "github.com:443"}
        self.no_modules = set()
        self.calls = []
        self.file("/etc/os-release", 'PRETTY_NAME="Ubuntu 24.04.4 LTS"\n'
                                     'ID=ubuntu\nID_LIKE=debian\n')
        self.file("/etc/apt/sources.list.d/ubuntu.sources",
                  f"Types: deb\nURIs: {UBUNTU}/\nSuites: noble\n")
        self.file("/var/lib/apt/lists/archive_Packages", "")
        self.file("/proc/meminfo", "MemAvailable: 64000000 kB\n"
                                   "HugePages_Total: 0\n")
        for name in (*ic.RDMA_NEEDED, *ic.RDMA_FOR_DPDK, *ic.RDMA_EXTRAS,
                     *ic.DPDK_NEEDED, "git"):
            self.offers[name] = UBUNTU
        self.free = 50000

    def file(self, path, text=""):
        target = self.root / path.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        return target

    def card(self, slot, vendor="0x15b3", kind="0x020000", driver="mlx5_core"):
        self.file(f"/sys/bus/pci/devices/{slot}/vendor", vendor + "\n")
        self.file(f"/sys/bus/pci/devices/{slot}/class", kind + "\n")
        folder = self.root / "drivers" / driver
        folder.mkdir(parents=True, exist_ok=True)
        (self.root / f"sys/bus/pci/devices/{slot}/driver").symlink_to(folder)

    def nvidia(self, folder="latest", version="3.3.0", signed=False):
        """NVIDIA's network software of `version`, from this folder of its
        site. signed: the server has the key of what is in it now."""
        source = f"{DOCA}/{folder}/{ARCH}"
        self.file("/etc/apt/sources.list.d/doca.list",
                  f"deb [signed-by=/usr/share/keyrings/doca.gpg] {source} /\n")
        self.sources[source] = "" if signed else "NO_PUBKEY DC726C5E41B9CC50"
        self.installed.update({"doca-runtime": f"{version}-088000",
                               "rdma-core": "2601.0.7-1",
                               "ibverbs-utils": "2601.0.7-1"})
        for name in ("perftest", "meson", *ic.RDMA_FOR_DPDK):
            self.offers[name] = source
            self.gone.add(f"{source}/./{name}_1_amd64.deb")
        self.answers.add("linux.mellanox.com:443")

    # what the server answers

    def run(self, cmd, timeout=60, **env):
        self.calls.append(list(cmd))
        name, words = os.path.basename(cmd[0]), [
            w for i, w in enumerate(cmd[1:]) if not w.startswith("-")
            and cmd[i] != "-o"]
        if name == "dpkg-query":
            found = {p: v for p, v in self.installed.items() for w in words
                     if p == w or (w.endswith("*") and p.startswith(w[:-1]))}
            return 0, "".join(f"{p}\tinstall ok installed\t{v}\n"
                              for p, v in found.items())
        if name == "dpkg":
            return 0, "amd64\n"
        if name == "apt-config":
            return 0, ('Acquire::IndexTargets::deb::Packages::ShortDesc "x";\n'
                       + getattr(self, "apt_config", ""))
        if name == "python3":
            return (0 if "python3-pyelftools" in self.installed else 1), ""
        if name == "modinfo":
            return (1 if cmd[-1] in self.no_modules else 0), ""
        sources = self.used_sources(cmd)
        if name == "apt-cache":
            return 0, "".join(
                f"{w}:\n  Installed: (none)\n  Candidate: "
                f"{'1' if w in self.offers else '(none)'}\n"
                for w in words[1:])
        assert name == "apt-get", cmd
        if words[0] == "indextargets":
            # Only what is in the lists: nothing when update never ran.
            here = list((self.root / "var/lib/apt/lists").glob("*Packages*"))
            return 0, "\n".join(f"{s}/dists/Packages" for s in self.sources
                                if here)
        if words[0] == "update" and "--print-uris" in cmd:
            return 0, "".join(f"'{s}/dists/Packages.xz' x_Packages 0 \n"
                              for s in self.sources)
        if words[0] == "update":
            return self.update(cmd, sources, env)
        assert words[0] == "install" and "--print-uris" in cmd, cmd
        if "--reinstall" in cmd:
            return self.once_more(words[1:], sources)
        return self.plan(words[1:], sources)

    def once_more(self, names, folder):
        out = ""
        for name, version in (n.split("=") for n in names):
            assert self.installed[name] == version, "never another version"
            if name in self.only_here:
                out += (f"Reinstallation of {name} is not possible, it cannot "
                        f"be downloaded.\n")
            elif name not in self.in_cache:
                out += (f"'{self.offers[name]}/{name}_{version}_amd64.deb' "
                        f"{name}_{version}_amd64.deb 1000 SHA\n")
        return self.again_code, out

    def used_sources(self, cmd):
        """The folder with sources that this apt command reads."""
        for option in cmd:
            if option.startswith("Dir::Etc::sourceparts="):
                return Path(option.split("=", 1)[1])
        return self.root / "etc/apt/sources.list.d"

    def doca_source(self, folder):
        text = "".join(p.read_text() for p in folder.iterdir())
        found = ic.DOCA_ADDRESS.search(text)
        return found.group(0).rstrip("/") if found else ""

    def update(self, cmd, folder, env):
        # The real lists of the server stay as they are.
        lists = [w for w in cmd if w.startswith("Dir::State::Lists=")]
        assert lists and not lists[0].split("=")[1].startswith(str(self.root))
        config = Path(env["APT_CONFIG"]).read_text()
        parts = Path(re.search(r'Parts "(.+)"', config).group(1))
        assert "#clear APT::Update::Post-Invoke;" in \
            (parts / "zzzz-netgen").read_text()
        out, code = "", 0
        named = "".join(p.read_text() for p in folder.iterdir())
        for number, source in enumerate(self.sources):
            if source not in named:
                continue
            why = self.sources[source]
            if why:
                code = 100
                out += (f"Err:{number} {source}  InRelease\n  {why}\n"
                        f"E: The repository '{source}  InRelease' is not "
                        f"signed.\n")
            else:
                out += f"Get:{number} {source}  InRelease [2 kB]\n"
        doca = self.doca_source(folder)
        if doca in self.sources and not self.sources[doca]:
            path = Path(lists[0].split("=")[1]) / (
                doca.split("://")[1].replace("/", "_") + "_Packages")
            path.write_text("")
        return code, out

    def plan(self, names, folder):
        doca = self.doca_source(folder)
        for n in names:
            if n not in self.offers:
                return 100, f"E: Unable to locate package {n}\n"
        all_names, out = [], ""
        for n in names:
            all_names += [n, *self.needs.get(n, [])]
            out += self.effects.get(n, "")
        code = 100 if "Depends:" in out else 0
        for n in dict.fromkeys(all_names):
            source = self.offers[n]
            if source.startswith(DOCA):
                source = doca + "/."
            out += f"'{source}/{n}_1_amd64.deb' {n}_1_amd64.deb 1000000 SHA\n"
        return code, out

    def file_there(self, url):
        return url not in self.gone


@pytest.fixture
def server(tmp_path, monkeypatch):
    s = Server(tmp_path / "root")
    monkeypatch.setattr(ic, "ROOT", str(s.root))
    monkeypatch.setattr(ic, "run", s.run)
    monkeypatch.setattr(ic, "sites_that_answer",
                        lambda sites, seconds=6: set(sites) & s.answers)
    monkeypatch.setattr(ic, "file_there", s.file_there)
    monkeypatch.setattr(ic, "free_mb", lambda path: s.free)
    monkeypatch.setattr(ic.os, "geteuid", lambda: 0)
    monkeypatch.setattr(ic.shutil, "which", lambda name: (
        "/usr/sbin/modinfo" if name == "modinfo" else None))
    monkeypatch.setattr(ic.tempfile, "tempdir", str(tmp_path))
    s.tmp = tmp_path
    return s


def rows(answer):
    return {c["id"]: c for c in answer["checks"]}


def states(answer):
    return {c["id"]: c["state"] for c in answer["checks"]}


# ─── a server where all is well ──────────────────────────────────────────────

def test_a_fresh_ubuntu_server_can_start_both(server):
    server.card("0000:01:00.0")
    for kind in ("rdma", "dpdk"):
        answer = ic.check(kind)
        assert answer["can_start"] and answer["kind"] == kind, answer
        assert not {"stop", "warn"} & set(states(answer).values()), answer
        assert {"system", "internet", "packages", "disk", "cards",
                "busy"} <= set(rows(answer))
    json.dumps(answer)


def test_nothing_is_changed_and_nothing_is_left_behind(server):
    server.nvidia()
    server.card("0000:01:00.0")
    before = {p: p.read_bytes() for p in server.root.rglob("*") if p.is_file()}
    for kind in ("rdma", "dpdk"):
        ic.check(kind)
    after = {p: p.read_bytes() for p in server.root.rglob("*") if p.is_file()}
    assert before == after
    assert [p.name for p in server.tmp.iterdir()] == ["root"]
    changing = [c for c in server.calls if c[0] == "apt-get" and
                "install" in c and "--print-uris" not in c]
    assert changing == []


def test_the_internet_is_named_with_the_dpdk_sites(server):
    text = rows(ic.check("dpdk"))["internet"]["text"]
    assert "dpdk.org" in text and "Reachable" in text


# ─── NVIDIA's folder has another version (the server of the report) ──────────

def test_a_moved_nvidia_folder_does_not_stop_the_install(server):
    server.nvidia()
    server.card("0000:01:00.0")
    server.sources[f"{DOCA}/3.3.0/{ARCH}"] = ""
    for kind in ("rdma", "dpdk"):
        answer = ic.check(kind)
        assert answer["can_start"], answer
        row = rows(answer)["nvidia"]
        assert row["state"] == "note"
        assert '"latest"' in row["text"] and "3.3.0" in row["text"]
        assert "DC726C5E41B9CC50" in row["text"]
        assert "sources" not in rows(answer), "said twice"


def test_without_the_old_nvidia_folder_the_lost_files_are_named(server):
    server.nvidia()
    answer = ic.check("rdma")
    assert not answer["can_start"]
    row = rows(answer)["packages"]
    assert row["state"] == "stop" and "perftest" in row["text"]
    assert "linux.mellanox.com no longer has this file" in row["text"]
    assert "DC726C5E41B9CC50" in row["fix"]
    # DPDK needs meson, and that comes from NVIDIA here too.
    row = rows(ic.check("dpdk"))["packages"]
    assert row["state"] == "stop" and "meson" in row["text"]


def test_the_old_folder_must_have_a_signature_that_fits(server):
    server.nvidia()
    server.sources[f"{DOCA}/3.3.0/{ARCH}"] = "EXPKEYSIG"
    assert not ic.check("rdma")["can_start"]


def test_a_source_with_the_right_version_stays(server):
    server.nvidia(folder="3.3.0", signed=True)
    server.gone.clear()
    answer = ic.check("rdma")
    assert answer["can_start"] and "nvidia" not in rows(answer), answer


def test_a_newer_nvidia_version_is_not_mixed_in(server):
    """The key is known, so apt would replace the software in use."""
    server.nvidia(signed=True)
    server.gone.clear()
    server.sources[f"{DOCA}/3.3.0/{ARCH}"] = ""
    row = rows(ic.check("rdma"))["nvidia"]
    assert "has another version than this server" in row["text"]


def test_the_folder_is_found_by_rdma_core_when_doca_is_not_installed(
        server, monkeypatch):
    server.nvidia()
    del server.installed["doca-runtime"]
    server.sources[f"{DOCA}/3.3.0/{ARCH}"] = ""

    class Page:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self, _):
            return b'<a href="3.6.1/"> <a href="3.3.0/"> <a href="latest/">'
    monkeypatch.setattr(ic, "_open", lambda url, first, timeout=8: Page())
    server.gone.add(f"{DOCA}/3.6.1/{ARCH}/rdma-core_2601.0.7-1_amd64.deb")
    assert "3.3.0" in rows(ic.check("rdma"))["nvidia"]["text"]


def test_a_switched_off_nvidia_source_is_left_alone(server):
    server.nvidia()
    path = server.root / "etc/apt/sources.list.d/doca.list"
    path.write_text("# " + path.read_text())
    assert ic.matching_nvidia(str(server.tmp / "w")) is None


def test_the_installer_gets_the_options(server, capsys):
    server.nvidia()
    server.sources[f"{DOCA}/3.3.0/{ARCH}"] = ""
    work = server.tmp / "w"
    ic.main(["sources", str(work)])
    said = capsys.readouterr().out.splitlines()
    assert said[0].startswith("SAY ") and "3.3.0" in said[0]
    options = said[1].split()
    assert options[0] == "OPTIONS" and "APT::Get::List-Cleanup=0" in options
    parts = server.used_sources(options)
    assert "doca/3.3.0/" in (parts / "doca.list").read_text()
    assert (parts / "ubuntu.sources").is_file()
    assert "doca/latest/" in (
        server.root / "etc/apt/sources.list.d/doca.list").read_text()
    # A server without NVIDIA's source needs nothing.
    (server.root / "etc/apt/sources.list.d/doca.list").unlink()
    ic.main(["sources", str(server.tmp / "w2")])
    assert capsys.readouterr().out == ""


def test_rdma_tools_can_be_installed_again(server, capsys):
    """"also reinstall RDMA should also be there"."""
    names = [*ic.RDMA_NEEDED, *ic.RDMA_FOR_DPDK, *ic.RDMA_EXTRAS]
    server.installed.update({n: "1:2.0-1" for n in names})
    server.in_cache = {"perftest"}
    answer = ic.check("rdma", rebuild=True)
    assert answer["can_start"]
    row = rows(answer)["again"]
    assert row["state"] == "ok" and row["text"].startswith("14 packages can be")
    assert "again" not in rows(ic.check("rdma"))
    # NVIDIA's own version is in none of the sources, or its file is gone.
    server.only_here = {"rdma-core"}
    server.gone = {f"{UBUNTU}/mstflint_1:2.0-1_amd64.deb"}
    row = rows(ic.check("rdma", rebuild=True))["again"]
    assert row["state"] == "note" and "12 packages can be" in row["text"]
    assert "rdma-core (no package source has this version)" in row["text"]
    assert "mstflint (archive.ubuntu.com no longer has this file)" in row["text"]
    capsys.readouterr()
    ic.main(["packages", str(server.tmp), "--again"])
    said = capsys.readouterr().out.splitlines()
    again = next(line for line in said if line.startswith("AGAIN ")).split()[1:]
    assert len(again) == 12 and "perftest=1:2.0-1" in again
    assert "KEEP rdma-core no package source has this version" in said
    ic.main(["packages", str(server.tmp)])
    assert "AGAIN" not in capsys.readouterr().out


def test_nothing_can_be_installed_again(server):
    server.installed.update({n: "9" for n in ic.RDMA_NEEDED})
    server.only_here = set(ic.RDMA_NEEDED)
    answer = ic.check("rdma", rebuild=True)
    assert rows(answer)["again"]["state"] == "warn"
    assert "only loads the kernel modules" in rows(answer)["again"]["text"]
    server.again_code = 100
    row = rows(ic.check("rdma", rebuild=True))["again"]
    assert "No package can be installed again" in row["text"]


def test_installing_again_needs_the_internet(server):
    server.installed.update({n: "9" for n in ic.RDMA_NEEDED})
    server.answers = set()
    assert ic.check("rdma")["can_start"]
    assert not ic.check("rdma", rebuild=True)["can_start"]


def test_the_installer_gets_the_packages(server, capsys):
    del server.offers["mstflint"]
    server.installed["rdma-core"] = "50"
    ic.main(["packages", str(server.tmp)])
    said = capsys.readouterr().out.splitlines()
    names = said[0].split()
    assert names[0] == "INSTALL" and "perftest" in names
    assert "rdma-core" not in names and "mstflint" not in names
    assert said[1:] == ["LEAVE mstflint no package source of this server has it"]


# ─── what is in the way ──────────────────────────────────────────────────────

def test_no_internet(server):
    server.answers = set()
    for kind in ("rdma", "dpdk"):
        answer = ic.check(kind)
        row = rows(answer)["internet"]
        assert not answer["can_start"] and row["state"] == "stop"
        assert "archive.ubuntu.com" in row["text"] and "proxy" in row["fix"]
    # apt is not asked then: that takes minutes.
    assert not any("update" in c for c in server.calls)


@pytest.mark.parametrize("kind", ["rdma", "dpdk"])
def test_the_internet_of_a_server_without_package_lists(server, kind):
    (server.root / "var/lib/apt/lists/archive_Packages").unlink()
    answer = ic.check(kind)
    assert answer["can_start"], answer
    assert rows(answer)["internet"]["state"] == "ok"
    assert "All package servers answer" in rows(answer)["internet"]["text"]
    server.answers = set()
    row = rows(ic.check(kind))["internet"]
    assert row["state"] == "stop" and "archive.ubuntu.com" in row["text"]


def test_package_sources_on_the_server_need_no_internet(server):
    server.sources = {"file:/var/repo": ""}
    server.answers = set()
    row = rows(ic.check("rdma"))["internet"]
    assert row["state"] == "ok" and "Not needed" in row["text"]
    # DPDK itself still has to be downloaded.
    row = rows(ic.check("dpdk"))["internet"]
    assert row["state"] == "stop" and "dpdk.org" in row["text"]


def test_a_server_without_package_sources(server):
    server.sources = {}
    row = rows(ic.check("rdma"))["internet"]
    assert row["state"] == "stop" and "no package sources" in row["text"]
    assert "/etc/apt" in row["fix"]


def test_no_internet_is_fine_when_all_is_here(server):
    server.answers = set()
    for name in (*ic.RDMA_NEEDED, *ic.DPDK_NEEDED, "git"):
        server.installed[name] = "1"
    server.file("/opt/dpdk-build/meson.build")
    for kind in ("rdma", "dpdk"):
        answer = ic.check(kind)
        assert answer["can_start"], answer
        assert rows(answer)["internet"]["state"] == "note"


def test_a_firewall_that_lets_only_the_packages_through(server):
    server.answers = {"archive.ubuntu.com:80"}
    row = rows(ic.check("dpdk"))["internet"]
    assert row["state"] == "stop" and "dpdk.org or github.com" in row["text"]
    assert "/opt/dpdk-build" in row["fix"]
    assert ic.check("rdma")["can_start"]
    server.file("/opt/dpdk-build/meson.build")
    assert ic.check("dpdk")["can_start"]


def test_the_dpdk_source_of_a_failed_install_does_not_count(server):
    """23.11 can't be compiled on Ubuntu 26.04: it has to be downloaded again."""
    server.file("/etc/os-release", 'PRETTY_NAME="Ubuntu 26.04.1 LTS"\nVERSION_ID="26.04"\nID=ubuntu\n')
    server.file("/opt/dpdk-build/meson.build")
    server.file("/opt/dpdk-build/VERSION", "23.11.0\n")
    server.answers = {"archive.ubuntu.com:80"}
    row = rows(ic.check("dpdk"))["internet"]
    assert row["state"] == "stop" and "/dpdk-23.11.8.tar.xz" in row["fix"]
    server.file("/opt/dpdk-build/VERSION", "23.11.8\n")
    assert ic.check("dpdk")["can_start"]


def test_one_of_the_two_dpdk_sites_is_enough(server):
    server.answers = {"archive.ubuntu.com:80", "github.com:443"}
    assert ic.check("dpdk")["can_start"]


def test_only_the_proxy_has_to_answer(server):
    server.apt_config = 'Acquire::http::Proxy "http://proxy.lab:3128";\n'
    server.answers = {"proxy.lab:3128", "dpdk.org:443"}
    assert ic.check("dpdk")["can_start"]


def test_universe_is_off(server):
    for name in ("meson", "ninja-build", "perftest"):
        del server.offers[name]
    for kind, name in (("dpdk", "meson"), ("rdma", "perftest")):
        row = rows(ic.check(kind))["packages"]
        assert row["state"] == "stop" and name in row["text"]
        assert "add-apt-repository universe" in row["fix"]


def test_a_new_server_without_package_lists(server):
    """The install gets them first, so nothing is said to be missing."""
    (server.root / "var/lib/apt/lists/archive_Packages").unlink()
    server.offers.clear()
    answer = ic.check("rdma")
    text = rows(answer)["packages"]["text"]
    assert answer["can_start"] and "the install gets them first" in text
    assert "can be downloaded" not in text      # nobody knows that yet


def test_only_extras_are_missing(server):
    del server.offers["opensm"]
    answer = ic.check("rdma")
    row = rows(answer)["packages"]
    assert answer["can_start"] and row["state"] == "warn"
    assert "opensm" in row["text"] and "extras" in row["text"]


def test_software_of_the_card_maker_is_never_replaced(server):
    server.effects["perftest"] = (
        "The following packages will be REMOVED:\n"
        "  mlnx-tools* rdma-core*\n")
    row = rows(ic.check("rdma"))["packages"]
    assert row["state"] == "stop"
    assert "remove mlnx-tools, remove rdma-core" in row["text"]
    server.effects["perftest"] = (
        "The following packages will be upgraded:\n  libc6 libibverbs1\n")
    row = rows(ic.check("rdma"))["packages"]
    assert "replace libibverbs1" in row["text"] and "libc6" not in row["text"]


def test_packages_that_do_not_fit_together(server):
    server.effects["perftest"] = (
        "The following packages have unmet dependencies:\n"
        " perftest : Depends: libibverbs1 (= 50) but 2601 is to be installed\n"
        "E: Unable to correct problems, you have held broken packages.\n")
    row = rows(ic.check("rdma"))["packages"]
    assert row["state"] == "stop" and "libibverbs1 (= 50)" in row["text"]


def test_a_package_whose_dependency_is_gone(server):
    broken = "https://pkgs.example.com/deb"
    server.sources[broken] = "404  Not Found"
    server.file("/etc/apt/sources.list.d/x.list", f"deb {broken} /\n")
    server.offers["libthing"] = broken
    server.needs["infiniband-diags"] = ["libthing"]
    server.gone.add(f"{broken}/libthing_1_amd64.deb")
    row = rows(ic.check("rdma"))["packages"]
    assert row["state"] == "warn" and "infiniband-diags" in row["text"]
    assert "perftest" not in row["text"]


def test_a_broken_source_that_is_not_needed_is_only_a_note(server):
    broken = "https://pkgs.example.com/deb"
    server.sources[broken] = "404  Not Found"
    server.file("/etc/apt/sources.list.d/x.list", f"deb {broken} /\n")
    answer = ic.check("rdma")
    row = rows(answer)["sources"]
    assert answer["can_start"] and row["state"] == "note"
    assert broken in row["text"] and "404" in row["text"]


def test_a_mistake_in_the_settings_of_apt(server):
    def run(cmd, timeout=60, **env):
        if "update" in cmd:
            return 100, ("E: Malformed entry 1 in list file x.list (URI)\n"
                         "E: The list of sources could not be read.\n")
        return Server.run(server, cmd, timeout, **env)
    ic.run = run        # the fixture puts the old one back
    row = rows(ic.check("rdma"))["packages"]
    assert row["state"] == "stop" and "could not be read" in row["text"]


@pytest.mark.parametrize("change, id, state, words", [
    (lambda s: setattr(s, "free", 900), "disk", "stop", "Not enough"),
    (lambda s: s.file("/var/lib/dpkg/updates/0001"), "busy", "stop",
     "cut off"),
    (lambda s: s.file("/etc/os-release", 'PRETTY_NAME="Rocky Linux 9"\n'
                                         'ID="rocky"\nID_LIKE="rhel"\n'),
     "system", "stop", "Ubuntu and Debian only"),
    (lambda s: s.file("/proc/meminfo", "MemAvailable: 2000000 kB\n"),
     "memory", "warn", "Only 1.9 GB free"),
])
def test_other_things_in_the_way_of_dpdk(server, change, id, state, words):
    change(server)
    answer = ic.check("dpdk")
    row = rows(answer)[id]
    assert row["state"] == state and words in row["text"], row
    assert answer["can_start"] is (state != "stop")


def test_not_root(server, monkeypatch):
    monkeypatch.setattr(ic.os, "geteuid", lambda: 1000)
    row = rows(ic.check("rdma"))["system"]
    assert row["state"] == "stop" and "root" in row["text"]


def test_another_program_installs_packages(server):
    lock = server.file("/var/lib/dpkg/lock-frontend")
    server.file("/proc/77/comm", "unattended-upgr\n")
    node = lock.stat().st_ino
    server.file("/proc/locks", f"1: POSIX  ADVISORY  WRITE 77 fd:01:{node} 0 "
                               f"EOF\n1: -> POSIX  ADVISORY  WRITE 78 "
                               f"fd:01:{node} 0 EOF\n")
    answer = ic.check("rdma")
    row = rows(answer)["busy"]
    assert answer["can_start"] and row["state"] == "warn"
    assert "unattended-upgr" in row["text"]


# ─── DPDK and the cards ──────────────────────────────────────────────────────

def test_dpdk_says_that_it_sets_up_rdma_first(server):
    server.card("0000:01:00.0")
    row = rows(ic.check("dpdk"))["rdma"]
    assert row["state"] == "note" and "RDMA first" in row["text"]
    server.file("/usr/include/infiniband/mlx5dv.h")
    assert rows(ic.check("dpdk"))["rdma"]["state"] == "ok"


def test_dpdk_stops_when_the_rdma_files_can_not_be_had(server):
    server.card("0000:01:00.0")
    del server.offers["libibverbs-dev"]
    row = rows(ic.check("dpdk"))["rdma"]
    assert row["state"] == "stop" and "libibverbs-dev" in row["text"]


def test_other_cards_need_no_rdma(server):
    server.card("0000:01:00.0", "0x8086", driver="ice")
    # InfiniBand is no port for netgen.
    server.card("0000:02:00.0", kind="0x020700")
    assert "rdma" not in rows(ic.check("dpdk"))


def test_what_is_here_is_not_built_again(server):
    arch = os.uname().machine + "-linux-gnu"
    server.file(f"/usr/local/lib/{arch}/pkgconfig/libdpdk.pc")
    server.card("0000:01:00.0", "0x8086", driver="ice")
    server.answers.discard("dpdk.org:443")
    server.answers.discard("github.com:443")
    answer = ic.check("dpdk")
    assert answer["can_start"] and "disk" not in rows(answer), answer
    assert not ic.check("dpdk", rebuild=True)["can_start"]
    # It can't drive an NVIDIA card: one that can is built.
    server.card("0000:02:00.0")
    server.file("/usr/include/infiniband/mlx5dv.h")
    assert ic.dpdk_here() == ("", False)


@pytest.mark.parametrize("iommu, no_vfio, state, words", [
    (True, False, "ok", "IOMMU is on"),
    (False, False, "note", "needs IOMMU, which is off"),
    (False, True, "note", "vfio-pci"),
])
def test_cards_that_need_more(server, iommu, no_vfio, state, words):
    server.card("0000:01:00.0")
    server.card("0000:02:00.0", "0x8086", driver="ice")
    server.card("0000:03:00.0", "0x14e4", driver="tg3")
    if iommu:
        server.file("/sys/kernel/iommu_groups/0/type")
    if no_vfio:
        server.no_modules.add("vfio-pci")
    row = rows(ic.check("dpdk", no_dpdk_drivers={"tg3"}))["cards"]
    assert row["state"] == state and words in row["text"], row
    assert "1 card can use DPDK right after" in row["text"]
    assert "1 other card" in row["text"], "tg3 can't use DPDK at all"


def test_no_card_for_rdma_and_no_kernel_modules(server):
    server.no_modules.update({"ib_uverbs", "rdma_ucm"})
    answer = ic.check("rdma")
    assert answer["can_start"]
    assert rows(answer)["cards"]["state"] == "warn"
    row = rows(answer)["kernel"]
    assert "ib_uverbs, rdma_ucm" in row["text"]
    assert "linux-modules-extra" in row["fix"]


# ─── small parts ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("address, site", [
    ("http://archive.ubuntu.com/ubuntu/dists", "archive.ubuntu.com:80"),
    ("https://user:pw@repo.lab:8443/x", "repo.lab:8443"),
    ("https://[2001:db8::1]/x", "2001:db8::1:443"),
    ("file:/var/repo", "local"), ("cdrom:[Ubuntu]/", "local"),
    ("nonsense", ""),
])
def test_site_of(address, site):
    assert ic.site_of(address) == site


def test_what_apt_says_about_its_sources():
    said = """Hit:1 http://archive.ubuntu.com/ubuntu noble InRelease
Err:2 https://a.example/deb  InRelease
  The following signatures couldn't be verified because the public key is not available: NO_PUBKEY 0123456789ABCDEF
Err:3 http://b.example/ubuntu noble Release
  404  Not Found [IP: 192.0.2.1 80]
Err:4 http://c.example/ubuntu noble InRelease
  Temporary failure resolving 'c.example'
Reading package lists...
W: GPG error: https://a.example/deb  InRelease: NO_PUBKEY 0123456789ABCDEF
E: The repository 'https://a.example/deb  InRelease' is not signed.
E: The repository 'http://b.example/ubuntu noble Release' does not have a Release file.
E: Release file for http://d.example/ubuntu/dists/noble/InRelease is not valid yet (invalid for another 3h).
"""
    assert ic.broken_sources(said) == {
        "https://a.example/deb":
            "its signing key 0123456789ABCDEF is not on this server",
        "http://b.example/ubuntu": "it no longer exists at this address (404)",
        "http://c.example/ubuntu": "it does not answer",
        "http://d.example/ubuntu": "its list has the wrong date: check the "
                                   "clock of this server"}


def test_sites_are_asked_at_once_and_not_for_long(monkeypatch):
    import time

    def connects(host, port, family, seconds):
        if host == "slow":
            time.sleep(5)
        return host == "good"
    monkeypatch.setattr(ic, "_connects", connects)
    start = time.monotonic()
    assert ic.sites_that_answer({"good:80", "bad:80", "slow:80"}, 1) == \
        {"good:80"}
    assert time.monotonic() - start < 3


def test_the_lists_are_the_ones_of_the_installers():
    dpdk = (REPO / "resources/dpdk/install_dpdk.sh").read_text()
    needed = re.search(r"for pkg in (build-essential [^;]+); do", dpdk).group(1)
    assert tuple(needed.split()) == ic.DPDK_NEEDED
    rdma = (REPO / "resources/dpdk/install_rdma.sh").read_text()
    for name, names in (("needed", ic.RDMA_NEEDED),
                        ("dpdk", ic.RDMA_FOR_DPDK), ("extra", ic.RDMA_EXTRAS)):
        said = re.search(rf'^{name}_packages="([^"]+)"', rdma, re.M).group(1)
        assert set(said.split()) == set(names), name


def test_it_runs_alone_with_the_python_of_the_server():
    """The install scripts start it without netgen's own packages."""
    done = subprocess.run(
        [sys.executable, "-I", str(REPO / "resources/dpdk/install_checks.py")],
        capture_output=True, text=True, timeout=30)
    assert done.returncode == 2 and "install_checks.py sources DIR" in \
        done.stdout, done.stderr


# ─── asking for a file ───────────────────────────────────────────────────────

@pytest.fixture
def site(monkeypatch):
    """A site with one file, on 127.0.0.1, that also has eight addresses that
    never answer: (its address, those of them that were tried)."""
    class Site(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/there" else 404)
            self.end_headers()

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    tried = []

    class Socket(socket.socket):
        def connect(self, where):
            if where[0] != "127.0.0.1":
                tried.append((where[0], self.gettimeout()))
                raise TimeoutError("timed out")
            return super().connect(where)

    dead = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (f"2001:db8::{n}", 80, 0, 0))
            for n in range(8)]
    here = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", server.server_address)]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: dead + here)
    monkeypatch.setattr(socket, "socket", Socket)
    monkeypatch.setattr(ic, "_apt_proxy", lambda: "")
    del ic._PROXY[:]
    yield "http://site.example", tried
    server.shutdown()
    server.server_close()
    del ic._PROXY[:]


def test_an_ipv6_that_leads_nowhere_does_not_hold_up_the_check(site):
    """Python alone waits for each IPv6 address first: with the ten of Ubuntu's
    site the check before "Reinstall RDMA tools" did not end."""
    address, tried = site
    assert ic.files_there([f"{address}/there", f"{address}/gone"]) == {
        f"{address}/there": True, f"{address}/gone": False}
    assert tried == []


def test_a_server_with_ipv6_only_gets_its_turn(monkeypatch):
    """The other way round: IPv4 leads nowhere, and is not waited for long."""
    tried = []

    class Socket:
        def __init__(self, *_):
            pass

        def settimeout(self, seconds):
            self.seconds = seconds

        def connect(self, where):
            tried.append((where[0], self.seconds))
            if where[0] != "2001:db8::1":
                raise TimeoutError("timed out")

        def close(self):
            pass

    found = [(kind, socket.SOCK_STREAM, 6, "", (host, 80)) for kind, host in (
        (socket.AF_INET, "192.0.2.1"), (socket.AF_INET, "192.0.2.2"),
        (socket.AF_INET6, "2001:db8::1"), (socket.AF_INET6, "2001:db8::2"))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: found)
    monkeypatch.setattr(socket, "socket", Socket)
    assert ic._connect(("site.example", 80), 8).seconds == 8
    assert [host for host, _ in tried] == ["192.0.2.1", "2001:db8::1"]
    assert tried[0][1] == 3
    del found[2:]
    with pytest.raises(TimeoutError):
        ic._connect(("site.example", 80), 8)


def test_a_site_that_keeps_everybody_waiting_ends_the_questions(monkeypatch):
    asked = []
    monkeypatch.setattr(ic, "file_there", lambda url: asked.append(url))
    urls = [f"http://slow.example/{n}" for n in range(50)]
    assert ic.files_there(urls, seconds=0) == dict.fromkeys(urls)
    assert asked == []
