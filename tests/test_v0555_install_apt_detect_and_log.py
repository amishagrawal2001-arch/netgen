"""v0.5.55 — apt-get update success detection by exit code +
install_rdma.sh preserves apt failure log.

Audit findings H6 + H7.

H6: install_dpdk.sh detected `apt-get update` success by:
    apt-get update ... 2>&1 | grep -q "Reading package lists"
False-positives when apt prints that line then fails (DNS, repo
signing, Hash mismatch). False-negatives when newer apt formats
omit the literal string on cached refreshes. With pipefail
already on, the real exit code is available — check $? directly.

H7: install_rdma.sh apt failure went to terminal only:
    if ! eval "$core_apt_cmd" 2>&1; then
       log_error "Core RDMA package install failed."
       exit 2
    fi
The wizard captures `exit 2` but has no log file to tail —
contradicts the v0.5.30 lesson learned in install_dpdk.sh
(preserve /tmp/dpdk_deps_install.log).
"""
from __future__ import annotations

import re
from pathlib import Path


_REPO = Path(__file__).resolve().parents[1]
_DPDK = _REPO / "resources" / "dpdk" / "install_dpdk.sh"
_RDMA = _REPO / "resources" / "dpdk" / "install_rdma.sh"


def test_dpdk_apt_update_no_longer_uses_string_match():
    """The `grep -q "Reading package lists"` pattern must be GONE
    from the apt-get update retry loop."""
    s = _DPDK.read_text()
    # Locate the retry loop body.
    loop = re.search(
        r"while\s+\[\[\s+\$RETRY_COUNT\s+-lt\s+\$MAX_RETRIES[\s\S]+?done",
        s,
    )
    assert loop, "apt-update retry loop not located"
    body = loop.group(0)
    assert "Reading package lists" not in body, (
        "Retry loop still uses `grep -q \"Reading package lists\"` "
        "— false-positives on apt-fail and false-negatives on "
        "newer apt versions."
    )


def test_dpdk_apt_update_uses_exit_code_via_pipeline_with_pipefail():
    """The fix uses pipefail-propagated exit code. The pipeline
    tail/sed is for log formatting — pipefail makes the apt-get
    exit propagate, so the `if` block checks the real rc."""
    s = _DPDK.read_text()
    loop = re.search(
        r"while\s+\[\[\s+\$RETRY_COUNT\s+-lt\s+\$MAX_RETRIES[\s\S]+?done",
        s,
    )
    body = loop.group(0)
    # `if apt_run "apt-get update ..."; then`: apt_run gives back the exit
    # code of apt through its own pipe into the log.
    assert re.search(r'if\s+apt_run\s+"apt-get\s+update[^\n]+;\s*then', body), (
        "Retry loop doesn't decide by the exit code of apt-get update."
    )
    runner = re.search(r"^apt_run\(\) \{[\s\S]+?^\}", s, re.MULTILINE).group(0)
    assert re.search(r'eval "\$cmd"[^\n]+\| tee[^\n]+\) \|\| rc=\$\?', runner)
    assert 'return "$rc"' in runner
    assert re.search(r"^set -\w*o pipefail|^set -\w+ pipefail|set -o pipefail", s, re.MULTILINE)


def test_rdma_apt_install_tees_to_log_file():
    """install_rdma.sh must tee apt-get install output to a known
    log file so the wizard can surface it on failure. v0.5.369
    rewrote the block to be tolerant (`set +e ... set -e` around
    the eval + `--fix-missing`), but the tee-to-log semantic must
    survive."""
    s = _RDMA.read_text()
    # v0.5.369 form: eval "$core_apt_cmd_fix" (the --fix-missing
    # variant), still wrapped in tee → RDMA_APT_LOG.
    assert re.search(
        r"eval\s+\"\$core_apt_cmd(_fix)?\"[\s\S]{0,200}?tee\s+\"?\$RDMA_APT_LOG",
        s,
    ), (
        "install_rdma.sh apt install doesn't `tee` output to "
        "$RDMA_APT_LOG — wizard has nothing to grep on failure."
    )
    assert "RDMA_APT_LOG=/tmp/" in s, (
        "Log path isn't defined as /tmp/... — operator can't find "
        "the file without source-diving."
    )


def test_rdma_apt_failure_preserves_log_context():
    """On apt failure the log path must remain grep-able. Pre-fix
    (v0.5.55) this was `tail -30 $RDMA_APT_LOG | sed` into
    log_error before `exit 2`. v0.5.369 removes the exit — it
    falls back to per-package retry (`tee -a` appends) and
    surfaces the log path in the recovery hint — so the tail-on-
    failure step is gone but the log file itself is preserved
    and mentioned to the operator."""
    s = _RDMA.read_text()
    # The log file is referenced in the failure path (either
    # tail via v0.5.55 legacy, or recovery-hint via v0.5.369).
    assert "$RDMA_APT_LOG" in s
    # Per-package retry appends to the same log (tee -a).
    assert re.search(
        r"tee\s+-a\s+\"?\$RDMA_APT_LOG",
        s,
    ), (
        "Per-package retry doesn't append to $RDMA_APT_LOG — "
        "operator loses per-package failure context."
    )


def test_rdma_apt_log_path_is_consistent_with_dpdk_log():
    """v0.5.30 introduced `/tmp/dpdk_deps_install.log` for
    install_dpdk.sh. install_rdma.sh's log should follow the same
    convention (`/tmp/<thing>_deps_install.log` or similar) so
    operators can predict where to look."""
    s = _RDMA.read_text()
    assert re.search(
        r"/tmp/rdma[_-]deps[_-]install\.log",
        s,
    ), (
        "install_rdma.sh log path doesn't follow the established "
        "`/tmp/<thing>_deps_install.log` naming convention."
    )


def test_pyproject_version_at_least_0555():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 55), (
        f"Version {m.group(1)} < 0.5.55"
    )
