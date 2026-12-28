"""Wait for a request in a thread while the window goes on working."""
from PyQt5.QtCore import QAbstractEventDispatcher, QCoreApplication


def run_and_wait(worker):
    """Start this QThread and come back when it has ended.

    This was `loop.exec_()` with the end of the thread as `loop.quit`. Such waits
    lie in each other: while Start waits, the time of a stream runs out and its
    Stop waits as well. On a Mac a loop inside takes the quit of the ones around
    it, and Start never came back although every answer was there. So each round
    looks at the thread itself, and at the end the loop around this one, such as
    that of a dialog, is told to look whether it was closed meanwhile.
    """
    worker.start()
    while not worker.wait(10):          # milliseconds
        QCoreApplication.processEvents()
    dispatcher = QAbstractEventDispatcher.instance()
    if dispatcher is not None:
        dispatcher.interrupt()
