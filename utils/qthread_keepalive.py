"""Process-global QThread keepalive registry.

Why this exists
---------------
On PyQt5 5.15.11 + Python 3.14 (the client's runtime), a QThread whose
last Python reference is dropped *during the window between ``run()``
returning and Qt's internal QThreadPrivate teardown completing* gets its
C++ object deleted by PyQt's wrapper destructor while Qt still thinks the
thread is running. Qt then aborts the process with:

    QThread: Destroyed while thread is still running

This bit the client repeatedly on startup (interface fetch, stream
auto-start, stats polling) and the codebase had already worked around an
earlier instance by *disabling* the devices-tab auto-refresh timer
(see widgets/devices_tab.py reload_devices_from_servers).

``QObject.setParent()`` fixes it **only when the worker and the intended
parent live on the same thread** — a QObject child must share its
parent's thread affinity. Workers spawned from a background
``threading.Thread`` (e.g. a monitor callback) can't be parented to the
main-thread window, so setParent silently no-ops and the race remains.

The bulletproof, thread-agnostic fix: keep a *process-global* strong
reference to every worker so Python never GCs the wrapper during the
race window. To bound the resulting leak, ``keep()`` trims workers that
finished more than ``_TRIM_AGE_S`` ago — long past the teardown window,
so their deletion is safe — and hands the C++ destruction to Qt via
``deleteLater()``.

A worker also stays until the window knows of its end. What it sent before
that waits in the window's queue, and PyQt reads such an answer with the help
of the worker's class: with a window that was held up for longer than
``_TRIM_AGE_S`` the client ended with a segmentation fault.

Usage
-----
    from utils.qthread_keepalive import keep
    worker = MyWorker(...)
    keep(worker)          # <-- in place of setParent / deleteLater
    worker.start()
"""

import time as _time
import logging as _logging

_logger = _logging.getLogger(__name__)

# Strong refs to every live (or recently-finished) worker.
_KEEP = []

# Trim only when the registry grows past this — amortises the scan cost.
_TRIM_THRESHOLD = 40

# A worker is safe to delete once it's not running AND has been parked
# at least this long. The post-run() teardown completes in microseconds;
# 30 s is paranoia margin so we never delete inside the race window.
_TRIM_AGE_S = 30.0


def keep(worker):
    """Register ``worker`` so Python never GCs it during the QThread
    destructor race window. Returns ``worker`` for call chaining.

    Idempotent: registering the same worker twice (e.g. an explicit
    keep() call plus the QThread.start monkeypatch from install()) only
    records it once. Safe to call from any thread — the registry is a
    plain list and the GIL serialises the append. The optional trim only
    ``deleteLater()``s workers that finished long ago, which Qt processes
    on the main thread's event loop regardless of which thread scheduled
    it.
    """
    # Dedup by identity — cheap because the list is bounded by the trim.
    for w in _KEEP:
        if w is worker:
            if getattr(w, "_ended_at", None):
                w._ended_at.clear()     # it starts once more
            return worker
    try:
        worker._kept_at = _time.monotonic()
        worker._ended_at = _listen_for_its_end(worker)
    except Exception:
        # Exotic worker that doesn't allow attribute set — still keep it,
        # it just won't be eligible for the age-based trim (we treat
        # missing _kept_at as "just kept").
        pass
    _KEEP.append(worker)

    if len(_KEEP) > _TRIM_THRESHOLD:
        _trim()
    return worker


def _listen_for_its_end(worker):
    """A list that gets the time at which the window heard of the worker's end:
    that comes after all that the worker sent. None for a worker of a thread
    without a loop of events, which would never hear of it."""
    from PyQt5.QtCore import QCoreApplication
    app = QCoreApplication.instance()
    if app is None or worker.thread() != app.thread():
        return None
    heard = []      # not the worker itself: the connection would keep it alive
    worker.finished.connect(lambda: heard.append(_time.monotonic()))
    return heard


_INSTALLED = False


def install():
    """Monkeypatch ``QThread.start`` so EVERY QThread in the process
    auto-registers in the keepalive on start — no per-call-site changes
    needed. Call once, as early as possible at client startup, before
    any QThread is created.

    This is the comprehensive form of the fix: individual ``keep()``
    calls cover the sites we know about, but a single app can spawn
    QThreads from dozens of widgets/dialogs/monitors, and any one of
    them hitting the destructor race aborts the whole process. Patching
    ``start`` catches them all, including workers that don't even keep a
    local reference (``MyWorker().start()``).

    Idempotent and best-effort: if the PyQt build doesn't allow patching
    the method (it does on PyQt5 5.15.x), we log and continue — the
    explicit keep() call sites still protect the known hot paths.
    """
    global _INSTALLED
    if _INSTALLED:
        return True
    try:
        from PyQt5.QtCore import QThread
    except Exception as e:
        _logger.warning("[QTHREAD KEEPALIVE] PyQt5 import failed, not installing: %s", e)
        return False

    try:
        _orig_start = QThread.start

        def _keeping_start(self, *args, **kwargs):
            try:
                keep(self)
            except Exception:
                pass  # never let bookkeeping break a thread start
            return _orig_start(self, *args, **kwargs)

        QThread.start = _keeping_start
        _INSTALLED = True
        _logger.info("[QTHREAD KEEPALIVE] Installed QThread.start hook")
        return True
    except (TypeError, AttributeError) as e:
        # Some SIP builds disallow assigning to the type's method.
        _logger.warning(
            "[QTHREAD KEEPALIVE] Could not patch QThread.start (%s); "
            "relying on explicit keep() call sites instead", e
        )
        return False


def _trim():
    """Release this registry's strong ref to workers that finished
    > _TRIM_AGE_S ago.

    IMPORTANT: we deliberately do NOT call ``deleteLater()`` here.
    deleteLater() destroys the underlying C++ QThread immediately on the
    next event-loop pass — but a finished worker is very often still
    referenced elsewhere (e.g. ``self.arp_operation_worker`` on a tab),
    and force-deleting the C++ object turns every one of those Python
    references into a dangling wrapper. The next ``.isRunning()`` /
    ``.isFinished()`` on such a wrapper raises
    ``RuntimeError: wrapped C/C++ object ... has been deleted``, which —
    unhandled inside a Qt slot — aborts the process. (Exactly what bit
    the device-apply path after the keepalive landed.)

    The registry's only job is to hold a strong ref across the
    post-run() teardown race window. Once a worker has been finished for
    > _TRIM_AGE_S the race is long over, so we simply stop holding our
    ref and let ordinary Python refcounting / Qt parent-child cleanup
    delete the C++ object when the LAST owner releases it — by which
    point no thread is running and no wrapper is left dangling.
    """
    now = _time.monotonic()
    survivors = []
    for w in _KEEP:
        try:
            running = w.isRunning()
        except RuntimeError:
            # C++ side already gone (a legitimate owner deleted it) —
            # drop our dead wrapper from the registry.
            continue
        except Exception:
            survivors.append(w)
            continue

        ended_at = getattr(w, "_ended_at", None)
        if ended_at is None:
            since = getattr(w, "_kept_at", now)
        else:
            since = ended_at[-1] if ended_at else now
        if (not running) and (now - since > _TRIM_AGE_S):
            # Safe to stop tracking — DON'T deleteLater (see docstring).
            # Dropping our ref lets the object die naturally once every
            # other owner has also released it.
            continue
        survivors.append(w)

    dropped = len(_KEEP) - len(survivors)
    if dropped:
        _logger.debug("[QTHREAD KEEPALIVE] released %d finished worker(s); %d live",
                      dropped, len(survivors))
    _KEEP[:] = survivors


def live_count():
    """Number of workers currently held (for diagnostics/tests)."""
    return len(_KEEP)
