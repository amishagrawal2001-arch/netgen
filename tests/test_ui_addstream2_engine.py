"""The Engine tab of Add Stream works with the port that is selected on the
left, without choosing it again."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.ui_stream_ports import run  # noqa: E402


def test_the_port_of_the_window_is_the_tx_port_from_the_start():
    """Recommend said "Choose the TX port first.", and nothing warned about a
    source MAC that is not that of the port."""
    out = run("""
def look(d):
    d.engine_combo.setCurrentIndex(d.engine_combo.findData("dpdk")); d.dpdk_tx_cores_recommend_btn.click()
    wait(lambda: "cores" in d.dpdk_tx_cores_hint.text(), 3); said = d.dpdk_tx_cores_hint.text(), d.dpdk_tx_cores_combo.currentText()
    ipv4(d); field = d.mac_source_address; field.selectAll(); QTest.keyClicks(field, "02:99:99:99:99:99"); field.editingFinished.emit(); d._refresh_mac_mismatch_warning()
    return said, d._mac_mismatch_label.text().split(" (")[0], not d._mac_mismatch_label.isHidden()
got = []
for port in ("TG 1 - ens2f0np0", "TG 0 - ens1f0np0"):
    left(port); got.append(dialog(w.open_add_stream_dialog, look)[0])
left(); nothing = dialog(w.open_add_stream_dialog, lambda d: (d.dpdk_tx_cores_recommend_btn.click(), d.dpdk_tx_cores_hint.text())[1])[0]
say(got=got, asked=ASKED_FOR, nothing=nothing)
""", """
ASKED_FOR = []
def advice(n):
    def answer(request):
        ASKED_FOR.append([n, request.query["iface"][0]]); return {"ok": True, "recommended_tx_cores": 8, "explanation": "8 cores"}
    return answer
for n, s in enumerate(SERVERS): s.answers["/api/dpdk/recommend"] = advice(n)
""")
    assert out["got"] == [[["8 cores", "8"], "<b>Source MAC differs from interface MAC</b>", True]] * 2
    assert out["asked"] == [[1, "ens2f0np0"], [0, "ens1f0np0"]]
    assert out["nothing"] == "Choose the TX port first."
