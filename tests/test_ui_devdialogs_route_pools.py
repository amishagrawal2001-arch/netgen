"""The route pools: Remove takes its own row, and Save what is typed in."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

DIALOG = """
from widgets.add_bgp_route_dialog import ManageRoutePoolsDialog
SERVERS[0].answers["/api/bgp/pools"] = lambda r: (201, {}) if r.command == "POST" else {"pools": []}
for n in "abcd":
    SERVERS[0].answers[f"/api/bgp/pools/{n}"] = {"ok": True}
def pools(names):
    return [{"name": n, "subnet": "192.0.2.0/24", "count": 1, "first_host": "", "last_host": ""} for n in names]
def asked(method):
    return [a for a in SERVERS[0].asked if a[0] == method and "/api/bgp/pools" in a[1]]
d = ManageRoutePoolsDialog(w, pools("abcd"), SERVERS[0].url)
d.show(); pump(.1)
def names(dialog):
    return [p["name"] for p in dialog.route_pools]
def ready(dialog):
    return wait(dialog.save_button.isEnabled)
def remove(table, column, row):
    table.cellWidget(row, column).click(); pump(.1); ready(d)
"""


def test_remove_takes_the_pool_of_its_own_row():
    """The button kept the number that its row had at first: after one removal
    it deleted the pool below, from the database too."""
    out = run_client(DIALOG + """
remove(d.pools_table, 7, 0)
remove(d.pools_table, 7, 1)
remove(d.pools_table, 7, 1)
say(left=names(d), rows=rows(d.pools_table), deleted=[a[1] for a in asked("DELETE")])
""")
    assert out["left"] == ["b"] and [r[1] for r in out["rows"]] == ["b"]
    assert out["deleted"] == [f"/api/bgp/pools/{n}" for n in "acd"]


def test_ok_closes_the_window_after_the_last_pool_was_deleted():
    """It said "No route pools to save" and stayed open."""
    out = run_client(DIALOG + """
for _ in "abcde":
    if d.pools_table.rowCount(): remove(d.pools_table, 7, 0)
BOXES.clear()
d.save_both_local_and_database(); pump(.2)
say(left=names(d), said=[b[1] for b in BOXES], closed=not d.isVisible(), accepted=d.result() == d.Accepted)
""")
    assert out["left"] == [] and out["said"] == [] and out["closed"] and out["accepted"]


def test_the_same_for_the_ospf_pools():
    out = run_client(DIALOG + """
from widgets.add_ospf_route_dialog import ManageOspfRoutePoolsDialog
o = ManageOspfRoutePoolsDialog(w); o.show()
for pool in pools("abcd"):
    o.add_pool_to_table(pool)
remove(o.attached_table, 4, 0)
remove(o.attached_table, 4, 1)
remove(o.attached_table, 4, 1)
say(left=names(o), rows=rows(o.attached_table))
""")
    assert out["left"] == ["b"] and [r[0] for r in out["rows"]] == ["b"]


def test_save_takes_along_what_is_typed_in():
    """It said "No route pools to save", or closed the dialog without it."""
    out = run_client(DIALOG + """
d = ManageRoutePoolsDialog(w, None, SERVERS[0].url); d.show(); ready(d)
d.pool_name_input.setText("customers"); d.subnet_input.setText("not a subnet")
d.save_both_local_and_database()
say(refused=[b[1] for b in BOXES], open=d.isVisible(), posted=asked("POST"))
BOXES.clear()
d.subnet_input.setText("198.51.100.0/24")
d.save_both_local_and_database(); wait(lambda: not d.isVisible())
say(sent=[a[2]["name"] for a in asked("POST")], left=names(d), said=[b[1] for b in BOXES], closed=not d.isVisible())
d = ManageRoutePoolsDialog(w, None, SERVERS[0].url); ready(d); BOXES.clear()
d.save_both_local_and_database()
say(empty=[b[1] for b in BOXES])
""")
    assert out["refused"] == ["Invalid Subnet"] and out["open"] and out["posted"] == []
    assert out["sent"] == out["left"] == ["customers"] and out["closed"]
    assert out["said"] == ["Save Successful"]
    assert out["empty"] == ["No Pools"]
