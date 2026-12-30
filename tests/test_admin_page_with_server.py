"""The admin page and the server together: what the server really answers is
given to the page, and what the page then sends goes back to the server."""
import json
import os
import subprocess
from unittest import mock

import pytest

from tests import _admin_page
from tests._admin_page import card, health
from tests.admin_console_host import PAGE, server  # noqa: F401
from tests.test_admin_console_answers import GB, pages  # noqa: F401
from tests.test_admin_console_status import cpu, grub  # noqa: F401


_REAL = {"run": subprocess.run, "Popen": subprocess.Popen}


def run_page(*args, **kw):
    """The pretend host answers every command, but node has to run."""
    with mock.patch.multiple(subprocess, **_REAL):
        return _admin_page.run_page(*args, **kw)


DETAILS = {f"GET /api/admin/iface/{name}/details": {"json": {}}
           for name in ("eno1", "ens9", "ens2f0")}


def ask(server, path, body):
    r = server.client.post(path, json=body, headers=PAGE)
    return {"status": r.status_code, "json": r.get_json()}


def talk(server, path, first, clicks, **answers):
    """`clicks` on the page, with the server's own answer to `first`. Returns
    what the page showed and the server's answer to what it sent then."""
    refused = ask(server, path, first)
    out = run_page(clicks + f"""
        return {{shown: seen, sent: t.posts('{path}').map(c => c.body), toasts: t.toasts()}};
    """, extra={f"POST {path}": [refused, {"json": {"success": True}}],
                **DETAILS}, **answers)
    assert out["sent"][0] == first
    return refused, out, ask(server, path, out["sent"][-1])


# ---- binding a card that the client sends to this page ----

BIND_ANYWAY = """
    await t.click('button[data-key="%s:details"]');
    await t.click('.bind-anyway'); await t.click('#ask-ok');
    const seen = t.question();
"""


def test_an_admin_can_bind_the_management_card_after_typing_its_name(server):
    refused, out, last = talk(
        server, "/api/dpdk/bind", {"interface": "eno1", "pci": "0000:01:00.0"},
        BIND_ANYWAY % "eno1" + """
            const off = t.$('#ask-ok').disabled;
            await t.type('#ask-input', 'eno1'); await t.clickAgain();
            if (!off) return 'the name was not asked for';
        """,
        cards=[card("eno1", "0000:01:00.0", "tg3", management=True,
                    management_reason="x"), card()])
    assert refused["json"]["code"] == "MANAGEMENT_CARD"
    assert "eno1 is the management card" in out["shown"]
    assert "cuts you off" in out["shown"]
    assert out["sent"][-1]["confirm"] == "eno1"
    assert last["status"] == 200 and server.host.ran("dpdk_bind", "0000:01:00.0")


def test_an_admin_can_bind_a_card_without_a_dpdk_driver(server):
    server.host.card("ens9", "0000:09:00.0", "tg3")
    refused, out, last = talk(
        server, "/api/dpdk/bind", {"interface": "ens9", "pci": "0000:09:00.0"},
        BIND_ANYWAY % "ens9" + "await t.clickAgain();",
        cards=[card("ens9", "0000:09:00.0", "tg3", pmd_supported=False)])
    assert refused["json"]["code"] == "NO_PMD"
    assert "does not support" in out["shown"]
    assert last["status"] == 200 and server.host.ran("dpdk_bind", "0000:09:00.0")


def test_other_cards_do_not_get_that_button():
    for one in (card(), card(driver="mlx5_core", management=True),
                card(driver="vfio-pci")):
        assert run_page("""
            const b = t.$('button[data-act="details"]');
            if (!b) return 0;
            await t.click('button[data-act="details"]');
            return t.all('.bind-anyway').length;
        """, cards=[one], extra=DETAILS) == 0


# ---- memory for DPDK ----

SET_PAGES = """
    await t.type('#hp-pages', '%d'); await t.click('#btn-config-hp');
    await t.click('#ask-ok'); const seen = t.question();
"""


def test_a_number_that_leaves_little_memory_is_asked_again(server, pages):
    pages.free = 20 * GB
    pages.meminfo()
    refused, out, last = talk(
        server, "/api/dpdk/hugepages", {"num_pages": 9216},
        SET_PAGES % 9216 + "await t.clickAgain();")
    assert refused["json"]["code"] == "NOT_ENOUGH_MEMORY"
    assert "little memory for everything else" in out["shown"]
    assert "That leaves only" in out["shown"]
    assert last["status"] == 200 and pages.now(2048) == 9216


def test_a_number_that_can_not_work_is_a_no(server, pages):
    pages.free = 1 * GB
    pages.meminfo()
    refused, out, _ = talk(server, "/api/dpdk/hugepages", {"num_pages": 4096},
                           SET_PAGES % 4096)
    assert out["shown"] == "" and len(out["sent"]) == 1
    assert "has only 1.0 GB free" in out["toasts"][-1]


# ---- IOMMU ----

def test_the_page_says_what_the_server_says_about_iommu(server, grub):
    """The page guessed the processor and always promised "on after the next
    reboot"."""
    cpu("GenuineIntel")
    answer = ask(server, "/api/dpdk/iommu", {"enable": True, "reboot": False})
    assert answer["json"]["success"] is True
    out = run_page("""
        const row = t.text('#p-iommu');
        await t.click('#btn-config-iommu'); await t.click('#ask-ok');
        return [row, t.toasts().pop(), t.posts('/api/dpdk/iommu')[0].body];
    """, cards=[card()], health_answer=health(iommu={
        "enabled": False, "requested": False,
        "details": "IOMMU not enabled in kernel (required for vfio-pci)"}),
        extra={"POST /api/dpdk/iommu": answer})
    assert "IOMMU not enabled in kernel" in out[0]
    assert answer["json"]["message"] in out[1]
    assert out[2] == {"enable": True, "reboot": False}


def test_no_button_for_an_iommu_that_the_bios_has_off():
    text = "IOMMU is asked for at boot, but it is not on."
    out = run_page("""
        return [t.text('#p-iommu'), t.$('#btn-config-iommu').hidden];
    """, cards=[card()], health_answer=health(iommu={
        "enabled": False, "requested": True, "details": text}))
    assert text in out[0] and out[1] is True


# ---- tools and the image ----

def _tools(rows):
    return run_page("""
        return {line: t.text('#deps-summary'), rows: t.all('#deps-table-wrap tbody tr').map(r => r.textContent.replace(/\\s+/g, ' ')),
                buttons: t.all('.btn-dep-install').map(b => b.dataset.pkg)};
    """, extra={"GET /api/admin/deps": {"json": {"packages": rows}}})


def test_all_that_is_missing_has_a_button(server, monkeypatch):
    """"1 missing: Ollama", and nothing to press."""
    server.host.answer("dpkg-query")
    with monkeypatch.context() as bare:     # none of the programs is there
        bare.setattr("shutil.which", lambda *a, **k: None)
        rows = server.client.get("/api/admin/deps", headers=PAGE).get_json()["packages"]
    kinds = {r["name"]: r["install"] for r in rows if not r["installed"]}
    assert {n: k for n, k in kinds.items() if k != "package"} == {
        "FRR image": "", "Docker": "docker", "DPDK": "dpdk",
        "RDMA tools": "rdma", "Ollama": "ollama", "Telemetry": "telemetry"}
    out = _tools(rows)
    assert set(out["buttons"]) == set(kinds) - {"FRR image"}
    # Without Docker nobody can make the image.
    image = next(r for r in out["rows"] if r.startswith("FRR image"))
    assert "It needs Docker first." in image
    assert "FRR image" not in out["line"]


def test_a_missing_image_is_no_fault(server):
    """Red "devices cannot start" on every fresh server, while the health
    answer said that the first device makes it."""
    engine = {"docker_ok": True, "frr_image": {"present": False, "created": ""}}
    out = run_page("""
        return [t.$('#p-engine').className, t.text('#engine-rows'), t.$('#engine-rows').innerHTML];
    """, health_answer=health(engine=engine))
    assert "warn" in out[0] and "bad" not in out[0]
    assert "first device that starts makes it" in out[1]
    assert "cannot start" not in out[1] and "t-bad" not in out[2]


# ---- recent changes ----

def test_changes_name_the_address_and_the_version(server):
    srv = server.srv
    with srv.app.test_request_context(environ_base={"REMOTE_ADDR": "10.9.9.9"}):
        srv._admin_audit("address_remove", "ens2f0", rc="ok", address="192.0.2.1/24")
        srv._admin_audit("upgrade", rc="ok", version="0.5.428")
        srv._admin_audit("remove_device", "router-1", rc="ok")
    actions = server.client.get("/api/admin/actions", headers=PAGE).get_json()
    out = run_page("""
        await t.open('#card-actions');
        return t.all('#actions-wrap tbody tr').map(r => r.querySelectorAll('td').slice(1, 3).map(c => c.textContent.trim()));
    """, extra={"GET /api/admin/actions": {"json": json.loads(json.dumps(actions))}})
    assert out == [["Remove device", "router-1"],
                   ["Upgrade netgen", "version 0.5.428"],
                   ["Remove address", "ens2f0, 192.0.2.1/24"]]


@pytest.mark.parametrize("busy", [False, True])
def test_a_second_dpdk_install_asks_and_still_builds_again(server, busy):
    """`rebuild` has to survive the question about the running install."""
    first = {"status": 409, "json": {
        "ok": False, "error": "The DPDK install is already running.",
        "code": "BUSY", "can_force": True, "type_to_confirm": ""}}
    out = run_page("""
        t.$('#btn-install-dpdk').disabled = false;
        await t.click('#btn-install-dpdk'); await t.click('#ask-ok');
        if (t.question()) await t.clickAgain();
        return t.posts('/api/admin/install_dpdk').map(c => c.body);
    """, extra={"POST /api/admin/install_dpdk":
                ([first] if busy else []) + [{"json": {"ok": True}}]})
    assert out[-1].get("rebuild") is True
    assert (out[-1].get("force") is True) is busy


OFF = {"enabled": False, "requested": False,
       "details": "IOMMU not enabled in kernel (required for vfio-pci)"}


def dpdk_part(cards, iommu):
    """What the page says about DPDK, and what pressing Bind does."""
    return run_page("""
        const said = [t.text('#p-dpdk'), t.text('#dpdk-line')];
        await t.click('button[data-act="bind"]');
        return [...said, t.$('#ask').open ? 'asks' : t.toasts().pop(),
                t.posts('/api/dpdk/bind').length];
    """, cards=cards, health_answer=health(iommu=iommu))


def test_dpdk_is_not_called_ready_while_no_card_can_be_bound():
    """A virtual machine, or a server with IOMMU off: the page said "Ready for
    fast traffic", and Bind failed without a reason."""
    pill, line, said, sent = dpdk_part([card()], OFF)
    assert pill == "Needs IOMMU"
    assert "The software is ready, but DPDK cannot take a card yet." in line
    assert "Turn it on below" in line and "Ready for fast traffic" not in line
    assert said.startswith("DPDK cannot take ens2f0 yet. IOMMU is off")
    assert sent == 0

    pill, line, said, sent = dpdk_part([card()], dict(OFF, requested=True))
    assert pill == "Needs IOMMU" and "BIOS" in line and "BIOS" in said


@pytest.mark.parametrize("driver", ["igb_uio", "uio_pci_generic", "vfio-pci"])
def test_a_server_whose_card_dpdk_has_already_needs_no_reboot(driver):
    """Somebody gave it to DPDK by hand, without IOMMU, and traffic runs."""
    given = card("ens9", "0000:5e:00.0", driver, status="dpdk-bound")
    pill, line, said, sent = dpdk_part([card(), given], OFF)
    assert (pill, line) == ("Ready", "Ready for fast traffic.")
    assert said.startswith("DPDK cannot take ens2f0 yet.") and sent == 0


def test_dpdk_is_ready_where_the_cards_need_no_iommu():
    nvidia = card("ens9", "0000:5e:00.0", "mlx5_core", vendor="Mellanox")
    out = run_page("return [t.text('#p-dpdk'), t.text('#dpdk-line')];",
                   cards=[nvidia], health_answer=health(iommu=OFF))
    assert out == ["Ready", "Ready for fast traffic."]
    pill, line, said, _ = dpdk_part(
        [card()], {"enabled": True, "requested": True, "details": "on"})
    assert (pill, line, said) == ("Ready", "Ready for fast traffic.", "asks")
    pill, line, said, _ = dpdk_part([card(), nvidia], OFF)
    assert "cannot take every card yet" in line


def test_a_failed_bind_says_why():
    from utils.dpdk_bind_safety import script_errors
    said = ("\x1b[0;34m[INFO]\x1b[0m Binding 0000:3b:00.0 (Broadcom)...\n"
            "\x1b[0;31m[✗]\x1b[0m Failed to bind to vfio-pci\n"
            "\x1b[0;31m[✗]\x1b[0m Recent kernel messages:\n"
            "\x1b[0;31m[✗]\x1b[0m   vfio-pci: probe failed with error -22\n"
            "\x1b[0;31m[✗]\x1b[0m Nothing was changed.\n")
    assert script_errors(said) == ("Failed to bind to vfio-pci. "
                                   "Nothing was changed.")
    assert script_errors("") == script_errors(None) == ""
