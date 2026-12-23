"""v0.5.428 — the server tarball's bin/ shim must parse as Python AND run.

The v0.5.256 shim written into bin/netgen-{install,upgrade,uninstall}

    "exec" "$(cd "$(dirname "$0")" && pwd)/../netgen-venv/bin/python3" "$0" "$@"

is not valid Python (the nested double quotes end the string literal
early, leaving a bare `$(dirname`), so the build's smoke test failed
on every run from v0.5.256 on and no server tarball was produced. Its
smoke test also still grepped for the pre-v0.5.256 absolute shebang,
so it could not pass either. The only test grepped the workflow text.

These tests run the workflow's OWN shell code, extracted from the
YAML: the bin/ build loop and the smoke-test checks. They check that
the built scripts parse, keep their docstrings, reach the bundled
Python from any directory and through a /usr/local/bin-style
symlink, and pass the arguments through unchanged. They also check
that the smoke test would have failed on the v0.5.256 shim.
"""
from __future__ import annotations

import ast
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "build-server-tarball.yml"
SCRIPTS = ("netgen-install", "netgen-upgrade", "netgen-uninstall")
V05256_SHIM = '"exec" "$(cd "$(dirname "$0")" && pwd)/../netgen-venv/bin/python3" "$0" "$@"'

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not Path("/bin/sh").exists(),
    reason="needs a POSIX /bin/sh",
)


def _step_runs() -> list[tuple[str, str]]:
    wf = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    out = []
    for job in wf["jobs"].values():
        for step in job.get("steps", []):
            if "run" in step:
                out.append((step.get("name") or "", step["run"]))
    return out


def _build_loop() -> str:
    """The workflow's `for script in netgen-install ...; do ... done`
    loop that copies scripts/tarball/* into bin/ and writes the shim."""
    for _, run in _step_runs():
        if '"""exec"' not in run:
            continue
        lines = run.splitlines()
        start = next(i for i, l in enumerate(lines)
                     if l.strip() == 'mkdir -p "$ROOT/bin"')
        for_line = next(i for i in range(start, len(lines))
                        if lines[i].lstrip().startswith("for script in netgen-install"))
        indent = len(lines[for_line]) - len(lines[for_line].lstrip())
        end = next(i for i in range(for_line + 1, len(lines))
                   if lines[i].strip() == "done"
                   and len(lines[i]) - len(lines[i].lstrip()) == indent)
        return textwrap.dedent("\n".join(lines[start:end + 1]))
    raise AssertionError("shim build loop not found in build-server-tarball.yml")


def _smoke_checks() -> str:
    """The smoke-test step's bin/ checks, from its script loop to the end."""
    for name, run in _step_runs():
        if name.startswith("Smoke-test the staged tree"):
            lines = run.splitlines()
            start = next(i for i, l in enumerate(lines)
                         if l.lstrip().startswith("for script in netgen-install"))
            return textwrap.dedent("\n".join(lines[start:]))
    raise AssertionError("smoke-test step not found")


def _bash(script: str, cwd: Path, env_extra: dict) -> subprocess.CompletedProcess:
    env = dict(os.environ, **env_extra)
    return subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + script],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=60,
    )


def _build(cwd: Path, root: Path) -> None:
    proc = _bash(_build_loop(), cwd, {"ROOT": str(root)})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    venv_bin = root / "netgen-venv" / "bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    # The shim execs netgen-venv/bin/python3: make it a wrapper that
    # records the path it was run as, so tests can prove the shim used
    # the bundled interpreter (sys.executable is platform-dependent;
    # macOS framework builds report the resolved Homebrew path).
    py3 = venv_bin / "python3"
    py3.write_text('#!/bin/sh\nNETGEN_TEST_BUNDLED_PY="$0" exec "%s" "$@"\n'
                   % sys.executable, encoding="utf-8")
    py3.chmod(0o755)
    py = venv_bin / "python"
    if not py.exists():
        py.symlink_to(sys.executable)


_PROBE = '''#!/usr/bin/env python3
"""{name} — probe docstring first line.

Second paragraph of the probe docstring.
"""
import json, os, sys

def _help():
    doc = __doc__ or ""
    first, sep, rest = doc.partition("\\n")
    return rest if sep and first.startswith('exec" ') else doc

if sys.argv[1:2] == ["--help"]:
    print(_help())
    sys.exit(0)
print(json.dumps({{"bundled": os.environ.get("NETGEN_TEST_BUNDLED_PY"),
                  "argv": sys.argv[1:], "doc": __doc__, "file": __file__}}))
'''


def _probe_tree(tmp_path: Path, shim_override: str | None = None) -> Path:
    """Build bin/ from probe scripts with the workflow's own loop."""
    src = tmp_path / "src" / "scripts" / "tarball"
    src.mkdir(parents=True)
    for name in SCRIPTS:
        (src / name).write_text(_PROBE.format(name=name), encoding="utf-8")
    root = tmp_path / "extract here" / "netgen-server-9.9.9"
    _build(tmp_path / "src", root)
    if shim_override is not None:
        for name in SCRIPTS:
            p = root / "bin" / name
            lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
            lines[1] = shim_override + "\n"
            p.write_text("".join(lines), encoding="utf-8")
    return root


# ── the real scripts ───────────────────────────────────────────────

def test_built_scripts_parse_and_keep_their_docstrings(tmp_path):
    root = tmp_path / "netgen-server-9.9.9"
    _build(REPO, root)
    for name in SCRIPTS:
        built = (root / "bin" / name).read_text(encoding="utf-8")
        source = (REPO / "scripts" / "tarball" / name).read_text(encoding="utf-8")
        assert built.splitlines()[0] == "#!/bin/sh", name
        assert built.splitlines()[1].startswith('"""exec" '), name
        assert '"""' not in built.splitlines()[1][3:], (
            f"{name}: shim line has a second triple quote; the docstring would end early")
        compile(built, name, "exec")
        doc = ast.get_docstring(ast.parse(built), clean=False)
        src_first = source.splitlines()[1][3:]
        assert doc.splitlines()[0].startswith('exec" '), name
        assert doc.splitlines()[1] == src_first, (name, doc.splitlines()[:2])
        # Everything after the merged docstring line is byte-identical.
        assert built.splitlines()[3:] == source.splitlines()[2:], name


def test_netgen_upgrade_help_drops_the_shim_line(tmp_path, monkeypatch, capsys):
    root = tmp_path / "netgen-server-9.9.9"
    _build(REPO, root)
    path = root / "bin" / "netgen-upgrade"
    loader = importlib.machinery.SourceFileLoader("ngu_built", str(path))
    spec = importlib.util.spec_from_loader("ngu_built", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    assert mod.__doc__.startswith('exec" ')
    assert mod._help_text().startswith("netgen-upgrade — install a new wheel"), \
        mod._help_text()[:120]
    # And main()'s --help path prints that, not the raw __doc__.
    monkeypatch.setattr(mod.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mod.sys, "argv", ["netgen-upgrade", "--help"])
    assert mod.main() == 0
    printed = capsys.readouterr().out
    assert printed.startswith("netgen-upgrade — install a new wheel"), printed[:120]
    assert 'exec" ' not in printed


# ── the shim actually runs ─────────────────────────────────────────

def _shells() -> list[list[str]]:
    shells = [[]]  # exec directly: the kernel reads #!/bin/sh
    for sh in ("/bin/sh", "/bin/dash", "/bin/bash"):
        if Path(sh).exists():
            shells.append([sh])
    return shells


@pytest.mark.parametrize("shell", _shells(), ids=lambda s: s[0] if s else "exec")
def test_shim_reaches_bundled_python_with_args_intact(tmp_path, shell):
    root = _probe_tree(tmp_path)
    args = ["a b", "c'd", 'e"f', "$HOME", "--install-root", ""]
    proc = subprocess.run(shell + [str(root / "bin" / "netgen-install"), *args],
                          cwd="/", capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["argv"] == args
    assert out["bundled"], "shim did not run netgen-venv/bin/python3"
    assert os.path.realpath(out["bundled"]) == os.path.realpath(
        root / "netgen-venv" / "bin" / "python3")
    assert out["doc"].splitlines()[1] == "netgen-install — probe docstring first line."


def test_shim_works_through_a_usr_local_bin_style_symlink(tmp_path):
    root = _probe_tree(tmp_path)
    link_dir = tmp_path / "usr-local-bin"
    link_dir.mkdir()
    link = link_dir / "netgen-upgrade"
    link.symlink_to(root / "bin" / "netgen-upgrade")
    proc = subprocess.run([str(link), "x.whl"], cwd=str(tmp_path),
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["argv"] == ["x.whl"]
    assert out["bundled"] and os.path.realpath(out["bundled"]) == os.path.realpath(
        root / "netgen-venv" / "bin" / "python3"), out
    assert out["file"] == str(link)


# ── the smoke test itself ──────────────────────────────────────────

_SUDO_STUB = 'sudo() { if [ "$1" = "-n" ]; then shift; fi; "$@"; }\n'


def _run_smoke(root: Path, tmp_path: Path) -> subprocess.CompletedProcess:
    rt = tmp_path / "runner-temp"
    rt.mkdir(exist_ok=True)
    return _bash(_SUDO_STUB + _smoke_checks(), root.parent,
                 {"ROOT": root.name, "RUNNER_TEMP": str(rt)})


def test_smoke_checks_pass_on_a_good_tree(tmp_path):
    root = _probe_tree(tmp_path)
    proc = _run_smoke(root, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (root / "bin" / "__pycache__").exists(), \
        "smoke test wrote bytecode into the tarball's bin/"


def test_smoke_checks_fail_on_the_v05256_shim(tmp_path):
    root = _probe_tree(tmp_path, shim_override=V05256_SHIM)
    proc = _run_smoke(root, tmp_path)
    assert proc.returncode != 0
    assert "SyntaxError" in proc.stderr or "invalid syntax" in proc.stderr, proc.stderr


def test_smoke_checks_fail_when_the_shim_cannot_find_python(tmp_path):
    root = _probe_tree(tmp_path)
    (root / "netgen-venv" / "bin" / "python3").unlink()  # `python` stays for compile()
    proc = _run_smoke(root, tmp_path)
    assert proc.returncode != 0
    # The direct run (not only the symlink run) must catch it.
    assert "shim did not reach the bundled Python" in proc.stdout + proc.stderr, \
        proc.stdout + proc.stderr


def test_smoke_checks_fail_when_the_shim_ignores_symlinks(tmp_path):
    # Valid Python, works from the extract dir, but `$(dirname "$0")`
    # without readlink -f looks for /usr/local/netgen-venv when run via
    # the /usr/local/bin/netgen-* symlinks netgen-install creates.
    no_readlink = '"""exec" "$(dirname "$0")/../netgen-venv/bin/python3" "$0" "$@"'
    root = _probe_tree(tmp_path, shim_override=no_readlink)
    direct = subprocess.run([str(root / "bin" / "netgen-upgrade"), "--help"],
                            capture_output=True, text=True, timeout=30)
    assert direct.returncode == 0, direct.stderr  # the direct run is fine...
    proc = _run_smoke(root, tmp_path)
    assert proc.returncode != 0  # ...the symlink run is what catches it
    assert "shim fails when run through a symlink" in proc.stdout + proc.stderr, \
        proc.stdout + proc.stderr
