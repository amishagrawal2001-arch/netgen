"""The VXLAN table showed "2026-05-01T14:03:59.808511+00:00"."""
import time

import pytest

from utils.local_time import local_time


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="no tzset")
@pytest.mark.parametrize("stored, shown", [
    ("2026-05-01T14:03:59.808511+00:00", "2026-05-01 07:03:59"), ("2026-05-01T14:03:59Z", "2026-05-01 07:03:59"),
    ("2026-05-01T14:03:59", "2026-05-01 07:03:59"), ("", ""), (None, ""), ("just now", "just now")])
def test_the_time_is_that_of_the_user(monkeypatch, stored, shown):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        assert local_time(stored) == shown
    finally:
        monkeypatch.undo()
        time.tzset()
