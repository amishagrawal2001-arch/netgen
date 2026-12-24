"""When the server refuses something, the client shows the server's whole
sentence. The answers here are the real ones of the server."""
import json

import pytest
import requests
from PyQt5.QtWidgets import QMessageBox, QWidget

from tests.admin_console_host import server  # noqa: F401
from tests.test_admin_console_answers import GB, pages  # noqa: F401
from tests.test_admin_console_devices import OPERATOR, lab, send  # noqa: F401
from tests.test_admin_console_guards import install_running, sys_class_net  # noqa: F401
from tests.test_v05428_isis_client_failure_reports import env  # noqa: F401
from traffic_client.dpdk_menu_actions import TrafficGenClientDPDKMenuActions
from traffic_client.server_section import TrafficGenClientServerSection

SERVER = "http://srv0:5050"


def as_client(answer):
    """The answer of the server's test client, as `requests` gives it."""
    r = requests.Response()
    r.status_code = answer.status_code
    r.headers["content-type"] = answer.content_type
    r._content = answer.data
    return r


# ---- a device on the management card ----

def _refused_device(lab, path):
    # Two reasons at once make the longest sentence.
    lab.host.routes["10.9.9.9"] = "eno1"
    answer = send(lab, path, OPERATOR, interface="eno1")
    assert answer.status_code == 409
    reason = answer.get_json()["error"]
    assert reason.endswith("Use another card, or a VLAN on this one.")
    return as_client(answer), reason


def test_start_names_the_management_card_in_full(lab, env):
    from widgets.devices_tab import DeviceOperationWorker
    env.answer, reason = _refused_device(lab, "/api/device/start")
    device = env.add()
    worker = DeviceOperationWorker("start", [(0, "isisB", device)], SERVER, env.tab)
    done = []
    worker.finished.connect(lambda *a: done.append(a))
    worker.run()
    (results, worked, failed), = done
    assert (worked, failed) == (0, 1)
    assert results == [f"❌ isisB: Not started: {reason}"]


def test_apply_names_the_management_card_in_full(lab, env):
    from widgets.devices_tab import MultiDeviceApplyWorker
    env.answer, reason = _refused_device(lab, "/api/device/apply")
    device = env.add()
    worker = MultiDeviceApplyWorker([(0, device)], SERVER, env.tab)
    done = []
    worker.finished.connect(lambda *a: done.append(a))
    worker.run()
    (results, worked, failed), = done
    assert (worked, failed) == (0, 1)
    assert reason in results[0]
    # No "Force Apply": that is for another device on the same VLAN.
    assert not (device.get("_apply_error_details") or {}).get("force_supported")


def test_a_very_long_reason_is_still_cut():
    from utils.server_errors import body_reason
    refusal = body_reason({"error": "x" * 5000, "code": "BUSY"}, 409)
    crash = body_reason({"error": "x" * 5000}, 500)
    assert (len(refusal), len(crash)) == (600, 200) and crash.endswith("…")
    assert body_reason("<html>", 502) == "the server returned HTTP 502"


# ---- the other actions that can be refused ----

@pytest.fixture
def boxes(qapp, monkeypatch):
    seen = []
    for kind in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, kind, staticmethod(
            lambda parent, title, text, *a, **k: seen.append(text)))
    return seen


class _Window(TrafficGenClientServerSection, TrafficGenClientDPDKMenuActions,
              QWidget):
    def __init__(self):
        QWidget.__init__(self)


def _refusal(server, path, body):
    answer = server.client.post(path, json=body)
    assert answer.status_code == 409
    return as_client(answer), answer.get_json()["error"]


def _shown(boxes, reason):
    assert len(boxes) == 1 and reason in boxes[0]
    assert '"error"' not in boxes[0] and "'error'" not in boxes[0]


def test_turning_the_management_card_off(server, sys_class_net, boxes, qapp, monkeypatch):
    answer, reason = _refusal(server, "/api/interfaces/eno1/admin", {"state": "down"})
    monkeypatch.setattr(requests, "post", lambda *a, **k: answer)
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(
        lambda parent, title, text, *a, **k:
        QMessageBox.Yes if "OFFLINE?" in text else boxes.append(text)))
    window = _Window()
    window._set_interface_admin_state(SERVER, "eno1", "down")
    import time
    end = time.monotonic() + 5
    while not boxes and time.monotonic() < end:
        qapp.processEvents()
        time.sleep(0.005)
    _shown(boxes, reason)


def test_too_many_hugepages(server, pages, boxes, monkeypatch):
    pages.free = 1 * GB
    pages.meminfo()
    answer, reason = _refusal(server, "/api/dpdk/hugepages", {"num_pages": 4096})
    monkeypatch.setattr(requests, "post", lambda *a, **k: answer)
    _Window()._perform_configure_hugepages(SERVER, 4096)
    _shown(boxes, reason)


def test_unbind_while_an_install_runs(server, boxes):
    install_running(server)
    answer, reason = _refusal(server, "/api/dpdk/unbind", {"pci": "0000:2b:00.0"})
    data = {**answer.json(), "_status_code": 409, "_full_text": answer.text}
    _Window()._handle_unbind_result("", "0000:2b:00.0", "i40e", False, data, "")
    _shown(boxes, reason)


def test_iommu_without_a_reboot(boxes):
    said = "IOMMU was already set to on when the server started. No reboot is needed."
    _Window()._handle_iommu_result(
        SERVER, True, False, {"_status_code": 200, "success": True, "message": said}, "")
    assert boxes == [said]


@pytest.mark.parametrize("running, follows", [("dpdk", False), ("rdma", True)])
def test_rdma_install_while_another_install_runs(server, monkeypatch, running, follows):
    """While DPDK was installed, the window said the RDMA install was already
    running, showed the log of the last one, and called that finished."""
    from widgets.setup_rdma_dialog import _InstallRdmaWorker
    install_running(server, running)
    answer, reason = _refusal(server, "/api/admin/install_rdma", {})
    monkeypatch.setattr(requests, "post", lambda *a, **k: answer)
    worker, started, failed = _InstallRdmaWorker(SERVER), [], []
    worker.started_ok.connect(started.append)
    worker.failed.connect(failed.append)
    worker.run()
    assert (len(started), failed) == ((1, []) if follows else (0, [reason]))


# ---- the texts in the client ----

def _guide(name):
    from widgets import stream_dialog
    return getattr(stream_dialog, name)


def test_the_login_recipe_is_the_one_of_the_install_guide():
    """The old one wrote $(openssl ...) into the systemd file. systemd does
    not run it, so the token was that text."""
    import html
    import pathlib
    import re
    install = pathlib.Path(__file__).resolve().parents[1] / "INSTALL.md"
    part = install.read_text().split("## Auth (optional)", 1)[1]
    recipe = re.search(r"```bash\n(.*?)\n```", part, re.S).group(1)
    assert recipe in html.unescape(_guide("_INSTALL_GUIDE_HTML"))
    assert "Environment=NETGEN_AUTH_TOKEN=" not in _guide("_INSTALL_GUIDE_HTML")


def test_the_api_table_names_the_methods_of_the_server(server):
    import re
    methods = {}
    for rule in server.srv.app.url_map.iter_rules():
        methods.setdefault(str(rule), set()).update(rule.methods)
    rows = re.findall(r'<td class="method">(\w+)</td>\s*<td><code>(/api/[^<{&;?\s]+)</code></td>',
                      _guide("_API_GUIDE_HTML"))
    assert len(rows) > 15
    assert [r for r in rows if r[1] in methods and r[0] not in methods[r[1]]] == []
