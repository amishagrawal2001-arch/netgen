"""v0.5.428 — the server package includes the FRR Docker image.

netgen-install used to run `docker build` on the server, which pulls
alpine and apk packages, so BGP / OSPF / IS-IS / DHCP never worked on a
server without internet access. build-server-tarball.yml now puts the
ready-made image into share/netgen/frr-image/ and netgen-install loads it.

These tests run the workflow's own shell code (extracted from the YAML)
and the real scripts/tarball/netgen-install functions against a fake
`docker` in PATH that keeps its images in a JSON file. No Docker daemon
and no network are needed. The server side (utils/frr_docker.py) is in
test_v05428_frr_image_server.py.
"""
from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "build-server-tarball.yml"
ADD_STEP = "Add the FRR Docker image to the tree"
VERIFY_STEP = "Verify the packaged FRR image works offline"
CONTEXT_FILES = ("Dockerfile.frr", "frr.conf.template", "start-frr.sh")


def _labels(context: Path) -> dict:
    """The labels of an image built from `context`."""
    shas = [hashlib.sha256((context / f).read_bytes()).hexdigest() for f in CONTEXT_FILES]
    listing = "".join(f"{sha}  {f}\n" for sha, f in zip(shas, CONTEXT_FILES))
    return {"netgen.dockerfile_sha": shas[0],
            "netgen.context_sha": hashlib.sha256(listing.encode()).hexdigest()}


LABELS = _labels(REPO / "ostg_docker")

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("bash") or not shutil.which("sha256sum"),
    reason="needs bash and sha256sum",
)

# State: {"images": {tag: labels}, "calls": [argv, ...]} plus switches set
# by the tests: fail (subcommands that exit 1), late_fail (`save` that breaks
# off after a complete archive), save_*, load_*, daemons, missing_tools.
_FAKE_DOCKER = r'''#!@PYTHON@ -IS
import io, json, os, re, subprocess, sys, tarfile
path = os.environ["FAKE_DOCKER_STATE"]
st = json.load(open(path))
argv = sys.argv[1:]
cmd = " ".join(argv[:2]) if argv[0] in ("image", "builder") else argv[0]
st["calls"].append(argv)

def done(rc=0):
    json.dump(st, open(path, "w"))
    sys.exit(rc)

if cmd in st.get("fail", []):
    sys.stderr.write("fake docker: %s failed\n" % cmd)
    done(1)
if cmd == "version":
    print("20.10.0")
elif cmd == "build":
    labels = dict(argv[i + 1].split("=", 1) for i, a in enumerate(argv) if a == "--label")
    for i, a in enumerate(argv):
        if a == "-t":
            st["images"][argv[i + 1]] = labels
elif cmd == "tag":
    st["images"][argv[2]] = st["images"][argv[1]]
elif cmd == "image rm":
    for t in argv[2:]:
        st["images"].pop(t, None)
elif cmd == "image inspect":
    if argv[-1] not in st["images"]:
        sys.stderr.write("No such image\n")
        done(1)
    if "--format" in argv:
        name = re.search(r'index .Config.Labels "([^"]+)"', argv[argv.index("--format") + 1]).group(1)
        print(st["images"][argv[-1]].get(name, ""))
    else:
        print("[{}]")
elif cmd == "save":
    if argv[1] not in st["images"]:
        sys.stderr.write("No such image\n")
        done(1)
    labels = dict(st["images"][argv[1]], **st.get("save_labels", {}))
    config = json.dumps({"architecture": st.get("save_arch", "amd64"),
                         "config": {"Labels": labels}})
    files = {"cfg.json": config, "layer.tar": "layer",
             "manifest.json": json.dumps([{"Config": "cfg.json", "RepoTags": argv[1:],
                                           "Layers": ["layer.tar"]}])}
    for name in st.get("save_without", []):
        del files[name]
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as tar:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text.encode()))
    if st.get("late_fail"):
        sys.stderr.write("fake docker: connection lost\n")
        done(1)
elif cmd == "load":
    with tarfile.open(argv[argv.index("-i") + 1]) as tar:
        image = json.load(tar.extractfile("manifest.json"))[0]
        labels = json.load(tar.extractfile(image["Config"]))["config"]["Labels"]
    for t in st.get("load_tags", image["RepoTags"]):
        st["images"][t] = dict(labels, **st.get("load_labels", {}))
elif cmd == "run" and "--entrypoint" in argv:
    # Run the given script with stand-ins for the tools the image has.
    tools = [t for t in ("vtysh", "dhclient", "dnsmasq") if t not in st.get("missing_tools", [])]
    script = "".join("%s() { echo %s ran; }\n" % (t, t) for t in tools) + argv[-1]
    done(subprocess.call([argv[argv.index("--entrypoint") + 1], argv[-2], script],
                         env={"PATH": "/nonexistent"}, executable="/bin/sh"))
elif cmd == "exec":
    print(st.get("daemons", " zebra ospfd ospf6d bgpd isisd staticd"))
done()
'''


class FakeDocker:
    def __init__(self, tmp_path: Path):
        self.bin = tmp_path / "fakebin"
        self.bin.mkdir()
        self.state = tmp_path / "docker-state.json"
        self.state.write_text(json.dumps({"images": {}, "calls": []}))
        exe = self.bin / "docker"
        exe.write_text(_FAKE_DOCKER.replace("@PYTHON@", sys.executable))
        exe.chmod(0o755)
        no_sleep = self.bin / "sleep"
        no_sleep.write_text("#!/bin/sh\n")
        no_sleep.chmod(0o755)

    def set(self, **kw):
        st = json.loads(self.state.read_text())
        st.update(kw)
        self.state.write_text(json.dumps(st))

    @property
    def images(self) -> dict:
        return json.loads(self.state.read_text())["images"]

    def calls(self, *prefix: str) -> list:
        return [c for c in json.loads(self.state.read_text())["calls"]
                if c[:len(prefix)] == list(prefix)]


@pytest.fixture
def fake_docker(tmp_path, monkeypatch):
    fd = FakeDocker(tmp_path)
    monkeypatch.setenv("FAKE_DOCKER_STATE", str(fd.state))
    monkeypatch.setenv("PATH", f"{fd.bin}{os.pathsep}{os.environ['PATH']}")
    return fd


# ── the workflow ───────────────────────────────────────────────────


def _steps() -> list[dict]:
    wf = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return wf["jobs"]["tarball"]["steps"]


def _step(name: str) -> dict:
    return next(s for s in _steps() if s.get("name") == name)


def _run_step(name: str, cwd: Path, install_root: Path | None = None) -> subprocess.CompletedProcess:
    script = _step(name)["run"].replace("${{ steps.ver.outputs.VERSION }}", "9.9.9")
    if install_root is not None:
        assert 'ROOT="/opt/netgen-server"' in script
        script = script.replace("/opt/netgen-server", str(install_root))
    # `bash -e {0}` is what GitHub runs for a step without `shell:`.
    return subprocess.run(["bash", "-e", "-c", script], cwd=cwd,
                          capture_output=True, text=True, timeout=120)


@pytest.fixture
def workspace(tmp_path, fake_docker):
    """The runner's checkout after the assemble step."""
    ws = tmp_path / "ws"
    share = ws / "netgen-server-9.9.9" / "share" / "netgen"
    share.mkdir(parents=True)
    shutil.copytree(REPO / "ostg_docker", share / "ostg_docker")
    (ws / "scripts").symlink_to(REPO / "scripts")
    return ws


def _image_dir(ws: Path) -> Path:
    return ws / "netgen-server-9.9.9" / "share" / "netgen" / "frr-image"


def _extracted(ws: Path) -> Path:
    """The staged tree as /opt/netgen-server, with the wheel's ostg_docker
    importable from a stand-in venv python."""
    root = ws.parent / "opt" / "netgen-server"
    shutil.copytree(ws / "netgen-server-9.9.9", root)
    site = root / "netgen-venv" / "lib" / "python3.10" / "site-packages"
    shutil.copytree(REPO / "ostg_docker", site / "ostg_docker")
    (root / "netgen-venv" / "bin").mkdir()
    py = root / "netgen-venv" / "bin" / "python"
    # `python -I -c CODE`: run CODE with the stand-in site-packages.
    py.write_text(f'#!/bin/sh\nshift; cd /; PYTHONPATH="{site}" exec "{sys.executable}" "$@"\n')
    py.chmod(0o755)
    return root


def test_every_run_script_is_valid_bash():
    major = subprocess.run(["bash", "-c", "echo $BASH_VERSINFO"],
                           capture_output=True, text=True).stdout.strip()
    for step in _steps():
        if "run" not in step:
            continue
        # macOS's bash 3.2 can't parse `case` inside $( ), which an older
        # step uses; the runner's bash 5 can.
        if int(major) < 4 and step.get("name") not in (ADD_STEP, VERIFY_STEP):
            continue
        proc = subprocess.run(["bash", "-n"], input=step["run"], capture_output=True, text=True)
        assert proc.returncode == 0, (step.get("name"), proc.stderr)


def test_image_steps_run_between_assemble_and_publish():
    names = [s.get("name") for s in _steps()]
    order = ["Assemble tarball directory tree", ADD_STEP, "Pack tarball",
             "Verify tarball extracts cleanly + venv still works", VERIFY_STEP,
             "Upload tarball as CI artifact", "Attach tarball to GitHub release"]
    assert [n for n in names if n in order] == order
    # Nothing may turn a failure of these steps into a published package.
    for name in (ADD_STEP, VERIFY_STEP):
        assert not {"continue-on-error", "if"} & set(_step(name)), name
    for name in order[-2:]:
        assert "always()" not in str(_step(name).get("if", "")), name


def test_add_step_writes_an_archive_the_package_can_use(workspace, fake_docker):
    proc = _run_step(ADD_STEP, workspace)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    archive = _image_dir(workspace) / "netgen-frr-image.tar.gz"
    assert json.loads((_image_dir(workspace) / "netgen-frr-image.json").read_text()) == {
        "dockerfile_sha": LABELS["netgen.dockerfile_sha"],
        "context_sha": LABELS["netgen.context_sha"],
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "image_tags": ["netgen-frr:latest", "ostg-frr:latest"],
        "architecture": "amd64",
    }
    build = fake_docker.calls("build")
    assert len(build) == 1
    assert build[0][build[0].index("--platform") + 1] == "linux/amd64"
    assert {"--provenance=false", "--sbom=false"} <= set(build[0])
    assert build[0][-1].endswith("share/netgen/ostg_docker")


def test_context_sha_covers_everything_the_dockerfile_copies():
    """The same file list is in the workflow, frr_image_archive.py,
    netgen-install and utils/frr_docker.py. A new COPY must be added there,
    or changes to that file don't reach servers that have an image."""
    dockerfile = (REPO / "ostg_docker" / "Dockerfile.frr").read_text()
    copied = re.findall(r"^\s*(?:COPY|ADD)\s+(\S+)", dockerfile, re.M)
    assert sorted(["Dockerfile.frr", *copied]) == sorted(CONTEXT_FILES)


@pytest.mark.parametrize("broken, message", [
    ({"fail": ["build"]}, "could not build the FRR image"),
    ({"fail": ["save"]}, "save failed"),
    ({"late_fail": True}, "connection lost"),
    ({"save_labels": {"netgen.dockerfile_sha": "x"}}, "label netgen.dockerfile_sha is x"),
    ({"save_labels": {"netgen.context_sha": "x"}}, "label netgen.context_sha is x"),
    ({"save_arch": "arm64"}, "architecture is arm64"),
    ({"save_without": ["manifest.json"]}, "no manifest.json"),
    ({"save_without": ["layer.tar"]}, "are missing"),
])
def test_add_step_fails_the_package_build(workspace, fake_docker, broken, message):
    fake_docker.set(**broken)
    proc = _run_step(ADD_STEP, workspace)
    assert proc.returncode != 0, proc.stdout
    assert message in proc.stdout + proc.stderr
    assert not (_image_dir(workspace) / "netgen-frr-image.json").exists()
    if broken.get("fail") == ["build"]:
        assert len(fake_docker.calls("build")) == 3  # retried first
        assert not fake_docker.calls("save")


def test_verify_step_uses_only_the_archive(workspace, fake_docker):
    assert _run_step(ADD_STEP, workspace).returncode == 0
    root = _extracted(workspace)
    proc = _run_step(VERIFY_STEP, workspace, root)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = fake_docker.calls()
    kinds = [" ".join(c[:2]) if c[0] == "image" else c[0] for c in calls]
    assert kinds.index("image rm") < kinds.index("load") < kinds.index("run")
    assert calls[kinds.index("load")][-1] == str(
        root / "share/netgen/frr-image/netgen-frr-image.tar.gz")
    for run in fake_docker.calls("run"):
        assert run[run.index("--network") + 1] == "none"
    # The check container is removed again.
    assert fake_docker.calls("rm")[-1] == ["rm", "-f", "netgen-frr-offline-check"]


def _flip_a_byte(root):
    p = root / "share/netgen/frr-image/netgen-frr-image.tar.gz"
    data = bytearray(p.read_bytes())
    data[4] ^= 0xFF  # gzip mtime: still unpacks, only the checksum notices
    p.write_bytes(bytes(data))


def _other_wheel(root, changed="Dockerfile.frr"):
    """A wheel whose `changed` differs; returns its image's labels."""
    p = root / "netgen-venv/lib/python3.10/site-packages/ostg_docker" / changed
    p.write_text(p.read_text() + "# newer\n")
    return _labels(p.parent)


@pytest.mark.parametrize("damage, docker_state, message", [
    (_flip_a_byte, {}, "doesn't match the archive"),
    (lambda root: (root / "share/netgen/frr-image/netgen-frr-image.tar.gz").unlink(), {}, "ERROR"),
    (_other_wheel, {}, "the wheel's Dockerfile.frr differs"),
    (lambda root: _other_wheel(root, "start-frr.sh"), {}, "the wheel's start-frr.sh differs"),
    (None, {"fail": ["image rm"]}, "image rm failed"),
    (None, {"fail": ["load"]}, "load failed"),
    (None, {"load_labels": {"netgen.context_sha": "other"}}, "after the load"),
    (None, {"fail": ["run"]}, "run failed"),
    (None, {"missing_tools": ["vtysh"]}, ""),
    (None, {"missing_tools": ["dhclient"]}, "dhclient"),
    (None, {"missing_tools": ["dnsmasq"]}, "dnsmasq"),
    (None, {"daemons": " zebra bgpd staticd ospfd isisd"}, "not running in the packaged image: ospf6d"),
])
def test_verify_step_fails_the_package_build(workspace, fake_docker, damage, docker_state, message):
    assert _run_step(ADD_STEP, workspace).returncode == 0
    root = _extracted(workspace)
    if damage:
        damage(root)
    fake_docker.set(**docker_state)
    proc = _run_step(VERIFY_STEP, workspace, root)
    assert proc.returncode != 0, proc.stdout
    assert message in proc.stdout + proc.stderr


# ── netgen-install: the FRR image ──────────────────────────────────


@pytest.fixture
def installer(monkeypatch):
    path = REPO / "scripts" / "tarball" / "netgen-install"
    loader = importlib.machinery.SourceFileLoader("netgen_install_frrimg", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    mod.logger.setLevel(logging.INFO)
    return mod


@pytest.fixture
def root(workspace, fake_docker):
    """An extracted package, on a host that has no FRR image yet. The
    archive comes from the workflow's own step."""
    proc = _run_step(ADD_STEP, workspace)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    root = _extracted(workspace)
    fake_docker.set(images={}, calls=[])
    return root


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


BOTH = {"netgen-frr:latest": LABELS, "ostg-frr:latest": LABELS}


def test_install_loads_the_included_image_and_does_not_build(installer, root, fake_docker, caplog):
    assert installer._setup_frr_image(root) is True
    assert fake_docker.images == BOTH
    assert len(fake_docker.calls("load")) == 1
    assert not fake_docker.calls("build")
    assert not _warnings(caplog)


def test_install_keeps_an_image_that_is_already_current(installer, root, fake_docker):
    fake_docker.set(images={"netgen-frr:latest": LABELS})
    assert installer._setup_frr_image(root) is True
    assert not fake_docker.calls("load") and not fake_docker.calls("build")
    assert fake_docker.images == BOTH


@pytest.mark.parametrize("labels", [
    {},
    dict.fromkeys(LABELS, "0" * 64),
    # Same Dockerfile, but an older start-frr.sh / frr.conf.template: built
    # by v0.5.427 or before (no context label), and by a later version.
    {"netgen.dockerfile_sha": LABELS["netgen.dockerfile_sha"]},
    {**LABELS, "netgen.context_sha": "0" * 64},
])
def test_install_replaces_an_unlabelled_or_older_image(installer, root, fake_docker, labels):
    fake_docker.set(images={"netgen-frr:latest": labels, "ostg-frr:latest": labels})
    assert installer._setup_frr_image(root) is True
    assert fake_docker.images == BOTH
    assert len(fake_docker.calls("load")) == 1 and not fake_docker.calls("build")


def test_install_sets_the_legacy_tag_itself(installer, root, fake_docker):
    fake_docker.set(load_tags=["netgen-frr:latest"])
    assert installer._setup_frr_image(root) is True
    assert fake_docker.images == BOTH


@pytest.mark.parametrize("changed", CONTEXT_FILES)
def test_reinstall_does_not_go_back_from_a_newer_wheels_image(installer, root, fake_docker, changed):
    """Wheel upgrade changed the image files, the server rebuilt the image,
    then netgen-install runs again: the package's image is the older one."""
    newer = _other_wheel(root, changed)
    fake_docker.set(images={"netgen-frr:latest": newer})
    assert installer._setup_frr_image(root) is True
    assert not fake_docker.calls("load") and not fake_docker.calls("build")
    assert fake_docker.images["netgen-frr:latest"] == newer


@pytest.mark.parametrize("damage, docker_state, reason", [
    (_flip_a_byte, {}, "checksum mismatch"),
    (None, {"fail": ["load"]}, "fake docker: load failed"),
    (None, {"load_labels": {"netgen.context_sha": "other"}}, "not the included image"),
])
def test_install_falls_back_to_a_labelled_build(installer, root, fake_docker, caplog,
                                               damage, docker_state, reason):
    if damage:
        damage(root)
    fake_docker.set(**docker_state)
    assert installer._setup_frr_image(root) is True
    warnings = _warnings(caplog)
    assert len(warnings) == 1 and reason in warnings[0] and "\n" not in warnings[0]
    # A damaged file never reaches Docker.
    assert len(fake_docker.calls("load")) == (0 if damage else 1)
    build, = fake_docker.calls("build")
    assert "--network=host" in build
    # Labelled, so the server's startup check finds it current: no second build.
    assert fake_docker.images == BOTH


def test_install_builds_when_the_package_has_no_image(installer, root, fake_docker):
    shutil.rmtree(root / "share" / "netgen" / "frr-image")
    assert installer._setup_frr_image(root) is True
    assert not fake_docker.calls("load")
    assert len(fake_docker.calls("build")) == 1
    assert fake_docker.images == BOTH


def test_failed_load_and_failed_build_keep_the_old_image(installer, root, fake_docker, caplog):
    _flip_a_byte(root)
    old = {"netgen-frr:latest": {"by": "hand"}, "ostg-frr:latest": {"by": "hand"}}
    fake_docker.set(images=old, fail=["build"])
    installer._setup_frr_image(root)
    assert fake_docker.images == old
    assert "Keeping the existing" in _warnings(caplog)[-1]
    fake_docker.set(images={})
    assert installer._setup_frr_image(root) is False
    assert "will be disabled" in _warnings(caplog)[-1]


@pytest.mark.parametrize("why", ["not installed", "daemon down"])
def test_install_without_docker_says_the_image_is_included(installer, root, fake_docker,
                                                          monkeypatch, caplog, why):
    if why == "not installed":
        monkeypatch.setenv("PATH", str(root / "bin"))
    else:
        fake_docker.set(fail=["version"])
    assert installer._setup_frr_image(root) is False
    warning, = _warnings(caplog)
    assert "included in this package" in warning
    assert "no need to re-run" in warning and "\n" not in warning
    assert not fake_docker.calls("load") and not fake_docker.calls("build")


@pytest.mark.parametrize("script,missing", [("exit 0", False), ("exit 1", True), (None, False)])
def test_kernel_without_the_vrf_module_is_noticed(installer, tmp_path, monkeypatch, script, missing):
    """Ubuntu cloud images leave it out; without modprobe nobody knows."""
    found = None
    if script:
        found = tmp_path / "modprobe"
        found.write_text(f"#!/bin/sh\n[ \"$*\" = \"-n vrf\" ] || exit 9\n{script}\n")
        found.chmod(0o755)
    monkeypatch.setattr(installer.os.path, "isdir", lambda p: False)
    monkeypatch.setattr(installer.shutil, "which", lambda name, path=None: found and str(found))
    assert installer._vrf_module_missing() is missing
    monkeypatch.setattr(installer.os.path, "isdir", lambda p: p == "/sys/module/vrf")
    assert installer._vrf_module_missing() is False


def test_main_sets_the_image_up_before_starting_the_server(installer, root, fake_docker, monkeypatch):
    order = []
    monkeypatch.setattr(sys, "argv", ["netgen-install", "--install-root", str(root)])
    monkeypatch.setattr(installer, "_setup_logging", lambda: None)
    for name in ("_require_root", "_preflight", "_setup_lldpd", "_setup_arping",
                 "_create_path_symlinks", "_create_ostg_compat_symlink",
                 "_create_netgen_compat_symlink"):
        monkeypatch.setattr(installer, name, lambda *a, **k: None)
    monkeypatch.setattr(installer, "_verify_running", lambda: True)
    monkeypatch.setattr(installer, "_write_systemd_unit",
                        lambda _root: order.append(dict(fake_docker.images)))
    assert installer.main() == 0
    assert order == [BOTH]


def test_uninstall_purge_removes_both_image_tags(tmp_path, fake_docker, monkeypatch):
    path = REPO / "scripts" / "tarball" / "netgen-uninstall"
    loader = importlib.machinery.SourceFileLoader("netgen_uninstall_frrimg", str(path))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    root = tmp_path / "netgen-server"
    (root / "share/netgen/frr-image").mkdir(parents=True)
    fake_docker.set(images=dict(BOTH, **{"other:latest": {}}))

    real_path = mod.Path
    monkeypatch.setattr(mod, "_require_root", lambda: None)
    monkeypatch.setattr(mod, "SYSTEMD_UNIT_PATH", tmp_path / "absent.service")
    monkeypatch.setattr(mod, "Path", lambda p: real_path(
        str(tmp_path) + str(p) if str(p).startswith(
            ("/usr/", "/var/log", "/var/lib/", "/etc/", "/opt/")) else p))
    monkeypatch.setattr(sys, "argv", ["netgen-uninstall", "--purge", "--install-root", str(root)])
    assert mod.main() == 0
    assert fake_docker.images == {"other:latest": {}}
    assert not root.exists()


# ── netgen-install: apt steps on a server without internet ─────────


@pytest.fixture
def fake_apt(tmp_path, monkeypatch, installer):
    """apt-get / dpkg-query / systemctl stand-ins; PATH has nothing else
    but /bin and /usr/bin's shell tools behind them."""
    bin_dir = tmp_path / "aptbin"
    bin_dir.mkdir()
    log = tmp_path / "apt.log"

    def tool(name, body):
        p = bin_dir / name
        p.write_text(f"#!/bin/sh\n{body}\n")
        p.chmod(0o755)

    tool("dpkg-query", "exit 1")
    tool("systemctl", "echo active")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/bin{os.pathsep}/usr/bin")
    monkeypatch.setattr(installer, "Path",
                        lambda p, _real=Path: _real(str(tmp_path) + str(p)))

    class Apt:
        conf = tmp_path / "etc/lldpd.d/netgen-server.conf"

        def __init__(self):
            self.tool = tool

        def script(self, body):
            tool("apt-get", f'echo "$@" >> "{log}"\n{body}')

        @property
        def calls(self):
            return log.read_text().splitlines() if log.exists() else []

    return Apt()


def test_unreachable_mirror_is_given_up_once(installer, fake_apt, monkeypatch, caplog):
    fake_apt.script("exec sleep 60")
    # Not shorter: on a busy computer it takes a while until apt-get even runs.
    monkeypatch.setattr(installer, "APT_DOWNLOAD_TIMEOUT_S", 8)
    t0 = time.monotonic()
    installer._setup_lldpd()
    installer._setup_arping()
    assert time.monotonic() - t0 < 30
    assert len(fake_apt.calls) == 1  # arping doesn't wait for it again
    warnings = _warnings(caplog)
    assert len(warnings) == 2 and "no answer from the package mirror" in warnings[0]


def test_failing_or_missing_apt_does_not_stop_the_install(installer, fake_apt, caplog):
    fake_apt.script("echo 'E: Failed to fetch' >&2; exit 100")
    installer._setup_lldpd()
    installer._setup_arping()
    assert len(fake_apt.calls) == 2 and all("--download-only" in c for c in fake_apt.calls)
    assert "E: Failed to fetch" in _warnings(caplog)[0]
    assert not fake_apt.conf.exists()


def test_missing_apt_get_does_not_stop_the_install(installer, monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("PATH", str(tmp_path))
    installer._setup_lldpd()
    installer._setup_arping()
    assert len(_warnings(caplog)) == 2


def test_download_then_install(installer, fake_apt, caplog):
    """Only the download is time-limited. The install step works for a
    package from a local `file:` repository (mounted ISO, offline mirror)
    too: apt doesn't copy that one to its cache, and then fails like this
    when --no-download is given."""
    fake_apt.script('case "$*" in *--no-download*)\n'
                    "  echo 'E: Internal Error, Pathname to install is not absolute' >&2\n"
                    "  exit 100;;\nesac")
    installer._setup_lldpd()
    first, second = fake_apt.calls
    assert "--download-only" in first and first.endswith(" lldpd")
    assert "--download-only" not in second and second.endswith(" lldpd")
    assert "Acquire::Retries=1" in second  # bounded, should it fetch after all
    assert fake_apt.conf.exists() and not _warnings(caplog)


def test_installed_package_needs_no_apt(installer, fake_apt):
    fake_apt.script("exit 100")
    fake_apt.tool("dpkg-query", "printf 'install ok installed'")
    installer._setup_lldpd()
    assert fake_apt.calls == []
    assert fake_apt.conf.exists()  # still configured
