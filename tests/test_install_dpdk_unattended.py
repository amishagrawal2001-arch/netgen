"""install_dpdk.sh without a terminal, on servers of different kinds.

A fresh install ran the script detached. Its first command was `clear`, which
fails without a real terminal, and `set -e` ended the script there without a
word: the server had no DPDK and nobody was told.

These tests run the real script in bash. Its system folders (/proc, /etc, /opt
...) are moved into a temporary folder, and apt-get, meson, ninja, git and the
like are small stand-ins that note how they were called.
"""
from __future__ import annotations

import os
import re
import selectors
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DPDK = REPO / "resources" / "dpdk"
ARCH = "x86_64-linux-gnu"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not Path("/bin/bash").exists(), reason="needs bash")

NEEDED = ["build-essential", "meson", "ninja-build", "pkg-config", "libnuma-dev",
          "libelf-dev", "python3-pyelftools"]

STUBS = {
    # The server: root, x86_64, four CPUs.
    "id": 'echo "${FAKE_UID:-0}"',
    "uname": 'case "$1" in -m) echo x86_64;; -r) echo 6.8.0-1-generic;; *) echo Linux;; esac',
    "nproc": "echo 4",
    # What broke the install: 'clear' without a terminal.
    "clear": 'echo "TERM environment variable not set." >&2; exit 1',
    "sleep": "exec /bin/sleep 0.02",
    "flock": '[ ! -e "$STATE/other_install_runs" ]',
    "ldconfig": "exit 0",
    "ldd": 'cat "$STATE/ldd" 2>/dev/null; exit 0',
    "modprobe": '[ ! -e "$STATE/no_vfio" ] || { echo "modprobe: FATAL: Module $1 not found"; exit 1; }',
    # Never allowed in an unattended run (see test_never_touches...).
    "update-grub": "exit 0",
    "reboot": "exit 0",
    "shutdown": "exit 0",
    "systemctl": "exit 0",
    "lsmod": 'cat "$STATE/lsmod" 2>/dev/null; exit 0',
    "sysctl": "exit 0",
    "dpdk-devbind.py": 'echo "Network devices using kernel driver"; '
                       'echo "0000:01:00.0 \'X710\' if=eno1 drv=i40e unused=vfio-pci *Active*"',
    "apt-config": 'cat "$STATE/apt_config" 2>/dev/null; exit 0',
    "apt-cache": "exit 0",
    "dpkg-query": '''
for last; do :; done
if [ -e "$STATE/installed/$last" ]; then printf 'install ok installed'; else exit 1; fi''',
    "python3": '''
case "$*" in
  *elftools*) [ -e "$STATE/installed/python3-pyelftools" ] || exit 1;;
  *install_checks.py*) cat "$STATE/checks_$2" 2>/dev/null; exit 0;;
esac''',
    # A probe is `timeout N bash -c '...' HOST PORT`; else run the command.
    "timeout": '''
case "$*" in
  *dev/tcp*)
    for port; do host="$prev"; prev="$port"; done
    grep -qx "$host" "$STATE/reachable" 2>/dev/null; exit $?;;
esac
while [ $# -gt 0 ]; do case "$1" in -k) shift 2;; [0-9]*) shift; break;; *) break;; esac; done
exec /bin/sh "$@"''',
    "apt-get": '''
pkgs=""; sim=0; verb=""; no_remove=0; print=0
while [ $# -gt 0 ]; do
  case "$1" in
    -o|--option|--format) shift;;
    -s) sim=1;;
    --no-remove) no_remove=1;;
    --print-uris) print=1;;
    -*) ;;
    install|update|indextargets) verb="$1";;
    *) pkgs="$pkgs $1";;
  esac
  shift
done
if [ "$verb" = indextargets ]; then [ -e "$STATE/no_lists" ] || cat "$STATE/uris"; exit 0; fi
if [ "$verb$print" = update1 ]; then sed "s/.*/'&.xz' x_Packages 0 /" "$STATE/uris"; exit 0; fi
if [ $sim = 0 ] && [ -s "$STATE/lock_count" ]; then
  n=$(cat "$STATE/lock_count")
  if [ "$n" -gt 0 ]; then
    echo $((n - 1)) > "$STATE/lock_count"
    echo "E: Could not get lock $(cat "$STATE/lock" 2>/dev/null || echo /var/lib/dpkg/lock-frontend). It is held by process 77 (unattended-upgr)"
    exit 100
  fi
fi
if [ "$verb" = update ]; then echo "Reading package lists..."; exit $(cat "$STATE/update_rc" 2>/dev/null || echo 0); fi
for p in $pkgs; do
  if [ -e "$STATE/unavailable/$p" ]; then echo "E: Unable to locate package $p"; exit 100; fi
done
for p in $pkgs; do
  if [ -e "$STATE/sim/$p" ]; then
    cat "$STATE/sim/$p"
    if [ $sim = 0 ]; then echo "HARM $p" >> "$CALLS"; fi
  else echo "Inst $p (1.0 Ubuntu:24.04/noble [amd64])"; fi
done
[ $sim = 1 ] && exit 0
if [ -e "$STATE/dpkg_broken" ]; then echo "E: dpkg was interrupted, you must manually run 'dpkg --configure -a'"; exit 100; fi
for p in $pkgs; do
  : > "$STATE/installed/$p"
  for tool in "$STATE/tools/$p"/*; do [ -e "$tool" ] && cp -P "$tool" "$BIN/"; done
  if [ -d "$STATE/files/$p" ]; then cp -R "$STATE/files/$p/." "$ROOT/"; fi
done
exit 0''',
}

# These appear on the PATH only once their package is installed.
TOOLS = {
    "git": ("git", '''
case "$1" in
  config) exit 1;;
  clone)
    for a; do url="$prev"; prev="$a"; done
    if grep -q "$url" "$STATE/git_fails" 2>/dev/null; then echo "fatal: unable to access $url"; exit 128; fi
    # A site that gives 48 kB/s: git ends it only when it was told to.
    if [ "$GIT_HTTP_LOW_SPEED_LIMIT" -gt 48000 ] && [ "$GIT_HTTP_LOW_SPEED_TIME" -gt 0 ] && grep -q "$url" "$STATE/git_slow" 2>/dev/null; then
      echo "error: RPC failed; curl 28 Operation too slow."; exit 128; fi
    mkdir -p "$prev/.git" "$prev/lib"; echo "project()" > "$prev/meson.build";;
esac
exit 0'''),
    "build-essential": ("gcc", "exit 0"),
    "pkg-config": ("pkg-config", '''
dirs="$(echo "$PKG_CONFIG_PATH" | tr ':' ' ') $ROOT/usr/local/lib/x86_64-linux-gnu/pkgconfig $ROOT/usr/lib/x86_64-linux-gnu/pkgconfig"
for d in $dirs; do [ -f "$d/libdpdk.pc" ] && exit 0; done
exit 1'''),
    # meson setup: notes which DPDK a build uses.
    "meson": ("meson", '''
shift; dir="$1"; src="$2"; prefix=""
for a; do case "$a" in --prefix=*) prefix="${a#--prefix=}";; esac; done
if [ -n "$prefix" ]; then
  [ -e "$STATE/dpdk_meson_fails" ] && { echo "ERROR: Dependency numa not found"; exit 1; }
  mkdir -p "$dir"; echo "$prefix" > "$dir/prefix"; exit 0
fi
[ -f "$PKG_CONFIG_PATH/libdpdk.pc" ] || { echo "ERROR: Dependency libdpdk not found"; exit 1; }
mkdir -p "$dir"; echo "$PKG_CONFIG_PATH" > "$dir/pc"; echo "$LDFLAGS" > "$dir/ldflags"
basename "$src" > "$dir/name"'''),
    "perftest": ("ib_send_bw", "exit 0"),
    "ibverbs-utils": ("ibv_devices", 'cat "$STATE/ibv_devices" 2>/dev/null; exit 0'),
    "ninja-build": ("ninja", '''
dir=""; install=0
while [ $# -gt 0 ]; do case "$1" in -C) dir="$2"; shift;; -j) shift;; install) install=1;; esac; shift; done
if [ -f "$dir/prefix" ]; then
  if [ $install = 0 ]; then
    echo "[1/2] Compiling C object lib/eal.o"
    if [ -e "$STATE/dpdk_build_fails" ]; then cat "$STATE/dpdk_build_fails"; exit 1; fi
    echo "[2/2] Linking target app/dpdk-testpmd"; exit 0
  fi
  lib="$(cat "$dir/prefix")/lib/x86_64-linux-gnu"
  mkdir -p "$lib/pkgconfig" "$lib/../../include"; : > "$lib/librte_eal.so.24"
  echo 23.11 > "$lib/../../include/rte_version.h"
  if [ -e "$ROOT/usr/include/infiniband/mlx5dv.h" ]; then : > "$lib/librte_net_mlx5.so.24"; fi
  printf 'Name: DPDK\\nVersion: 23.11.0\\n' > "$lib/pkgconfig/libdpdk.pc"; exit 0
fi
name=$(cat "$dir/name")
if [ -e "$STATE/${name}_fails" ] || grep -q "Version: 20" "$(cat "$dir/pc")/libdpdk.pc"; then echo "$name.c:10: error: unknown type"; exit 1; fi
{ echo '#!/bin/sh'
  if grep -qxF "$(cat "$dir/pc")" "$STATE/worker_dies_with" 2>/dev/null; then
    echo 'echo "EAL: Error - exiting with code: 1"; exit 1'
  else echo "echo 'Usage: $name EAL... -- --src-mac'; exit 1"; fi
  echo "# built with $(cat "$dir/pc") from $(cksum < "$dir/../$name.c")"
} > "$dir/$name"
chmod 755 "$dir/$name"'''),
}


# The only real programs the script can find. Anything else (git, apt-get, a
# compiler) must be a stand-in, or a test could change this computer or go
# to the internet.
BASIC_TOOLS = ("awk basename bash cat chmod cksum cp cut date df dirname env grep head install ln "
               "ls mkdir mktemp printf readlink rm sed sh sort tail tee touch tr wc").split()


class Server:
    """A make-believe server in a temporary folder."""

    def __init__(self, tmp: Path, stubs: Path):
        self.root = tmp / "root"
        self.state = tmp / "state"
        self.bin = tmp / "bin"
        self.calls_file = tmp / "calls"
        self.calls_file.write_text("")
        for d in ("installed", "unavailable", "sim", "tools"):
            (self.state / d).mkdir(parents=True)
        self.bin.mkdir()
        self.basic = stubs.parent / "basic"
        for name in STUBS:
            (self.bin / name).symlink_to(stubs)
        for pkg, (name, _) in TOOLS.items():
            (self.state / "tools" / pkg).mkdir()
            (self.state / "tools" / pkg / name).symlink_to(stubs)

        self.write("etc/os-release", 'ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\n')
        self.write("etc/default/grub", 'GRUB_CMDLINE_LINUX_DEFAULT="quiet"\n')
        self.write("proc/cpuinfo", "vendor_id : GenuineIntel\n")
        self.write("proc/cmdline", "BOOT_IMAGE=/vmlinuz quiet\n")
        self.write("proc/self/status", "Cpus_allowed_list:\t2-5\n")
        self.memory(available_mb=64000)
        self.write("sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages", "0\n")
        (self.root / "sys/kernel/iommu_groups").mkdir(parents=True)
        for d in ("run", "tmp", "opt", "etc/sysctl.d", "usr/local/lib", "usr/include"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
        for header in ("infiniband/verbs.h", "infiniband/mlx5dv.h", "rdma/rdma_cma.h"):
            pkg = "librdmacm-dev" if "cma" in header else "libibverbs-dev"
            path = self.state / "files" / pkg / "usr/include" / header
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")
        self.set("uris", "http://archive.ubuntu.com/ubuntu/dists/noble/main/Packages\n")
        self.online("archive.ubuntu.com", "dpdk.org", "github.com")

        # The script and the worker sources, with the system folders moved.
        self.pkg = self.root / "opt/netgen-server/share/netgen/resources/dpdk"
        for worker in ("tx_worker", "rx_worker"):
            (self.pkg / worker).mkdir(parents=True)
            shutil.copy(DPDK / worker / f"{worker}.c", self.pkg / worker)
        # A program that was built elsewhere and doesn't run here (the package has one).
        self._tool(self.pkg / "tx_worker/build/tx_worker", "echo stale; exit 127")
        for name in ("dpdk_tx_worker.sh", "verify_dpdk.sh", "apt_wait.sh"):
            shutil.copy(DPDK / name, self.pkg)
        self.rdma_script = self._copy_script("install_rdma.sh")
        self.script = self._copy_script("install_dpdk.sh")

    def _copy_script(self, name: str) -> Path:
        text = (DPDK / name).read_text(encoding="utf-8")
        # The script adds the system's program folders to the PATH.
        text = re.sub(r"^export PATH=.*$", "", text, flags=re.M)
        script = self.pkg / name
        script.write_text(re.sub(
            r"""(?<![\w.}*/])/(?=(?:proc|sys|etc|usr|opt|run|var|tmp|boot)(?:[/"'\s;)*]|$))""",
            str(self.root) + "/", text, flags=re.M), encoding="utf-8")
        return script

    @staticmethod
    def _tool(path: Path, body: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        path.write_text('#!/bin/sh\n[ -z "$CALLS" ] || echo "${0##*/} $*" >> "$CALLS"\n'
                        + body + "\n", encoding="utf-8")
        path.chmod(0o755)

    def write(self, rel: str, text: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def read(self, rel: str) -> str:
        return (self.root / rel).read_text(encoding="utf-8")

    def set(self, name: str, text: str = ""):
        (self.state / name).write_text(text, encoding="utf-8")

    def online(self, *hosts: str):
        self.set("reachable", "".join(h + "\n" for h in hosts))

    def memory(self, available_mb: int, page_kb: int = 2048):
        self.write("proc/meminfo", f"MemTotal: {available_mb * 1024 * 2} kB\n"
                   f"MemAvailable: {available_mb * 1024} kB\nHugepagesize: {page_kb} kB\n")

    def have(self, *pkgs: str):
        for pkg in pkgs:
            (self.state / "installed" / pkg).write_text("")
            if pkg in TOOLS:
                name = TOOLS[pkg][0]
                shutil.copy(self.state / "tools" / pkg / name, self.bin, follow_symlinks=False)

    def dpdk_at(self, libdir: str, version: str = "23.11.0", mlx5: bool = False) -> Path:
        pc = self.write(f"{libdir}/pkgconfig/libdpdk.pc", f"Name: DPDK\nVersion: {version}\n")
        if mlx5:
            self.write(f"{libdir}/librte_net_mlx5.so.24", "")
        return pc.parent

    def card(self, vendor: str, slot: str = "0000:01:00.0", kind: str = "0x020000"):
        self.write(f"sys/bus/pci/devices/{slot}/vendor", vendor + "\n")
        self.write(f"sys/bus/pci/devices/{slot}/class", kind + "\n")

    def without(self, *pkgs: str):
        """The packages are removed again."""
        for pkg in pkgs:
            (self.state / "installed" / pkg).unlink()
            if pkg in TOOLS:
                (self.bin / TOOLS[pkg][0]).unlink()

    def env(self) -> dict:
        return {"PATH": f"{self.bin}:{self.basic}", "ROOT": str(self.root),
                "STATE": str(self.state), "BIN": str(self.bin), "CALLS": str(self.calls_file),
                "TMPDIR": str(self.root / "tmp")}

    def by_hand(self, *args: str, answers: dict | None = None) -> "Run":
        """A person at a terminal, who presses Enter at every question that
        `answers` ({part of the question: answer}) doesn't name."""
        import pty
        ours, theirs = pty.openpty()
        proc = subprocess.Popen(["/bin/bash", str(self.script), *args],
                                env={**self.env(), "TERM": "xterm"}, stdin=theirs, stdout=theirs,
                                stderr=theirs, start_new_session=True)
        os.close(theirs)
        out, asked_to, end = b"", 0, time.monotonic() + 90
        # Not select(): in a long test run the number of the file can be
        # above 1023, which it refuses.
        ready = selectors.DefaultSelector()
        ready.register(ours, selectors.EVENT_READ)
        try:
            while time.monotonic() < end:
                if ready.select(0.2):
                    try:
                        data = os.read(ours, 65536)
                    except OSError:         # Linux: the other side is closed
                        break
                    if not data:
                        break
                    out += data
                elif proc.poll() is not None:
                    break
                question = out[asked_to:].decode("utf-8", "replace").splitlines()[-1:]
                if question and question[0].endswith("]: "):
                    reply = next((a for part, a in (answers or {}).items() if part in question[0]), "")
                    asked_to = len(out)
                    os.write(ours, reply.encode() + b"\n")
            rc = proc.wait(timeout=10)
        finally:
            proc.kill()
            ready.close()
            os.close(ours)
        text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out.decode("utf-8", "replace")).replace("\r", "")
        return Run(rc, text, self.calls_file.read_text().splitlines())

    def run(self, *args: str, env: dict | None = None, stdin=subprocess.DEVNULL,
            script: str | None = None) -> "Run":
        full = {**self.env(), **(env or {})}
        proc = subprocess.run(
            ["/bin/bash", str(self.script), *args] if script is None
            else ["/bin/bash", "-c", script],
            env=full, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=100)
        return Run(proc.returncode, proc.stdout, self.calls_file.read_text().splitlines())


class Run:
    def __init__(self, rc: int, out: str, calls: list[str]):
        self.rc, self.out, self.calls = rc, out, calls

    @property
    def last(self) -> str:
        return self.out.rstrip("\n").splitlines()[-1]

    def called(self, start: str) -> list[str]:
        return [c for c in self.calls if c.startswith(start)]

    def __repr__(self):
        return f"rc={self.rc}\n{self.out}\n--- calls\n" + "\n".join(self.calls)


def write_stubs(folder: Path) -> Path:
    """All stand-ins in one file that looks at the name it was called by. A
    computer with a virus scanner checks every new program for seconds."""
    path = folder / "standin"
    (folder / "basic").mkdir()
    for name in BASIC_TOOLS:
        (folder / "basic" / name).symlink_to(shutil.which(name, path="/usr/bin:/bin"))
    names = {**STUBS, **dict(TOOLS.values())}
    Server._tool(path, 'case "${0##*/}" in\n' + "\n".join(
        f"{name})\n{body}\n;;" for name, body in names.items()) + "\nesac")
    return path


@pytest.fixture(scope="session")
def stubs(tmp_path_factory):
    return write_stubs(tmp_path_factory.mktemp("stubs"))


@pytest.fixture
def server(tmp_path, stubs):
    return Server(tmp_path, stubs)


def test_the_script_can_find_no_real_git_or_compiler(server):
    found = server.run(script="for t in git gcc meson ninja pkg-config curl wget; do command -v $t; done; true")
    assert found.out == ""


def assert_ready(server: Server, run: Run):
    assert run.last == "DPDK-RESULT ok reason=", run
    assert run.rc == 0, run
    assert os.access(server.root / "usr/local/bin/tx_worker", os.X_OK), run


# ── without a terminal ──────────────────────────────────────────────


@pytest.mark.parametrize("env", [{}, {"TERM": "dumb"}, {"TERM": "unknown", "HOME": "/root"},
                                 {"AUTO_MODE": "1"}],
                         ids=["no TERM, no HOME", "TERM=dumb", "TERM=unknown", "AUTO_MODE"])
def test_a_fresh_server_gets_dpdk(server, env):
    run = server.run("--auto", env=env)
    assert_ready(server, run)
    assert os.access(server.root / "usr/local/bin/rx_worker", os.X_OK)
    assert (server.root / f"usr/local/lib/{ARCH}/pkgconfig/libdpdk.pc").is_file()
    assert "\x1b" not in run.out, "no colour codes in a log file"


def test_closed_stdin_and_output_into_a_pipe(server):
    run = server.run(script=f'exec 0<&-; /bin/bash "{server.script}" --auto | cat; exit ${{PIPESTATUS[0]}}')
    assert_ready(server, run)


def test_output_into_a_file(server, tmp_path):
    log = tmp_path / "install.log"
    run = server.run(script=f'/bin/bash "{server.script}" --auto > "{log}" 2>&1')
    assert run.rc == 0, log.read_text()
    assert log.read_text().rstrip().endswith("DPDK-RESULT ok reason=")
    assert run.out == ""


def test_nobody_is_asked_without_a_terminal(server):
    """Without --auto too: the questions would wait for ever or fail."""
    run = server.run()
    assert_ready(server, run)
    assert "[Y/n]" not in run.out and "[y/N]" not in run.out


def test_packages_are_installed_without_dialogs(server):
    server._tool(server.bin / "apt-get", '''
echo "ENV $DEBIAN_FRONTEND $NEEDRESTART_MODE $NEEDRESTART_SUSPEND" >> "$CALLS"''' + STUBS["apt-get"])
    run = server.run("--auto")
    assert_ready(server, run)
    assert set(run.called("ENV")) == {"ENV noninteractive l 1"}
    installs = [c for c in run.called("apt-get install") if " -s " not in c]
    assert installs
    for call in installs:
        assert "--force-confdef" in call and "--force-confold" in call and " -y " in call


# ── it always says how it ended ─────────────────────────────────────


@pytest.mark.parametrize("state, reason", [
    ("dpdk_meson_fails", "meson setup failed"),
    ("dpdk_build_fails", "Building DPDK failed"),
    ("tx_worker_fails", "it could not be compiled"),
    ("dpkg_broken", "dpkg --configure -a"),
    ("other_install_runs", "Another DPDK installation is already running"),
])
def test_a_failure_gives_its_reason(server, state, reason):
    server.set(state)
    run = server.run("--auto")
    assert run.rc not in (0, 3, 75), run
    assert run.last.startswith("DPDK-RESULT failed reason="), run
    assert reason in run.last, run
    assert "DPDK Is Not Ready" in run.out and "completed successfully" not in run.out


def test_an_unexpected_failure_names_the_step_and_the_command(server):
    """A command that nobody thought of: 'set -e' ends the script."""
    text = server.script.read_text()
    server.script.write_text(text.replace(
        'log_info "This may take 10-30 minutes', 'cp /no/such/file /nowhere\n    log_info "This may', 1))
    run = server.run("--auto")
    assert run.rc == 1, run
    assert run.last.startswith("DPDK-RESULT failed reason=The DPDK installation stopped at: Step 5: Building DPDK."), run
    assert "cp /no/such/file /nowhere" in run.last


def test_a_stopped_install_says_so_and_ends(server):
    """The old script printed a note and went on after the signal."""
    server._tool(server.state / "tools/ninja-build/ninja", 'kill -TERM $PPID; exit 0')
    run = server.run("--auto")
    assert run.rc == 143, run
    assert run.last.startswith("DPDK-RESULT failed reason=The DPDK installation was stopped (signal TERM) at: Step 5"), run
    assert "Step 6" not in run.out


def test_a_sender_that_does_not_start_is_not_a_success(server):
    server.set("worker_dies_with", str(server.root / f"usr/local/lib/{ARCH}/pkgconfig") + "\n")
    run = server.run("--auto")
    assert run.rc == 1, run
    assert "does not start" in run.last
    assert "EAL: Error" in run.out
    assert not (server.root / "usr/local/bin/tx_worker").exists()


def test_missing_libraries_are_not_a_success(server):
    server.set("ldd", "\tlibrte_eal.so.24 => not found\n")
    run = server.run("--auto")
    assert run.rc == 1, run
    assert "doesn't find its DPDK libraries" in run.last


def test_only_root_can_run_it(server):
    run = server.run("--auto", env={"FAKE_UID": "1000"})
    assert run.rc == 1 and "must be run as root" in run.last, run


def test_help_needs_no_root_and_no_result(server):
    run = server.run("--help", env={"FAKE_UID": "1000"})
    assert run.rc == 0 and "Usage:" in run.out and "DPDK-RESULT" not in run.out


def test_a_missing_receiver_does_not_stop_the_rest(server):
    server.set("rx_worker_fails")
    run = server.run("--auto")
    assert_ready(server, run)
    assert "Receiving with DPDK doesn't work" in run.out
    assert server.read("sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages").strip() == "1024"


def test_only_the_packages(server):
    """--skip-build: neither a success nor a failure, and nothing is cloned."""
    run = server.run("--auto", "--skip-build")
    assert run.rc == 4, run
    assert run.last.startswith("DPDK-RESULT skipped reason=The packages that DPDK needs are installed."), run
    assert (server.state / "installed/meson").exists()
    assert not run.called("git clone") and not run.called("meson")
    assert "DPDK Was Not Built" in run.out and "[✗]" not in run.out


@pytest.mark.parametrize("trouble, result", [
    ("offline", "DPDK-RESULT no-internet reason=This server has no internet access"),
    ("dpkg_broken", "DPDK-RESULT failed reason=An earlier package install on this server was cut off")])
def test_only_the_packages_but_they_are_missing(server, trouble, result):
    server.online() if trouble == "offline" else server.set(trouble)
    run = server.run("--auto", "--skip-build")
    assert run.rc not in (0, 4) and run.last.startswith(result), run


# ── internet ────────────────────────────────────────────────────────


def test_without_internet_it_says_so_at_once(server):
    server.online()
    run = server.run("--auto")
    assert run.rc == 3, run
    assert run.last.startswith("DPDK-RESULT no-internet reason=This server has no internet access"), run
    assert not [c for c in run.called("apt-get") if "indextargets" not in c], run
    assert not run.called("git clone") and not run.called("sleep")


def test_a_new_server_without_package_lists(server):
    server.set("no_lists")
    assert_ready(server, server.run("--auto"))


def test_a_new_server_without_package_lists_and_internet(server):
    server.set("no_lists")
    server.online()
    run = server.run("--auto")
    assert run.rc == 3 and "This server has no internet access" in run.last, run


def test_packages_but_no_dpdk_download(server):
    server.online("archive.ubuntu.com")
    run = server.run("--auto")
    assert run.rc == 3, run
    assert "can't reach dpdk.org or github.com" in run.last


def test_without_internet_but_everything_here(server):
    """The source was copied to the server and the packages are installed."""
    server.online()
    server.have(*NEEDED)
    server.write("opt/dpdk-build/meson.build", "project()")
    (server.root / "opt/dpdk-build/lib").mkdir()
    run = server.run("--auto")
    assert_ready(server, run)
    assert not [c for c in run.called("apt-get") if "indextargets" not in c], run


def test_a_proxy_counts_instead_of_the_sites(server):
    server.set("apt_config", 'Acquire::http::Proxy "http://user@proxy.lab:3128";\n')
    server.online("proxy.lab", "github.com")
    assert_ready(server, server.run("--auto"))


@pytest.mark.parametrize("uri", ["file:/srv/mirror/Packages",
                                 "mirror+file:/etc/apt/apt-mirrors.txt/dists/noble/Packages"])
def test_a_package_source_named_on_the_server_itself(server, uri):
    server.set("uris", uri + "\n")
    server.online("github.com")
    assert_ready(server, server.run("--auto"))


def test_an_ipv6_that_leads_nowhere_is_not_taken_for_no_internet(server):
    """The IPv6 address is tried first and never answers."""
    server._tool(server.bin / "timeout", STUBS["timeout"].replace(
        'grep -qx "$host"', 'case "$*" in *ahostsv4*) ;; *) exit 124;; esac\n    grep -qx "$host"'))
    assert_ready(server, server.run("--auto"))


def test_another_download_site_is_used(server):
    server.set("git_fails", "https://dpdk.org/git/dpdk\n")
    run = server.run("--auto")
    assert_ready(server, run)
    assert "github.com/DPDK/dpdk.git" in run.called("git clone")[-1]


def test_a_crawling_download_goes_to_the_other_site(server):
    """dpdk.org sent 48 kB/s: ten minutes, where github.com took seven seconds."""
    server.set("git_slow", "https://dpdk.org/git/dpdk\n")
    run = server.run("--auto")
    assert_ready(server, run)
    assert ["dpdk.org" in c for c in run.called("git clone")] == [True, False]
    assert "too slow" in run.out


def test_a_slow_network_still_gets_there(server):
    """With both sites slow it is the network. The next try is patient."""
    server.set("git_slow", "https://dpdk.org/git/dpdk\nhttps://github.com/DPDK/dpdk.git\n")
    run = server.run("--auto")
    assert_ready(server, run)
    clones = run.called("git clone")
    assert len(clones) == 3 and clones[2] == clones[0] and "--depth 1" in clones[2]


UBUNTU_26 = 'PRETTY_NAME="Ubuntu 26.04.1 LTS"\nVERSION_ID="26.04"\nID=ubuntu\nID_LIKE=debian\n'


@pytest.mark.parametrize("release,version,repo", [
    ('ID=ubuntu\nVERSION_ID="22.04"\n', "23.11", "dpdk"),
    ('ID=ubuntu\nVERSION_ID="24.04"\n', "23.11", "dpdk"),
    (UBUNTU_26, "23.11.8", "dpdk-stable"),
    ('ID="ubuntu"\nVERSION_ID=26.10\n', "23.11.8", "dpdk-stable"),
    ('ID=debian\nVERSION_ID="13"\n', "23.11", "dpdk"),
    ('ID=ubuntu\n', "23.11", "dpdk"),
])
def test_the_dpdk_that_can_be_compiled_there(server, monkeypatch, release, version, repo):
    """23.11 itself stops in two network drivers on Ubuntu 26.04."""
    import resources.dpdk.install_checks as checks
    server.write("etc/os-release", release)
    server.set("git_fails", f"https://dpdk.org/git/{repo}\n")
    run = server.run("--auto")
    assert_ready(server, run)
    # Of the three ways to get it, the second worked here.
    first, second = run.called("git clone")
    assert f"--branch v{version} https://dpdk.org/git/{repo} " in first
    assert f"--branch v{version} https://github.com/DPDK/{repo}.git " in second
    monkeypatch.setattr(checks, "ROOT", str(server.root))
    assert checks.dpdk_version() == version


def test_a_source_that_can_not_be_compiled_here_is_replaced(server, monkeypatch):
    """An install that failed on Ubuntu 26.04 left it. It was used again."""
    import resources.dpdk.install_checks as checks
    monkeypatch.setattr(checks, "ROOT", str(server.root))
    server.write("etc/os-release", UBUNTU_26)
    server.write("opt/dpdk-build/VERSION", "23.11.0\n")
    server.write("opt/dpdk-build/meson.build", "old")
    (server.root / "opt/dpdk-build/lib").mkdir()
    assert not checks._dpdk_source_here()
    run = server.run("--auto")
    assert_ready(server, run)
    assert len(run.called("git clone")) == 1 and server.read("opt/dpdk-build/meson.build") != "old"
    # The right one is used as it is.
    server.write("opt/dpdk-build/VERSION", "23.11.8\n")
    assert checks._dpdk_source_here()
    assert len(server.run("--auto", "--rebuild").called("git clone")) == 1


def test_a_source_that_fits_is_used_again(server):
    server.write("opt/dpdk-build/VERSION", "23.11.0\n")
    server.write("opt/dpdk-build/meson.build", "mine")
    (server.root / "opt/dpdk-build/lib").mkdir()
    run = server.run("--auto")
    assert_ready(server, run)
    assert not run.called("git clone") and server.read("opt/dpdk-build/meson.build") == "mine"


MLX5 = "drivers/common/mlx5/linux/meson.build"
MTCR = "lib = cc.find_library('mtcr_ul', required:false)\nif lib.found()\n"


@pytest.mark.parametrize("links", [True, False])
@pytest.mark.parametrize("folder,ours", [("opt/dpdk-build", True), ("srv/dpdk", False)])
def test_mstflint_can_not_stop_the_build(server, links, folder, ours):
    """On Ubuntu 26.04 DPDK could no longer be built once RDMA was installed:
    mstflint's library is C++ there, and DPDK links it when it is there."""
    server._tool(server.bin / "cc", "cat >/dev/null; " + (
        "exit 0" if links else "echo \"undefined reference to 'operator delete(void*)'\"; exit 1"))
    server.write(f"{folder}/meson.build", "project()")
    (server.root / folder / "lib").mkdir()
    server.write(f"{folder}/{MLX5}", MTCR)
    run = server.run("--auto", "--dpdk-dir", str(server.root / folder))
    assert_ready(server, run)
    assert not run.called("git clone")
    text = server.read(f"{folder}/{MLX5}")
    if links or not ours:
        assert text == MTCR
    else:
        assert text == "lib = dependency('', required: false)\nif lib.found()\n"
        assert "without mstflint" in run.out
    assert bool(run.called("cc ")) == ours
    if ours:
        assert "-lmtcr_ul" in run.called("cc ")[0]


@pytest.mark.parametrize("said,reason", [
    ("gcc: fatal error: Killed signal terminated program cc1\n", "ran out of memory"),
    ("/tmp/cc1.s: Fatal error: can't write 12 bytes: No space left on device\n", "disk of this server is full"),
    ("../drivers/net/x/osdep.h:40:18: error: conflicting types for '__le64'\nninja: build stopped\n",
     "failed: ../drivers/net/x/osdep.h:40:18: error: conflicting types for '__le64'. The output"),
    ("ld: libx.a(y.o): undefined reference to `operator delete(void*)'\ncollect2: error: ld returned 1 exit status\n",
     "undefined reference to `operator delete(void*)'. The output"),
    ("something else\n", "Building DPDK failed. The output of the build shows more."),
])
def test_why_dpdk_was_not_built(server, said, reason):
    """It said "too little memory" for every failure."""
    server.set("dpdk_build_fails", said)
    run = server.run("--auto")
    assert run.rc not in (0, 3, 75) and reason in run.last, run
    assert said.splitlines()[0] in run.out


# ── packages ────────────────────────────────────────────────────────


def test_waits_for_the_automatic_updates(server):
    server.set("lock_count", "3")
    run = server.run("--auto")
    assert_ready(server, run)
    assert "Another program is installing packages" in run.out


def test_does_not_wait_for_ever(server):
    server.set("lock_count", "1000000")
    server.script.write_text(server.script.read_text().replace("APT_LOCK_WAIT=600", "APT_LOCK_WAIT=1"))
    run = server.run("--auto")
    assert run.rc == 1, run
    assert "kept the package system of this server busy" in run.last


def lists_are_locked(server, limit: int):
    """Another program holds the package lists the whole time; installing works."""
    server._tool(server.bin / "apt-get", STUBS["apt-get"].replace('if [ "$verb" = update ]; then', """
if [ "$verb" = update ]; then
  echo "E: Could not get lock /var/lib/apt/lists/lock. It is held by process 77 (apt-get)"; exit 100
fi
if [ "$verb" = update ]; then"""))
    server.script.write_text(server.script.read_text().replace(
        "APT_LOCK_WAIT=600", f"APT_LOCK_WAIT={limit}"))


def test_a_lock_that_is_gone_does_not_stop_the_install(server):
    """One package was not available, so they are installed one by one. That
    stopped after the first one because of the lock on the lists before."""
    lists_are_locked(server, limit=1)
    (server.state / "unavailable/libxdp-dev").write_text("")
    run = server.run("--auto")
    assert_ready(server, run)
    assert "Another program still holds the package lists" in run.out


def test_the_time_to_wait_counts_for_the_whole_run(server):
    """It said 'at most 10 minutes' and began to count again for every command."""
    server.set("lock_count", "1000000")
    server.script.write_text(server.script.read_text().replace("APT_LOCK_WAIT=600", "APT_LOCK_WAIT=3"))
    run = server.run("--auto")
    assert "kept the package system of this server busy" in run.last
    waited = [int(n) for n in re.findall(r"\((\d+) of at most 3 seconds\)", run.out)]
    assert waited and waited == sorted(waited), waited


def test_only_missing_packages_are_installed(server):
    server.have("build-essential", "libnuma-dev", "libssl-dev")
    run = server.run("--auto")
    assert_ready(server, run)
    batch = [c for c in run.called("apt-get install") if " -s " not in c][-1].split()
    assert "meson" in batch and "libelf-dev" in batch
    assert not {"build-essential", "libnuma-dev", "libssl-dev"} & set(batch)
    # A service, and headers that make DKMS rebuild the drivers of the server.
    assert not [p for p in batch if p == "lldpd" or p.startswith("linux-headers")]


DOCA_REMOVED = ("The following packages will be REMOVED:\n  doca-ofed rdma-core*\n"
                "Remv doca-ofed [2.9]\nRemv rdma-core [2410mlnx54-1]\n"
                "Inst libpcap-dev (1.10 Ubuntu:24.04 [amd64])\n")
DOCA_REPLACED = "Inst libibverbs1 [2410mlnx54-1] (50.0-2ubuntu0.2 Ubuntu:24.04 [amd64])\n"
DOWNGRADED = "The following packages will be DOWNGRADED:\n  libibverbs1\nInst libpcap-dev (1.10)\n"


@pytest.mark.parametrize("plan", [DOCA_REMOVED, DOCA_REPLACED, DOWNGRADED],
                         ids=["removes", "replaces", "downgrades"])
def test_an_optional_package_must_not_harm_the_nvidia_software(server, plan):
    (server.state / "sim/libpcap-dev").write_text(plan)
    run = server.run("--auto")
    assert_ready(server, run)
    assert not run.called("HARM"), run
    assert "libpcap-dev is left out" in run.out
    assert (server.state / "installed/libssl-dev").exists()


def test_a_needed_package_that_would_harm_stops_the_install(server):
    (server.state / "sim/libnuma-dev").write_text(DOCA_REMOVED)
    run = server.run("--auto")
    assert run.rc == 1, run
    assert not run.called("HARM"), run
    assert "nothing was replaced" in run.last and "remove rdma-core" in run.last


def test_an_unavailable_optional_package_is_no_problem(server):
    """libxdp-dev is in 'universe', which some lab servers don't have."""
    (server.state / "unavailable/libxdp-dev").write_text("")
    run = server.run("--auto")
    assert_ready(server, run)
    assert (server.state / "installed/libbpf-dev").exists()


def test_a_broken_package_source_does_not_stop_it(server):
    server.set("update_rc", "100")
    run = server.run("--auto")
    assert_ready(server, run)


# ── what an unattended run leaves alone ─────────────────────────────


def test_it_never_touches_boot_settings_cards_or_power(server):
    server.card("0x8086")
    before = server.read("etc/default/grub")
    run = server.run("--auto")
    assert_ready(server, run)
    assert server.read("etc/default/grub") == before
    assert not list((server.root / "etc/default").glob("*bak*"))
    for tool in ("update-grub", "reboot", "shutdown", "systemctl", "dpdk-devbind.py", "sysctl"):
        assert not run.called(tool), run
    assert not (server.root / "run/netgen-reboot-required").exists()
    todo = run.out[run.out.index("Still to do"):]
    assert "IOMMU is off. Only Intel and Broadcom cards need it" in todo
    assert "It needs a reboot" in todo
    assert "Never choose the port that connects this server" in todo


def test_by_hand_the_boot_settings_need_a_yes(server):
    """Enter at every question changed them, and none of them was about that."""
    before = server.read("etc/default/grub")
    run = server.by_hand()
    assert_ready(server, run)
    assert "Change the boot settings of this server to switch it on" in run.out
    assert server.read("etc/default/grub") == before
    assert not run.called("update-grub") and not (server.root / "run/netgen-reboot-required").exists()
    assert "IOMMU is off. Only Intel and Broadcom cards need it" in run.out[run.out.index("Still to do"):]


def test_by_hand_the_boot_settings_are_changed_after_a_yes(server):
    run = server.by_hand(answers={"Change the boot settings": "y"})
    assert run.rc == 75, run
    assert server.read("etc/default/grub") == \
        'GRUB_CMDLINE_LINUX_DEFAULT="quiet intel_iommu=on iommu=pt"\n'
    assert run.called("update-grub") and "REBOOT REQUIRED" in run.out


def test_nothing_to_do_about_an_iommu_that_is_on(server):
    (server.root / "sys/kernel/iommu_groups/0").mkdir()
    run = server.run("--auto")
    assert_ready(server, run)
    assert "IOMMU is off" not in run.out


def test_the_vfio_driver_is_loaded_and_kept(server):
    run = server.run("--auto")
    assert run.called("modprobe vfio-pci")
    assert "vfio-pci" in server.read("etc/modules-load.d/netgen-vfio.conf").splitlines()


def test_no_vfio_driver_is_only_a_note(server):
    server.set("no_vfio")
    run = server.run("--auto")
    assert_ready(server, run)
    assert "The vfio-pci driver could not be loaded" in run.out


# ── hugepages ───────────────────────────────────────────────────────

NR = "sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages"
CONF = "etc/sysctl.d/99-netgen-hugepages.conf"


def pages_kept(server) -> int:
    return int(re.search(r"^vm\.nr_hugepages = (\d+)$", server.read(CONF), re.M).group(1))


def test_hugepages_are_set_now_and_after_a_restart(server):
    server.run("--auto")
    assert server.read(NR).strip() == "1024"
    assert pages_kept(server) == 1024


def test_more_hugepages_are_never_made_less_but_not_kept_for_ever(server):
    """Somebody set up 40 GB for a test, only until the next restart. That was
    written down, and the server lost 40 GB at every start from then on."""
    server.write(NR, "20000\n")
    run = server.run("--auto")
    assert_ready(server, run)
    assert server.read(NR).strip() == "20000"
    assert pages_kept(server) == 1024


def test_the_number_from_the_admin_console_is_kept(server):
    """The admin console writes into the same file."""
    server.write(NR, "8192\n")
    server.write(CONF, "vm.nr_hugepages = 8192\n")
    server.run("--auto")
    assert server.read(NR).strip() == "8192" and pages_kept(server) == 8192


@pytest.mark.parametrize("words, asks", [
    ("hugepages=8192", 8192),
    ("default_hugepagesz=2M hugepagesz=1G hugepages=4 hugepagesz=2M hugepages=0:3000,1:3000", 6000),
    ("hugepagesz=1G hugepages=5000", 0)], ids=["usual size", "per node", "only 1 GB"])
def test_a_number_in_the_boot_settings_is_not_lowered(server, words, asks):
    """Our file is read after them: 1024 there would lower their number."""
    server.write("proc/cmdline", f"BOOT_IMAGE=/vmlinuz quiet {words}\n")
    server.write(NR, f"{asks}\n")
    server.write(CONF, "vm.nr_hugepages = 1024\n")
    server.run("--auto")
    assert pages_kept(server) == max(asks, 1024)
    if asks:
        (server.root / CONF).unlink()
        run = server.run("--auto")
        assert not (server.root / CONF).exists() and f"already ask for {asks} hugepages" in run.out


def test_a_higher_number_in_another_file_is_kept(server):
    """Ours is read last: it would win and lower the other one."""
    server.write("etc/sysctl.d/50-storage.conf", "vm.nr_hugepages=4096\n")
    server.write(CONF, "vm.nr_hugepages = 1024\n")
    server.run("--auto")
    assert pages_kept(server) == 4096


def test_a_small_server_keeps_its_memory(server):
    server.memory(available_mb=4000)
    server.run("--auto")
    assert int(server.read(NR)) == 500      # 1000 MB of 4000 MB


def test_too_little_memory_for_hugepages(server):
    """Without hugepages DPDK can't send: it was called a success."""
    server.memory(available_mb=300)
    run = server.run("--auto")
    assert server.read(NR).strip() == "0"
    assert run.rc == 1 and run.last.startswith("DPDK-RESULT failed reason=DPDK needs hugepages"), run
    assert "only 300 MB of memory are free" in run.last
    assert not (server.root / CONF).exists()


@pytest.mark.parametrize("gives", [0, 20])
def test_a_kernel_that_gives_no_hugepages(server, gives):
    """The memory of a server that runs for long is in small pieces."""
    text = server.script.read_text()
    server.script.write_text(text.replace("read_number() {", f"""read_number() {{
    case "$1" in *2048kB*) if [[ ! -e "$STATE/restarted" ]]; then echo {gives}; return; fi ;; esac"""))
    run = server.run("--auto")
    assert run.rc == 1, run
    assert run.last.startswith(f"DPDK-RESULT failed reason=Only {gives} of 1024 hugepages could be set up"), run
    assert "Restart the server" in run.last and "DPDK Is Not Ready" in run.out
    assert "Still to do" in run.out, "the other points are not lost"
    assert pages_kept(server) == 1024

    server.set("restarted")
    server.write(NR, "1024\n")
    server.calls_file.write_text("")
    again = server.run("--auto")
    assert_ready(server, again)
    assert not again.called("meson"), "nothing is built a second time"


def test_the_setting_does_not_count_pages_of_1_gb(server):
    """vm.nr_hugepages = 1024 would ask for 1024 GB there."""
    server.memory(available_mb=64000, page_kb=1048576)
    server.write(CONF, "vm.nr_hugepages = 1024\n")
    server.run("--auto")
    assert not (server.root / CONF).exists()
    line = server.read("etc/tmpfiles.d/netgen-hugepages.conf").splitlines()[-1]
    assert line.startswith("w /") or line.startswith(f"w {server.root}")
    assert line.endswith("hugepages-2048kB/nr_hugepages - - - - 1024")


@pytest.fixture
def console(server, monkeypatch):
    """What the admin console reads and writes on the same server."""
    from utils import hugepages
    for name in ("MEMINFO", "SYS_DIR", "SYSCTL_FILE", "TMPFILES_FILE"):
        monkeypatch.setattr(hugepages, name, f"{server.root}{getattr(hugepages, name)}")
    return hugepages


@pytest.mark.parametrize("page_kb, saved", [
    (2048, {"standard": (1024, 2048), "others": {}}),
    (1048576, {"standard": None, "others": {2048: 1024}})])
def test_the_admin_console_reads_what_the_install_saved(server, console, page_kb, saved):
    server.memory(available_mb=64000, page_kb=page_kb)
    server.run("--auto")
    assert {"standard": console._saved_standard(), "others": console._saved_others()} == saved
    # and the console writes the very same files
    mine = [server.root / CONF, server.root / "etc/tmpfiles.d/netgen-hugepages.conf"]
    texts = [f.read_text() if f.exists() else "" for f in mine]
    console.keep_at_start(1024, 2048)
    assert [f.read_text() if f.exists() else "" for f in mine] == texts


@pytest.mark.parametrize("page_kb", [2048, 1048576])
def test_pages_of_1_gb_from_the_admin_console_are_kept(server, console, page_kb):
    """They were gone after the next install of DPDK and a restart."""
    server.memory(available_mb=64000, page_kb=page_kb)
    console.keep_at_start(4, 1048576)
    server.run("--auto")
    kept = {**console._saved_others(), console.standard_kb(): (console._saved_standard() or [0])[0]}
    assert kept == {2048: 1024, 1048576: 4}


def test_existing_1_gb_pages_are_enough(server):
    server.write("sys/kernel/mm/hugepages/hugepages-1048576kB/nr_hugepages", "16\n")
    run = server.run("--auto")
    assert_ready(server, run)
    assert server.read(NR).strip() == "0"


# ── a DPDK that is already here ─────────────────────────────────────


def test_an_installed_dpdk_is_not_built_again(server):
    server.dpdk_at(f"usr/local/lib/{ARCH}")
    run = server.run("--auto")
    assert_ready(server, run)
    assert not run.called("git clone")
    assert not [c for c in run.called("meson") if "--prefix" in c]


OWN = f"opt/netgen-dpdk/lib/{ARCH}/pkgconfig/libdpdk.pc"


def builds(run) -> list[str]:
    return [c for c in run.called("meson") if "--prefix" in c]


@pytest.mark.parametrize("libdir", [f"usr/local/lib/{ARCH}", "usr/local/lib64", f"usr/lib/{ARCH}"])
def test_the_dpdk_of_another_team_is_not_replaced(server, libdir):
    """netgen's sender can't be built with DPDK 20.11. 23.11 then went over it,
    while the log said that it is left as it is."""
    pc = server.dpdk_at(libdir, version="20.11.3") / "libdpdk.pc"
    before = pc.read_text()
    header = server.write("usr/local/include/rte_version.h", "20.11\n")
    run = server.run("--auto")
    assert_ready(server, run)
    assert pc.read_text() == before and header.read_text() == "20.11\n"
    assert "23.11" in server.read(OWN)
    assert str((server.root / OWN).parent) in server.read("usr/local/bin/tx_worker")
    # Nor is ours the one that their next build finds.
    found = server.root / f"usr/local/lib/{ARCH}/pkgconfig/libdpdk.pc"
    assert found == pc or not os.path.lexists(found)

    # The next run uses ours and doesn't build for 40 minutes again.
    server.calls_file.write_text("")
    for option in ("--auto", "--workers-only"):
        again = server.run(option)
        assert_ready(server, again)
        assert not again.called("meson"), again


def test_rebuild_does_not_replace_the_dpdk_of_another_team(server):
    server.dpdk_at(f"usr/local/lib/{ARCH}", version="22.11.0")
    run = server.run("--auto", "--rebuild")
    assert_ready(server, run)
    assert builds(run) and "Version: 23.11.0" in server.read(OWN)
    assert "Version: 22.11.0" in server.read(f"usr/local/lib/{ARCH}/pkgconfig/libdpdk.pc")


def test_rebuild_replaces_the_dpdk_that_netgen_installed(server):
    assert_ready(server, server.run("--auto"))
    server.calls_file.write_text("")
    run = server.run("--auto", "--rebuild")
    assert_ready(server, run)
    assert builds(run) and not (server.root / "opt/netgen-dpdk").exists()

    # Another team installs its own over it: from then on it is theirs.
    server.dpdk_at(f"usr/local/lib/{ARCH}", version="24.11.0")
    assert_ready(server, server.run("--auto", "--rebuild"))
    assert "Version: 24.11.0" in server.read(f"usr/local/lib/{ARCH}/pkgconfig/libdpdk.pc")
    assert "Version: 23.11.0" in server.read(OWN)


def test_a_working_dpdk_needs_no_build_tools_and_no_internet(server):
    """--dpdk-only said 'no internet' although nothing had to be built."""
    assert_ready(server, server.run("--auto"))
    server.without(*(p for p in NEEDED if p != "pkg-config"))
    server.online()
    server.calls_file.write_text("")
    run = server.run("--auto")
    assert_ready(server, run)
    assert not run.called("meson") and not run.called("apt-get install"), run

    # With another DPDK the sender has to be built again, and that needs them.
    server.dpdk_at(f"usr/local/lib/{ARCH}", version="24.11.0")
    run = server.run("--auto")
    assert run.rc == 3 and "packages that are not here: build-essential" in run.last, run


def test_a_missing_receiver_does_not_need_the_internet_either(server):
    assert_ready(server, server.run("--auto"))
    server.without(*(p for p in NEEDED if p != "pkg-config"))
    (server.root / "usr/local/bin/rx_worker").unlink()
    server.online()
    run = server.run("--auto")
    assert_ready(server, run)
    assert "Receiving with DPDK doesn't work" in run.out


def test_the_dpdk_of_doca_is_used_and_the_server_finds_it(server):
    server.card("0x15b3")
    doca = server.dpdk_at(f"opt/mellanox/dpdk/lib/{ARCH}", version="24.11.0", mlx5=True)
    run = server.run("--auto")
    assert_ready(server, run)
    assert not run.called("git clone")
    link = server.root / f"usr/local/lib/{ARCH}/pkgconfig/libdpdk.pc"
    assert link.is_symlink() and link.resolve() == (doca / "libdpdk.pc").resolve()
    assert str(doca) in server.read("usr/local/bin/tx_worker")
    assert f"-rpath,{doca.parent.resolve()}" in (server.pkg / "tx_worker/build/ldflags").read_text()
    # Its libraries are not offered to every program of the server.
    assert not (server.root / "etc/ld.so.conf.d/dpdk.conf").exists()
    # Few packages, and none that belongs to the NVIDIA software.
    batch = " ".join(run.called("apt-get install"))
    assert "libpcap-dev" not in batch and "libssl-dev" not in batch


def test_a_dpdk_that_does_not_fit_is_left_alone(server):
    server.card("0x15b3")
    server.write("usr/include/infiniband/mlx5dv.h", "")
    doca = server.dpdk_at(f"opt/mellanox/dpdk/lib/{ARCH}", version="26.07.0", mlx5=True)
    server.set("worker_dies_with", f"{doca}\n")
    run = server.run("--auto")
    assert_ready(server, run)
    assert (doca / "libdpdk.pc").read_text().endswith("Version: 26.07.0\n")
    # Ours goes beside it, not where DOCA programs could load it by mistake.
    own = server.root / f"opt/netgen-dpdk/lib/{ARCH}/pkgconfig/libdpdk.pc"
    assert own.is_file()
    assert (server.root / f"usr/local/lib/{ARCH}/pkgconfig/libdpdk.pc").resolve() == own.resolve()


@pytest.mark.parametrize("other_card", [None, "0x8086"], ids=["only NVIDIA", "Intel too"])
def test_rdma_comes_before_a_long_build(server, other_card):
    """DPDK was built for 10-40 minutes without the driver for the card, called
    ready, and had to be built again after 'Setup RDMA'."""
    server.card("0x15b3")
    if other_card:
        server.card(other_card, "0000:02:00.0")
    run = server.run("--auto")
    assert run.rc == 1, run
    assert run.last.startswith("DPDK-RESULT failed reason=RDMA has to be set up first"), run
    assert "Setup RDMA" in run.last
    assert not run.called("git clone") and not run.called("apt-get install") and not run.called("meson")
    assert ("only for the other cards" in run.out) is bool(other_card)


def test_rdma_comes_first_also_when_the_dpdk_here_does_not_fit(server):
    server.card("0x15b3")
    server.dpdk_at(f"usr/local/lib/{ARCH}", version="20.11.3", mlx5=True)
    run = server.run("--auto")
    assert run.rc == 1 and "RDMA has to be set up first" in run.last, run
    assert not run.called("git clone") and not builds(run)


def test_a_person_can_build_it_for_the_other_cards(server):
    server.card("0x15b3")
    server.card("0x8086", "0000:02:00.0")
    run = server.by_hand(answers={"Set up RDMA now": "n", "only for the other cards": "y"})
    assert run.rc == 0 and builds(run), run
    assert run.last.startswith("DPDK-RESULT ok reason=DPDK can't use the NVIDIA/Mellanox card"), run


def test_a_card_in_infiniband_mode_does_not_count(server):
    """It is no port for netgen, with or without RDMA."""
    server.card("0x15b3", kind="0x020700")
    assert_ready(server, server.run("--auto"))


def test_a_dpdk_without_the_driver_for_the_only_card_is_not_ready(server):
    server.card("0x15b3")
    server.dpdk_at(f"usr/local/lib/{ARCH}")
    run = server.run("--auto")
    assert run.rc == 1, run
    assert run.last.startswith("DPDK-RESULT failed reason=DPDK can't use the NVIDIA/Mellanox card"), run
    assert "Install RDMA tools" in run.last and "completed successfully" not in run.out

    # With another card DPDK works, and the reason says what doesn't.
    server.card("0x8086", "0000:02:00.0")
    run = server.run("--auto")
    assert run.rc == 0, run
    assert run.last.startswith("DPDK-RESULT ok reason=DPDK can't use the NVIDIA/Mellanox card"), run
    assert "completed successfully" not in run.out and "not for every card" in run.out


def test_the_nvidia_driver_is_built_once_its_files_are_here(server):
    server.card("0x15b3")
    theirs = server.dpdk_at(f"usr/local/lib/{ARCH}", version="23.11.1") / "libdpdk.pc"
    server.write("usr/include/infiniband/mlx5dv.h", "")
    run = server.run("--auto")
    assert_ready(server, run)
    assert builds(run) and "23.11.0" in server.read(OWN)
    assert "23.11.1" in theirs.read_text(), "the DPDK that was here is not replaced"


def test_other_dpdk_trees_are_not_touched(server):
    """/opt/dpdk belongs to somebody else: the old script wiped its build."""
    server.write("opt/dpdk/meson.build", "project()")
    mark = server.write("opt/dpdk/build/their-file", "x")
    run = server.run("--auto")
    assert_ready(server, run)
    assert mark.exists()


def test_a_folder_of_the_user_is_not_deleted(server):
    mark = server.write("srv/mine/notes.txt", "x")
    run = server.run("--auto", "--dpdk-dir", str(server.root / "srv/mine"))
    assert run.rc == 1, run
    assert mark.exists() and "is not empty and holds no DPDK source" in run.last


# ── the sender ──────────────────────────────────────────────────────


def test_the_sender_is_built_from_the_source_of_this_version(server):
    """The old script overwrote tx_worker.c with a copy from 2024 that doesn't
    know --tx-cores: every DPDK stream then ended with an unknown option."""
    source = (DPDK / "tx_worker/tx_worker.c").read_text(encoding="utf-8")
    assert "tx-cores" in source
    run = server.run("--auto")
    assert_ready(server, run)
    assert (server.pkg / "tx_worker/tx_worker.c").read_text(encoding="utf-8") == source


def test_workers_only_updates_an_old_sender(server):
    server.have(*NEEDED)
    server.dpdk_at(f"usr/local/lib/{ARCH}")
    server._tool(server.root / "usr/local/bin/tx_worker", "echo old")
    run = server.run("--workers-only")
    assert_ready(server, run)
    assert "echo old" not in server.read("usr/local/bin/tx_worker")
    assert not run.called("apt-get") and server.read(NR).strip() == "0"

    # A second time there is nothing to do.
    server.calls_file.write_text("")
    again = server.run("--workers-only")
    assert_ready(server, again)
    assert "up to date" in again.out and not again.called("meson")

    # A new version of netgen brings a new source.
    with open(server.pkg / "tx_worker/tx_worker.c", "a") as fh:
        fh.write("/* newer */\n")
    third = server.run("--workers-only")
    assert_ready(server, third)
    assert third.called("meson setup")


def test_workers_only_without_build_tools(server):
    server.dpdk_at(f"usr/local/lib/{ARCH}")
    server._tool(server.root / "usr/local/bin/tx_worker", "echo old")
    run = server.run("--workers-only")
    assert run.rc == 1 and "packages are missing: build-essential meson" in run.last, run
    assert "echo old" in server.read("usr/local/bin/tx_worker")


def test_workers_only_without_dpdk(server):
    """Nothing is updated and nothing failed: there is no DPDK."""
    server._tool(server.root / "usr/local/bin/tx_worker", "echo old")
    run = server.run("--workers-only")
    assert run.rc == 1, run
    assert run.last == ("DPDK-RESULT skipped reason=netgen's DPDK sender is on this server, "
                        "but the DPDK libraries that it needs are not."), run


def test_workers_only_keeps_a_working_sender(server):
    server.have(*NEEDED)
    server.dpdk_at(f"usr/local/lib/{ARCH}")
    server._tool(server.root / "usr/local/bin/tx_worker", "echo old")
    server.set("tx_worker_fails")
    run = server.run("--workers-only")
    assert run.rc == 1 and "The old one was kept" in run.last, run
    assert "echo old" in server.read("usr/local/bin/tx_worker")
