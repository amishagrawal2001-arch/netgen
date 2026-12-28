"""Wait for a request in a thread while the window goes on working."""
from PyQt5.QtCore import QEventLoop, QTimer


def run_and_wait(worker):
    """Start this QThread and come back when it has ended.

    This was `loop.exec_()` with the end of the thread as `loop.quit`. Such waits
    lie in each other: while Start waits, the time of a stream runs out and its
    Stop waits as well. With a processEvents() in between, the outer ones missed
    their quit on a Mac, and Start never came back although every answer was
    there. Each round looks at the thread itself now.
    """
    loop, tick = QEventLoop(), QTimer()
    worker.finished.connect(loop.quit)      # wakes the wait
    tick.start(100)                         # and so does this, whatever happens
    worker.start()
    while not worker.isFinished():
        loop.processEvents(QEventLoop.AllEvents | QEventLoop.WaitForMoreEvents)
    tick.stop()
    worker.wait()       # fully done before its attributes are read
