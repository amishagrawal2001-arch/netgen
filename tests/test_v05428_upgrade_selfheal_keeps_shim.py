"""v0.5.428 — replacing bin/netgen-upgrade must keep the tarball's shim.

The tarball's bin/netgen-upgrade starts with a sh/Python shim
(#!/bin/sh plus a line that execs netgen-venv/bin/python3), so it runs
under the bundled Python. Two things overwrite that file with the
wheel's resources/tarball/netgen-upgrade, which is the plain source
(#!/usr/bin/env python3):

  * the server's startup self-heal,
    run_tgen_server._ensure_netgen_upgrade_script_deployed (v0.5.49);
  * netgen-upgrade's own _maybe_self_update_and_reexec.

Both used to copy it verbatim. The two files never byte-match, so the
first server start (inside netgen-install) dropped the shim, and every
later upgrade ran under whatever python3 was on PATH. Both now use
_keep_tarball_shim. These tests build bin/ with the workflow's own
build loop (shared with test_v05428_tarball_shim_runs) and run the
real functions against that tree.
"""
from __future__ import annotations

import ast
import hashlib
import importlib.machinery
import importlib.util
import logging
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SERVER = REPO / "run_tgen_server.py"
UPGRADE_SRC = REPO / "scripts" / "tarball" / "netgen-upgrade"
BUNDLED = REPO / "resources" / "tarball" / "netgen-upgrade"
DST_LITERAL = '"/opt/netgen-server/bin/netgen-upgrade"'

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not Path("/bin/sh").exists(),
    reason="needs a POSIX /bin/sh",
)


def _shim_runs_module():
    path = Path(__file__).with_name("test_v05428_tarball_shim_runs.py")
    spec = importlib.util.spec_from_file_location("_shim_runs_helpers", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_tree(tmp_path: Path) -> Path:
    root = tmp_path / "netgen-server-9.9.9"
    _shim_runs_module()._build(REPO, root)
    # A bundled python3 that leaves a marker, so tests can prove which
    # interpreter ran the script.
    marker = tmp_path / "bundled-python-ran"
    py3 = root / "netgen-venv" / "bin" / "python3"
    py3.unlink()
    py3.write_text('#!/bin/sh\necho "$0" > "%s"\nexec "%s" "$@"\n'
                   % (marker, sys.executable), encoding="utf-8")
    py3.chmod(0o755)
    return root


def _func_source(path: Path, name: str) -> str:
    src = path.read_text(encoding="utf-8")
    for node in ast.parse(src).body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(src, node)
    raise AssertionError(f"{name} not found in {path}")


def _server_funcs(dst: Path) -> dict:
    """The server's helper + self-heal, with the hardcoded dst pointed
    at a temp tree (everything else is the real code)."""
    heal = _func_source(SERVER, "_ensure_netgen_upgrade_script_deployed")
    assert heal.count(DST_LITERAL) == 1
    heal = heal.replace(DST_LITERAL, repr(str(dst)))
    ns = {"os": os, "logging": logging}
    exec(_func_source(SERVER, "_keep_tarball_shim"), ns)
    exec(heal, ns)
    return ns


def _load_upgrade(path: Path):
    loader = importlib.machinery.SourceFileLoader(f"ngu_{abs(hash(path))}", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _bumped(src: bytes) -> bytes:
    """A 'newer' netgen-upgrade: same layout, different body."""
    return src + b"\n# a later release changed this file\n"


# ── the helper ─────────────────────────────────────────────────────

def test_both_copies_of_the_helper_are_identical():
    assert (_func_source(SERVER, "_keep_tarball_shim")
            == _func_source(UPGRADE_SRC, "_keep_tarball_shim"))


def test_helper_reproduces_the_tarball_build_exactly(tmp_path):
    root = _build_tree(tmp_path)
    keep = _server_funcs(tmp_path / "unused")["_keep_tarball_shim"]
    for name in ("netgen-install", "netgen-upgrade", "netgen-uninstall"):
        built = (root / "bin" / name).read_bytes()
        source = (REPO / "scripts" / "tarball" / name).read_bytes()
        assert keep(source, built) == built, name


def test_helper_leaves_non_shim_files_alone():
    keep = _server_funcs(Path("/unused"))["_keep_tarball_shim"]
    new = BUNDLED.read_bytes()
    legacy = b"#!/opt/netgen-server/netgen-venv/bin/python\n'''old'''\nx = 1\n"
    for current in (b"", b"#!/usr/bin/env python3\n\"\"\"doc\"\"\"\n",
                    legacy, b"#!/bin/sh\necho hi\nexit 0\n", b"#!/bin/sh\n"):
        assert keep(new, current) == new, current
    shim_current = b'#!/bin/sh\n"""exec" "x" "$0" "$@"\ndoc\n"""\n'
    # new_bytes not laid out like the source: returned unchanged.
    for odd in (b"", b"no shebang\n\"\"\"doc\n\"\"\"\n",
                b"#!/usr/bin/env python3\nimport os\nx = 1\n", shim_current):
        assert keep(odd, shim_current) == odd, odd


# ── server startup self-heal ───────────────────────────────────────

def test_selfheal_leaves_an_in_sync_tarball_install_untouched(tmp_path):
    root = _build_tree(tmp_path)
    dst = root / "bin" / "netgen-upgrade"
    before = dst.read_bytes()
    _server_funcs(dst)["_ensure_netgen_upgrade_script_deployed"]()
    assert dst.read_bytes() == before
    assert not list(dst.parent.glob("netgen-upgrade.bak.*"))


def test_selfheal_updates_an_old_tarball_install_and_keeps_the_shim(tmp_path):
    root = _build_tree(tmp_path)
    dst = root / "bin" / "netgen-upgrade"
    fresh = dst.read_bytes()
    lines = fresh.split(b"\n")
    old = b"\n".join(lines[:5] + [b"# an older release"] + lines[5:])
    dst.write_bytes(old)
    _server_funcs(dst)["_ensure_netgen_upgrade_script_deployed"]()
    assert dst.read_bytes() == fresh, "not what a fresh build of this wheel gives"
    bak = dst.parent / f"netgen-upgrade.bak.{hashlib.sha256(old).hexdigest()[:8]}"
    assert bak.read_bytes() == old
    assert os.access(dst, os.X_OK)
    # It still runs under the bundled Python.
    marker = tmp_path / "bundled-python-ran"
    proc = subprocess.run([str(dst), "--help"], capture_output=True, text=True,
                          timeout=60, env=dict(os.environ, PATH="/usr/bin:/bin"))
    assert marker.exists(), proc.stdout + proc.stderr
    assert proc.stdout.startswith("netgen-upgrade — install a new wheel"), proc.stderr


def test_selfheal_also_updates_the_other_two_scripts(tmp_path):
    """The DPDK install (netgen-install --dpdk-only) stayed that of the
    version that was installed first, however often it was upgraded."""
    root = _build_tree(tmp_path)
    install, uninstall = root / "bin/netgen-install", root / "bin/netgen-uninstall"
    fresh = install.read_bytes(), uninstall.read_bytes()
    install.write_bytes(fresh[0] + b"# an older release\n")
    uninstall.unlink()          # gets the start line of the others
    _server_funcs(root / "bin/netgen-upgrade")["_ensure_netgen_upgrade_script_deployed"]()
    assert (install.read_bytes(), uninstall.read_bytes()) == fresh
    assert os.access(install, os.X_OK) and os.access(uninstall, os.X_OK)


def test_selfheal_still_copies_verbatim_without_the_shim(tmp_path):
    dst = tmp_path / "bin" / "netgen-upgrade"
    dst.parent.mkdir()
    dst.write_bytes(b"#!/usr/bin/env python3\n# pre-shim install\n")
    _server_funcs(dst)["_ensure_netgen_upgrade_script_deployed"]()
    assert dst.read_bytes() == BUNDLED.read_bytes()


# ── netgen-upgrade self-update ─────────────────────────────────────

def _wheel_with(tmp_path: Path, script: bytes) -> Path:
    whl = tmp_path / "ostg_trafficgen-9.9.9-py3-none-any.whl"
    with zipfile.ZipFile(whl, "w") as zf:
        zf.writestr("resources/tarball/netgen-upgrade", script)
        info = "ostg_trafficgen-9.9.9.dist-info/"
        zf.writestr(info + "METADATA", "Name: ostg-trafficgen\nVersion: 9.9.9\n")
        zf.writestr(info + "RECORD", "")
    return whl


def test_self_update_noop_when_the_wheel_matches(tmp_path, monkeypatch):
    root = _build_tree(tmp_path)
    dst = root / "bin" / "netgen-upgrade"
    before = dst.read_bytes()
    mod = _load_upgrade(dst)
    calls = []
    monkeypatch.setattr(mod.os, "execv", lambda *a: calls.append(a))
    mod._maybe_self_update_and_reexec(
        mod.Wheel(_wheel_with(tmp_path, BUNDLED.read_bytes())), ["x.whl"])
    assert calls == []
    assert dst.read_bytes() == before


def test_self_update_keeps_the_shim_and_reexecs_through_it(tmp_path, monkeypatch):
    root = _build_tree(tmp_path)
    dst = root / "bin" / "netgen-upgrade"
    shim_head = dst.read_bytes().split(b"\n")[:2]
    newer = _bumped(BUNDLED.read_bytes())
    mod = _load_upgrade(dst)
    calls = []
    monkeypatch.setattr(mod.os, "execv", lambda *a: calls.append(a))
    mod._maybe_self_update_and_reexec(mod.Wheel(_wheel_with(tmp_path, newer)), ["x.whl"])
    written = dst.read_bytes()
    assert written.split(b"\n")[:2] == shim_head
    compile(written, str(dst), "exec")
    assert written.endswith(b"# a later release changed this file\n")
    assert calls and calls[0][0] == str(dst.resolve())
    # What it re-execs runs under the bundled Python.
    marker = tmp_path / "bundled-python-ran"
    marker.unlink(missing_ok=True)
    subprocess.run([str(dst), "--help"], capture_output=True, timeout=60,
                   env=dict(os.environ, PATH="/usr/bin:/bin"))
    assert marker.exists()
