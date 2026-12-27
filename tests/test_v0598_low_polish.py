"""v0.5.98 — audit batch 7: LOW polish (final).

Consolidates the remaining LOW items from the v0.5.91 admin-
console audit:

  L3 — Duplicate `@app.before_request` / `@app.after_request`
        hooks. v0.5.92 didn't touch them — every request was
        logged twice in journalctl. Deleted the newer pair
        that added [REQUEST DATA] (more noise than signal).

  M13 — `_ethtool_link_fallback`'s non-timeout error path was
        at `logging.debug` so real OSError / parse crashes
        never surfaced at default log level. Bumped to
        warning.

  UX polish:
    - Drawer "Failed:" used raw hex `#b91c1c`. Now `var(--bad)`.
    - Lifecycle button span gains `flex-wrap: wrap` so the 5
      glyphs drop to a 2nd line gracefully at narrow widths.
    - `refreshInterfaces()` skips the "Loading…" placeholder
      when content already exists. No more jarring 700ms-after-
      action flicker.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests._admin_page import card, page, run_page


_REPO = Path(__file__).resolve().parents[1]
_SERVER = _REPO / "run_tgen_server.py"


def _src() -> str:
    return _SERVER.read_text()


# ─── L3: duplicate before_request hooks ───


def test_only_one_request_logger_pair_remains():
    src = _src()
    # The remaining pair is _log_request_info / _log_response_info.
    # The deleted pair was log_request_info / log_response_info
    # (no leading underscore).
    assert "def log_request_info(" not in src, (
        "Duplicate before_request hook still present"
    )
    assert "def log_response_info(" not in src, (
        "Duplicate after_request hook still present"
    )
    assert "def _log_request_info(" in src, (
        "Original underscore-prefixed hook was deleted"
    )


def test_request_data_noise_removed():
    src = _src()
    # The `[REQUEST DATA]` debug line was part of the deleted
    # duplicate. No remaining `logging.debug(f"[REQUEST DATA]`
    # call sites should fire it (a mention in a comment is OK).
    assert 'logging.debug(f"[REQUEST DATA]' not in src
    assert 'logging.debug("[REQUEST DATA]' not in src


# ─── M13: ETHTOOL warning level ───


def test_ethtool_non_timeout_logs_at_warning():
    src = _src()
    # Find the _ethtool_link_fallback function.
    m = re.search(
        r"def _ethtool_link_fallback[\s\S]+?(?=\ndef [a-z_])",
        src,
    )
    body = m.group(0)
    assert 'logging.warning(f"[ETHTOOL]' in body, (
        "ETHTOOL non-timeout errors still at debug level"
    )


# ─── UX polish ───


def test_drawer_failure_is_shown_in_the_error_colour():
    out = run_page("""
        await t.click('button[data-act="details"]');
        const e = t.$('.details-row .t-bad'); return e.textContent;
    """, cards=[card()], extra={"GET /api/admin/iface/ens2f0/details": {
        "status": 500, "json": {"error": "ethtool is missing"}}})
    assert out == "Could not read the details. ethtool is missing"
    assert ".t-bad { color: var(--bad); }" in page()


def test_lifecycle_buttons_wrap_on_narrow_viewport():
    """They are in the menu "More", and below each other in the card itself
    on a phone."""
    assert run_page("return !!t.$('button[data-act=\"down\"]').closest('.more-menu')",
                    cards=[card()])
    assert re.search(r"\.row-actions \{([^}]*)\}", page()).group(1).count(
        "flex-wrap: wrap")
    phone = page().split("@media (max-width: 760px)")[1]
    assert "flex-wrap: wrap" in re.search(
        r"\.more-menu, \.more-menu \.apart \{([^}]*)\}", phone).group(1)


def test_refresh_interfaces_keeps_the_table_while_loading():
    """No "Loading" flash on every refresh. When the answer is an error,
    the last table stays and the error is told."""
    out = run_page("""
        const run = refreshInterfaces(), during = t.all('#iface-table-wrap tbody tr').length;
        await run; t.routes['GET /api/dpdk/interfaces'] = 'down';
        await refreshInterfaces();
        return [during, t.all('#iface-table-wrap tbody tr').length, t.toasts().join()];
    """, cards=[card()])
    assert out[:2] == [1, 1]
    assert "The server does not answer." in out[2]


# ─── Version ───


def test_pyproject_version_at_least_0598():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 98)
