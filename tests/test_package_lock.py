"""Locked packages: what the release build writes and the client opens."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from utils import package_lock as pl

MB = 1024 * 1024
TOOL = Path(pl.__file__)
SECRET = bytes(range(32))
KEY = pl.release_key(SECRET, "1.2.3")
WHEEL = "ostg_trafficgen-1.2.3-py3-none-any.whl"


def _locked(tmp_path, data=b"x" * 5000, name=WHEEL, key=KEY):
    path = tmp_path / name
    path.write_bytes(data)
    return Path(pl.lock(str(path), key)), tmp_path / "out"


def test_the_key_of_a_release_is_what_the_license_server_makes():
    """The license server has its own code for this. It must never change:
    nobody could open the packages that are published."""
    assert KEY.hex() == "2352558798956fcf908f4e10042f6e54b1295126f2050a717fde963c14e3e1b5"
    assert KEY == hmac.new(SECRET, b"netgen package key v1:1.2.3", hashlib.sha256).digest()
    assert KEY != pl.release_key(SECRET, "1.2.4")
    for bad in ("", "1", "v1.2.3", "1.2.3\n", "1.2.3/..", "latest"):
        with pytest.raises(ValueError):
            pl.release_key(SECRET, bad)
    with pytest.raises(ValueError):
        pl.release_key(b"short", "1.2.3")


@pytest.mark.parametrize("size", [1, MB - 1, MB, MB + 1, 2 * MB, 2 * MB + 7])
def test_there_and_back(tmp_path, size):
    data = os.urandom(size)
    locked, out = _locked(tmp_path, data)
    assert locked.name == WHEEL + ".locked"
    assert size < 64 or data[:64] not in locked.read_bytes()
    seen = []
    said = pl.unlock(str(locked), KEY, str(out), lambda *at: seen.append(at))
    assert out.read_bytes() == data and seen[-1] == (size, size)
    assert (said.name, said.version, said.size, said.sha256) == (
        WHEEL, "1.2.3", size, hashlib.sha256(data).hexdigest())
    assert pl.read_header(str(locked)) == said
    if os.name == "posix":
        assert out.stat().st_mode & 0o777 == 0o600


def test_two_locked_files_never_look_alike(tmp_path):
    one = _locked(tmp_path)[0].read_bytes()
    assert one != _locked(tmp_path)[0].read_bytes()


def test_another_key_opens_nothing(tmp_path):
    locked, out = _locked(tmp_path)
    for key in (pl.release_key(SECRET, "1.2.4"), b"", b"x" * 32):
        with pytest.raises(pl.WrongKey):
            pl.unlock(str(locked), key, str(out))
        assert not out.exists()


def test_every_change_is_noticed(tmp_path):
    locked, out = _locked(tmp_path, os.urandom(2 * MB + 50))
    good = locked.read_bytes()
    start = len(pl.read_header(str(locked)).raw)
    part = MB + 16
    swapped = (good[:start] + good[start + part:start + 2 * part] + good[start:start + part]
               + good[start + 2 * part:])
    renamed = good.replace(b"ostg_trafficgen", b"ostg_trafficgem", 1)
    for what, bad in {
            "one bit": good[:start + 900] + bytes([good[start + 900] ^ 1]) + good[start + 901:],
            "the last byte": good[:-1] + bytes([good[-1] ^ 1]),
            "cut": good[:-10], "a part less": good[:start + 2 * part], "no part": good[:start],
            "more": good + b"x", "two parts swapped": swapped, "another name": renamed}.items():
        locked.write_bytes(bad)
        with pytest.raises(pl.BadPackage) as e:
            pl.unlock(str(locked), KEY, str(out))
        assert str(e.value) == "The package is damaged or incomplete.", what
        assert not out.exists(), what


def test_the_parts_of_two_files_do_not_fit_together(tmp_path):
    one = _locked(tmp_path, b"a" * 5000)[0].read_bytes()
    locked, out = _locked(tmp_path, b"b" * 5000)
    two = locked.read_bytes()
    start = len(pl.read_header(str(locked)).raw)
    locked.write_bytes(two[:start] + one[start:])
    with pytest.raises(pl.BadPackage):
        pl.unlock(str(locked), KEY, str(out))


@pytest.mark.parametrize("change", [
    {"name": "../../etc/cron.d/x-1.2.3-.whl"}, {"name": "/tmp/a-1.2.3-.whl"}, {"name": "a-1.2.3-.exe"},
    {"name": 5}, {"version": "9.9.9"}, {"version": "1.2.3; rm"}, {"size": -1}, {"size": "5000"},
    {"size": True}, {"size": 2 ** 50}, {"sha256": "x"}, {"salt": "00"}, {"salt": None},
    {"key_check": ""}, {"name": None}])
def test_a_header_that_makes_no_sense(tmp_path, change):
    locked, out = _locked(tmp_path)
    header = pl.read_header(str(locked))
    said = json.loads(header.raw[len(pl._MAGIC) + 4:]) | change
    text = json.dumps(said).encode()
    locked.write_bytes(pl._MAGIC + struct.pack(">I", len(text)) + text + b"x" * 99)
    with pytest.raises(pl.BadPackage):
        pl.read_header(str(locked))


@pytest.mark.parametrize("data", [
    b"", b"PK\3\4" + b"x" * 200, b"NGPKG1\n", b"NGPKG1\n\0\0\0\0", b"NGPKG1\n\xff\xff\xff\xff" + b"x" * 99,
    b"NGPKG1\n\0\0\0\2{}", b"NGPKG1\n\0\0\0\2[]", b"NGPKG1\n\0\0\0\3\xff\xff\xff"])
def test_files_that_are_something_else(tmp_path, data):
    path = tmp_path / "x.locked"
    path.write_bytes(data)
    with pytest.raises(pl.BadPackage):
        pl.read_header(str(path))


def test_stopped_in_the_middle(tmp_path):
    locked, out = _locked(tmp_path, b"x" * 3 * MB)
    asked = []
    with pytest.raises(pl.Stopped):
        pl.unlock(str(locked), KEY, str(out), should_stop=lambda: asked.append(1) or len(asked) > 2)
    assert not out.exists()


def test_it_never_writes_through_a_link(tmp_path):
    locked, out = _locked(tmp_path)
    other = tmp_path / "other"
    other.write_text("mine")
    out.symlink_to(other)
    pl.unlock(str(locked), KEY, str(out))
    assert other.read_text() == "mine" and not out.is_symlink()


def test_only_packages_are_locked(tmp_path):
    for name in ("notes.txt", "ostg_trafficgen.whl", "netgen-server-1.2.3-linux-x86_64.zip", WHEEL + ".locked"):
        path = tmp_path / name
        path.write_text("x")
        with pytest.raises(pl.BadPackage):
            pl.lock(str(path), KEY)
        assert not (tmp_path / (name + ".locked")).exists()
    (tmp_path / WHEEL).write_bytes(b"")
    with pytest.raises(pl.BadPackage):
        pl.lock(str(tmp_path / WHEEL), KEY)


@pytest.mark.parametrize("text", [pl.key_text(KEY), pl.key_text(KEY) + "=", "  " + pl.key_text(KEY) + "\n"])
def test_keys_as_text(text):
    assert pl.secret_from_text(text) == KEY
    assert pl.secret_from_text(text.replace("-", "+").replace("_", "/")) == KEY


def _tool(*args, secret=None, cwd=None):
    env = {k: v for k, v in os.environ.items() if k != pl.SECRET_ENV}
    if secret is not None:
        env[pl.SECRET_ENV] = secret
    return subprocess.run([sys.executable, "-B", str(TOOL), *map(str, args)], env=env, cwd=cwd,
                          capture_output=True, text=True, timeout=60)


def test_the_command_of_the_release_build(tmp_path):
    secret = _tool("new-secret").stdout.strip()
    assert len(pl.secret_from_text(secret)) == 32 and secret != _tool("new-secret").stdout.strip()
    files = [tmp_path / WHEEL, tmp_path / "netgen-server-1.2.3-linux-x86_64.tar.gz"]
    for f in files:
        f.write_bytes(os.urandom(3000))
    was = [f.read_bytes() for f in files]
    done = _tool("lock", *files, secret=secret, cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert sorted(f.name for f in tmp_path.iterdir()) == sorted(f.name + ".locked" for f in files)
    assert secret not in done.stdout + done.stderr
    key = pl.secret_from_text(_tool("key", "1.2.3", secret=secret).stdout)
    for f, data in zip(files, was):
        pl.unlock(str(f) + ".locked", key, str(tmp_path / "out"))
        assert (tmp_path / "out").read_bytes() == data


@pytest.mark.parametrize("secret", [None, "", "  ", "c2hvcnQ", "no base64 at all !"])
def test_the_command_without_a_good_secret_keeps_the_file_and_fails(tmp_path, secret):
    path = tmp_path / WHEEL
    path.write_bytes(b"x")
    done = _tool("lock", path, secret=secret)
    assert done.returncode == 1 and done.stderr.startswith("Not locked: "), done
    assert [f.name for f in tmp_path.iterdir()] == [WHEEL]


def test_the_command_says_how_it_is_used():
    for args in ((), ("lock",), ("key",), ("open", "x"), ("new-secret", "x")):
        assert _tool(*args, secret=pl.key_text(SECRET)).returncode == 2


def test_netgen_upgrade_says_what_a_locked_file_is(tmp_path):
    import importlib.machinery
    import importlib.util
    script = TOOL.parent.parent / "resources/tarball/netgen-upgrade"
    loader = importlib.machinery.SourceFileLoader("netgen_upgrade_script", str(script))
    it = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(it)
    path = tmp_path / (WHEEL + ".locked")
    path.write_bytes(b"x")
    with pytest.raises(it.UpgradeStopped, match="is locked, and only the netgen client can open it"):
        it._wheel_path([str(path)])


# ──────────────────────────────────────────────── the release build


def _bundled_wheel(spec, folder):
    """What the function of this name in a .spec file gives."""
    import ast
    import glob
    tree = ast.parse((TOOL.parent.parent / spec).read_text())
    tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_discover_bundled_wheel"]
    place = {"os": os, "glob": glob, "SPECPATH": str(folder)}
    exec(compile(tree, spec, "exec"), place)
    return place["_discover_bundled_wheel"]()


@pytest.mark.parametrize("spec", ["ostg_client.spec", "ostg_client_windows.spec"])
def test_a_client_does_not_carry_what_is_locked(spec, tmp_path, monkeypatch):
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / WHEEL).write_bytes(b"x")
    monkeypatch.delenv("NETGEN_LOCKED_PACKAGES", raising=False)
    assert _bundled_wheel(spec, tmp_path) == [(str(tmp_path / "dist" / WHEEL), ".")]
    monkeypatch.setenv("NETGEN_LOCKED_PACKAGES", "yes")
    assert _bundled_wheel(spec, tmp_path) == []


def test_the_builds_lock_before_they_upload():
    """An artifact of a public repository can be had by anyone."""
    yaml = pytest.importorskip("yaml")
    place = TOOL.parent.parent / ".github/workflows"
    for name, job in (("release.yml", "build-wheel"), ("build-server-tarball.yml", "tarball")):
        it = yaml.safe_load((place / name).read_text())["jobs"][job]
        assert it["env"]["NETGEN_PACKAGE_SECRET"] == "${{ secrets.NETGEN_PACKAGE_SECRET }}"
        steps = it["steps"]
        locks = [n for n, s in enumerate(steps) if "package_lock.py lock" in s.get("run", "")]
        uploads = [n for n, s in enumerate(steps) if "upload-artifact" in s.get("uses", "")
                   or "action-gh-release" in s.get("uses", "")]
        assert len(locks) == 1 and uploads and locks[0] < min(uploads), name
        assert steps[locks[0]]["if"] == "env.NETGEN_PACKAGE_SECRET != ''"
    jobs = yaml.safe_load((place / "release.yml").read_text())["jobs"]
    for job in ("build-macos", "build-windows"):
        assert any("NETGEN_LOCKED_PACKAGES" in s.get("env", {}) for s in jobs[job]["steps"]), job
    assert any("*.whl.locked" in s.get("run", "") for s in jobs["release"]["steps"])
