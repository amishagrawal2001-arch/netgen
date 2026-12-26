"""The guard in conftest.py: tests only stop what they started."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")


def test_a_program_of_somebody_else_does_not_exist():
    other = os.getppid()        # it is there, and it is not ours
    os.kill(other, 0)
    for call in (lambda: os.kill(other, signal.SIGCONT),
                 lambda: os.killpg(other, signal.SIGCONT), lambda: os.getpgid(other)):
        with pytest.raises(ProcessLookupError):
            call()


def test_our_own_can_be_stopped():
    one = subprocess.Popen(["sleep", "60"], start_new_session=True)
    assert os.getpgid(one.pid) == one.pid
    os.killpg(one.pid, signal.SIGTERM)
    assert one.wait(10) == -signal.SIGTERM
    # Started by a program that we started.
    two = subprocess.Popen(["/bin/sh", "-c", "sleep 60 & echo $!; wait"], stdout=subprocess.PIPE)
    child = int(two.stdout.readline())
    os.kill(child, signal.SIGTERM)
    assert two.wait(10) is not None
    two.stdout.close()
    # Its parent has ended.
    three = subprocess.run(["/bin/sh", "-c", "sleep 60 >/dev/null 2>&1 & echo $!"],
                           stdout=subprocess.PIPE)
    os.kill(int(three.stdout), signal.SIGTERM)
    time.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(child, signal.SIGTERM)
