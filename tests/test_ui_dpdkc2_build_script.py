"""dpdk_tx_worker.sh, which the guides use to build the DPDK sender."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
DPDK = REPO / "resources" / "dpdk"

pytestmark = pytest.mark.skipif(not shutil.which("bash"), reason="no bash here")


@pytest.fixture
def run(tmp_path):
    """Runs a copy of the script from another folder, with build tools that
    only write down what they get."""
    folder = tmp_path / "dpdk"
    (folder / "tx_worker").mkdir(parents=True)
    shutil.copy(DPDK / "dpdk_tx_worker.sh", folder)
    for name in ("tx_worker.c", "meson.build"):
        shutil.copy(DPDK / "tx_worker" / name, folder / "tx_worker")
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("meson", "ninja", "pkg-config"):
        (tools / name).write_text(f'#!/bin/sh\necho "{name} $* in $(pwd -P)" >> {tmp_path}/calls\n'
                                  f'mkdir -p build && : > build/tx_worker\n')
        (tools / name).chmod(0o755)
    (tmp_path / "calls").write_text("")

    def _run(*args):
        done = subprocess.run(["bash", str(folder / "dpdk_tx_worker.sh"), *args], cwd=tmp_path,
                              capture_output=True, text=True, timeout=30,
                              env=dict(os.environ, HOME=str(tmp_path), PATH=f"{tools}:{os.environ['PATH']}"))
        return done, (tmp_path / "calls").read_text()
    _run.folder = folder
    return _run


def test_it_builds_the_program_of_this_version(run):
    """It carried a copy of 2024, which doesn't know --tx-cores: the streams of
    who followed a guide ended at once."""
    done, calls = run()
    assert done.returncode == 0, done.stdout + done.stderr
    place = (run.folder / "tx_worker").resolve()
    assert f"ninja -C build in {place}\n" in calls
    assert (place / "tx_worker.c").read_text() == (DPDK / "tx_worker" / "tx_worker.c").read_text()
    assert not (run.folder.parent / "tx_worker").exists()


def test_without_the_source_it_says_so(run):
    (run.folder / "tx_worker" / "tx_worker.c").unlink()
    done, calls = run()
    assert done.returncode == 1 and "There is no tx_worker.c in" in done.stderr
    assert not calls and not (run.folder / "tx_worker" / "tx_worker.c").exists()


def test_no_copy_of_the_source_and_no_option_for_it():
    script = (DPDK / "dpdk_tx_worker.sh").read_text(encoding="utf-8")
    assert "#include" not in script and "rewrite-src" not in script
    guides = [p.name for p in (REPO / "README_ALL").rglob("*")
              if p.is_file() and b"rewrite-src" in p.read_bytes()]
    assert guides == []
