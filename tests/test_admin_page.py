"""The admin page: what it shows, what it asks and what it sends.

The page's own script runs in node with answers given here (see
_admin_page.py). No server and no browser is needed.
"""
import json
import re

import pytest

from tests._admin_page import (
    card, health, page, routes, run_page, script, stream,
)

HOSTILE = "<img src=x onerror=a()>"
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
    assert "Main disk (/): 61 GB free of 436 GB, 14%" in out["list"][1]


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
            hugepages={"total": 0, "free": 0}, iommu={"enabled": False},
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
                             "restarting": True}}
    out = run_page("""
        return [t.text('#p-engine'), t.text('#engine-rows'), t.text('#containers-count')];
    """, health_answer=health(engine=engine))
    assert out[0] == "Not working"
    assert "no socket" in out[1]
    assert "Protocol imagenot known" in out[1]
    assert "Device containersnot known" in out[1]
    assert "Keeps restarting: 12 times" in out[1]
    assert out[2] == "not known, Docker does not answer"


def test_build_is_shown_with_the_version():
    assert run_page("return t.text('#subline')") == \
        "Port 5050, Version 1.2.3, build abcdef12, 23 Dec 09:12 UTC"


# ---- DPDK ----

def _dpdk(**changes):
    return run_page("""
        return [t.text('#p-dpdk'), t.all('#iface-table-wrap .pill').map(p => p.textContent)];
    """, cards=[card(driver="mlx5_core")], health_answer=health(**changes))


def test_dpdk_ready_only_when_it_is():
    assert _dpdk() == ["Ready", ["Ready for DPDK"]]
    assert _dpdk(dpdk={"ready": False}) == \
        ["Not finished", ["Works with DPDK once it is set up"]]


@pytest.mark.parametrize("missing", [
    {"dpdk": {"ready": None, "installed": False}},
    {"dpdk": {"ready": None}, "tx_worker": {"present": False}},
    {"dpdk": {"ready": None}, "hugepages": {"total": 0, "free": 0}},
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
        dpdk={"installed": False, "ready": False}, iommu={"enabled": False}))
    for text in ("10 to 20 minutes", "package sources", "1,024 memory pages",
                 "2 GB of 64 GB", "Turns on IOMMU", "vfio"):
        assert text in out[0]
    assert out[1] == 0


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


# ---- Refusals: the code decides, not the words ----

def _refusal(code, text="No.", status=409, **more):
    return {"status": status, "json": {
        "ok": False, "success": False, "error": text, "code": code,
        "can_force": True, "type_to_confirm": "", **more}}


def test_management_refusal_asks_for_the_card_name():
    out = run_page(act("ens2f0", "bind") + """
        await t.click('#ask-ok');
        const q = t.question(), off = t.$('#ask-ok').disabled;
        await t.type('#ask-input', 'eno1'); await t.click('#ask-ok');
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


def test_same_refusal_twice_is_a_no():
    """A server that keeps refusing must not lead to endless questions."""
    out = run_page(act("ens2f0", "bind") + """
        await t.click('#ask-ok'); await t.click('#ask-ok');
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
            "error": "insufficient role: this endpoint requires 'admin'"}}})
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


def test_support_files_are_not_called_safe_to_share():
    """The service settings are packed as they are, and a login token can be
    set there. Only the log is cleaned."""
    text = run_page("return t.text('#support-card')")
    assert "Safe to share" not in text
    assert "A login token can be in the settings" in text
