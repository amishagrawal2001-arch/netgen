"""Shared pytest fixtures.

Split into two groups:

* Path / directory helpers — used by the existing server-side tests
  (preserved verbatim from the original conftest).

* GUI test scaffolding — `qapp` (session-scoped, offscreen QApplication)
  and `client_stub` (factory that builds a minimal stub of the client's
  StreamControl + ServerSection mixins on a QWidget base). The stub
  pattern replaces the ~30-line headless harness that was being copy-
  pasted into every regression repro — see test_client_stream_ops.py
  for what it makes possible.
"""

import atexit
import os
import shutil
import sys
import tempfile

import pytest

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# No test may use the home folder of the person who runs it: they wrote into the
# license log there, and renewed the sign-in at the real license server. This
# is before the first import of netgen, which looks the folder up once.
if not os.environ.get("NETGEN_TEST_HOME"):
    os.environ["NETGEN_TEST_HOME"] = tempfile.mkdtemp(prefix="netgen-test-home-")
    atexit.register(shutil.rmtree, os.environ["NETGEN_TEST_HOME"], ignore_errors=True)
os.environ["HOME"] = os.environ["NETGEN_TEST_HOME"]

# DPDK and Netgen AI need a license. Here it is the trial, as for a new user.
try:
    from utils import license as _license
except ImportError:
    pass
else:
    if _license.can_start_trial():
        _license.start_trial()

# No test may start a container on the computer that it runs on: with the
# netgen-frr image there, one of them started a real privileged one.
if not os.environ.get("NETGEN_TEST_DOCKER"):
    try:
        import docker.errors
        from docker.models.containers import ContainerCollection
    except ImportError:
        pass
    else:
        def _no_container(_self, image, *_a, **_kw):
            raise docker.errors.ImageNotFound(f"{image}: not in the tests")
        ContainerCollection.run = ContainerCollection.create = _no_container

# As the client does when it starts: a window that a test left behind can still
# start a thread, and without this Qt ends the whole program when nobody keeps it.
try:
    from utils.qthread_keepalive import install as _keep_threads
except ImportError:
    pass
else:
    _keep_threads()


def _only_our_own_programs():
    """No test may stop a program that the tests did not start. Some of them
    use made-up process numbers such as 12345, and a real program can have
    that number. For the tests, such a process does not exist."""
    import subprocess

    import psutil
    if not hasattr(os, "killpg"):
        return      # Windows
    me, started, began = os.getpid(), set(), psutil.Process().create_time()
    start, real = subprocess.Popen.__init__, {n: getattr(os, n) for n in ("kill", "killpg", "getpgid")}

    def popen(self, *args, **kwargs):
        start(self, *args, **kwargs)
        started.add(self.pid)

    def is_ours(pid):
        if pid in (0, me) or pid in started:
            return True
        try:
            process = psutil.Process(pid)
            if any(p.pid == me for p in process.parents()):
                return True
            # Left behind by a program that has ended: it is still in the
            # process group or the session of that one, or in ours.
            return process.create_time() >= began and (
                real["getpgid"](pid) in started | {real["getpgid"](0)}
                or os.getsid(pid) in started | {os.getsid(0)})
        except (psutil.Error, OSError, ValueError, OverflowError):
            return False

    def guarded(name):
        def call(pid, *signal):
            if signal != (0,) and not is_ours(pid):
                raise ProcessLookupError(3, "No such process (not started by the tests)")
            return real[name](pid, *signal)
        return call
    subprocess.Popen.__init__ = popen
    for name in real:
        setattr(os, name, guarded(name))


_only_our_own_programs()


@pytest.fixture(autouse=True)
def _modules_put_back():
    """Some tests load utils.frr_docker again with a made-up docker. The tests
    after them patched one of the two modules, and the server used the other."""
    names = ("docker", "docker.errors", "utils.frr_docker")
    before = {name: sys.modules[name] for name in names if name in sys.modules}
    yield
    for name, module in before.items():
        if sys.modules.get(name) is not module:
            sys.modules[name] = module
            package, _, attribute = name.rpartition(".")
            if package:
                setattr(sys.modules[package], attribute, module)


@pytest.fixture(autouse=True)
def announced(monkeypatch):
    """[(interface, address, ...)] of Apply and Start. Without this a thread
    would send packets, seconds later, in the middle of another test."""
    from utils import mac_neighbors
    told = []
    monkeypatch.setattr(mac_neighbors, "announce", lambda *args: told.append(args))
    return told


# ──────────────────────────────────────────────────────────── path fixtures
@pytest.fixture
def project_root():
    """Return the project root directory path."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def utils_dir(project_root):
    """Return the utils directory path."""
    return os.path.join(project_root, "utils")


@pytest.fixture
def config_dir(project_root):
    """Return the config directory path."""
    return os.path.join(project_root, "config")


# ────────────────────────────────────────────────────────── GUI scaffolding


@pytest.fixture(scope="session")
def qapp():
    """Session-scoped offscreen QApplication for headless GUI tests.

    Force the offscreen Qt platform BEFORE the first QApplication is
    instantiated — otherwise PyQt would try to talk to the host's display
    (no display on CI / headless runs → crash).
    """
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.fixture
def asks_at_once(monkeypatch):
    """The stream dialog asks a server in a thread. Here the answer of
    requests.get, which a test replaces, is there at once, and no server is
    asked without that."""
    import requests
    from widgets.stream_dialog import AddStreamDialog

    def nobody(url, *_a, **_kw):
        raise ConnectionError("no server in this test")

    def get(_self, url, on_ok, on_err=None, timeout=3.0):
        try:
            answer = requests.get(url, timeout=timeout)
            problem = "" if answer.ok else "HTTP 500"
        except Exception as exc:
            problem = str(exc)
        if not problem:
            on_ok(dict(answer.json(), _status_code=200))
        elif on_err:
            on_err(problem)
    monkeypatch.setattr(requests, "get", nobody)
    monkeypatch.setattr(AddStreamDialog, "_stream_async_get", get)


@pytest.fixture
def client_stub(qapp):
    """Factory returning a fresh `_Stub` for client-side regression tests.

    The Stub composes the client's two big mixins — `StreamControl`
    (Streams-tab widgets / handlers) and `ServerSection` (server-tree +
    the `_do_update_stream_table` rebuild) — over a `QWidget` base, so
    Qt-parent-aware operations (selection models, focus, itemWidget)
    behave as they do in the real client. Every external handler the
    mixins reference is stubbed to a no-op so tests can call
    `copy_selected_stream`, `paste_stream_to_interface`, etc. without
    needing a live server, dialogs, or stats workers.

    Pass `streams=` to seed the model and `servers=` to override the
    default single-server `server_interfaces`. The tree is left at None
    (some tests build their own tree with the real itemWidget layout to
    exercise tg_id resolution).

    Modal `QMessageBox` calls are monkey-patched to no-ops so a guard
    failing open doesn't block the test runner.
    """
    from PyQt5.QtWidgets import QWidget
    from PyQt5 import QtWidgets
    from traffic_client.stream_control import TrafficGenClientStreamControl
    from traffic_client.server_section import TrafficGenClientServerSection

    # Every handler `setup_stream_section` wires up (button slots etc.)
    # and every mixin attribute touched during a rebuild. Stubbed at the
    # class level so all instances share them.
    NO_OP_HANDLERS = (
        "open_add_stream_dialog", "edit_selected_stream", "remove_selected_stream",
        "start_stream", "stop_stream", "_toggle_all_streams", "apply_stream",
        "update_all_streams_toggle_ui", "handle_enabled_combo_change",
        "handle_flow_tracking_change", "update_stream_empty_state",
        "ensure_unique_stream_ids", "_find_table_row",
        "_prepare_tx_rate", "_prepare_duration", "_streams_in_flight",
    )

    class _Stub(TrafficGenClientStreamControl,
                TrafficGenClientServerSection, QWidget):
        def __init__(self, streams=None, servers=None):
            QWidget.__init__(self)
            self.streams = streams or {}
            self.server_interfaces = servers or [
                {"tg_id": "0", "address": "http://1.1.1.1", "online": True}
            ]
            self.selected_servers = list(self.server_interfaces)    # ticked
            self.server_tree = None

    for name in NO_OP_HANDLERS:
        setattr(_Stub, name, (lambda self, *a, **k: None))

    # _alloc_stream_id is called from paste — give it a real (uuid) impl
    # so pasted streams get unique IDs.
    import uuid
    _Stub._alloc_stream_id = lambda self, extra_used=None: str(uuid.uuid4())

    # Silence modal dialogs in headless runs.
    QtWidgets.QMessageBox.warning = staticmethod(lambda *a, **k: None)
    QtWidgets.QMessageBox.information = staticmethod(lambda *a, **k: None)
    QtWidgets.QMessageBox.critical = staticmethod(lambda *a, **k: None)

    def _make(streams=None, servers=None):
        s = _Stub(streams=streams, servers=servers)
        s.setup_stream_section(s)
        return s

    return _make
