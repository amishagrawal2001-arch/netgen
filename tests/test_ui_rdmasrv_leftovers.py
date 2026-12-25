"""Test addresses that a client left behind: RDMA Devices lists them, and
removes them after a question."""
import pytest

pytest.importorskip("PyQt5")
from tests.rdma_window import run_rdma  # noqa: E402

DEVICES = """
answer = []
QMessageBox.question = staticmethod(lambda *a, **k: (BOXES.append(a[2]), answer[0])[1])
QMessageBox.warning = staticmethod(lambda *a, **k: BOXES.append(a[2]))
def devices(*servers):
    of_client(*servers); w.show_rdma_devices_dialog(); pump(.3)
    return [x for x in app.topLevelWidgets() if x.windowTitle() == "RDMA Devices" and x.isVisible()][-1]
def everything(d): return " ".join(x.toPlainText() for x in d.findChildren(QTextEdit))
def left(server, state, card, cidr):
    c = server.cards[card]; c["ip"].append(cidr)
    server.states.setdefault(state, []).append({"name": c["iface"], "cidr": cidr})
left(A, "s1", "mlx5_0", "10.142.0.1/24"); left(A, "s1", "mlx5_1", "10.143.0.1/24"); left(B, None, "mlx5_0", "10.142.0.2/24")
"""


def test_addresses_that_were_left_behind_are_listed_and_removed():
    out = run_rdma(DEVICES + """
d = devices(A, B); say(text=everything(d), can=d._remove_btn.isEnabled())
answer[:] = [QMessageBox.No]; d._remove_btn.click(); pump(.2); say(no=len(A.did("test_ifaces/cleanup")))
answer[:] = [QMessageBox.Yes]; d._remove_btn.click(); pump(.6)
say(asked=BOXES[0], sent=[s.did("test_ifaces/cleanup") for s in (A, B)], after=everything(d), can_after=d._remove_btn.isEnabled())
""")
    assert "10.142.0.1/24 on ens1f0np0, set " in out["text"] and out["can"]
    assert "10.142.0.2/24 on ens1f0np0, left behind" in out["text"]
    assert out["no"] == 0 and "Someone else may test" in out["asked"]
    assert "10.143.0.1/24 on ens1f1np1" in out["asked"]
    # A set at once, and those that no record knows without its number.
    assert out["sent"] == [[{"state_id": "s1"}], [{"orphans": True}]]
    assert "Test addresses" not in out["after"] and not out["can_after"]


def test_an_address_that_stays_is_told_and_an_older_server_is_left_alone():
    out = run_rdma(DEVICES + """
A.no_removal = True; answer[:] = [QMessageBox.Yes]
d = devices(A); d._remove_btn.click(); pump(.6); say(said=BOXES[-1], can=d._remove_btn.isEnabled())
A.wrong["/api/rdma/test_ifaces/orphans"] = 200, {"orphans": []}
d.refresh(); pump(.4); say(old=d._remove_btn.isEnabled(), text=everything(d))
""")
    assert "Operation not permitted" in out["said"] and out["can"]
    assert not out["old"] and "Test addresses" not in out["text"] and "ens1f0np0" in out["text"]
