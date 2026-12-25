"""How the RDMA windows look: readable in light and dark, nothing that must be
read is cut off, and what they are filled with when they open."""
import pytest

pytest.importorskip("PyQt5")
from tests.rdma_window import run_rdma  # noqa: E402

CONTRAST = """
def light(c):
    def part(v): v /= 255; return v / 12.92 if v <= .03928 else ((v + .055) / 1.055) ** 2.4
    return .2126 * part(c.red()) + .7152 * part(c.green()) + .0722 * part(c.blue())
def contrast(a, b):
    a, b = sorted((light(a), light(b))); return (b + .05) / (a + .05)
def hard_to_read(window):
    "Labels and titles as they are drawn, and each colour inside of a text."
    from collections import Counter
    pump(.1); bad = []
    for x in window.findChildren(QLabel) + window.findChildren(QGroupBox):
        said = x.title() if isinstance(x, QGroupBox) else text(x)
        if not said.strip() or not x.isVisibleTo(window) or not x.width() or not x.height(): continue
        area = QRect(8, 0, x.fontMetrics().horizontalAdvance(said) + 10, x.fontMetrics().height() + 4) if isinstance(x, QGroupBox) else x.rect()
        image = QImage(x.size(), QImage.Format_RGB32); image.fill(window.palette().color(QPalette.Window))
        x.render(image, QPoint(), QRegion(area), QWidget.DrawWindowBackground if x.styleSheet().count("background") else QWidget.RenderFlags())
        image = image.copy(area.intersected(x.rect()))
        drawn = Counter(image.pixel(a, b) for a in range(image.width()) for b in range(image.height()))
        back = QColor(drawn.most_common(1)[0][0])
        best = max(contrast(QColor(p), back) for p in drawn)
        inner = [contrast(QColor(c), back) for c in re.findall(r"[^-]color: ?(#[0-9a-fA-F]{6})", x.text())] if isinstance(x, QLabel) else []
        if min([best] + inner) < 4.5: bad.append((said[:50], round(best, 1), [round(i, 1) for i in inner]))
    return bad
def dress(dark):
    p = QPalette()
    for role, bright, dim in ((QPalette.Window, "#ececec", "#323232"), (QPalette.WindowText, "#000000", "#ffffff"),
            (QPalette.Base, "#ffffff", "#1e1e1e"), (QPalette.Text, "#000000", "#ffffff"), (QPalette.Button, "#ececec", "#323232"),
            (QPalette.ButtonText, "#000000", "#ffffff"), (QPalette.Mid, "#b8b8b8", "#5a5a5a")):
        p.setColor(role, QColor(dim if dark else bright))
    app.setPalette(p); pump(.1)
"""

WINDOWS = """
from widgets.rdma_preflight_dialog import RdmaPreflightDialog
from widgets.rdma_topology_dialog import _EndpointPickerDialog, _LoopbackPickerDialog
from widgets.rdma_blast_flow_dialog import _StartBlockerConfirmDialog, _QpVerifyHelpDialog
def ask(reason): return _StartBlockerConfirmDialog(reason=reason, detail="d", srv_iface="ens1f0np0", cli_iface="ens1f1np1", parent=w)
"""


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_every_text_can_be_read(dark):
    """The names of the fields and the titles were dark on dark."""
    out = run_rdma(CONTRAST + WINDOWS + f"""
dress({dark}); bad = {{}}
d = blast(); bad["blast"] = hard_to_read(d); d._start_btn.click(); pump(.1); bad["blast runs"] = hard_to_read(d)
wait(lambda: d._run_log); bad["blast done"] = hard_to_read(d)
t = topology("A mlx5_0", "B mlx5_0"); bad["topology"] = hard_to_read(t); t._start_btn.click(); wait(lambda: t._run_log)
bad["topology done"] = hard_to_read(t); t._server_edit.setPlainText("what"); bad["typing"] = hard_to_read(t)
A.result = B.result = lambda job: "Couldn't connect"; d._start_btn.click(); wait(lambda: len(d._run_log) == 2); bad["failed"] = hard_to_read(d)
for name, make in dict(preflight=lambda: RdmaPreflightDialog([("Server", A.url, "mlx5_0", 1), ("Client", A.url, "mlx5_0", 1)], parent=w),
        picker=lambda: _EndpointPickerDialog([(A.url, "TG 0")], parent=w), loop=lambda: _LoopbackPickerDialog(servers=[(A.url, "TG 0")], parent=w),
        trap=lambda: ask("same_subnet"), address=lambda: ask("missing_ip"), port=lambda: ask("down_port"), asked=lambda: ask("probe_failed"),
        help=lambda: _QpVerifyHelpDialog(srv_host="192.0.2.1", cli_host="192.0.2.2", srv_dev="mlx5_0", cli_dev="mlx5_0", srv_port=1, cli_port=1, qp_n=4, same_host=False, parent=w)).items():
    x = make(); x.show(); pump(.3); bad[name] = hard_to_read(x); x.close()
of_client(A); w.show_rdma_devices_dialog(); w.show_rdma_jobs_dialog(); pump(.3)
for x in app.topLevelWidgets():
    if x.windowTitle() in ("RDMA Devices", "RDMA perftest Jobs"): bad[x.windowTitle()] = hard_to_read(x)
say(bad={{k: v for k, v in bad.items() if v}}, looked=len(bad))
""")
    assert out["bad"] == {} and out["looked"] == 17


def test_a_window_that_is_open_follows_a_change_to_dark():
    out = run_rdma(CONTRAST + """
dress(False); d = blast(); t = topology("A mlx5_0", "B mlx5_0"); d._start_btn.click(); wait(lambda: d._run_log)
dress(True); say(blast=hard_to_read(d), topology=hard_to_read(t))
""")
    assert out["blast"] == [] and out["topology"] == []


def test_names_and_addresses_are_whole_in_the_size_the_windows_open_with():
    out = run_rdma(WINDOWS + """
A.cards["rocep160s0f0np0_long"] = dict(A.cards["mlx5_0"])
p = _EndpointPickerDialog([(A.url, "TG 0")], parent=w); p.show(); wait(lambda: p._tree.topLevelItem(0).childCount()); pump(.1)
say(card=[p._tree.columnWidth(0), p._tree.sizeHintForColumn(0)]); p.close()
f = RdmaPreflightDialog([("Server", A.url, "mlx5_0", 1), ("Client", B.url, "mlx5_0", 1)], parent=w); f.show(); wait(lambda: f._config_rows); pump(.1)
t = f._probe_table; names = [t.horizontalHeaderItem(c).text() for c in range(t.columnCount())]; c = names.index("Test CIDR")
say(names=names, cidr=[t.columnViewportPosition(c), t.columnViewportPosition(c) + t.columnWidth(c), t.viewport().width()],
    first=[t.columnWidth(0), t.sizeHintForColumn(0)], high=[t.rowHeight(0), 2 * t.fontMetrics().lineSpacing()], side=text(f.findChildren(QLabel)[0]))
""")
    assert out["card"][0] >= out["card"][1]
    left, right, room = out["cidr"]
    assert 0 <= left and right <= room
    assert out["names"].index("Test CIDR") == out["names"].index("Port state") + 1
    assert out["first"][0] >= out["first"][1] and out["high"][0] >= out["high"][1]


def test_a_long_error_does_not_widen_the_topology_window():
    out = run_rdma("""
B.wrong["/api/rdma/perftest/start"] = 400, {"status": "error", "error": "Couldn't_connect_" * 30}
t = topology("A mlx5_0", "B mlx5_0"); t.resize(720, 560); pump(.1)
t._start_btn.click(); wait(lambda: t._run_log); pump(.2)
area = t.findChild(QScrollArea)
say(bar=area.horizontalScrollBar().maximum(), wide=[area.widget().width(), area.viewport().width()], tip=t._status_label.toolTip(),
    shown=text(t._status_label))
""")
    assert out["bar"] == 0 and out["wide"][0] <= out["wide"][1]
    assert out["tip"].count("Couldn't_connect_") > out["shown"].count("Couldn't_connect_") > 0


def test_two_selected_servers_are_a_test_between_the_two():
    """Both were on both sides: 4 pairs, two of them a server with itself."""
    out = run_rdma("""
A.cards["mlx5_0"]["state"] = "DOWN"
def opened(*servers):
    of_client(*servers); w.show_rdma_topology_dialog(); d = w._rdma_topology_dialogs[-1]
    wait(lambda: d._client_edit.toPlainText()); pump(.05)
    said = lambda e: e.toPlainText().replace(A.url, "A").replace(B.url, "B").split("\\n")
    return [said(d._server_edit), said(d._client_edit), d._current_shape(), text(d._pair_count_label)]
C = Rdma(30); C.url = C.url
say(two=opened(A, B), three=opened(A, B, C), one=opened(A))
""")
    assert out["two"] == [["A mlx5_1"], ["B mlx5_0"], "single", "1 pair"]
    assert out["three"][2:] == ["fan_in", "2 pairs"] and out["three"][0] == ["A mlx5_1"]
    assert out["one"][:2] == [["A mlx5_1"], ["A mlx5_1"]] and out["one"][3] == "1 pair"


def test_the_servers_pick_the_ports_unless_the_user_does():
    """Two windows on one server used the same port, and the second failed."""
    out = run_rdma("""
A.lasts = B.lasts = .5
ds = [topology("A mlx5_0", "B mlx5_0, B mlx5_1") for _ in range(2)]
for d in ds: d._start_btn.click()
wait(lambda: all(d._run_log for d in ds))
say(auto=starts()); A.asked.clear(); B.asked.clear()
d = ds[0]; d._base_port_spin.setValue(20000); d._parallel_workers_spin.setValue(2); d._start_btn.click(); wait(lambda: len(d._run_log) == 2); say(chosen=starts())
""")
    servers = [s for s in out["auto"] if s["role"] == "server"]
    clients = [s["listen_port"] for s in out["auto"] if s["role"] == "client"]
    assert len(servers) == 4 and not any("listen_port" in s for s in servers)
    assert len(set(clients)) == 4
    ports = {(s["handshake_id"], s["listen_port"]) for s in out["chosen"]}
    assert len(out["chosen"]) == 8 and sorted(p for _id, p in ports) == [20000, 20001, 20002, 20003]


@pytest.mark.parametrize("window, told, peer", [
    ("blast()", "192.0.2.10", "192.0.2.10"), ("blast()", None, "localhost"),
    ('topology("A mlx5_0", "B mlx5_0")', "192.0.2.10", "localhost"),
], ids=["blast", "blast, card without an address", "topology"])
def test_each_client_goes_to_the_address_and_port_of_its_server(window, told, peer):
    """Clients of the other workers got no port, took any one, and failed."""
    out = run_rdma(f"""
A.url = A.url.replace("127.0.0.1", "localhost"); A.lasts = B.lasts = .4; d = {window}; d._parallel_workers_spin.setValue(3)
d._start_btn.click(); wait(lambda: len(running()) == 6)
say(servers={{j["handshake_id"]: j["listen_port"] for j in A.jobs.values()}}, clients={{s["handshake_id"]: s["listen_port"] for s in B.did("perftest/start")}},
    peers=[s["peer_addr"] for s in B.did("perftest/start")])
""", before=f"""
def do_start(self, r, real=Rdma.do_perftest_start): return dict(real(self, r), listen_addr={told!r})
Rdma.do_perftest_start = do_start
""")
    assert len(out["servers"]) == 3 and out["clients"] == out["servers"]
    assert out["peers"] == [peer] * 3


def test_picked_cards_are_added_to_what_was_typed():
    out = run_rdma("""
d = topology("A mlx5_0", "B mlx5_0"); d._client_edit.setPlainText(f"# rack 2\\n{B.url} mlx5_0 label=far")
def pick(p):
    server = p._tree.topLevelItem(1); wait(lambda: server.childCount()); server.child(1).setCheckState(0, Qt.Checked); p._on_accept()
modal("_EndpointPickerDialog", pick); [b for b in d.findChildren(QPushButton) if b.text() == "Pick from servers…"][1].click()
say(sides=[e.toPlainText().replace(A.url, "A").replace(B.url, "B").split("\\n") for e in (d._server_edit, d._client_edit)])
""")
    assert out["sides"] == [["A mlx5_0"], ["# rack 2", "B mlx5_0 label=far", "B mlx5_1"]]


def test_a_card_that_is_picked_again_stays_one_line():
    out = run_rdma("""
d = topology("A mlx5_0", "B mlx5_0")
d._add_lines(d._client_edit, [f"{B.url} mlx5_0", f"{B.url} mlx5_1"]); d._add_lines(d._client_edit, [f"{B.url} mlx5_1 gid=1"])
say(lines=d._client_edit.toPlainText().replace(B.url, "B").split("\\n"))
""")
    assert out["lines"] == ["B mlx5_0", "B mlx5_1 gid=1"]
