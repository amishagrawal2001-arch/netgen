"""Slow work beside the window, for the Devices tab, the tabs of its protocols
and their dialogs: the window stays usable while a server is asked.
"""
import logging
import threading

from PyQt5 import sip
from PyQt5.QtCore import QThread, pyqtSignal
from PyQt5.QtWidgets import QDialog

from utils.qthread_keepalive import keep

logger = logging.getLogger(__name__)


class _Worker(QThread):
    answered = pyqtSignal(object, object)       # what work() returned, or its exception

    def __init__(self, work):
        super().__init__()
        self._work = work

    def run(self):
        answer, error = None, None
        try:
            answer = self._work()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[BACKGROUND] {exc.__class__.__name__}: {exc}")
            error = exc
        self.answered.emit(answer, error)


_running = []
_turns = {}         # {device id: an Event, set when its last request is over}


def in_background(window, work, then, doing="", closed=None, devices=()):
    """work() runs in a thread, then ``then(answer, error)`` in the window's
    thread. If `window` (the Devices tab or a dialog) was closed meanwhile,
    ``closed(answer, error)`` instead: it must not touch the window.
    `doing` is shown in the status bar until then.

    `devices`: ids of the devices that work() changes on a server. What asks
    for the same ones later waits: see wait_for_turn(). A message box waits for
    a click, so then() returns a function that shows it: it is called when the
    others can go on."""
    turn = threading.Event()
    before = {_turns.get(device): None for device in devices}
    _turns.update(dict.fromkeys(devices, turn))

    def in_turn():
        for earlier in filter(None, before):
            earlier.wait()
        return work()

    worker, gone = keep(_Worker(in_turn)), []
    if isinstance(window, QDialog):
        window.finished.connect(lambda _result: gone.append(True))
    main_window = getattr(window, "main_window", None)
    if doing:
        tell(window, doing, 0)

    def answered(answer, error):
        _running.remove(worker)
        if doing:
            _forget(window, doing)
        try:
            if gone or sip.isdeleted(window) or getattr(main_window, "_is_closing", False):
                then_say = closed(answer, error) if closed is not None else None
            else:
                then_say = then(answer, error)
        finally:
            turn.set()
            for device in devices:
                if _turns.get(device) is turn:
                    del _turns[device]
        if callable(then_say):
            then_say()

    worker.answered.connect(answered)
    _running.append(worker)
    worker.start()
    return worker


def side_by_side(work, items, at_once=None):
    """[work(item)] with a thread for each item, or for `at_once` of them at a
    time. In a thread itself. They are daemons: Python would wait for others
    before it ends, however slow a server is."""
    answers = [None] * len(items)
    places = iter(range(len(items)))

    def some():
        for place in places:
            answers[place] = work(items[place])

    threads = [threading.Thread(target=some, daemon=True)
               for _ in range(min(len(items), at_once or len(items)))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return answers


def wait_for_turn(devices):
    """In a thread, before a server is asked to change these devices (dicts):
    wait until what in_background() asks for them is done. A Delete that is
    still under way would take away again what an Apply after it brings."""
    for device in devices:
        turn = _turns.get(device.get("device_id"))
        if turn is not None:
            turn.wait()


def busy():
    """Whether something that in_background() started has no answer yet."""
    return bool(_running)


def _status_bar(widget):
    while widget is not None and not sip.isdeleted(widget):
        if callable(getattr(widget, "statusBar", None)):
            return widget.statusBar()
        widget = getattr(widget, "main_window", None) or widget.parent()
    return None


def tell(widget, text, milliseconds=8000):
    """A line in the status bar of the window that `widget` belongs to."""
    bar = _status_bar(widget)
    if bar is not None:
        bar.showMessage(text, milliseconds)


def _forget(widget, text):
    bar = _status_bar(widget)
    if bar is not None and bar.currentMessage() == text:
        bar.clearMessage()
