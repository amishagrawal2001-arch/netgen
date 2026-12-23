"""v0.5.428 — utils/frr_docker.py loads the server package's FRR image.

A server without internet access can't `docker build` the FRR image. The
server package includes it (share/netgen/frr-image/), and
_build_frr_image_now loads that archive when it was built from the wheel's
own Dockerfile, and as a last resort when nothing else works. Wheel-only
and legacy installs have no archive and must behave as before.

A fake docker client stands in for the daemon; the archive is a small JSON
file holding the label its "image" has. The installer and the workflow
that writes the real archive are in test_v05428_frr_image_package.py.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
WHEEL_SHA = hashlib.sha256((REPO / "ostg_docker" / "Dockerfile.frr").read_bytes()).hexdigest()
OLDER_SHA = "0" * 64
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
        self.tags = dict(images or {})  # tag -> label (None = unlabelled)
        self.build_ok, self.load_error, self.delay = build_ok, load_error, delay
        self.loads, self.builds = [], []
        self.timeouts = []  # api.timeout seen by each load
        self.busy = self.max_busy = 0
        self.api = SimpleNamespace(timeout=60)
        self.images = SimpleNamespace(get=self._get, load=self._load, build=self._build)

    def _image(self, label):
        def tag(repo, tag="latest"):
            self.tags[f"{repo}:{tag}"] = label
            return True
        return SimpleNamespace(labels={fd._FRR_DOCKERFILE_LABEL: label} if label else {},
                               short_id="sha256:abc", tag=tag)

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
        self.tags[NEW_TAG] = self.tags[LEGACY_TAG] = data["label"]
        return [self._get(NEW_TAG)]

    def _build(self, **kw):
        self.builds.append(kw)
        self._work()
        if not self.build_ok:
            raise BuildError("no internet", iter([{"stream": "FROM alpine:3.18"}]))
        self.tags[kw["tag"]] = (kw.get("labels") or {}).get(fd._FRR_DOCKERFILE_LABEL)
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

    def bundle(sha, root=server_root, image_label=None, damaged=False):
        image_dir = root / "share" / "netgen" / "frr-image"
        image_dir.mkdir(parents=True)
        data = json.dumps({"label": image_label or sha}).encode()
        (image_dir / "netgen-frr-image.tar.gz").write_bytes(data)
        (image_dir / "netgen-frr-image.json").write_text(json.dumps({
            "dockerfile_sha": sha,
            "archive_sha256": hashlib.sha256(b"x" if damaged else data).hexdigest(),
            "image_tags": [NEW_TAG, LEGACY_TAG], "architecture": "amd64"}))
        return image_dir

    return SimpleNamespace(root=server_root, bundle=bundle, tmp=tmp_path)


# ── archive present ────────────────────────────────────────────────


def test_matching_archive_is_loaded_instead_of_building(host):
    host.bundle(WHEEL_SHA)
    c = FakeClient(build_ok=False)
    assert fd._try_build_frr_image(c) == NEW_TAG
    assert c.tags == {NEW_TAG: WHEEL_SHA, LEGACY_TAG: WHEEL_SHA}
    assert len(c.loads) == 1 and not c.builds
    # The daemon is silent while it loads: 60 s could be too short.
    assert c.timeouts == [fd._FRR_IMAGE_LOAD_TIMEOUT_SEC] and c.api.timeout == 60


def test_startup_check_finds_the_loaded_image_current(host):
    host.bundle(WHEEL_SHA)
    c = FakeClient()
    assert fd.maybe_rebuild_frr_image(c) == "missing"  # still left to the first apply
    assert not c.loads
    fd._build_frr_image_now(c)
    assert fd.maybe_rebuild_frr_image(c) == "current"
    assert len(c.loads) == 1 and not c.builds


def test_startup_check_replaces_a_stale_image_from_the_archive(host):
    """New package installed over an older image."""
    host.bundle(WHEEL_SHA)
    c = FakeClient({NEW_TAG: OLDER_SHA, LEGACY_TAG: OLDER_SHA}, build_ok=False)
    assert fd.maybe_rebuild_frr_image(c) == "rebuilt"
    assert c.tags == {NEW_TAG: WHEEL_SHA, LEGACY_TAG: WHEEL_SHA} and not c.builds


def test_older_archive_is_not_used_when_the_build_works(host):
    """Wheel upgrade changed the Dockerfile; share/netgen/ is still old."""
    host.bundle(OLDER_SHA)
    c = FakeClient()
    assert fd._build_frr_image_now(c) == NEW_TAG
    assert not c.loads and len(c.builds) == 1
    assert c.tags == {NEW_TAG: WHEEL_SHA, LEGACY_TAG: WHEEL_SHA}


def test_older_archive_is_the_last_resort_without_any_image(host, caplog):
    host.bundle(OLDER_SHA)
    c = FakeClient(build_ok=False)
    assert fd._try_build_frr_image(c) == NEW_TAG
    assert c.tags == {NEW_TAG: OLDER_SHA, LEGACY_TAG: OLDER_SHA}
    assert any("built for another netgen version" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("have", [NEW_TAG, LEGACY_TAG])
def test_failed_build_never_replaces_an_existing_image(host, have):
    host.bundle(OLDER_SHA)
    c = FakeClient({have: "some-other-build"}, build_ok=False)
    assert fd._build_frr_image_now(c) is None
    assert not c.loads and c.tags == {have: "some-other-build"}


def test_last_resort_needs_a_clear_answer_from_docker(host):
    """A daemon error is not "no image": keep whatever may be there."""
    host.bundle(OLDER_SHA)
    c = FakeClient(build_ok=False)

    def broken(_name):
        raise RuntimeError("daemon restarting")
    c.images.get = broken
    assert fd._build_frr_image_now(c) is None
    assert not c.loads


def test_damaged_archive_is_never_loaded(host, caplog):
    host.bundle(WHEEL_SHA, damaged=True)
    c = FakeClient({NEW_TAG: OLDER_SHA}, build_ok=False)
    assert fd.maybe_rebuild_frr_image(c) == "failed"
    assert not c.loads and c.tags == {NEW_TAG: OLDER_SHA}
    assert any("checksum mismatch" in r.getMessage() for r in caplog.records)
    # Building still works when there is internet.
    c.build_ok = True
    assert fd.maybe_rebuild_frr_image(c) == "rebuilt" and not c.loads


@pytest.mark.parametrize("client_kw, image_label", [
    ({"load_error": RuntimeError("no space left on device")}, None),
    ({}, "not what the description says"),
])
def test_failed_load_falls_back_to_the_build_once(host, client_kw, image_label):
    host.bundle(WHEEL_SHA, image_label=image_label)
    c = FakeClient(**client_kw)
    assert fd._build_frr_image_now(c) == NEW_TAG
    assert len(c.loads) == 1 and len(c.builds) == 1
    assert c.tags[NEW_TAG] == WHEEL_SHA and c.api.timeout == 60
    # Load and build both fail: the same file isn't tried a second time.
    c = FakeClient(build_ok=False, **client_kw)
    assert fd._build_frr_image_now(c) is None
    assert len(c.loads) == 1


@pytest.mark.parametrize("text", ["", "[]", "{}", '{"dockerfile_sha": "x"}'])
def test_archive_with_unusable_description_is_ignored(host, text):
    (host.bundle(WHEEL_SHA) / "netgen-frr-image.json").write_text(text)
    c = FakeClient()
    assert fd._build_frr_image_now(c) == NEW_TAG
    assert not c.loads and len(c.builds) == 1


def test_archive_is_found_under_the_running_venvs_install_root(host, monkeypatch):
    """--install-root somewhere else: the venv this runs from decides."""
    other = host.tmp / "srv" / "tgen"
    image_dir = host.bundle(WHEEL_SHA, root=other)
    assert fd._find_bundled_frr_image() is None
    monkeypatch.setattr(sys, "prefix", str(other / "netgen-venv"))
    assert fd._find_bundled_frr_image()["archive"] == str(image_dir / "netgen-frr-image.tar.gz")


def test_archive_is_found_when_opt_netgen_is_a_real_directory(host, monkeypatch):
    """Hosts migrated from an older install keep /opt/netgen as it was."""
    legacy = host.tmp / "legacy-netgen"
    legacy.mkdir()
    monkeypatch.setattr(fd, "_FRR_BUILD_DIR", str(legacy))
    host.bundle(WHEEL_SHA)
    c = FakeClient(build_ok=False)
    assert fd._build_frr_image_now(c) == NEW_TAG and len(c.loads) == 1


# ── archive absent: as before ──────────────────────────────────────


def test_without_archive_it_builds_with_label_and_host_network(host):
    c = FakeClient()
    assert fd._try_build_frr_image(c) == NEW_TAG
    kw, = c.builds
    assert kw["labels"] == {fd._FRR_DOCKERFILE_LABEL: WHEEL_SHA}
    assert kw["network_mode"] == "host" and kw["tag"] == NEW_TAG
    assert c.tags == {NEW_TAG: WHEEL_SHA, LEGACY_TAG: WHEEL_SHA}


def test_without_archive_a_failed_build_is_tried_once_per_process(host):
    c = FakeClient(build_ok=False)
    assert fd._try_build_frr_image(c) is None
    assert fd._try_build_frr_image(c) is None
    assert len(c.builds) == 1 and not c.tags


def test_lookup_and_manager_init_never_load_or_build(host, monkeypatch):
    host.bundle(WHEEL_SHA)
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
    host.bundle(WHEEL_SHA)
    c = FakeClient(build_ok=False, delay=0.2)
    apply = lambda: fd._try_build_frr_image(c)          # noqa: E731
    dhcp = lambda: fd._build_frr_image_now(c, "DHCP")   # noqa: E731
    assert _together(apply, dhcp, apply, dhcp) == [NEW_TAG] * 4
    assert len(c.loads) == 1 and not c.builds


def test_startup_refresh_and_first_apply_do_one_job(host):
    host.bundle(OLDER_SHA)  # so both would build
    c = FakeClient({NEW_TAG: OLDER_SHA}, delay=0.2)
    assert _together(lambda: fd.maybe_rebuild_frr_image(c),
                     lambda: fd._try_build_frr_image(c)) in (
        ["rebuilt", NEW_TAG], ["current", NEW_TAG])
    assert len(c.builds) == 1 and c.max_busy == 1


def test_concurrent_applies_after_a_failure_all_give_up(host):
    c = FakeClient(build_ok=False, delay=0.2)
    apply = lambda: fd._try_build_frr_image(c)  # noqa: E731
    assert _together(apply, apply, apply) == [None] * 3
    assert len(c.builds) == 1
