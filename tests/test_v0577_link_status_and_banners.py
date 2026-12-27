"""v0.5.77 — link status in iface table + audit batch 2.

Operator on srv06 (Jun 9 2026):

  "also show the link status of interface on admin console,
   also check any further gaps and bugs in admin console"

Two audit fan-outs returned 27 findings. This release ships:

  1. Operator-explicit ask: link status (sysfs carrier + speed +
     duplex) per kernel-bound iface, rendered as a muted second
     line under the State pill so column count is unchanged.

  2. Audit HIGH #1: reboot_needed banner. /api/admin/health has
     reported reboot_needed since v0.5.69 but the JS never
     rendered it — after Configure IOMMU the operator saw a
     green toast and walked away thinking it took effect.

  3. Audit HIGH #2: install/upgrade-running indicator banner.
     install_running / rdma_install_running / upgrade_running
     are all in /api/admin/health since v0.5.69; pre-fix only
     install_running was consumed → operators clicking
     destructive actions mid-wheel-upgrade raced and lost.

  4. Audit endpoint #1 (HIGH TOCTOU): _ADMIN_INSTALL_LOCK around
     re-check + Popen + state-set in /api/admin/install_dpdk.
     Pre-fix two parallel POSTs both saw `proc.poll() is None`
     and both spawned — second overwrote first's state dict.
"""
from __future__ import annotations

import re
from pathlib import Path

from tests._admin_page import card, health, run_page


_REPO = Path(__file__).resolve().parents[1]
_SERVER = _REPO / "run_tgen_server.py"


def _src() -> str:
    return _SERVER.read_text()


# ─────── Link status ───────


def test_get_link_info_helper_defined():
    src = _src()
    assert "def _get_link_info(" in src, (
        "_get_link_info() helper not defined"
    )
    # Reads sysfs, not ethtool.
    m = re.search(
        r"def _get_link_info\([\s\S]+?(?=\n\n\ndef [a-z_]|\n\n\n# )",
        src,
    )
    assert m
    body = m.group(0)
    assert "/sys/class/net/" in body
    assert "/carrier" in body
    assert "/speed" in body
    assert "/duplex" in body
    assert "subprocess.run(" not in body, (
        "_get_link_info shouldn't subprocess — sysfs only"
    )


def test_link_info_handles_down_link_speed_minus_one():
    """Kernel returns -1 for speed on a down link. Helper must
    map that to None (not surface -1 as a real speed)."""
    src = _src()
    m = re.search(
        r"def _get_link_info\([\s\S]+?(?=\n\n\ndef [a-z_]|\n\n\n# )",
        src,
    )
    body = m.group(0)
    # Either explicit `if _i > 0` guard or `if int(...) > 0`.
    assert re.search(r"_i\s*>\s*0|>\s*0\s+else\s+None", body), (
        "_get_link_info doesn't guard against -1 speed"
    )


def test_iface_response_includes_link_field():
    src = _src()
    idx = src.find('"card_model": _detect_nic_model(pci)')
    assert idx > 0
    post = src[idx:idx + 800]
    assert '"link":' in post, (
        "DPDK iface entry doesn't include `link` field"
    )
    assert "_get_link_info(iface)" in post


def test_the_link_has_its_own_column():
    """Up with its speed, down with the reason, and "not known" are three
    different things."""
    def shown(link, **more):
        return run_page("""
            const at = t.all('.cards-table th').map(x => x.textContent).indexOf('Link');
            const cell = t.$('.cards-table tbody tr').children[at];
            return [cell.textContent.trim(), t.text('td[data-label="State"]')];
        """, cards=[card(link=link, **more)])[0]
    assert shown({"carrier": True, "speed_mbps": 100000}) == "Up100 Gb/s"
    assert shown({"carrier": True, "speed_mbps": 100}) == "Up100 Mb/s"
    assert shown({"carrier": False, "speed_mbps": None}) == "Down"
    assert shown({"carrier": False, "speed_mbps": None, "why": "no cable"}) == "Downno cable"
    assert shown({"carrier": None, "speed_mbps": None}) == "Not known"
    assert shown({}, name="", driver="vfio-pci") == "not shown while DPDK has the card"


def test_a_link_that_is_down_says_why(monkeypatch, tmp_path):
    import run_tgen_server as srv
    flags = {"off0": "0x1002", "open0": "0x1003", "up0": "0x11043"}
    real = open

    def fake(path, *a, **k):
        name, file = str(path).split("/")[-2:]
        if not str(path).startswith("/sys/class/net/"):
            return real(path, *a, **k)
        text = {"flags": flags[name], "operstate": "up" if name == "up0" else "down",
                "carrier": "1" if name == "up0" else "0"}.get(file)
        if text is None:
            raise OSError(22, "Invalid argument")
        (tmp_path / "f").write_text(text)
        return real(tmp_path / "f")
    monkeypatch.setattr("builtins.open", fake)
    monkeypatch.setattr(srv, "_ethtool_link_fallback", lambda name: {
        "carrier": False, "why": "no cable"} if name != "up0" else {
        "carrier": True, "speed_mbps": 100000, "why": ""})
    assert srv._get_link_info("off0")["why"] == "turned off"
    assert srv._get_link_info("open0")["why"] == "no cable"
    up = srv._get_link_info("up0")
    assert up["carrier"] is True and up["speed_mbps"] == 100000 and "why" not in up


# ─────── Banner: reboot_needed ───────


def test_admin_js_renders_reboot_needed_banner():
    """The banner says why, and that everybody on the server is affected."""
    show = "return [t.$('#banner-reboot').hidden, t.text('#banner-reboot')];"
    assert run_page(show) == [True, ""]
    out = run_page(show, health_answer=health(
        reboot_needed=True, reboot_reasons=["kernel update", "IOMMU"]))
    assert out[0] is False
    assert "needs a reboot to finish a change: kernel update, IOMMU" in out[1]
    assert "All users of the server are affected" in out[1]


# ─────── Banner: install/upgrade in progress ───────


def test_admin_js_renders_inflight_banner_for_three_flags():
    """While something is installed the page says what, and its buttons that
    change the server are off, as the text claims."""
    for flag, text in (("install_running", "DPDK install is running."),
                       ("rdma_install_running", "RDMA install is running."),
                       ("upgrade_running", "Upgrade is running.")):
        out = run_page("""
            const on = () => t.all('button[data-change]').filter(b => !b.disabled).length;
            const first = [t.$('#banner-inflight').hidden, t.text('#banner-inflight'), on()];
            await t.click('#btn-ignore-busy');
            return [...first, on()];
        """, health_answer=health(**{flag: True}), extra={
            f"GET /api/admin/{p}/log": {"json": {"running": True, "log": ""}}
            for p in ("install_dpdk", "install_rdma", "upgrade_wheel")})
        assert out[0] is False and text in out[1], flag
        assert "are off until it ends" in out[1]
        assert out[2] == 0 and out[3] > 0


# ─────── Install lock (HIGH TOCTOU) ───────


def test_admin_install_lock_defined():
    src = _src()
    assert "_ADMIN_INSTALL_LOCK = threading.Lock()" in src, (
        "_ADMIN_INSTALL_LOCK not defined"
    )


def test_install_dpdk_holds_lock_around_spawn():
    """The check-then-set TOCTOU window between the early
    `proc.poll() is None` read and the Popen must be closed by a
    lock-held re-check + spawn + state-set."""
    src = _src()
    # Find install_dpdk function.
    m = re.search(
        r"def api_admin_install_dpdk\(\)[\s\S]+?(?=\n@app\.route|\ndef [a-z_])",
        src,
    )
    assert m
    body = m.group(0)
    # `with _ADMIN_INSTALL_LOCK:` block must exist.
    assert "with _ADMIN_INSTALL_LOCK:" in body, (
        "install_dpdk doesn't take _ADMIN_INSTALL_LOCK around spawn"
    )
    # Inside the lock, re-check the state.
    assert re.search(
        r"with _ADMIN_INSTALL_LOCK:\s*\n\s*refused = _install_refusal\(\"dpdk\", False\)",
        body,
    ), "Lock doesn't wrap a re-check of _ADMIN_INSTALL_STATE"
    # Popen is INSIDE the lock context.
    assert re.search(
        r"with _ADMIN_INSTALL_LOCK:[\s\S]{0,1500}?subprocess\.Popen\(",
        body,
    ), "Popen isn't inside the lock context"
    # State set is INSIDE the lock context (must precede the
    # final `return jsonify(...)` AND be after the Popen).
    assert re.search(
        r'with _ADMIN_INSTALL_LOCK:[\s\S]{0,2000}?\n            _install_started\("dpdk", new_proc',
        body,
    ), "_ADMIN_INSTALL_STATE['process'] assignment not under lock"


# ─────── Version ───────


def test_pyproject_version_at_least_0577():
    pyproject = (_REPO / "pyproject.toml").read_text()
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    parts = [int(x) for x in m.group(1).split(".")]
    assert (parts[0], parts[1], parts[2]) >= (0, 5, 77), (
        f"Version {m.group(1)} < 0.5.77"
    )
