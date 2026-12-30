"""Both API guides (API_GUIDE.md, and Help → API Guide… in the client) tell what
the server does: every call is there, no call that it doesn't have, and the
examples work."""
import json
import os
import re
import subprocess
import sys
import textwrap

import pytest

import tests.admin_console_host  # noqa: F401  sets the database before the server's import
import run_tgen_server as srv

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(HERE, "API_GUIDE.md"), encoding="utf-8") as file:
    GUIDE = file.read()


def same(path):
    """A path with its placeholders all alike"""
    return re.sub(r"<[^>]*>|\{[^}]*\}", "<>", path)


def calls():
    """{path: its methods}. Some are only there when the server has started, so
    they are read from its code."""
    found = {}
    for rule in srv.app.url_map.iter_rules():
        if rule.endpoint != "static":
            found.setdefault(rule.rule, set()).update(rule.methods - {"HEAD", "OPTIONS"})
    with open(srv.__file__, encoding="utf-8") as code:
        for path, methods in re.findall(
                r"""^    @app\.route\(\s*['"]([^'"]+)['"](?:,\s*methods=\[([^\]]*)\])?""", code.read(), re.M):
            found.setdefault(path, set()).update(re.findall(r"\w+", methods) or ["GET"])
    return found


CALLS = calls()
ROUTES = sorted({same(path): path for path in CALLS}.items())
TEXT = same(GUIDE).replace("&amp;", "&")


@pytest.mark.parametrize("path, rule", ROUTES, ids=[rule for _path, rule in ROUTES])
def test_every_call_is_in_the_guide(path, rule):
    if path == "/api/l2/<>/start":
        path = "/api/l2/lacp/start"         # the guide has one for each protocol
    assert re.search(re.escape(path) + r"(?![\w/<])", TEXT), f"{rule} is not in API_GUIDE.md"


def test_no_call_in_the_guide_that_the_server_does_not_have():
    paths = {path for path, _rule in ROUTES}
    named = set(re.findall(r"^\| [A-Z, ]+ \| `(/[^`?]*)", TEXT, re.M))
    assert len(named) > 250
    assert {p for p in named - paths if not re.fullmatch(r"/api/l2/\w+/start", p)} == set()


def test_the_methods_in_the_guide_are_right():
    has = {}
    for path, methods in CALLS.items():
        has.setdefault(same(path), set()).update(methods)
    said = {}
    for methods, path in re.findall(r"^\| ([A-Z, ]+) \| `(/[^`?]*)", TEXT, re.M):
        said.setdefault(path, set()).update(methods.replace(" ", "").split(","))
    wrong = {path: (sorted(said[path]), sorted(has[path])) for path in said
             if path in has and not said[path] <= has[path]}
    assert wrong == {}


def test_the_port_is_the_one_of_the_server():
    from widgets.stream_dialog import _API_GUIDE_HTML
    for text in (GUIDE, _API_GUIDE_HTML):
        assert "5051" not in text and ":5050" in text


def test_the_start_example_can_be_built():
    example = next(json.loads(e) for e in re.findall(r"```json\n(.*?)```", GUIDE, re.S)
                   if e.startswith('{"streams": {"ens1f0": [{'))
    (port, (stream,)), = example["streams"].items()
    assert srv._why_not_built(stream, port) is None


def test_the_links_inside_the_guide_lead_somewhere():
    names = {re.sub(r"[^\w\- ]", "", h.lower()).strip().replace(" ", "-")
             for h in re.findall(r"^#+ (.+)$", GUIDE.replace("&amp;", "&"), re.M)}
    assert set(re.findall(r"\]\(#([^)]+)\)", GUIDE)) - names == set()
    for path in re.findall(r"\]\((?!#|https?:)([^)]+)\)", GUIDE):
        assert os.path.exists(os.path.join(HERE, path.split("#")[0])), path


def test_the_client_guide_names_no_call_that_is_gone():
    import html
    from widgets.stream_dialog import _API_GUIDE_HTML
    text = same(html.unescape(re.sub(r"</?(?!lt)\w[^>]*>", " ", _API_GUIDE_HTML)))
    known = [re.escape(path).replace("<>", r"[^/\s]+") + "$" for path, _rule in ROUTES]
    named = {p.rstrip(".,:;/") for p in re.findall(r"/api/[\w\-/<>{},|.]+", text)}
    gone = {p for p in named if not any(re.match(k, p) for k in known)
            and not any(path.startswith(p) for path, _rule in ROUTES)       # "/api/dpdk/…"
            and "," not in p and "|" not in p
            and not re.search(r"/<>(/|$)", p)}      # "/api/evpn/{type2,type5}/clear" and the like
    assert gone == set()


# ---- Save Python Example… ----

WINDOW = """
    import os, sys
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PyQt5.QtCore import Qt, QTimer
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox, QPushButton, QWidget
    app = QApplication([])
    from widgets import python_example, stream_dialog
    folder = sys.argv[1]
    parent = QWidget()
    parent.server_interfaces = [{"address": "http://tgen-9:5050", "online": False},
                                {"address": "http://tgen-2:5050/", "online": True}]
    said, boxes = {}, []
    def button(window, text):
        return next(b for b in window.findChildren(QPushButton) if b.text().replace("&", "") == text)
    def later(work, ms=50):
        QTimer.singleShot(ms, work)
"""


def in_a_window(tmp_path, rest):
    code = textwrap.dedent(WINDOW) + textwrap.dedent(rest) + "\nimport json; print(json.dumps(said))"
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path)], cwd=HERE, text=True,
                          capture_output=True, timeout=100, env={**os.environ, "HOME": str(tmp_path)})
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.splitlines()[-1])


def test_the_example_is_saved_from_the_guide_and_works(tmp_path):
    said = in_a_window(tmp_path, """
        asked = []
        QFileDialog.getSaveFileName = lambda *a: asked.append(a[2]) or (folder + "/my example.py", "")
        def box():
            window = app.activeModalWidget()
            said.update(title=window.windowTitle(), text=window.line.text())
            button(window, "Copy Command").click()
            said.update(copied=app.clipboard().text(), open=window.isVisible())
            button(window, "Close").click()
        def guide():
            window = app.activeModalWidget()
            later(box)
            button(window, "Save Python Example…").click()
            said["guide"] = window.isVisible()
            window.accept()
        later(guide, 300)
        stream_dialog.show_api_guide(parent)
        said["asked"] = os.path.basename(asked[0])
    """)
    path = f"{tmp_path}/my example.py"
    assert said["asked"] == "netgen_example.py" and said["guide"] and said["open"]
    assert said["copied"] == f"python3 '{path}' http://tgen-2:5050"
    assert said["title"] == "Python Example Saved" and said["text"] == said["copied"]
    with open(path, "rb") as saved, open(os.path.join(
            HERE, "resources", "examples", "netgen_example.py"), "rb") as own:
        assert saved.read() == own.read()
    assert subprocess.run([sys.executable, path, "--help"], capture_output=True).returncode == 0


def test_a_place_that_can_not_be_written_is_said(tmp_path):
    said = in_a_window(tmp_path, """
        QFileDialog.getSaveFileName = lambda *a: (folder + "/not there/x.py", "")
        QMessageBox.warning = lambda _p, title, text: said.update(title=title, text=text)
        python_example.save_example(parent, parent)
        QFileDialog.getSaveFileName = lambda *a: ("", "")
        python_example.save_example(parent, parent)         # Cancel: nothing happens
    """)
    assert said["title"] == "Not Saved" and "not there/x.py" in said["text"]
    assert "No such file" in said["text"] and "Errno" not in said["text"]


def test_enter_searches_and_does_not_close_the_guide(tmp_path):
    said = in_a_window(tmp_path, """
        from PyQt5.QtWidgets import QLineEdit
        def search():
            window = app.activeModalWidget()
            box = window.findChild(QLineEdit)
            QTest.keyClicks(box, "netgen_example")
            QTest.keyClick(box, Qt.Key_Return)
            said["open"] = window.isVisible()
            window.accept()
        later(search, 300)
        stream_dialog.show_api_guide(parent)
    """)
    assert said["open"]


def test_the_command_on_windows():
    from widgets.python_example import command
    assert command(r"C:\Users\me\x y.py", "http://t:5050", True) == r'py "C:\Users\me\x y.py" http://t:5050'
