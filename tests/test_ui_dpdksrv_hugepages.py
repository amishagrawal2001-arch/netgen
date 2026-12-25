"""Memory pages of other programs are not taken without a question, and the
pages that DPDK had can be given back."""
import pytest

pytest.importorskip("PyQt5")
from tests.admin_console_host import server  # noqa: E402,F401
from tests.test_admin_console_answers import GB, pages  # noqa: E402,F401
from tests.test_ui_setup_dpdk_menu import client  # noqa: E402
from utils import hugepages  # noqa: E402

SMALL = 2048


@pytest.fixture
def others(pages, tmp_path, monkeypatch):  # noqa: F811
    """A file of somebody else that sets pages aside; `write(pages)`."""
    folder = tmp_path / "sysctl.d"
    folder.mkdir()
    monkeypatch.setattr(hugepages, "SYSCTL_PLACES", (f"{folder}/*.conf",))

    def write(number, name="50-virtual-machines.conf"):
        (folder / name).write_text(f"# for them\nvm.nr_hugepages={number}\n")
        return str(folder / name)
    return write


def in_use(pages, free, promised=0):  # noqa: F811
    folder = pages.file(SMALL).parent
    (folder / "free_hugepages").write_text(str(free))
    (folder / "resv_hugepages").write_text(str(promised))


def test_fewer_pages_than_now_need_a_yes(pages, others):  # noqa: F811
    pages.file(SMALL).write_text("8192")
    file = others(8192)
    in_use(pages, 8000)
    r = pages.set(1024)
    d = r.get_json()
    assert (r.status_code, d["code"], d["can_force"]) == (
        409, "FEWER_PAGES", True)
    assert "8,192 pages of 2 MB are set aside now, and 192 of them are in " \
           "use" in d["error"]
    assert file in d["error"]
    assert pages.now(SMALL) == 8192 and not pages.sysctl.exists()
    assert pages.set(1024, force="true").status_code == 409

    assert pages.set(1024, force=True).status_code == 200
    assert pages.now(SMALL) == 1024


def test_more_pages_need_none(pages, others):  # noqa: F811
    pages.file(SMALL).write_text("512")
    others(512)
    assert pages.set(1024).status_code == 200


@pytest.mark.parametrize("why", ["", "used", "promised", "other file",
                                 "changed by hand"])
def test_pages_that_only_netgen_has_can_go(pages, others, why):  # noqa: F811
    """Released clients can not say "all the same"."""
    assert pages.set(4096).status_code == 200
    in_use(pages, 4000 if why == "used" else 4096,
           8 if why == "promised" else 0)
    if why == "other file":
        others(100)
    if why == "changed by hand":
        pages.file(SMALL).write_text("5000")
    others(0, "60-none.conf")
    assert pages.set(1024).status_code == (409 if why else 200)


@pytest.mark.parametrize("nothing", [0, "0"])
def test_nothing_gives_all_pages_back(server, pages, nothing):  # noqa: F811
    assert pages.set(1024).status_code == 200
    server.host.commands.clear()
    r = pages.set(nothing)
    assert (r.status_code, r.get_json()["success"]) == (200, True)
    assert pages.now(SMALL) == 0
    # No line with 0: it would win over the file of another program.
    assert not pages.sysctl.exists() and r.get_json()["persist_path"] is None
    assert not server.host.ran("mount")


def test_nothing_of_the_other_size_leaves_the_rest(pages):  # noqa: F811
    pages.set(1024)
    pages.set(4, "1GB")
    assert pages.set(0, "1GB").status_code == 200
    assert (pages.now(SMALL), pages.now(GB)) == (1024, 0)
    assert pages.sysctl.exists() and not pages.tmpfiles.exists()


@pytest.mark.parametrize("wrong", [True, False, None, "x", "", -1, 1.5, [4]])
def test_what_is_not_a_number_of_pages(pages, wrong):  # noqa: F811
    pages.file(SMALL).write_text("7")
    r = pages.set(wrong)
    assert r.status_code == 400 and "num_pages" in r.get_json()["error"]
    assert pages.now(SMALL) == 7


# ─────────────────────────────── the window

REFUSED = (409, {"success": False, "code": "FEWER_PAGES", "can_force": True,
                 "error": "8,192 pages of 2 MB are set aside now."})
ANSWER = """
clicked = []
def answer(box):
    clicked.append([box.text(), box.informativeText(), box.defaultButton().text()])
    next(b for b in box.buttons() if b.text().replace("&", "") == CLICK).click()
QMessageBox.exec_ = answer
"""


@pytest.mark.parametrize("click, sent", [
    ("Cancel", [None]), ("Set anyway", [None, True])])
def test_the_window_asks_before_it_takes_them(click, sent):
    out = client(f"CLICK = {click!r}\n" + ANSWER + """
w._perform_configure_hugepages(SERVERS[0].url, 1024)
wait(lambda: clicked); pump(1.2)
say(clicked=clicked, sent=[b.get("force") for b in asked("/api/dpdk/hugepages")])
""", {"/api/dpdk/hugepages": REFUSED})
    assert out["sent"] == sent
    text, more, default = out["clicked"][0]
    assert "were not set" in text and default == "Cancel"
    assert "8,192 pages of 2 MB are set aside now." in more
    # After the yes there is no second question, only what the server says.
    assert len(out["clicked"]) == 1 and len(out["boxes"]) == len(sent) - 1


def test_the_window_can_give_all_back():
    out = client("""
def none(window):
    window.findChild(QComboBox).setCurrentText("0")
    say(text=[l.text() for l in window.findChildren(QLabel)])
user("Configure Hugepages", "OK", none)
w.configure_hugepages()
wait(lambda: BOXES)
say(sent=asked("/api/dpdk/hugepages"))
""", {"/api/dpdk/hugepages": {"success": True, "requested": 0,
                              "actual_allocated": 0, "page_size": "2MB"}})
    assert out["sent"] == [{"num_pages": 0, "page_size": "2MB"}]
    assert any("given back" in text for text in out["text"])
    assert "are given back" in out["boxes"][0][2]
