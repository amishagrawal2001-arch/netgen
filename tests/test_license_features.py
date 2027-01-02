"""DPDK and Netgen AI can be sold separately: a license names what it
includes. One that names nothing includes both, as all did before."""
import datetime as dt
import json
from unittest.mock import patch

import pytest

from tests.test_license_online import VALID, _resp, home  # noqa: F401 - a fixture
from tests.test_v05183_license import _mint_token, rsa_keypair  # noqa: F401 - a fixture
from utils import license as licenses
from utils import license_online as online

BOTH = ["dpdk", "ai"]


def included(lic):
    return [one for one in BOTH if lic.is_feature_licensed(one)]


@pytest.mark.parametrize("said, has", [
    (None, BOTH), (["dpdk"], ["dpdk"]), (["AI "], ["ai"]), (BOTH, BOTH), ([], []),
    (["rdma", "something new"], []), ("dpdk", BOTH)])
def test_a_license_key_includes_what_it_names(rsa_keypair, said, has):
    more = {} if said is None else {"features": said}
    lic = licenses.verify_jwt(_mint_token(rsa_keypair["priv_pem"], **more))
    assert lic.is_valid and included(lic) == has
    assert lic.is_feature_licensed("dpdk_blast") == ("dpdk" in has)
    assert lic.is_feature_licensed("rdma_blast") and lic.is_feature_licensed("rfc2544")


def test_a_license_that_just_ended_includes_what_it_did(rsa_keypair):
    ended = (dt.date.today() - dt.timedelta(days=2)).isoformat()
    lic = licenses._maybe_grace(licenses.verify_jwt(
        _mint_token(rsa_keypair["priv_pem"], end_date=ended, features=["ai"])))
    assert lic.in_grace_period() and included(lic) == ["ai"]


def test_without_a_valid_license_there_is_neither(rsa_keypair):
    ended = (dt.date.today() - dt.timedelta(days=200)).isoformat()
    old = licenses.verify_jwt(_mint_token(rsa_keypair["priv_pem"], end_date=ended, features=BOTH))
    for lic in (licenses.License(), old):
        assert included(lic) == []
    assert licenses.why_locked("ai", licenses.License()) == "Netgen AI needs a license."
    assert licenses.why_locked("dpdk", old).startswith("DPDK needs a valid license: entitlement expired on ")


def test_the_trial_includes_both():
    licenses.start_trial(licenses.TRIAL_FILE, licenses.LICENSE_DIR / "used")
    assert included(licenses.load()) == BOTH


def signed_in(**said):
    with patch("requests.post", return_value=_resp(200, {**VALID, **said})):
        online.sign_in("pat@example.com", "pw")


def checked_in(**said):
    with patch("requests.post", return_value=_resp(200, {"status": "VALID", "access_token": "a2", **said})):
        return online.heartbeat()


def test_signing_in_and_checking_in_say_what_is_included():
    signed_in()
    assert included(licenses.load()) == BOTH, "the license server of today names nothing"
    signed_in(features=["dpdk"])
    assert included(licenses.load()) == ["dpdk"]
    assert licenses.why_locked("ai") == "Your license does not include Netgen AI."
    checked_in()
    assert included(licenses.load()) == ["dpdk"], "a check-in that does not name them changes nothing"
    checked_in(features=BOTH)
    assert included(licenses.load()) == BOTH, "bought since then"
    checked_in(features=[])
    assert included(licenses.load()) == []


def test_a_renewed_session_keeps_them():
    signed_in(features=["ai"])
    with patch("requests.post", return_value=_resp(200, {"license_status": "VALID", "access_token": "a3"})):
        assert online.refresh() == ("ok", "")
    assert included(licenses.load()) == ["ai"]


def test_signing_out_unlocks_nothing():
    signed_in(features=[])
    with patch("requests.post", return_value=_resp(200, {})):
        online.sign_out()
    assert included(licenses.load()) == []


@pytest.mark.parametrize("stream, uses", [
    ({"engine": "scapy"}, []), ({}, []), ({"engine": "rdma"}, ["rdma_blast"]),
    ({"protocol_selection": {"engine": "rdma"}, "rx_engine": "dpdk"}, ["rdma_blast"]),
    ({"engine": "dpdk"}, ["dpdk"]), ({"dpdk_enable": True}, ["dpdk"]),
    ({"protocol_selection": {"engine": "dpdk"}}, ["dpdk"]),
    ({"engine": "scapy", "rx_engine": "dpdk"}, ["dpdk"]), ({"engine": "scapy", "rx_engine": "scapy"}, []),
    ({"engine": "scapy", "rx_engine": "dpdk", "flow_tracking_enabled": False}, [])])
def test_what_a_stream_needs(stream, uses):
    assert licenses.needed_by(stream) == uses


def test_the_command_line_says_what_is_included(capsys):
    import netgen_cli
    signed_in(features=["ai"])
    netgen_cli.cmd_license_status(None)
    assert "includes:         Netgen AI\n" in capsys.readouterr().out


# ─────────────────────────────────────────────── in the window of the client

LICENSE = '''
SAID = []
def _shown(box):
    """What a message with its own buttons says. ANSWERS: what is clicked"""
    SAID.append([box.text(), box.informativeText(), [b.text() for b in box.buttons()]])
    answer = ANSWERS.pop(0) if ANSWERS else ""
    clicked = next((b for b in box.buttons() if b.text() == answer), None)
    box.clickedButton = lambda: clicked
QMessageBox.exec_ = _shown
ANSWERS = []
def buy(*features, online=True):
    """Signed in, with a license that includes these"""
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc)
    os.makedirs(TMP + "/.netgen", exist_ok=True)
    json.dump({"server": SERVERS[0].url, "email": "pat@example.com", "license_id": "L", "features": list(features),
               "end_date": str(now.date() + datetime.timedelta(days=99)), "last_ok_at": now.isoformat(),
               "access_token": "a", "refresh_token": "r"}, open(TMP + "/.netgen/online-session.json", "w"))
def check_in(**said):
    SERVERS[0].answers["/api/v1/licenses/heartbeat"] = dict({"status": "VALID", "access_token": "b"}, **said)
'''


def run(code, more=""):
    pytest.importorskip("PyQt5")
    from tests.ui_streams import run as run_streams
    return run_streams(code, LICENSE + more)


DPDK_STREAMS = '''
STREAMS["TG 0 - Port: ens1f0np0"][1].update(engine="dpdk", dpdk_enable=True)
STREAMS["TG 1 - Port: ens2f0np0"][0].update(rx_engine="dpdk")
write_session()
'''


@pytest.mark.parametrize("click", ("T.selectAll(); w.start_stream()", "w.start_all_streams()"))
def test_only_the_streams_without_dpdk_start(click):
    out = run(f"""
buy("ai"); {click}; pump(.4)
say(sent=sent("start"), said=SAID, boxes=BOXES, flight=sorted(w._streams_in_flight()))
for s in SERVERS: s.asked.clear()
buy("dpdk"); SAID.clear(); {click}; pump(.4); say(all=sent("start"), none=SAID)
""", DPDK_STREAMS)
    assert out["sent"] == [[0, ["a1"]], [1, ["b1", "b2"]]] and out["flight"] == [] and out["boxes"] == []
    (text, more, _buttons), = out["said"]
    assert text == "Your license does not include DPDK."
    assert "two  —  TG 0 - Port: ens1f0np0\nthree  —  TG 1 - Port: ens2f0np0" in more and "Scapy" in more
    assert sorted(x for _n, ids in out["all"] for x in ids) == ["a1", "a2", "b1", "b2", "b3"]
    assert out["none"] == []


def test_an_rdma_stream_needs_any_valid_license():
    out = run("""
T.selectAll(); w.start_stream(); pump(.4); say(sent=sent("start"), said=SAID)
for s in SERVERS: s.asked.clear()
SAID.clear(); buy(); w.start_stream(); pump(.4); say(all=sent("start"), none=SAID)
""", """
STREAMS["TG 0 - Port: ens1f0np0"][1].update(engine="rdma")
write_session(); os.remove(TMP + '/.netgen/trial.json')
""")
    assert out["sent"] == [[0, ["a1"]], [1, ["b1", "b2", "b3"]]]
    (text, more, _buttons), = out["said"]
    assert text == "RDMA needs a license." and "because they use RDMA:\ntwo  —  TG 0" in more and "Scapy" not in more
    assert sorted(x for _n, ids in out["all"] for x in ids) == ["a1", "a2", "b1", "b2", "b3"] and out["none"] == []


def test_apply_leaves_a_stream_as_it_runs():
    out = run("""
T.selectAll(); w.start_stream(); pump(.4); buy()
T.item(row("a1"), 8).setText("512"); T.item(row("a2"), 8).setText("512"); pump(.1)
w.apply_stream(); pump(.4)
say(sent=sent("restart"), box=BOXES[-1][2], left=sorted(w._dirty_streams()), runs=model("a2")["status"])
""", DPDK_STREAMS)
    assert out["sent"] == [[0, ["a1"]]] and out["left"] == ["a2"] and out["runs"] == "running"
    assert "still running as before. Your license does not include DPDK." in out["box"]


def test_every_way_into_dpdk_and_the_ai_says_why_not():
    out = run("""
w.server_tree.setCurrentItem(w.server_tree.topLevelItem(0)); pump(.3)
ways = dict(
    dpdk=[w.show_dpdk_make_ready_dialog, w.show_dpdk_blast_flow_dialog, w.show_dpdk_quick_start_wizard,
          w.bind_interface_to_dpdk, w.load_vfio_modules],
    ai=[w.ai_button.click, w.show_install_ai] + [a.trigger for a in w.ai_menu.actions() if a.text()])
buy("dpdk"); w.show_license_dialog = lambda: None
opened = []
QDialog.exec_ = lambda d: opened.append(type(d).__name__)
for what in ("ai", "dpdk"):
    buy(*{"ai", "dpdk"} - {what}); got = []
    for way in ways[what]:
        SAID.clear(); way(); got.append([s[0] for s in SAID])
    say(**{what: got})
say(opened=opened, window=getattr(w, "_ai_window", None) is not None, blast=w._dpdk_blast_action.isEnabled())
buy("ai"); SAID.clear(); w.ai_button.click(); pump(.2)
say(shown=w._ai_window.isVisible(), quiet=SAID)
buy(); w._refresh_licensed_actions(); say(closed=not w._ai_window.isVisible())
""")
    assert out["dpdk"] == [["Your license does not include DPDK."]] * 5
    assert out["ai"] == [["Your license does not include Netgen AI."]] * 8
    assert out["opened"] == [] and not out["window"] and out["blast"], "a grey entry would not say why"
    assert out["shown"] and out["quiet"] == [] and out["closed"]


def test_check_again_asks_the_license_server_and_goes_on():
    out = run("""
from widgets import license_gate
buy(); check_in(); ANSWERS[:] = ["Check Again"]
say(no=license_gate.may_use(w, "ai"), twice=[s[1] for s in SAID], buttons=SAID[0][2])
SAID.clear(); check_in(features=["ai"]); ANSWERS[:] = ["Check Again"]
say(yes=license_gate.may_use(w, "ai"), once=len(SAID))
# the seat is gone
buy(); SERVERS[0].answers["/api/v1/licenses/heartbeat"] = {"status": "INVALID", "reason_code": "SEAT_REVOKED"}
SAID.clear(); ANSWERS[:] = ["Check Again"]
say(gone=license_gate.may_use(w, "dpdk"), why=SAID[-1])
SAID.clear(); w.show_license_dialog = lambda: buy("dpdk"); ANSWERS[:] = ["License Status…"]
say(other=license_gate.may_use(w, "dpdk"))
""", "os.remove(TMP + '/.netgen/trial.json')\n")
    assert out["no"] is False and "still not included" in out["twice"][1] and "Check Again" in out["buttons"]
    assert out["yes"] is True and out["once"] == 1
    assert out["gone"] is False and "Your seat on this license was removed" in out["why"][1]
    assert out["why"][0] == "DPDK needs a license." and "Check Again" not in out["why"][2]
    assert out["other"] is True


def test_the_windows_do_not_offer_dpdk():
    out = run("""
from widgets.stream_dialog import AddStreamDialog
from widgets.rfc2544_dialog import Rfc2544Dialog
from widgets.license_dialog import LicenseDialog
def look(features):
    buy(*features)
    d = AddStreamDialog(w); box = d.engine_combo; n = box.findData("dpdk")
    d.populate_stream_fields(model("a2")); pump(.1)
    stored = [box.currentData(), d._engine_hint.text()]
    box.setCurrentIndex(box.findData("scapy")); pump(.1)
    t = d.template_combo; key = next(i for i in range(t.count()) if "DPDK" in t.itemText(i)); t.setCurrentIndex(key); pump(.1)
    r = Rfc2544Dialog(server_url=SERVERS[0].url, parent=w)
    return [box.itemText(n), bool(box.model().item(n).isEnabled()), stored, box.currentData(),
            d._traffic_template_summary.text(), [r.dpdk_checkbox.isEnabled(), r.dpdk_checkbox.isChecked()],
            LicenseDialog(w)._features_label.text()]
say(without=look(["ai"]), both=look(["ai", "dpdk"]))
""", DPDK_STREAMS)
    text, can, (stored, hint), template, summary, rfc, features = out["without"]
    assert text == "DPDK (not in your license)" and not can
    assert stored == "dpdk" and "can't be started" in hint, "what is stored is shown, and why it does not start"
    assert template == "scapy" and "Your license does not include DPDK." in summary
    assert rfc == [False, False]
    assert "Not in this license:</b> DPDK" in features and "Netgen AI" in features
    text, can, (stored, hint), template, summary, rfc, features = out["both"]
    assert "license" not in text + hint + summary and can and template == "dpdk" and rfc == [True, True]
    assert "Not in" not in features
