"""v0.5.30 — hard gate on python3-pyelftools post-apt-install.

Operator-reported on srv06 (Jun 8 2026, post v0.5.29 wheel upgrade):

  Step 5: Building DPDK
  buildtools/meson.build:58:8: ERROR: Problem encountered:
      missing python module: elftools

Same error. THIRD time in a row (v0.5.25 added the package to
apt list; v0.5.29 stopped skipping apt-install on stale check;
yet here it is again).

The new failure mode v0.5.30 closes: even with v0.5.29's always-
run apt-install, the `if/else` block around `eval
"$deps_install_cmd"` falls into a `prompt_yes_no "Continue
anyway?"` path on apt failure. In AUTO_MODE the prompt returns
"y" automatically → script proceeds to Step 5 → meson errors
out 100+ log lines later, by which time the apt install log
has been `rm -f`'d.

v0.5.30 converts the failure mode:

  Before: apt fails → silent continuation → meson dies confusingly
                      → operator sees Step 5 error, no Step 4 trace
                      → /tmp/dpdk_deps_install.log already deleted

  After:  apt fails → `python3 -c "import elftools"` probe runs
                      → fails → exit 1 in Step 4 with explicit
                        error, manual-recovery command, AND
                        last 30 lines of the apt log inlined
                        in the install_dpdk log (which the GUI
                        surfaces as its 'last 30 log lines'
                        view automatically)

The tests run the script (see test_install_dpdk_unattended.py for the
make-believe server) instead of comparing its text.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.test_install_dpdk_unattended import (  # noqa: F401  (fixtures)
    assert_ready, pytestmark, server, stubs)


@pytest.fixture
def no_pyelftools(server):
    """apt can't deliver the one package."""
    (server.state / "unavailable/python3-pyelftools").write_text("")
    return server, server.run("--auto")


def test_without_elftools_it_stops_in_step_4(no_pyelftools):
    server, run = no_pyelftools
    assert run.rc not in (0, 3, 75), run
    assert "Step 4" in run.out and "Step 5" not in run.out, "the build can't work without it"
    assert not run.called("ninja")


def test_the_reason_names_the_package_and_the_command(no_pyelftools):
    _, run = no_pyelftools
    assert run.last.startswith("DPDK-RESULT failed reason="), run
    assert "apt-get install python3-pyelftools" in run.last


def test_the_log_says_why_the_package_is_missing(no_pyelftools):
    """The window that shows the log is all that the user has."""
    _, run = no_pyelftools
    assert "python3-pyelftools is not available from the package sources" in run.out


def test_the_words_of_apt_are_in_the_log(server):
    server.set("dpkg_broken")
    run = server.run("--auto")
    assert run.out.index("E: dpkg was interrupted") < run.out.index("DPDK-RESULT failed")


def test_a_module_from_pip_is_enough(server):
    """DPDK's build needs the module, not the package."""
    (server.state / "unavailable/python3-pyelftools").write_text("")
    (server.bin / "python3").unlink()
    server._tool(server.bin / "python3", "exit 0")
    assert_ready(server, server.run("--auto"))


def test_with_elftools_step_4_says_so(server):
    run = server.run("--auto")
    assert_ready(server, run)
    assert "All essential DPDK build deps installed" in run.out


def test_pyproject_version_at_least_0530():
    pyproject = (
        Path(__file__).resolve().parents[1] / "pyproject.toml"
    ).read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 30), (
        f"Version {m.group(1)} < 0.5.30"
    )
