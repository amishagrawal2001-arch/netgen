"""v0.5.428 — utils/frr_docker.py loads the server package's FRR image.

A server without internet access can't `docker build` the FRR image. The
server package includes it (share/netgen/frr-image/), and
_build_frr_image_now loads that archive when it was made of the wheel's
own files, and as a last resort when nothing else works. Wheel-only and
legacy installs have no archive and must behave as before.

A fake docker client stands in for the daemon; the archive is a small JSON
file holding the labels its "image" has. The installer and the workflow
that writes the real archive are in test_v05428_frr_image_package.py.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import shutil
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
DOCKERFILE_LABEL, CONTEXT_LABEL = "netgen.dockerfile_sha", "netgen.context_sha"


def _labels(context: Path) -> dict:
    """The labels of an image built from `context`."""
    files = ("Dockerfile.frr", "frr.conf.template", "start-frr.sh")
    shas = [hashlib.sha256((context / f).read_bytes()).hexdigest() for f in files]
    listing = "".join(f"{sha}  {f}\n" for sha, f in zip(shas, files))
    return {DOCKERFILE_LABEL: shas[0],
            CONTEXT_LABEL: hashlib.sha256(listing.encode()).hexdigest()}


WHEEL = _labels(REPO / "ostg_docker")
OLDER = dict.fromkeys(WHEEL, "0" * 64)
# Same Dockerfile, other start-frr.sh / frr.conf.template.
OLDER_SCRIPTS = {**WHEEL, CONTEXT_LABEL: "0" * 64}
# As built by servers up to v0.5.427: they only recorded the Dockerfile.
BEFORE_V05428 = {DOCKERFILE_LABEL: WHEEL[DOCKERFILE_LABEL]}
NEW_TAG, LEGACY_TAG = "netgen-frr:latest", "ostg-frr:latest"

fd = None  # utils.frr_docker, set per test by _frr_docker_module


class ImageNotFound(Exception):
    pass


class BuildError(Exception):
    def __init__(self, msg, build_log):
        super().__init__(msg)
        self.msg, self.build_log = msg, build_log


@pytest.fixture(autouse=True)
def _frr_docker_module(monkeypatch):
    """Other test files swap sys.modules["docker"] for bare stubs and
    re-import utils.frr_docker, so bring our own docker module."""
    global fd
    fd = importlib.import_module("utils.frr_docker")
    monkeypatch.setattr(fd, "docker", SimpleNamespace(
        errors=SimpleNamespace(ImageNotFound=ImageNotFound, BuildError=BuildError)))


class FakeClient:
    def __init__(self, images=None, build_ok=True, load_error=None, delay=0.0):
        self.tags = dict(images or {})  # tag -> labels
        self.build_ok, self.load_error, self.delay = build_ok, load_error, delay
        self.loads, self.builds = [], []
        self.timeouts = []  # api.timeout seen by each load
        self.busy = self.max_busy = 0
        self.api = SimpleNamespace(timeout=60)
        self.images = SimpleNamespace(get=self._get, load=self._load, build=self._build)

    def _image(self, labels):
        def tag(repo, tag="latest"):
            self.tags[f"{repo}:{tag}"] = labels
            return True
        return SimpleNamespace(labels=labels, short_id="sha256:abc", tag=tag)

    def _get(self, name):
        if name not in self.tags:
            raise ImageNotFound(name)
        return self._image(self.tags[name])

    def _work(self):
        self.busy += 1
        self.max_busy = max(self.max_busy, self.busy)
        time.sleep(self.delay)
        self.busy -= 1

    def _load(self, fh):
        self.timeouts.append(self.api.timeout)
        data = json.loads(fh.read())  # must be rewound after the checksum
        self.loads.append(fh.name)
        self._work()
        if self.load_error:
            raise self.load_error
        for tag in data["tags"]:
            self.tags[tag] = data["labels"]
        return [self._get(NEW_TAG)]

    def _build(self, **kw):
        self.builds.append(kw)
        self._work()
        if not self.build_ok:
            raise BuildError("no internet", iter([{"stream": "FROM alpine:3.18"}]))
        self.tags[kw["tag"]] = kw.get("labels") or {}
        return self._get(kw["tag"]), iter(())


@pytest.fixture
def host(tmp_path, monkeypatch):
    """/opt/netgen and /opt/netgen-server in tmp; nothing bundled yet."""
    build_dir, server_root = tmp_path / "netgen", tmp_path / "netgen-server"
    server_root.mkdir()
    build_dir.symlink_to(server_root)  # as netgen-install sets it up
    monkeypatch.setattr(fd, "_FRR_BUILD_DIR", str(build_dir))
    monkeypatch.setattr(fd, "_NETGEN_SERVER_ROOT", str(server_root))
    monkeypatch.setattr(fd, "_FRR_BUILD_ATTEMPTED", False)

    def bundle(labels, root=server_root, image_labels=None, damaged=False,
               tags=(NEW_TAG, LEGACY_TAG)):
        image_dir = root / "share" / "netgen" / "frr-image"
        image_dir.mkdir(parents=True)
        data = json.dumps({"labels": image_labels or labels, "tags": tags}).encode()
        (image_dir / "netgen-frr-image.tar.gz").write_bytes(data)
        (image_dir / "netgen-frr-image.json").write_text(json.dumps({
            "dockerfile_sha": labels[DOCKERFILE_LABEL],
            "context_sha": labels[CONTEXT_LABEL],
            "archive_sha256": hashlib.sha256(b"x" if damaged else data).hexdigest(),
            "image_tags": [NEW_TAG, LEGACY_TAG], "architecture": "amd64"}))
        return image_dir

    def wheel(changed):
        """Install a wheel whose ostg_docker/<changed> has a fix."""
        pkg = tmp_path / "site-packages" / "ostg_docker"
        shutil.copytree(REPO / "ostg_docker", pkg)
        (pkg / changed).write_text((pkg / changed).read_text() + "# fixed\n")
        monkeypatch.setitem(sys.modules, "ostg_docker",
                            SimpleNamespace(__file__=str(pkg / "__init__.py")))
        return _labels(pkg)

    return SimpleNamespace(root=server_root, bundle=bundle, tmp=tmp_path, wheel=wheel)


# ── archive present ────────────────────────────────────────────────


def test_matching_archive_is_loaded_instead_of_building(host):
    host.bundle(WHEEL)
    c = FakeClient(build_ok=False)
    assert fd._try_build_frr_image(c) == NEW_TAG
    assert c.tags == {NEW_TAG: WHEEL, LEGACY_TAG: WHEEL}
    assert len(c.loads) == 1 and not c.builds
    # The daemon is silent while it loads: 60 s could be too short.
    assert c.timeouts == [fd._FRR_IMAGE_LOAD_TIMEOUT_SEC] and c.api.timeout == 60


def test_startup_check_finds_the_loaded_image_current(host):
    host.bundle(WHEEL)
    c = FakeClient()
    assert fd.maybe_rebuild_frr_image(c) == "missing"  # still left to the first apply
    assert not c.loads
    fd._build_frr_image_now(c)
    assert fd.maybe_rebuild_frr_image(c) == "current"
    assert len(c.loads) == 1 and not c.builds


def test_startup_check_replaces_a_stale_image_from_the_archive(host):
    """New package installed over an older image."""
    host.bundle(WHEEL)
    c = FakeClient({NEW_TAG: OLDER, LEGACY_TAG: OLDER}, build_ok=False)
    assert fd.maybe_rebuild_frr_image(c) == "rebuilt"
    assert c.tags == {NEW_TAG: WHEEL, LEGACY_TAG: WHEEL} and not c.builds


def test_older_archive_is_not_used_when_the_build_works(host):
    """Wheel upgrade changed the Dockerfile; share/netgen/ is still old."""
    host.bundle(OLDER)
    c = FakeClient()
    assert fd._build_frr_image_now(c) == NEW_TAG
    assert not c.loads and len(c.builds) == 1
    assert c.tags == {NEW_TAG: WHEEL, LEGACY_TAG: WHEEL}


def test_older_archive_is_the_last_resort_without_any_image(host, caplog):
    host.bundle(OLDER)
    c = FakeClient(build_ok=False)
    assert fd._try_build_frr_image(c) == NEW_TAG
    assert c.tags == {NEW_TAG: OLDER, LEGACY_TAG: OLDER}
    assert any("built for another netgen version" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("have", [NEW_TAG, LEGACY_TAG])
def test_failed_build_never_replaces_an_existing_image(host, have):
    host.bundle(OLDER)
    c = FakeClient({have: {"by": "hand"}}, build_ok=False)
    assert fd._build_frr_image_now(c, refresh=True) is None
    assert not c.loads and c.tags == {have: {"by": "hand"}}


def test_last_resort_needs_a_clear_answer_from_docker(host):
    """A daemon error is not "no image": keep whatever may be there."""
    host.bundle(OLDER)
    c = FakeClient(build_ok=False)

    def broken(_name):
        raise RuntimeError("daemon restarting")
    c.images.get = broken
    assert fd._build_frr_image_now(c) is None
    assert not c.loads


def test_damaged_archive_is_never_loaded(host, caplog):
    host.bundle(WHEEL, damaged=True)
    c = FakeClient({NEW_TAG: OLDER}, build_ok=False)
    assert fd.maybe_rebuild_frr_image(c) == "failed"
    assert not c.loads and c.tags == {NEW_TAG: OLDER}
    assert any("checksum mismatch" in r.getMessage() for r in caplog.records)
    # Building still works when there is internet.
    c.build_ok = True
    assert fd.maybe_rebuild_frr_image(c) == "rebuilt" and not c.loads


@pytest.mark.parametrize("client_kw, image_labels", [
    ({"load_error": RuntimeError("no space left on device")}, None),
    ({}, OLDER_SCRIPTS),  # not what the description says
])
def test_failed_load_falls_back_to_the_build_once(host, client_kw, image_labels):
    host.bundle(WHEEL, image_labels=image_labels)
    c = FakeClient(**client_kw)
    assert fd._build_frr_image_now(c) == NEW_TAG
    assert len(c.loads) == 1 and len(c.builds) == 1
    assert c.tags[NEW_TAG] == WHEEL and c.api.timeout == 60
    # Load and build both fail: the same file isn't tried a second time.
    c = FakeClient(build_ok=False, **client_kw)
    assert fd._build_frr_image_now(c) is None
    assert len(c.loads) == 1


@pytest.mark.parametrize("text", ["", "[]", "{}", '{"context_sha": "x"}'])
def test_archive_with_unusable_description_is_ignored(host, text):
    (host.bundle(WHEEL) / "netgen-frr-image.json").write_text(text)
    c = FakeClient()
    assert fd._build_frr_image_now(c) == NEW_TAG
    assert not c.loads and len(c.builds) == 1


def test_archive_is_found_under_the_running_venvs_install_root(host, monkeypatch):
    """--install-root somewhere else: the venv this runs from decides."""
    other = host.tmp / "srv" / "tgen"
    image_dir = host.bundle(WHEEL, root=other)
    assert fd._find_bundled_frr_image() is None
    monkeypatch.setattr(sys, "prefix", str(other / "netgen-venv"))
    assert fd._find_bundled_frr_image()["archive"] == str(image_dir / "netgen-frr-image.tar.gz")


def test_archive_is_found_when_opt_netgen_is_a_real_directory(host, monkeypatch):
    """Hosts migrated from an older install keep /opt/netgen as it was."""
    legacy = host.tmp / "legacy-netgen"
    legacy.mkdir()
    monkeypatch.setattr(fd, "_FRR_BUILD_DIR", str(legacy))
    host.bundle(WHEEL)
    c = FakeClient(build_ok=False)
    assert fd._build_frr_image_now(c) == NEW_TAG and len(c.loads) == 1


def test_load_sets_the_legacy_tag_itself(host):
    host.bundle(WHEEL, tags=[NEW_TAG])
    c = FakeClient(build_ok=False)
    assert fd._build_frr_image_now(c) == NEW_TAG
    assert c.tags == {NEW_TAG: WHEEL, LEGACY_TAG: WHEEL}


# ── fixes in start-frr.sh / frr.conf.template, Dockerfile unchanged ─


@pytest.mark.parametrize("have", [BEFORE_V05428, OLDER_SCRIPTS])
def test_startup_check_replaces_an_image_with_older_scripts(host, have):
    """New package installed while Docker was down, so netgen-install
    could not replace the image of the previous version."""
    host.bundle(WHEEL)
    c = FakeClient({NEW_TAG: have, LEGACY_TAG: have}, build_ok=False)
    assert fd.maybe_rebuild_frr_image(c) == "rebuilt"
    assert c.tags == {NEW_TAG: WHEEL, LEGACY_TAG: WHEEL} and not c.builds
    assert fd.maybe_rebuild_frr_image(c) == "current"


@pytest.mark.parametrize("changed", ["Dockerfile.frr", "frr.conf.template", "start-frr.sh"])
def test_wheel_upgrade_with_a_fix_does_not_use_the_older_archive(host, changed):
    host.bundle(WHEEL)
    fixed = host.wheel(changed)
    assert fixed[CONTEXT_LABEL] != WHEEL[CONTEXT_LABEL]
    # No image yet: the first apply builds the fixed one.
    c = FakeClient()
    assert fd._try_build_frr_image(c) == NEW_TAG
    assert not c.loads and c.tags == {NEW_TAG: fixed, LEGACY_TAG: fixed}
    # The package's image is in use: the startup check replaces it.
    c = FakeClient({NEW_TAG: WHEEL, LEGACY_TAG: WHEEL})
    assert fd.maybe_rebuild_frr_image(c) == "rebuilt"
    assert not c.loads and c.tags == {NEW_TAG: fixed, LEGACY_TAG: fixed}
    assert fd.maybe_rebuild_frr_image(c) == "current"


def test_wheel_only_upgrade_does_not_rebuild_an_image_from_before_v05428(host):
    """No archive to load, and nothing says that the image is older."""
    c = FakeClient({NEW_TAG: BEFORE_V05428})
    assert fd.maybe_rebuild_frr_image(c) == "current"
    assert not c.builds


# ── archive absent: as before ──────────────────────────────────────


def test_without_archive_it_builds_with_label_and_host_network(host):
    c = FakeClient()
    assert fd._try_build_frr_image(c) == NEW_TAG
    kw, = c.builds
    assert kw["labels"] == WHEEL
    assert kw["network_mode"] == "host" and kw["tag"] == NEW_TAG
    assert c.tags == {NEW_TAG: WHEEL, LEGACY_TAG: WHEEL}


def test_without_archive_a_failed_build_is_tried_once_per_process(host):
    c = FakeClient(build_ok=False)
    assert fd._try_build_frr_image(c) is None
    assert fd._try_build_frr_image(c) is None
    assert len(c.builds) == 1 and not c.tags


def test_lookup_and_manager_init_never_load_or_build(host, monkeypatch):
    host.bundle(WHEEL)
    c = FakeClient()
    monkeypatch.delenv("NETGEN_FRR_IMAGE", raising=False)
    monkeypatch.delenv("OSTG_FRR_IMAGE", raising=False)
    fd.docker.from_env = lambda *a, **k: c
    assert fd._resolve_frr_image(c) == LEGACY_TAG
    fd.FRRDockerManager()
    assert not c.loads and not c.builds


# ── concurrent callers ─────────────────────────────────────────────


def _together(*calls):
    out, gate = [None] * len(calls), threading.Barrier(len(calls))

    def run(i, call):
        gate.wait()
        out[i] = call()
    threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(calls)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    return out


def test_concurrent_first_applies_share_one_load(host):
    host.bundle(WHEEL)
    c = FakeClient(build_ok=False, delay=0.2)
    apply = lambda: fd._try_build_frr_image(c)          # noqa: E731
    dhcp = lambda: fd._build_frr_image_now(c, "DHCP")   # noqa: E731
    assert _together(apply, dhcp, apply, dhcp) == [NEW_TAG] * 4
    assert len(c.loads) == 1 and not c.builds


def test_startup_refresh_and_first_apply_do_one_job(host):
    host.bundle(OLDER)  # so both would build
    c = FakeClient({NEW_TAG: OLDER}, delay=0.2)
    assert _together(lambda: fd.maybe_rebuild_frr_image(c),
                     lambda: fd._try_build_frr_image(c)) in (
        ["rebuilt", NEW_TAG], ["current", NEW_TAG])
    assert len(c.builds) == 1 and c.max_busy == 1


def test_concurrent_applies_after_a_failure_all_give_up(host):
    c = FakeClient(build_ok=False, delay=0.2)
    apply = lambda: fd._try_build_frr_image(c)  # noqa: E731
    assert _together(apply, apply, apply) == [None] * 3
    assert len(c.builds) == 1


def test_devices_applied_together_share_the_older_archive(host):
    """The first caller gets the last-resort image, whose labels are not
    the wheel's. The others must use it, not repeat the failed build."""
    host.bundle(OLDER)
    c = FakeClient(build_ok=False, delay=0.2)
    apply = lambda: fd._try_build_frr_image(c)          # noqa: E731
    dhcp = lambda: fd._build_frr_image_now(c, "DHCP")   # noqa: E731
    assert _together(dhcp, dhcp, apply, dhcp, dhcp) == [NEW_TAG] * 5
    assert len(c.builds) == 1 and len(c.loads) == 1


def test_devices_applied_together_do_not_queue_up_failing_builds(host):
    """One after another, each waits for all the builds before its own."""
    c = FakeClient(build_ok=False, delay=0.2)
    dhcp = lambda: fd._build_frr_image_now(c, "DHCP")   # noqa: E731
    assert _together(*[dhcp] * 5) == [None] * 5
    assert len(c.builds) == 1
    # A later attempt (internet is back) is not held back by that.
    c.build_ok = True
    assert dhcp() == NEW_TAG


# ── DHCP containers ────────────────────────────────────────────────


@pytest.fixture
def dhcp(monkeypatch):
    """utils.dhcp for a server that started before any FRR image existed:
    it looks for the legacy tag until the next restart."""
    mod = importlib.import_module("utils.dhcp")
    monkeypatch.setattr(mod, "DHCP_DOCKER_IMAGE", LEGACY_TAG)
    monkeypatch.setattr(mod, "NotFound", ImageNotFound)
    monkeypatch.setattr(mod, "time", SimpleNamespace(sleep=lambda _s: None, time=time.time))

    def start(client, *devices):
        def get(name):
            raise ImageNotFound(name)

        def run(image, name, **_kw):
            client.images.get(image)
            return SimpleNamespace(name=name, status="running", reload=lambda: None)
        client.containers = SimpleNamespace(get=get, run=run)
        monkeypatch.setattr(mod, "docker", SimpleNamespace(
            from_env=lambda **_kw: client,
            errors=SimpleNamespace(ImageNotFound=ImageNotFound, APIError=RuntimeError)))
        started = _together(*[lambda d=d: mod._ensure_dhcp_container(d, mode="client")
                              for d in devices])
        return [c is not None for c in started]
    return start


def test_dhcp_devices_applied_together_with_an_older_archive(host, dhcp):
    host.bundle(OLDER)
    c = FakeClient(build_ok=False, delay=0.2)
    assert dhcp(c, "dev1", "dev2", "dev3", "dev4", "dev5") == [True] * 5
    assert len(c.builds) == 1


@pytest.mark.parametrize("have", [WHEEL, OLDER])
def test_dhcp_start_restores_a_missing_legacy_tag(host, dhcp, have):
    c = FakeClient({NEW_TAG: have}, build_ok=False)
    assert dhcp(c, "dev1") == [True]
    assert c.tags == {NEW_TAG: have, LEGACY_TAG: have} and not c.builds
