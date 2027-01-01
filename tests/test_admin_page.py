"""The admin page: what it shows, what it asks and what it sends.

The page's own script runs in node with answers given here (see
_admin_page.py). No server and no browser is needed.
"""
import json
import re
import subprocess

import pytest

from tests._admin_page import (
    REPO, card, health, page, routes, run_page, script, stream,
)

HOSTILE = "<img src=x onerror=a()>"
NO_PAGES = {"total": 0, "free": 0, "per_size": {"2MB": 0, "1GB": 0}}
MGMT = card("eno1", "0000:02:00.0", "tg3", management=True,
            management_reason="Its address answers this page.")


def act(name, action):
    return f"""await t.click('button[data-key="{name}:{action}"]');"""


# ---- The state of the server comes first ----

def _top(**answers):
    return run_page("""
        return {line: t.text('#status-line'), color: t.$('#card-status').className,
                list: t.all('#status-list li').map(l => l.textContent),
                links: t.all('#status-list a').map(a => a.getAttribute('href'))};
    """, **answers)


def test_problems_are_listed_worst_first_with_links():
    out = _top(health_answer=health(
        summary={"level": "bad", "text": "Not ready"},
        problems=[{"level": "warn", "text": "Little space.", "card": "disk"},
                  {"level": "bad", "text": "Docker is down.",
                   "card": "engine"}]))
    assert out == {
        "line": "Not ready", "color": "card wide bad",
        "list": ["FaultDocker is down.Show protocol engine",
                 "WarningLittle space.Show disks"],
        "links": ["#card-engine", "#card-disks"]}


def test_every_link_leads_to_a_card():
    ids = set(re.findall(r'id="([\w-]+)"', page()))
    for target in run_page("return Object.values(CARDS).map(c => c[0])"):
        assert target in ids


def test_a_fault_never_sits_under_ready():
    """The list counts, also when the summary says something nicer."""
    out = _top(health_answer=health(problems=[
        {"level": "bad", "text": "Docker is down.", "card": "engine"}]))
    assert out["line"] == "Not ready"


def test_older_server_problems_are_put_in_plain_words():
    """Without `problems` the page reads `issues` and judges disks itself."""
    answer = health(
        problems=None, summary=None, disks=None, engine=None,
        issues=["tx_worker binary missing", "DPDK install in progress"],
        disk={"mounts": [
            {"mountpoint": "/", "device": "/dev/sda", "fstype": "ext4",
             "total_mb": 446953, "free_mb": 62363, "used_pct": 86},
            {"mountpoint": "/data", "device": "/dev/sdb", "fstype": "xfs",
             "total_mb": 1000, "free_mb": 1, "used_pct": 99}]})
    out = _top(health_answer=answer)
    assert out["line"] == "Ready, with warnings"
    assert out["links"] == ["#card-dpdk", "#card-disks"]
    # 14 % free. /data is not used by netgen, so it is no problem here.
    assert "Main disk (/): 61 GB free of 436 GB (14% free)" in out["list"][1]


@pytest.mark.parametrize("status, code, text", [
    (403, "UNKNOWN_NAME", "This server does not know the name tg.example.com, so it does not answer."),
    (503, "LOGIN_SETTINGS", "Nobody can sign in to this server: NETGEN_AUTH_TOKEN is empty."),
])
def test_a_server_that_refuses_the_page_says_why(status, code, text):
    out = run_page(f"""
        const seen = [t.text('#banner-conn-lost'), t.text('#subline')];
        showSignIn(false);
        await t.type('#signin-token', '{TOKEN}'); await t.click('#btn-sign-in');
        return [...seen, t.text('#signin-error')];
    """, extra={"GET /api/admin/health": {
        "status": status, "json": {"ok": False, "code": code, "error": text}}})
    assert out == [f"{text} Trying again…",
                   "It answers, but does not let this page read it.", text]


@pytest.mark.parametrize("answer, text", [
    ("hang", "No answer from the server yet."),
    ("down", "No answer from the server yet."),
    ({"status": 500, "json": {"error": "boom"}}, "It answers with an error."),
    ({"status": 502, "text": "Bad Gateway"}, "It answers with an error."),
    ({"status": 403, "json": {"error": "No."}}, "It answers, but does not let this page read it."),
])
def test_a_first_answer_that_does_not_come_is_not_called_a_refusal(answer, text):
    assert run_page("await t.advance(31000); return t.text('#subline');",
                    extra={"GET /api/admin/health": answer}) == text


def test_page_copes_with_an_empty_health_answer():
    out = run_page("""
        return {line: t.text('#status-line'), warnings: t.warnings};
    """, extra={"GET /api/admin/health": {"json": {"hostname": "srv"}}})
    assert out == {"line": "Ready", "warnings": []}


def test_no_red_on_a_working_server_without_dpdk_and_rdma():
    """Not installed and not needed are no faults."""
    out = run_page("""
        return t.all('.pill.bad').concat(t.all('.t-bad')).map(e => e.textContent).filter(Boolean);
    """, cards=[card(), card("eno2", "0000:02:00.1", "tg3", link="down")],
        health_answer=health(
            dpdk={"installed": False, "version": None, "ready": False},
            tx_worker={"present": False, "path": None},
            hugepages=NO_PAGES, iommu={"enabled": False},
            vfio={"vfio_loaded": False, "vfio_pci_loaded": False},
            rdma={"perftest_installed": False, "hca_count": 0,
                  "ports_active": 0, "ports_total": 0,
                  "modules_loaded": {"ib_uverbs": False}}))
    assert out == []


def test_docker_down_is_a_fault_and_hides_guesses():
    """With Docker down nobody knows about the image or the containers, so
    neither may be called missing or zero."""
    engine = {"docker_ok": False, "docker_error": "no socket",
              "frr_image": {"present": False, "created": None},
              "containers": {"running": 0, "stopped": 0},
              "containerd": {"active": True, "restarts": 12, "since": None,
                             "restarting": True, "affects_devices": True,
                             "note": "Docker may not answer."}}
    out = run_page("""
        return [t.text('#p-engine'), t.text('#engine-rows'), t.text('#containers-count')];
    """, health_answer=health(engine=engine))
    assert out[0] == "Not working"
    assert "no socket" in out[1]
    assert "Protocol imagenot known" in out[1]
    assert "Device containersnot known" in out[1]
    assert "Running, restarted 12 timesDocker may not answer." in out[1]
    assert out[2] == "not known, Docker does not answer"


@pytest.mark.parametrize("running,affects,pill,amber", [
    (0, False, ("pill ok", "Ready"), 0),
    (2, True, ("pill warn", "Interruptions"), 1),
    (2, False, ("pill ok", "Working"), 0),
])
def test_restarts_below_docker_warn_only_when_a_device_can_notice(
        running, affects, pill, amber):
    """ "Unstable", in amber, on a server where no protocol ran."""
    out = run_page("""
        return [t.$('#p-engine').className, t.text('#p-engine'),
                t.all('#engine-rows .t-warn').length, t.text('#engine-rows')];
    """, health_answer=health(engine={
        "containers": {"running": running, "stopped": 0},
        "containerd": {"active": True, "restarts": 262, "restarting": True,
                       "since": "2026-12-26T18:54:31Z", "note": "What <b>it</b> means.",
                       "affects_devices": affects}}))
    assert (out[0], out[1]) == pill and out[2] == amber
    assert "restarted 262 times, last start 26 Dec 18:54 UTC" in out[3]
    assert "What <b>it</b> means." in out[3]
    assert "Unstable" not in out[3] and "Keeps" not in out[3]


def test_build_is_shown_with_the_version():
    assert run_page("return t.text('#subline')") == \
        "Port 5050, Version 1.2.3, build abcdef12, 23 Dec 09:12 UTC"


# ---- RDMA ----

def _rdma(**changes):
    return run_page("""
        return [t.text('#p-rdma'), t.all('#card-rdma .t-warn, #card-rdma .pill.warn').length,
                t.$('#btn-install-rdma').hidden];
    """, health_answer=health(rdma={
        "perftest_installed": True, "hca_count": 0, "ports_active": 0,
        "ports_total": 0, "modules_loaded": {"ib_uverbs": False}, **changes}))


def test_rdma_without_a_card_for_it_is_not_used_here():
    assert _rdma(usable=False) == ["Not used here", 0, True]
    assert _rdma(usable=False, perftest_installed=False) == [
        "Not used here", 0, False]
    # An older server does not say whether there is one.
    for more in ({}, {"usable": True}):
        assert _rdma(**more) == ["Not finished", 2, False]


# ---- DPDK ----

def _dpdk(**changes):
    return run_page("""
        return [t.text('#p-dpdk'), t.all('#iface-table-wrap td[data-label="State"] .pill').map(p => p.textContent)];
    """, cards=[card(driver="mlx5_core")], health_answer=health(**changes))


def test_dpdk_ready_only_when_it_is():
    assert _dpdk() == ["Ready", ["Ready for DPDK"]]
    assert _dpdk(dpdk={"ready": False}) == \
        ["Not finished", ["Works with DPDK once it is set up"]]


@pytest.mark.parametrize("missing", [
    {"dpdk": {"ready": None, "installed": False}},
    {"dpdk": {"ready": None}, "tx_worker": {"present": False}},
    {"dpdk": {"ready": None}, "hugepages": NO_PAGES},
])
def test_older_server_needs_all_three_parts_for_dpdk(missing):
    pill, cards = _dpdk(**missing)
    assert pill != "Ready" and cards == ["Works with DPDK once it is set up"]


def test_memory_question_gives_the_size_and_the_current_value():
    out = run_page("""
        const now = t.$('#hp-pages').value;
        await t.type('#hp-pages', '4096');
        const live = t.text('#hp-size');
        await t.click('#btn-config-hp'); const q = t.question();
        await t.click('#ask-ok');
        return {now, live, q, sent: t.posts('/api/dpdk/hugepages')[0].body, says: t.toasts()};
    """, extra={"POST /api/dpdk/hugepages": {"json": {
        "success": True, "actual_allocated": 2048, "requested": 4096}}})
    assert out["now"] == "1024"
    assert "4,096 pages = 8 GB of 64 GB" in out["live"]
    for text in ("4,096 pages (8 GB)", "Now it is 1,024 (2 GB)",
                 "of the 64 GB", "after a reboot"):
        assert text in out["q"]
    assert out["sent"] == {"num_pages": 4096}
    # The server got fewer than asked for: that is no success.
    assert "Only 2,048 of 4,096 pages" in out["says"][0]


def test_install_question_lists_what_changes_on_the_host():
    out = run_page("""
        await t.click('#btn-install-dpdk'); const q = t.question();
        await t.click('#ask-cancel');
        return [q, t.calls.filter(c => c.method === 'POST').length];
    """, health_answer=health(
        dpdk={"installed": False, "ready": False}, iommu={"enabled": False},
        hugepages=NO_PAGES))
    for text in ("10 to 20 minutes", "package sources",
                 "up to 1,024 memory pages", "2 GB of 64 GB",
                 "a quarter of the free memory", "Binds no card",
                 "does not change the start settings", "IOMMU stays off"):
        assert text in out[0]
    assert out[1] == 0


_INSTALL_QUESTION = "await t.click('#btn-install-dpdk'); return t.question();"


def test_install_question_does_not_promise_the_card_driver():
    """The installer may leave vfio alone, and a card that is not from NVIDIA
    needs it. The question says what to do then."""
    off = health(vfio={"vfio_loaded": False, "vfio_pci_loaded": False})
    broadcom = run_page(_INSTALL_QUESTION, cards=[card()], health_answer=off)
    assert "Loads the card driver" not in broadcom
    assert 'press "Load the card driver"' in broadcom
    nvidia = run_page(_INSTALL_QUESTION, cards=[card(driver="mlx5_core")],
                      health_answer=off)
    assert "card driver" not in nvidia


@pytest.mark.parametrize("pages, text", [
    ({"total": 8192, "per_size": {"2MB": 8192, "1GB": 0}},
     "Leaves the memory set aside for DPDK as it is: 8,192 pages (16 GB)."),
    ({"total": 4, "per_size": {"2MB": 0, "1GB": 4}},
     "Leaves the memory set aside for DPDK as it is."),
])
def test_install_question_says_that_enough_memory_stays(pages, text):
    """install_dpdk.sh never takes pages away."""
    out = run_page(_INSTALL_QUESTION, health_answer=health(hugepages=pages))
    assert text in out and "1,024" not in out and "lower" not in out


@pytest.mark.parametrize("state, button, sent", [
    (dict(dpdk={"installed": False, "ready": False}), "Install DPDK", {}),
    (dict(tx_worker={"present": False}, dpdk={"ready": False}),
     "Repair DPDK", {}),
    (dict(dpdk={"version_mismatch": True}), "Repair DPDK", {"rebuild": True}),
    ({}, "Rebuild DPDK", {"rebuild": True}),
])
def test_dpdk_is_built_again_when_the_button_says_so(state, button, sent):
    """install_dpdk.sh keeps a DPDK that is here, unless it is told not to:
    "Rebuild DPDK" ended after a second and had built nothing."""
    out = run_page("""
        const name = t.text('#btn-install-dpdk');
        await t.click('#btn-install-dpdk'); const q = t.question();
        await t.click('#ask-ok');
        return [name, q, t.posts('/api/admin/install_dpdk')[0].body];
    """, health_answer=health(**state),
        extra={"POST /api/admin/install_dpdk": {"json": {"started": True}}})
    assert out[0] == button and out[2] == sent
    assert ("a few minutes" in out[1]) == (
        button == "Repair DPDK" and not sent)


def _pages(**hugepages):
    return run_page("""
        const row = t.text('#p-hugepages');
        await t.type('#hp-pages', '2048'); await t.click('#btn-config-hp');
        return [row, t.question()];
    """, health_answer=health(hugepages=hugepages))


def test_memory_in_pages_of_1_gb_is_counted_right():
    """The total counts the standard page size of the server, which can be
    1 GB. 32 GB were shown as 64 MB."""
    row, question = _pages(total=32, free=32, per_size={"2MB": 0, "1GB": 32})
    assert row == "32 free of 32 pages of 1 GB (32 GB)"
    assert "32 pages of 1 GB (32 GB)" in question
    # The server saves the number together with the page size.
    assert "It stays so after a reboot" in question
    assert "2,048 pages of 1 GB" not in question


def test_memory_in_both_page_sizes_is_shown():
    row, question = _pages(total=1024, free=1000,
                           per_size={"2MB": 1024, "1GB": 4})
    assert row == ("1,000 free of 1,024 pages (2 GB), "
                   "and 4 pages of 1 GB (4 GB)")
    assert "It stays so after a reboot" in question


def test_memory_only_in_pages_of_1_gb_is_not_none():
    row, _ = _pages(total=0, free=0, per_size={"2MB": 0, "1GB": 4})
    assert row == "4 pages of 1 GB (4 GB)"


def test_memory_of_an_older_server_is_still_shown():
    row, _ = _pages(total=1024, free=1000, per_size=None)
    assert row == "1,000 free of 1,024 pages (2 GB)"


@pytest.mark.parametrize("saved", [True, False])
def test_memory_that_could_not_be_saved_is_said(saved):
    out = run_page("""
        await t.type('#hp-pages', '2048'); await t.click('#btn-config-hp');
        await t.click('#ask-ok'); return t.toasts();
    """, extra={"POST /api/dpdk/hugepages": {"json": {
        "success": True, "actual_allocated": 2048, "persisted": saved}}})
    assert "2,048 pages (4 GB) are set aside" in out[0]
    assert ("a reboot takes it back" in out[0]) is not saved


# ---- Network cards ----

def test_management_card_is_marked_last_and_has_no_dangerous_button():
    out = run_page("""
        const row = t.all('#iface-table-wrap tbody tr').pop();
        return [row.textContent, row.querySelectorAll('button[data-act]').map(b => b.dataset.act)];
    """, cards=[MGMT, card()])
    assert "eno1" in out[0] and "Management - do not touch" in out[0]
    assert not {"bind", "unbind", "down", "reset"} & set(out[1])


def test_card_with_the_address_of_this_page_is_management():
    """An older server does not mark it. The page's own address tells."""
    out = run_page("""
        return t.all('#iface-table-wrap tbody tr').pop().textContent;
    """, cards=[card("aaa"), card("bbb", "0000:3b:00.1")],
        ips={"aaa": {"ipv4": ["10.0.0.5/24"], "ipv6": []}})
    assert "aaa" in out and "Management - do not touch" in out


def test_removing_a_management_address_needs_the_name_typed():
    out = run_page(act("eno1", "ips") + """
        await t.click('button[data-cidr]');
        const ok = t.$('#ask-ok'), seen = [ok.disabled];
        await t.type('#ask-input', 'eno'); seen.push(ok.disabled);
        await t.type('#ask-input', 'eno1'); seen.push(ok.disabled);
        const q = t.question(); await t.click('#ask-ok');
        return {seen, q, body: t.posts('/api/admin/interface_ip')[0].body};
    """, cards=[MGMT], ips={"eno1": {"ipv4": ["10.0.0.5/24"], "ipv6": []}},
        extra={"POST /api/admin/interface_ip": {"json": {"ok": True}}})
    assert out["seen"] == [True, True, False]
    assert "cuts you off" in out["q"]
    assert out["body"] == {
        "iface": "eno1", "action": "remove", "address": "10.0.0.5",
        "prefix_len": 24, "force": True, "confirm": "eno1"}


def test_devices_that_are_no_network_card_get_no_buttons():
    out = run_page("""
        return [t.all('button[data-act]').length, t.text('#iface-table-wrap')];
    """, cards=[card("idrac", "1-10.3:1.0", "unknown")])
    assert out[0] == 0
    assert "Not usable for tests" in out[1] and "idrac" in out[1]


_NVIDIA = card(driver="mlx5_core")
_PILLS = "t.all('#iface-table-wrap td[data-label=\"State\"] .pill').map(p => p.textContent)"


def test_cards_follow_a_dpdk_state_that_comes_later():
    """The health answer is often slower than the list of cards."""
    out = run_page(f"""
        const before = {_PILLS}; await t.advance(1000);
        return [before, t.text('#p-dpdk'), {_PILLS}];
    """, cards=[_NVIDIA], extra={
        "GET /api/admin/health": {"json": health(), "delay": 500}})
    assert out == [["Works with DPDK once it is set up"], "Ready",
                   ["Ready for DPDK"]]


def test_cards_follow_a_dpdk_state_that_changes():
    out = run_page(f"""
        const first = {_PILLS};
        t.routes['GET /api/admin/health'].json.dpdk.ready = true;
        await t.advance(30000);
        return [first, {_PILLS}];
    """, cards=[_NVIDIA], health_answer=health(dpdk={"ready": False}))
    assert out == [["Works with DPDK once it is set up"], ["Ready for DPDK"]]


def test_containers_follow_a_docker_state_that_comes_later():
    """Docker down gives an empty list, which was called "none" for good when
    the list came before the health answer."""
    out = run_page("""
        await t.advance(1000);
        return [t.text('#containers-count'), t.text('#containers-table-wrap')];
    """, extra={"GET /api/admin/health": {"delay": 500, "json": health(
        engine={"docker_ok": False})}})
    assert out == ["not known, Docker does not answer",
                   "Docker does not answer, so the containers are not known."]


_SLOT = "0000:3b:00.1"
_KEPT = {"name": "ens2f1", "kernel_driver": "i40e"}


@pytest.mark.parametrize("name, driver, kept, sent", [
    # A give-back that failed half way: no name and no driver any more.
    ("", "unknown", _KEPT, _KEPT),
    (f"{_SLOT} (no interface)", "i40e", _KEPT, _KEPT),
    ("ens2f1", "i40e", None, _KEPT),
    # Too little is known, so what the server has must stay as it is.
    ("", "unknown", None, None),
    ("", "i40e", None, None),
])
def test_binding_never_wipes_what_the_card_was_called(name, driver, kept,
                                                      sent):
    out = run_page("""
        await t.click('button[data-act="bind"]'); await t.click('#ask-ok');
        return [t.posts('/api/admin/bind_history').map(c => c.body), t.posts('/api/dpdk/bind').length];
    """, cards=[card(name, _SLOT, driver)], extra={
        "GET /api/admin/bind_history": {"json": {
            "history": {_SLOT: kept} if kept else {}}},
        "POST /api/dpdk/bind": {"json": {"success": True}}})
    assert out == [[dict(sent, pci=_SLOT)] if sent else [], 1]


def test_give_back_names_only_cards_on_the_same_driver():
    """tg3 is Broadcom too, but another driver: that card is not affected."""
    out = run_page("""
        await t.click('button[data-act="unbind"]'); return t.question();
    """, cards=[card("", _SLOT, "vfio-pci"), MGMT, card("ens3f0")], extra={
        "GET /api/admin/bind_history": {"json": {"history": {
            _SLOT: {"name": "ens2f1", "kernel_driver": "bnxt_en"}}}}})
    assert "Give ens2f1 back to Linux?" in out
    assert "ens3f0" in out and "eno1" not in out


# ---- Device containers ----

def _containers(states, devices):
    return run_page("""
        return [t.all('#containers-table-wrap .pill.warn').map(p => p.textContent), t.text('#engine-rows')];
    """, devices=devices, containers=[
        {"name": f"ostg-frr-{i}", "device_id": str(i), "status": s,
         "has_db_row": False} for i, s in enumerate(states)])


def test_only_a_stopped_container_is_called_safe_to_remove():
    other = [{"device_id": "x", "device_name": "x", "status": "Running"}]
    pills, engine = _containers(["running", "exited", "restarting"], other)
    assert pills == ["No matching device found", "Left over, safe to remove",
                     "No matching device found"]
    assert "1 left over" in engine


@pytest.mark.parametrize("devices", [0, 1000])
def test_no_container_is_safe_to_remove_without_the_whole_list(devices):
    """A damaged database gives an empty list, and the list ends at 1,000.
    Then containers of devices that exist look left over."""
    pills, engine = _containers(["running", "exited", "paused"], [
        {"device_id": f"x{i}", "status": "Running"} for i in range(devices)])
    assert pills == ["No matching device found"] * 3
    assert "left over" not in engine


# ---- Refusals: the code decides, not the words ----

def _refusal(code, text="No.", status=409, **more):
    return {"status": status, "json": {
        "ok": False, "success": False, "error": text, "code": code,
        "can_force": True, "type_to_confirm": "", **more}}


def test_management_refusal_asks_for_the_card_name():
    out = run_page(act("ens2f0", "bind") + """
        await t.click('#ask-ok');
        const q = t.question(), off = t.$('#ask-ok').disabled;
        await t.type('#ask-input', 'eno1'); await t.clickAgain();
        return {q, off, last: t.posts('/api/dpdk/bind').pop().body};
    """, cards=[card()], extra={"POST /api/dpdk/bind": [
        _refusal("MANAGEMENT_CARD", "eno1 is the management card.",
                 type_to_confirm="eno1"), {"json": {"success": True}}]})
    assert "eno1 is the management card." in out["q"]
    assert out["off"] is True
    assert out["last"]["force"] is True and out["last"]["confirm"] == "eno1"


@pytest.mark.parametrize("code", ["BIND_UNSAFE", "BUSY", "NO_DPDK_DRIVER",
                                  "SOMETHING_NEW"])
def test_refusal_is_asked_with_the_server_text(code):
    """The text can name a second danger, so it is always shown in full."""
    text = "First danger. Second danger."
    out = run_page(act("ens2f0", "bind") + """
        await t.click('#ask-ok'); const q = t.question();
        await t.click('#ask-cancel');
        return [q, t.posts('/api/dpdk/bind').length, t.toasts().pop()];
    """, cards=[card()], extra={"POST /api/dpdk/bind": _refusal(code, text)})
    assert text in out[0]
    assert out[1] == 1 and out[2] == "Nothing was changed."


def test_no_question_when_force_is_not_possible():
    out = run_page(act("ens2f0", "bind") + """
        await t.click('#ask-ok'); return [t.question(), t.toasts().pop()];
    """, cards=[card()], extra={"POST /api/dpdk/bind": _refusal(
        "BUSY", "The RDMA install is running.", can_force=False)})
    assert out[0] == "" and "The RDMA install is running." in out[1]


def test_a_double_click_does_not_answer_the_next_question():
    """The refusal opens a second question with its button at the same place."""
    out = run_page(act("ens2f0", "bind") + """
        const ok = t.$('#ask-ok'), press = async (detail) => { ok.click({detail}); await t.settle(); };
        await press(1); await press(2); await press(1);     // the third one comes too early
        const early = t.posts('/api/dpdk/bind').length;
        await t.advance(700); await press(2);
        const twice = t.posts('/api/dpdk/bind').length, q = t.question();
        await press(1);
        return {early, twice, q, sent: t.posts('/api/dpdk/bind').map(c => !!c.body.force)};
    """, cards=[card()], extra={"POST /api/dpdk/bind": [
        _refusal("BIND_UNSAFE", "Careful."), {"json": {"success": True}}]})
    assert (out["early"], out["twice"]) == (1, 1) and "Careful." in out["q"]
    assert out["sent"] == [False, True]


def test_the_pause_does_not_allow_an_answer_without_the_name():
    out = run_page(act("ens2f0", "bind") + """
        await t.click('#ask-ok'); const ok = t.$('#ask-ok'), seen = [];
        await t.type('#ask-input', 'eno1'); seen.push(ok.disabled);
        await t.advance(700); seen.push(ok.disabled);
        await t.type('#ask-input', 'eno'); seen.push(ok.disabled);
        return seen;
    """, cards=[card()], extra={"POST /api/dpdk/bind": _refusal(
        "MANAGEMENT_CARD", type_to_confirm="eno1")})
    assert out == [True, False, True]


@pytest.mark.parametrize("path, action, code, driver", [
    ("bind", "bind", "BIND_UNSAFE", "bnxt_en"),
    ("unbind", "unbind", "STREAMS_RUNNING", "vfio-pci")])
def test_a_left_over_program_is_shown_before_anything_is_forced(path, action, code, driver):
    """The page has no list with this program, so nobody has agreed to it."""
    text = "1 traffic program of an earlier stream still uses ens2f0. sudo kill -9 4242"
    out = run_page(act("ens2f0", action) + f"""
        await t.click('#ask-ok');
        const q = t.question(), sent = t.posts('/api/dpdk/{path}').length, ok = t.text('#ask-ok');
        await t.clickAgain();
        return [q, sent, ok, t.posts('/api/dpdk/{path}').pop().body.force];
    """, cards=[card(driver=driver, status="bound" if driver == "vfio-pci" else "unbound")],
        extra={f"POST /api/dpdk/{path}": [
            _refusal(code, text, streams=0, leftover_processes=[4242]),
            {"json": {"success": True}}]})
    assert "4242" in out[0] and out[1] == 1
    assert out[2] == "Do it anyway", "force does not end that program"
    assert out[3] is True


def test_same_refusal_twice_is_a_no():
    """A server that keeps refusing must not lead to endless questions."""
    out = run_page(act("ens2f0", "bind") + """
        await t.click('#ask-ok'); await t.clickAgain();
        return [t.question(), t.posts('/api/dpdk/bind').length, t.toasts().pop()];
    """, cards=[card()], extra={"POST /api/dpdk/bind": _refusal("X", "No!")})
    assert out == ["", 2, "No!Close"]


@pytest.mark.parametrize("counted, second_question", [(1, False), (3, True)])
def test_restart_asks_again_only_when_more_would_stop(counted, second_question):
    out = run_page("""
        await t.click('#btn-restart-server'); const q = t.question();
        await t.click('#ask-ok');
        return {q, again: t.question() !== '', sent: t.posts('/api/system/restart_service').length};
    """, streams=[stream("web"), stream("old", status="Stopped")],
        devices=[{"device_id": "a", "status": "Running"},
                 {"device_id": "b", "status": "Stopped"}],
        extra={"POST /api/system/restart_service": [
            _refusal("STREAMS_RUNNING", streams=counted),
            {"json": {"ok": True}}]})
    assert "This stops 1 running stream (web)" in out["q"]
    assert "1 running device" in out["q"]
    assert out["again"] is second_question
    assert out["sent"] == (1 if second_question else 2)


def test_restart_question_admits_that_it_does_not_know():
    out = run_page("""
        await t.click('#btn-restart-server'); return t.question();
    """, extra={"GET /api/streams/stats": {"status": 500, "json": {}}})
    assert "could not say whether traffic is running" in out


# ---- Install logs ----

_RUNNING = {"json": {"running": True, "tail": "x\n" * 50, "log_size": 100}}


def _dpdk_log(test):
    return run_page(test, health_answer=health(install_running=True), extra={
        "GET /api/admin/install_dpdk/log": _RUNNING})


_MORE = """
    t.routes['GET /api/admin/install_dpdk/log'].json = {running: true, tail: 'y\\n'.repeat(50), log_size: 200};
    await t.advance(2000);
    const log = t.$('#log');
"""


def test_log_follows_new_lines():
    """The place has to be read before the text is added; after it, the end
    has moved away and the log stopped following."""
    out = _dpdk_log("t.$('#log').scrollTop = 1e6 && t.$('#log').scrollHeight - 100;"
                    + _MORE + "return [log.scrollTop, log.scrollHeight];")
    assert out[0] == out[1] == 1010


def test_log_stays_where_the_reader_is():
    out = _dpdk_log("t.$('#log').scrollTop = 120;" + _MORE
                    + "return [log.scrollTop, log.textContent.includes('y')];")
    assert out == [120, True]


def test_log_box_can_stop_following():
    out = _dpdk_log("""
        await t.click('#log-autoscroll'); const at = t.$('#log').scrollTop;
    """ + _MORE + "return log.scrollTop === at;")
    assert out is True


def test_log_asks_only_for_what_is_new():
    out = _dpdk_log("""
        await t.advance(2000);
        return t.calls.map(c => c.path).filter(p => p.includes('install_dpdk/log'));
    """)
    assert [p.split("offset=")[1] for p in out] == ["0", "100"]


def test_log_that_only_has_its_end_is_joined_without_doubles():
    """RDMA and upgrade logs come as "the last 64 KB". Earlier lines stay."""
    out = run_page("""
        const line = (a, b) => Array.from({length: b - a}, (_, i) => 'line ' + (a + i)).join('\\n');
        const all = joinLog(line(0, 400), line(200, 500));
        return [all === line(0, 500), joinLog('old', 'a new log')];
    """)
    assert out == [True, "a new log"]


def test_lost_connection_does_not_end_the_log():
    out = _dpdk_log("""
        const r = 'GET /api/admin/install_dpdk/log', good = t.routes[r];
        t.routes[r] = 'down'; await t.advance(20000);
        const during = t.text('#install-status');
        t.routes[r] = good; await t.advance(2000);
        return [during, t.text('#install-status')];
    """)
    assert out[0] == "The server does not answer. Trying again…"
    assert out[1].startswith("DPDK install is running.")


def _rdma_run(name, result):
    """A log of install_rdma.sh: every run starts and ends the same way."""
    return {"json": {
        "running": False, "return_code": 0,
        "log_path": f"/tmp/netgen_install_rdma_{name}.log",
        "log": "Netgen RDMA install\n" + f"{result}\n" * 40
               + "This closing text is the same in every run.\n" * 60}}


def test_log_of_an_earlier_run_is_not_shown_as_the_last_one():
    out = run_page("""
        const rdma = t.all('.log-tab').find(b => b.dataset.source === 'rdma'), seen = [];
        for (let i = 0; i < 2; i++) { await t.click(rdma); seen.push(t.$('#log').textContent); }
        return seen;
    """, extra={"GET /api/admin/install_rdma/log": [
        _rdma_run("one", "FAILED"), _rdma_run("two", "all good")]})
    assert "FAILED" in out[0] and "all good" not in out[0]
    assert "all good" in out[1] and "FAILED" not in out[1]


@pytest.mark.parametrize("running", [True, False])
def test_log_starts_again_when_another_run_took_over(running):
    """It writes to another file, so "what is new" starts in the middle."""
    out = _dpdk_log(r"""
        const r = 'GET /api/admin/install_dpdk/log';
        t.routes[r].json = {running: true, log_path: '/tmp/a', tail: 'a\n', log_size: 102};
        await t.advance(2000);
        t.routes[r].json = {running: RUNNING, return_code: 0, log_path: '/tmp/b', log: 'start and middle', tail: 'middle', log_size: 500};
        await t.advance(4000);
        return t.$('#log').textContent;
    """.replace("RUNNING", json.dumps(running)))
    assert out == "start and middle"


def _installer_output(script_name):
    """Lines as the installer writes them, by its own functions."""
    text = (REPO / "resources/dpdk" / script_name).read_text()
    parts = re.findall(r"^\s*[A-Z]+='\\033.*$", text, re.M) + re.findall(
        r"^log_(?:info|warning)\(\)\s*\{.*?\}$", text, re.M | re.S)
    out = subprocess.run(
        ["bash", "-c", "\n".join(parts) + "\nlog_info one && log_warning two"],
        capture_output=True, text=True, check=True).stdout
    assert out.count("\x1b[") == 4, "the colours or functions have moved"
    return out


@pytest.mark.parametrize("script_name",
                         ["install_dpdk.sh", "install_rdma.sh"])
def test_log_has_no_colour_codes(script_name):
    written = _installer_output(script_name)
    plain = re.sub(r"\x1b\[[0-9;]*m", "", written)
    out = run_page("""
        await t.click(t.all('.log-tab').find(b => b.dataset.source === 'rdma'));
        return t.$('#log').textContent;
    """, extra={"GET /api/admin/install_rdma/log": {
        "json": {"running": False, "log": written}}})
    assert out == plain
    # The DPDK log comes in pieces, cut anywhere, also inside a code.
    pieces = [written[i:i + 3] for i in range(0, len(written), 3)]
    out = run_page("""
        await t.advance(2000 * 80); return t.$('#log').textContent;
    """, health_answer=health(install_running=True), extra={
        "GET /api/admin/install_dpdk/log": [
            {"json": {"running": True, "tail": p, "log_size": 3 * (i + 1)}}
            for i, p in enumerate(pieces)]})
    assert out == plain


# ---- A server that is stuck: it neither answers nor refuses ----

_STUCK = "for (const k of Object.keys(t.routes)) t.routes[k] = 'hang';"
_STATE = """({line: t.text('#status-line'), color: t.$('#card-status').className.trim(),
    banner: t.$('#banner-conn-lost').hidden ? '' : t.text('#banner-conn-lost')})"""


def test_stuck_server_is_not_shown_as_ready():
    out = run_page(f"""
        const good = Object.assign({{}}, t.routes);
        {_STUCK} await t.advance(75000); const stuck = {_STATE};
        Object.assign(t.routes, good); await t.advance(35000);
        return [stuck, {_STATE}];
    """)
    assert not out[0]["line"].startswith("Ready")
    assert out[0]["color"] == "card wide"
    assert "The server does not answer. Last answer" in out[0]["banner"]
    assert out[1] == {"line": "Ready", "color": "card wide ok", "banner": ""}


def test_stuck_server_does_not_collect_requests():
    """A browser opens only a few connections to one server."""
    out = run_page(f"""
        let open = 0, most = 0; const real = fetch;
        fetch = (...a) => {{ most = Math.max(most, ++open); return real(...a).finally(() => {{ open--; }}); }};
        {_STUCK} await t.advance(300000); return most;
    """)
    assert 1 <= out <= 2


def test_restart_ends_when_the_server_gets_stuck():
    out = run_page(f"""
        await t.click('#btn-restart-server'); await t.click('#ask-ok');
        {_STUCK} await t.advance(130000);
        return [t.toasts().join(), t.$('#btn-restart-server').disabled, {_STATE}.banner];
    """, extra={"POST /api/system/restart_service": {"json": {"ok": True}}})
    assert "The server did not come back" in out[0]
    assert out[1] is False and out[2]


def test_log_of_a_stuck_server_says_so():
    out = _dpdk_log(f"""
        {_STUCK} await t.advance(40000); const first = t.text('#install-status');
        await t.advance(120000); return [first, t.text('#install-status')];
    """)
    assert out[0] == "The server does not answer. Trying again…"
    assert out[1].startswith("The server has not answered for")


def test_change_without_an_answer_is_not_known():
    """The command can have worked, so the page must not call it failed."""
    out = run_page(act("ens2f0", "down") + f"""
        {_STUCK} await t.click('#ask-ok'); await t.advance(70000);
        return [t.all('.toast.bad').map(x => x.textContent), t.$('button[data-key="ens2f0:down"]').disabled];
    """, cards=[card()], extra={"POST /api/admin/iface/ens2f0/down": "hang"})
    assert any("not known whether this was done" in x for x in out[0])
    assert out[1] is False


@pytest.mark.parametrize("answer", ["hang", "down"])
def test_install_that_got_no_answer_does_not_say_starting(answer):
    out = run_page("""
        await t.click('#btn-install-dpdk'); await t.click('#ask-ok');
        await t.advance(70000);
        return [note.dpdk, t.all('.toast.bad').length];
    """, extra={"POST /api/admin/install_dpdk": answer})
    assert "Starting" not in out[0] and "answer" in out[0]
    assert out[1] == 1


@pytest.mark.parametrize("path, press, place", [
    ("containers/remove", "await t.click('.container-select');"
     " await t.click('#btn-remove-containers');", "#containers-remove-result"),
    ("deps/install", "await t.click('.btn-dep-install');", "#deps-install-log"),
    ("install_dpdk", "await t.click('#btn-install-dpdk');", None),
])
def test_work_that_the_login_stopped_does_not_seem_to_go_on(path, press, place):
    seen = f"t.text('{place}')" if place else "note.dpdk"
    out = run_page(f"""
        {press} await t.click('#ask-ok');
        return [{seen}, t.$('#signin').hidden];
    """, containers=[{"name": "ostg-frr-a", "status": "running", "device_id": "a"}], extra={
        "GET /api/admin/deps": {"json": {"packages": [
            {"name": "lldpd", "criticality": "optional", "installed": False}]}},
        f"POST /api/admin/{path}": {"status": 401, "json": {"error": "no"}}})
    assert "…" not in out[0] and "Sign in first." in out[0], out
    assert out[1] is False


def test_slow_work_on_the_server_is_not_cut_off():
    """Installing a package can take three minutes."""
    out = run_page("""
        await t.click('.btn-dep-install'); await t.click('#ask-ok');
        await t.advance(175000); return t.text('#deps-install-log');
    """, extra={
        "GET /api/admin/deps": {"json": {"packages": [
            {"name": "lldpd", "criticality": "optional",
             "installed": False}]}},
        "POST /api/admin/deps/install": {"delay": 170000,
                                         "json": {"success": True}}})
    assert "lldpd is installed." in out


def test_answer_that_breaks_off_is_no_answer():
    out = run_page(f"""
        t.routes['GET /api/admin/health'] = {{broken: true}};
        await t.advance(30000); return {_STATE};
    """)
    assert not out["line"].startswith("Ready") and out["banner"]


def test_reboot_needed_after_dpdk_is_a_success():
    """install_dpdk.sh ends with 75 when it worked but needs a reboot."""
    out = _dpdk_log("""
        t.routes['GET /api/admin/install_dpdk/log'].json = {running: false, return_code: 75, tail: '', log_size: 100};
        t.routes['GET /api/admin/health'].json.install_running = false;
        await t.advance(2000);
        return [t.text('#install-status'), t.all('.toast.bad').length, t.$('#banner-inflight').hidden];
    """)
    assert out == ["DPDK install finished. The server needs a reboot before "
                   "DPDK works.", 0, True]


@pytest.mark.parametrize("code, line, says", [
    (0, "DPDK-RESULT ok reason=", "DPDK install finished."),
    (0, "DPDK-RESULT ok reason=DPDK can't use the NVIDIA card yet.",
     "DPDK install finished. DPDK can't use the NVIDIA card yet."),
    (3, "DPDK-RESULT no-internet reason=This server has no internet access.",
     "DPDK install failed. This server has no internet access."),
    (137, "", "DPDK install failed. The reason is at the end of the log."),
])
def test_end_of_a_dpdk_install_gives_the_reason_of_the_installer(
        code, line, says):
    answer = {"running": False, "return_code": code, "success": code == 0,
              "tail": f"Step 10\n{line}\n", "log_size": 200}
    out = _dpdk_log(f"""
        t.routes['GET /api/admin/install_dpdk/log'].json = {json.dumps(answer)};
        t.routes['GET /api/admin/health'].json.install_running = false;
        await t.advance(2000); return t.text('#install-status');
    """)
    assert out == says


# ---- Upgrade ----

_OLD, _NEW = "1.2.3", "1.3.0"


@pytest.mark.parametrize("seen, state", [
    (dict(code=0, expected=_NEW, running=_NEW, installed=_NEW), "ok"),
    # The server that restarted does not know the job any more.
    (dict(code=None, expected=_NEW, running=_NEW, installed=_NEW), "ok"),
    (dict(code=0, expected=_NEW, running=_OLD, installed=_NEW), "wait"),
    (dict(code=0, expected=_NEW, running=_OLD, installed=_OLD), "wait"),
    (dict(code=0, expected=_OLD, before=_OLD, running=_OLD, installed=_OLD,
          restarted=False), "wait"),
    (dict(code=0, expected=_OLD, before=_OLD, running=_OLD, installed=_OLD,
          restarted=True), "ok"),
    (dict(code=1, expected=_NEW, running=_OLD, installed=_OLD), "failed"),
    (dict(code=None, expected=_NEW, running=_OLD, installed=_OLD), "failed"),
])
def test_upgrade_is_judged_by_the_running_version(seen, state):
    assert run_page(f"return upgradeVerdict({json.dumps(seen)}).state") == state


def test_upgrade_gives_the_reason_of_the_upgrade():
    out = run_page(f"""
        const seen = {{expected: '{_NEW}', before: '{_OLD}', installed: '{_NEW}', running: '{_NEW}'}};
        return [upgradeVerdict({{...seen, code: 1, running: '{_OLD}', reason: 'No space left.'}}).text,
                upgradeVerdict({{...seen, code: 0, reason: 'DPDK was not updated.'}}).text,
                upgradeVerdict({{...seen, code: 0, reason: ''}}).text];
    """)
    assert out == ["The upgrade failed. No space left.",
                   f"Upgraded to {_NEW}. But: DPDK was not updated.", f"Upgraded to {_NEW}."]


def test_a_release_candidate_comes_before_its_release():
    out = run_page("""
        const c = (a, b) => Math.sign(compareVersions(a, b));
        return [c('1.2.3rc1', '1.2.3'), c('1.2.3', '1.2.3rc1'), c('1.2.4rc1', '1.2.3'), c('1.2.10', '1.2.9'), c('1.2', '1.2.0')];
    """)
    assert out == [-1, 1, 1, 1, 0]


def test_a_locked_package_is_not_sent_to_the_server():
    out = run_page("""
        t.$('#upgrade-wheel-file').files = [{name: 'ostg_trafficgen-1.3.0-py3-none-any.whl.locked', size: 9}];
        await t.click('#btn-upgrade-wheel');
        return [t.toasts().length, t.all('.toast.bad').map(x => x.textContent).join(' ')];
    """)
    assert out[0] == 1 and "only the netgen client can open it" in out[1], out


def test_upgrade_that_loses_the_connection_is_no_failure():
    """The server restarts at the end. Calling that a failure was wrong."""
    out = run_page("""
        t.$('#upgrade-wheel-file').files = [{name: 'ostg_trafficgen-1.3.0-py3-none-any.whl', size: 9}];
        await t.click('#btn-upgrade-wheel'); await t.click('#ask-ok');
        for (const r of ['GET /api/admin/upgrade_wheel/log', 'GET /api/health', 'GET /api/admin/health']) t.routes[r] = 'down';
        await t.advance(30000);
        const during = [t.text('#upgrade-state'), t.toasts().length, t.text('#banner-conn-lost')];
        t.routes['GET /api/admin/upgrade_wheel/log'] = {json: {running: false, log: '', log_path: null}};
        t.routes['GET /api/health'] = {json: {netgen_version: '1.3.0', running_version: '1.3.0'}};
        await t.advance(2000);
        return {during, end: t.text('#upgrade-state'), bad: t.all('.toast.bad').length, kept: t.storage['netgen.upgrade'] || ''};
    """, extra={"POST /api/admin/upgrade_wheel": {"json": {"ok": True}},
                "GET /api/admin/upgrade_wheel/log": {
                    "json": {"running": True, "log": "pip"}}})
    assert out["during"][:2] == ["The server is restarting…", 0]
    assert "This page reconnects by itself." in out["during"][2]
    assert out["end"] == "Upgraded to 1.3.0."
    assert out["bad"] == 0 and out["kept"] == ""


def test_upgrade_goes_on_after_a_reload():
    out = run_page("return t.text('#upgrade-state')", setup="""
        t.storage['netgen.upgrade'] = JSON.stringify({expected: '1.3.0', before: '1.2.3', at: Date.now()});
    """, extra={"GET /api/admin/upgrade_wheel/log": {
        "json": {"running": True, "log": "pip"}}})
    assert out == "Upgrade is running."


# ---- Login ----

TOKEN = "secret-1"


def _with_login(**extra):
    answers = {k: dict(v, token=TOKEN) for k, v in routes().items()
               if k != "GET /api/health"}
    answers.update({k: dict(v, token=TOKEN) for k, v in extra.items()})
    return answers


_SIGN_IN = f"await t.type('#signin-token', '{TOKEN}'); await t.click('#btn-sign-in');"


def test_sign_in_box_instead_of_an_empty_page():
    out = run_page("""
        const first = [t.$('#signin').hidden, t.$('#content').hidden, document.activeElement.getAttribute('id')];
        await t.type('#signin-token', 'wrong'); await t.click('#btn-sign-in');
        const wrong = t.text('#signin-error');
    """ + _SIGN_IN + """
        return {first, wrong, after: [t.$('#signin').hidden, t.$('#content').hidden, t.text('#hostname')],
                kept: t.storage, field: t.$('#signin-token').value};
    """, extra=_with_login())
    assert out["first"] == [False, True, "signin-token"]
    assert "did not accept" in out["wrong"]
    assert out["after"] == [True, False, "srv"]
    assert out["kept"] == {"netgen.token": TOKEN} and out["field"] == ""


def test_token_goes_with_every_call_downloads_included():
    out = run_page(_SIGN_IN + """
        const from = t.calls.length;
        await t.click('#btn-refresh'); await t.click('#btn-diag-bundle'); await t.click('#btn-export-report');
        await t.click('#btn-lldp-raw'); await t.click('#btn-cache-flush');
        for (const s of ['#card-journal', '#card-actions', '#card-accelerators']) await t.open(s);
        await t.click('#btn-restart-server');
        const calls = t.calls.slice(from).filter(c => c.path !== '/api/health');
        return {n: calls.length, without: calls.filter(c => c.headers.Authorization !== 'Bearer secret-1').map(c => c.path)};
    """, extra=_with_login(**{
        "GET /api/admin/diag_bundle": {}, "GET /api/admin/report.html": {},
        "POST /api/admin/caches/flush": {"json": {"ok": True}}}))
    assert out["n"] > 12 and out["without"] == []


def test_token_is_kept_for_this_tab_only():
    js = script()
    assert "localStorage" not in js and "document.cookie" not in js
    out = run_page(_SIGN_IN + """
        await t.click('#btn-sign-out'); return [t.storage, t.$('#content').hidden];
    """, extra=_with_login())
    assert out == [{}, True]


def test_note_when_no_login_is_set():
    show = "return [t.$('#banner-no-login').hidden, t.text('#banner-no-login')];"
    out = run_page(show)
    assert out == [False, "No login is set. Anyone on this network can "
                          "change this server."]
    assert run_page(show, health_answer=health(auth_required=True))[0] is True
    # Nobody said that there is no login, so the page does not claim it.
    assert run_page(show, health_answer=health(auth_required=None), extra={
        "GET /api/health": {"json": {"status": "ok"}}})[0] is True


def test_login_that_may_only_look_is_told_so():
    out = run_page("""
        await t.click('#btn-load-modules'); return t.toasts().join();
    """, cards=[card()], health_answer=health(
        vfio={"vfio_loaded": False, "vfio_pci_loaded": False}), extra={
        "POST /api/dpdk/load_modules": {"status": 403, "json": {
            "code": "insufficient_role", "error": "Your login may not do this. It needs the role 'admin'."}}})
    assert "may only look" in out and "requires" not in out


# ---- Text from outside, words, and access ----

def _poison(value):
    """The same answer with markup in every text."""
    if isinstance(value, dict):
        return {k: _poison(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_poison(v) for v in value]
    return value + HOSTILE if isinstance(value, str) else value


def test_no_answer_can_put_markup_into_the_page():
    row = card(vendor=HOSTILE, card_model=HOSTILE, management_reason=HOSTILE,
               lldp_neighbor={"sys_name": HOSTILE, "port_id": HOSTILE},
               drvinfo={"fw_version": HOSTILE}, link=HOSTILE)
    answer = _poison(health(
        issues=["x"], reboot_reasons=["x"],
        disk={"mounts": [{"mountpoint": "/", "device": "d", "fstype": "f",
                          "total_mb": 9, "free_mb": 5, "used_pct": "5"}],
              "block_devices": [{"name": "n", "type": "t", "size_bytes": 1,
                                 "model": "m", "serial": "s",
                                 "fstype": "f", "mountpoint": "p"}]}))
    answer["reboot_needed"] = True
    answer["problems"] = [{"level": HOSTILE, "text": HOSTILE, "card": HOSTILE},
                          {"level": "bad", "text": HOSTILE, "card": "nics"}]
    answer["last_install"] = {"kind": HOSTILE, "text": HOSTILE, "ok": False,
                              "ended": HOSTILE, "log_path": HOSTILE}
    detail = {"drvinfo": {"driver": HOSTILE, "version": HOSTILE},
              "sections": {"link": {"stdout": HOSTILE, "error": HOSTILE}}}
    out = run_page("""
        await t.click('#btn-ignore-busy');
        for (const s of ['#card-journal', '#card-actions', '#card-accelerators']) await t.open(s);
        for (const b of t.all('button[data-act="details"]')) await t.click(b);
        await t.click('#container-select-all'); await t.click('#btn-remove-containers');
        const asked = t.question(); await t.click('#ask-cancel');
        await t.click('button[data-key="ens2f0:ips"]'); await t.click('button[data-cidr]');
        toast('%s', true);
        return {found: document.querySelectorAll('img').length, asked, warnings: t.warnings,
                shown: document.body.textContent.split('onerror=').length};
    """ % HOSTILE, health_answer=answer,
        cards=[row, card(HOSTILE, "0000:3b:00.1"), card(HOSTILE, HOSTILE)],
        streams=[stream(HOSTILE, interface=HOSTILE)],
        ips={"ens2f0": {"ipv4": [HOSTILE + "/24"], "ipv6": []}},
        containers=[{"name": HOSTILE, "device_id": "a", "status": HOSTILE,
                     "image": HOSTILE, "vrf": HOSTILE, "interface": HOSTILE,
                     "has_db_row": True}],
        extra={
            "GET /api/admin/deps": {"json": {"packages": [
                {"name": HOSTILE, "purpose": HOSTILE, "criticality": HOSTILE,
                 "version": HOSTILE, "installed": False}]}},
            "GET /api/admin/journal": {"json": {"lines": [HOSTILE]}},
            "GET /api/admin/actions": {"json": {"actions": [
                {"time": HOSTILE, "action": HOSTILE, "target": HOSTILE,
                 "caller": HOSTILE, "forced": True}]}},
            "GET /api/dpdk/accelerators": {"json": {
                "accelerators": [{"pci": HOSTILE, "driver": HOSTILE,
                                  "vendor": HOSTILE, "label": HOSTILE}],
                "counts_by_label": {HOSTILE: 1}}},
            "GET /api/admin/iface/ens2f0/details": {"json": detail}})
    assert out["found"] == 0 and out["warnings"] == []
    assert HOSTILE in out["asked"]
    assert out["shown"] > 40


def test_page_has_no_internal_version_tags():
    html = page()
    assert not re.search(r"v?0\.5\.\d+", html)
    assert "audit" not in html.lower()


def test_script_only_uses_ids_that_are_on_the_page():
    ids = set(re.findall(r'id="([\w-]+)"', page()))
    used = set(re.findall(r"\$\('([\w-]+)'\)", script()))
    assert len(used) > 60 and used <= ids, used - ids


def test_every_field_and_button_has_a_name():
    out = run_page("""
        const labels = new Set(t.all('label').map(l => l.getAttribute('for')));
        const named = (e) => e.textContent.trim() || e.getAttribute('aria-label') || labels.has(e.getAttribute('id')) || e.closest('label');
        return t.all('button').concat(t.all('input'), t.all('select')).filter(e => !named(e)).map(e => e.getAttribute('id') || e.className);
    """, cards=[card()], containers=[{"name": "c", "status": "running",
                                      "has_db_row": True}])
    assert out == []


def test_recent_changes_do_not_claim_that_a_refused_one_was_made():
    out = run_page("""
        await t.open('#card-actions'); return t.all('#actions-wrap tbody tr').map(r => r.textContent.replace(/\\s+/g, ' '));
    """, extra={"GET /api/admin/actions": {"json": {"actions": [
        {"time": "2026-12-24T09:00:00Z", "action": "iface_down", "rc": "refused",
         "target": "eno1", "caller": "10.0.0.9", "forced": False},
        {"time": "2026-12-24T08:00:00Z", "action": "bind", "rc": "ok",
         "target": "ens2f0", "caller": "10.0.0.9", "forced": True}]}}})
    assert out == ["24 Dec 09:00 UTCTurn off card Refused eno110.0.0.9",
                   "24 Dec 08:00 UTCBind to DPDK Forced ens2f010.0.0.9"]


def test_missing_tool_is_named_and_can_be_installed():
    out = run_page("""
        const first = t.text('#deps-summary');
        await t.click('.btn-dep-install'); await t.click('#ask-ok');
        return [first, t.posts('/api/admin/deps/install')[0].body, t.text('#deps-install-log')];
    """, extra={
        "GET /api/admin/deps": {"json": {"packages": [
            {"name": "lldpd", "purpose": "x", "criticality": "recommended",
             "installed": False}]}},
        "POST /api/admin/deps/install": {"json": {
            "success": False, "stderr": "E: no route to host"}}})
    assert out[0] == "1 missing: lldpd"
    assert out[1] == {"name": "lldpd"}
    assert "Could not install lldpd." in out[2]
    assert "E: no route to host" in out[2]


def test_a_failed_install_is_not_called_present():
    """"Could not install dnsmasq" below a table that said "Present"."""
    out = run_page("""
        const row = t.text('#deps-table-wrap tbody tr');
        await t.click('.btn-dep-install'); await t.click('#ask-ok');
        return [row, t.text('#deps-install-log')];
    """, extra={
        "GET /api/admin/deps": {"json": {"packages": [
            {"name": "dnsmasq", "purpose": "x", "criticality": "optional",
             "installed": False, "unfinished": True, "install": "package",
             "note": "Its install stopped half way."}]}},
        "POST /api/admin/deps/install": {"json": {
            "success": False, "error": "dnsmasq-base could not be set up: no.",
            "stdout": "Setting up dnsmasq-base"}}})
    assert "Not finished" in out[0] and "Present" not in out[0]
    assert "Missing" not in out[0] and "Install" in out[0]
    assert "Could not install dnsmasq. dnsmasq-base could not be set up: no." \
        in out[1] and "Setting up dnsmasq-base" in out[1]


def test_support_files_are_not_called_safe_to_share():
    """The server takes login tokens out; addresses and names stay in."""
    text = run_page("return t.text('#support-card')")
    assert "Safe to share" not in text
    assert "Login tokens are taken out" in text and "only with support" in text


def test_a_bind_that_takes_more_than_the_page_said_asks_again():
    """The user agreed to stop one stream, not to lose a VLAN and a device."""
    refused = _refusal("BIND_UNSAFE", "1 stream is running on ens2f0. ens2f0 "
                       "is in use: VLAN vlan104.", streams=0, devices=1,
                       in_use=["VLAN vlan104"])
    out = run_page(act("ens2f0", "bind") + """
        await t.click('#ask-ok');
        const q = t.question(), sent = t.posts('/api/dpdk/bind').length;
        await t.clickAgain();
        return [q, sent, t.posts('/api/dpdk/bind').pop().body.force, t.toasts().pop()];
    """, cards=[card()], extra={"POST /api/dpdk/bind": [
        refused, {"json": {"success": True, "warning": "ens2f1 is still with Linux."}}]})
    assert "vlan104" in out[0] and out[1:3] == [1, True]
    assert "ens2f1 is still with Linux." in out[3]


def test_give_back_names_what_is_not_set_up_again():
    out = run_page(act("ens2f0", "unbind") + """
        await t.click('#ask-ok'); return t.toasts().pop();
    """, cards=[card(driver="vfio-pci", status="bound")], extra={
        "POST /api/dpdk/unbind": {"json": {
            "success": True, "had": ["address 10.5.0.5/24"]}}})
    assert "is back with Linux. Not set up again: address 10.5.0.5/24." in out


def test_all_pages_can_be_given_back_on_the_page():
    out = run_page("""
        await t.type('#hp-pages', ''); await t.click('#btn-config-hp');
        const none = t.question();
        await t.type('#hp-pages', '0'); await t.click('#btn-config-hp');
        const q = t.question();
        await t.click('#ask-ok'); const again = t.question();
        await t.clickAgain();
        return [none, q, again, t.posts('/api/dpdk/hugepages').map(c => c.body), t.toasts().pop()];
    """, extra={"POST /api/dpdk/hugepages": [
        _refusal("FEWER_PAGES", "1,024 pages are set aside now, 9 in use."),
        {"json": {"success": True, "requested": 0, "actual_allocated": 0}}]})
    assert out[0] == "" and "Give all pages of 2 MB back?" in out[1]
    assert "9 in use" in out[2]
    assert out[3] == [{"num_pages": 0}, {"num_pages": 0, "force": True}]
    assert "The pages are given back." in out[4]
