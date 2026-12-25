"""The entries of Tools > DPDK that change a server, when it is slow or says
no: the window goes on, each question comes in its turn, nothing is sent twice."""
import pytest

pytest.importorskip("PyQt5")
from tests.client_window import run_client  # noqa: E402

BEFORE = """
A = SERVERS[0].answers
def late(answer, seconds=.6):
    def f(_request):
        time.sleep(seconds)
        return answer
    return f
"""
START = """
def asked(path):
    return [a[2] for a in SERVERS[0].asked if a[1] == path]

# The own windows of the client, answered as the user would. SEEN has the order
# of windows and boxes.
SEEN = []
def user(title, button, then=None):
    '''Click the button in the next window with this title.'''
    def look():
        window = app.activeModalWidget()
        if window is None or window.windowTitle() != title \\
                or isinstance(window, QProgressDialog):
            QTimer.singleShot(20, look)
            return
        SEEN.append(title)
        if then:
            then(window)
        [b for b in window.findChildren(QPushButton) if b.text() == button][0].click()
    QTimer.singleShot(20, look)
def note(kind):
    old = getattr(QMessageBox, kind)
    def shown(parent, title, text, *a, **k):
        SEEN.append(title)
        return old(parent, title, text, *a, **k)
    setattr(QMessageBox, kind, staticmethod(shown))
for kind in ("information", "warning", "critical", "question"):
    note(kind)

def going_on():
    '''What the small window says that is shown while the server is asked.'''
    pump(.4)
    say(blocked=app.activeModalWidget() is not None)
    return [d.labelText() for d in w.findChildren(QProgressDialog) if d.isVisible()]

w.server_tree.setCurrentItem(w.server_tree.topLevelItem(0))
IN_WINDOW.clear()
"""
END = """
say(seen=SEEN, boxes=BOXES, waited=IN_WINDOW, url=SERVERS[0].url)
"""
STATUS = {"iommu_enabled": False, "iommu_details": "off", "dpdk_installed": True}


def client(code, answers):
    before = BEFORE + "".join(f"A[{path!r}] = late({answer!r})\n"
                              for path, answer in answers.items())
    out = run_client(START + code + END, before=before)
    assert out["waited"] == [], "the window waited for the server"
    return out


# ── Load Modules ────────────────────────────────────────────────────

LOAD = """
user("Load VFIO Modules", "Yes, Load Modules")
w.show_dpdk_status = lambda _servers: SEEN.append("DPDK Status")
w.load_vfio_modules()
says = going_on()
wait(lambda: "Refresh Status?" in SEEN); pump(.2)
say(says=says, sent=len(asked("/api/dpdk/load_modules")))
"""


def test_load_modules():
    out = client(LOAD, {"/api/dpdk/load_modules": {
        "success": True, "loaded": ["vfio", "vfio-pci"]}})
    assert out["says"] == [f"Loading VFIO modules on {out['url']}..."]
    assert out["sent"] == 1 and not out["blocked"]
    assert out["seen"] == ["Load VFIO Modules", "Success", "Refresh Status?", "DPDK Status"]
    assert f"loaded successfully on {out['url']}:" in out["boxes"][0][2]


def test_load_modules_refused():
    out = client(LOAD, {"/api/dpdk/load_modules": (
        403, {"error": "this needs the role admin"})})
    assert out["seen"] == ["Load VFIO Modules", "Error", "Refresh Status?", "DPDK Status"]
    text = out["boxes"][0][2]
    assert "not loaded" in text and out["url"] in text and "needs the role admin" in text


def test_load_modules_from_the_status_window():
    out = client("""
user("DPDK Status", "OK", then=lambda window: (
    w._handle_load_modules_from_status({"address": SERVERS[0].url}, window),
    wait(lambda: "Success" in SEEN), window.setWindowTitle("old")))
w.show_dpdk_status()
user("DPDK Status", "OK")
wait(lambda: SEEN.count("DPDK Status") == 2, 5)
""", {"/api/dpdk/status": STATUS,
      "/api/dpdk/load_modules": {"success": True, "loaded": ["vfio"]}})
    assert out["seen"] == ["DPDK Status", "Load VFIO Modules", "Success", "DPDK Status"]


# Two servers. Only the first one has the modules, after they were loaded.
TWO = """
SERVERS.append(Server())
with open(os.path.join(TMP, "session.json"), "w") as f:
    json.dump({"servers": [{"tg_id": n, "address": s.url, "online": True,
                            "interfaces": [port("ens1f0np0")]}
                           for n, s in enumerate(SERVERS)],
               "streams": {}, "devices": {}}, f)
ARGS = {}
A["/api/dpdk/load_modules"] = late({"success": True, "loaded": ["vfio"]})
for n, s in enumerate(SERVERS):
    s.answers["/api/dpdk/status"] = {"iommu_enabled": True, "vfio_pci_loaded": n == 0}
"""
OTHER = """
def other():
    w.server_tree.clearSelection()
    w.server_tree.setCurrentItem(w.server_tree.topLevelItem(1))
    say(selected=[s["address"] for s in w._get_selected_servers()])
def shown(window):
    say(status=[l.text() for l in window.findChildren(QLabel) if l.text().startswith("TG ")])
"""


def test_the_status_after_the_load_is_that_of_the_same_server():
    """The user can go on with another server while the modules are loaded."""
    out = run_client(START + OTHER + """
user("Load VFIO Modules", "Yes, Load Modules")
w.load_vfio_modules()
other()
user("DPDK Status", "OK", then=shown)
wait(lambda: "DPDK Status" in SEEN); pump(.3)
""" + END, before=BEFORE + TWO)
    assert out["selected"] != [out["url"]]
    assert out["status"] == [f"TG 0 ({out['url']}):"]
    assert out["url"] in out["boxes"][1][2]         # Refresh Status?


def test_the_status_window_comes_back_for_the_same_server():
    out = run_client(START + OTHER + """
user("DPDK Status", "OK", then=lambda window: (
    w._handle_load_modules_from_status({"address": SERVERS[0].url}, window),
    wait(lambda: "Success" in SEEN), window.setWindowTitle("old")))
w.show_dpdk_status()
other()
user("DPDK Status", "OK", then=shown)
wait(lambda: SEEN.count("DPDK Status") == 2, 5)
""" + END, before=BEFORE + TWO)
    assert out["selected"] != [out["url"]]
    assert out["status"] == [f"TG 0 ({out['url']}):"]


# What the server says when modprobe fails, as run_tgen_server.py builds it.
MODPROBE = ("modprobe rc=1; journalctl says: modprobe: ERROR: could not insert "
            "'{}': Operation not permitted; Main process exited, code=exited, "
            "status=1/FAILURE")
FAILED = [{"module": m, "error": MODPROBE.format(m)} for m in ("vfio", "vfio-pci")]
CAUSES = """

Possible causes:
1. Systemd service has ProtectKernelModules=true (check systemd service file)
2. Service doesn't have sudo permissions
3. Modules not available in kernel (check: lsmod | grep vfio)
4. IOMMU not enabled (required for vfio-pci)

Try manually: sudo modprobe vfio && sudo modprobe vfio-pci"""


@pytest.mark.parametrize("message, failed, listed", [
    ("Failed to load modules: " + ", ".join(
        f"{f['module']}: {f['error']}" for f in FAILED) + CAUSES, FAILED, 0),
    ("modprobe command not found. Cannot load kernel modules.",
     [{"module": "vfio", "error": "modprobe not found"}], 1),
    ("Failed to load modules: " + "the reason " * 40 + "ends here", None, 0),
], ids=["modprobe fails", "no modprobe", "another error"])
def test_a_failed_load_is_told_in_full(message, failed, listed):
    answer = {"success": False, "message": message, "loaded": []}
    if failed:
        answer["failed"] = failed
    out = client("""
user("Failed to Load VFIO Modules", "OK",
     then=lambda window: say(text=window.findChild(QTextEdit).toPlainText()))
w._perform_load_modules(SERVERS[0].url, afterwards=lambda: SEEN.append("afterwards"))
wait(lambda: "afterwards" in SEEN)
""", {"/api/dpdk/load_modules": (500, answer)})
    assert out["seen"] == ["Failed to Load VFIO Modules", "afterwards"]
    assert message in out["text"] and out["url"] in out["text"]
    # Each error once: the message of the server has them already.
    assert out["text"].count("Module errors:") == listed
    for f in failed or ():
        assert out["text"].count(f["error"]) == 1


def test_nothing_is_started_twice():
    """Also not by another entry: the first one still changes the server."""
    out = client("""
w._perform_load_modules(SERVERS[0].url)
pump(.2)
w._perform_load_modules(SERVERS[0].url)
w._perform_configure_hugepages(SERVERS[0].url, 64)
wait(lambda: "Success" in SEEN)
w._perform_configure_hugepages(SERVERS[0].url, 64)
wait(lambda: asked("/api/dpdk/hugepages")); pump(1)
say(loads=len(asked("/api/dpdk/load_modules")), pages=asked("/api/dpdk/hugepages"))
""", {"/api/dpdk/load_modules": {"success": True, "loaded": ["vfio"]},
      "/api/dpdk/hugepages": {"success": True, "requested": 64, "actual_allocated": 64}})
    assert out["loads"] == 1
    assert out["pages"] == [{"num_pages": 64, "page_size": "2MB"}]
    for _kind, _title, text in out["boxes"][:2]:
        assert "no answer yet" in text
        assert f"Loading VFIO modules on {out['url']}..." in text


def test_hide_only_hides_what_changes_the_server():
    out = client("""
w._perform_load_modules(SERVERS[0].url)
pump(.3)
[b for d in w.findChildren(QProgressDialog) for b in d.findChildren(QPushButton)
 if b.text() == "Hide"][0].click()
w._perform_load_modules(SERVERS[0].url)
wait(lambda: len(SEEN) > 1)
say(sent=len(asked("/api/dpdk/load_modules")))
""", {"/api/dpdk/load_modules": (500, {"error": "modprobe failed"})})
    assert out["sent"] == 1
    assert out["seen"] == ["Load VFIO Modules", "Error"]
    assert "modprobe failed" in out["boxes"][1][2]


# ── Configure Hugepages ─────────────────────────────────────────────

@pytest.mark.parametrize("answer, title, said", [
    ({"success": True, "requested": 64, "actual_allocated": 64}, "Hugepages", "Allocated 64"),
    ({"success": True, "requested": 64, "actual_allocated": 9}, "Hugepages", "Partial"),
    ({"success": True}, "Hugepages", "configured successfully"),
    ((409, {"error": "not enough free memory"}), "Hugepages", "not enough free memory"),
    ({"success": False, "message": "no room"}, "Failed", "no room"),
])
def test_configure_hugepages(answer, title, said):
    out = client("""
w._perform_configure_hugepages(SERVERS[0].url, 64)
says = going_on()
wait(lambda: SEEN)
say(says=says)
""", {"/api/dpdk/hugepages": answer})
    assert out["says"] == [f"Setting 64 hugepages on {out['url']}..."]
    assert not out["blocked"]
    assert out["seen"] == [title] and said in out["boxes"][0][2]
    assert out["url"] in out["boxes"][0][2]


# ── IOMMU ───────────────────────────────────────────────────────────

IOMMU = """
user("Configure IOMMU", "Configure")
{start}
says = going_on()
wait(lambda: "Success" in SEEN or len(SEEN) > {boxes})
say(says=says, sent=asked("/api/dpdk/iommu"))
"""
FROM_MENU = "w.configure_iommu()"
FROM_STATUS = "w._handle_fix_iommu_from_status({'address': SERVERS[0].url}, QDialog(w))"


@pytest.mark.parametrize("start", [FROM_MENU, FROM_STATUS], ids=["menu", "status"])
def test_configure_iommu(start):
    out = client(IOMMU.replace("{start}", start).replace("{boxes}", "9"), {
        "/api/dpdk/status": STATUS, "/api/dpdk/cpu-vendor": {"vendor": "amd"},
        "/api/dpdk/iommu": {"success": True, "message": "done"}})
    assert out["says"] == [f"Checking IOMMU on {out['url']}..."]
    assert out["seen"] == ["Configure IOMMU", "Confirm IOMMU Configuration", "Success"]
    assert "CPU Vendor: AMD" in out["boxes"][0][2]
    sent, = out["sent"]
    assert sent["enable"] is True and sent["cpu_vendor"] == "amd"


@pytest.mark.parametrize("start", [FROM_MENU, FROM_STATUS], ids=["menu", "status"])
@pytest.mark.parametrize("status, vendor, title", [
    ((500, {"error": "lspci failed"}), {"vendor": "intel"}, "Cannot determine IOMMU status"),
    (STATUS, {"vendor": "unknown"}, "Cannot determine CPU vendor"),
    (STATUS, (500, {"error": "no"}), "Cannot determine CPU vendor"),
])
def test_iommu_is_not_changed_on_a_guess(start, status, vendor, title):
    out = client(IOMMU.replace("{start}", start).replace("{boxes}", "0"), {
        "/api/dpdk/status": status, "/api/dpdk/cpu-vendor": vendor,
        "/api/dpdk/iommu": {"success": True}})
    assert out["seen"] == [title] and out["sent"] == []


def test_a_question_can_be_cancelled():
    """The answer that still comes opens nothing, and the next try is free."""
    out = client("""
w.configure_iommu(); pump(.3)
[b for d in w.findChildren(QProgressDialog) for b in d.findChildren(QPushButton)
 if b.text() == "Cancel"][0].click()
pump(1.2)
say(first=list(SEEN), vendor=len(asked("/api/dpdk/cpu-vendor")))
user("Configure IOMMU", "Cancel")
w.configure_iommu(); wait(lambda: SEEN)
""", {"/api/dpdk/status": STATUS, "/api/dpdk/cpu-vendor": {"vendor": "amd"}})
    assert out["first"] == [] and out["vendor"] == 0
    assert out["seen"] == ["Configure IOMMU"]


# ── Unbind Interface ────────────────────────────────────────────────

UNBIND = """
w.unbind_interface_from_dpdk()
says = going_on()
wait(lambda: SEEN)
say(says=says)
"""


def test_unbind_interface():
    out = client("""
def pick(window):
    window.findChild(QListWidget).setCurrentRow(0)
user("Unbind from DPDK / Restore to Kernel — " + SERVERS[0].url.split("//")[1],
     "OK", then=pick)
w.unbind_interface_from_dpdk()
says = going_on()
wait(lambda: asked("/api/dpdk/unbind")); pump(.5)
say(says=says, sent=asked("/api/dpdk/unbind"))
""", {"/api/dpdk/interfaces": {"interfaces": [
        {"name": "ens1f0np0", "pci": "0000:2b:00.0", "driver": "vfio-pci",
         "kernel_driver": "i40e"}]},
      "/api/dpdk/unbind": {"success": True}})
    assert out["says"] == [f"Fetching interfaces from {out['url']}..."]
    assert out["seen"][0].startswith("Unbind from DPDK / Restore to Kernel — 127.")
    assert out["seen"][1] == "Confirm DPDK unbind"
    assert len(out["sent"]) == 1


@pytest.mark.parametrize("answer, title, said", [
    ({"interfaces": []}, "No Interfaces", "No interfaces are currently bound"),
    ((403, {"error": "this needs a login"}), "Error", "this needs a login"),
    ({"hello": "another web server"}, "Error", "Failed to get interfaces"),
])
def test_unbind_says_why_there_is_no_list(answer, title, said):
    out = client(UNBIND, {"/api/dpdk/interfaces": answer})
    assert out["seen"] == [title] and said in out["boxes"][0][2]


def test_a_server_that_does_not_answer():
    """Named, and in words that say what happened."""
    out = run_client(START + """
w._ask_server("Load VFIO Modules", "Loading...", "POST",
              SERVERS[0].url + "/api/dpdk/load_modules",
              lambda data, err: w._show_load_modules_result(
                  SERVERS[0].url, data, err, None), timeout=.5)
wait(lambda: SEEN)
""" + END, before=BEFORE + 'A["/api/dpdk/load_modules"] = late({"success": True}, 1.5)')
    (kind, title, text), = out["boxes"]
    assert (kind, title) == ("critical", "Error")
    assert text == f"{out['url']} did not answer.\n\nRequest timed out after 0.5s."
