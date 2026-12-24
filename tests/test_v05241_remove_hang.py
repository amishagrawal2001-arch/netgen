"""v0.5.241 — /api/device/remove hangs forever on DHCP-mode devices;
UI shows "removed" then row REAPPEARS on refresh.

Operator on srv06 2026-08-31 reported: after clicking Remove on a
DHCP client row, the row disappeared briefly then came back on the
next refresh. Both DHCP client Remove AND DHCP server Remove
exhibited the same behavior.

Trace on srv06:
  23:19:37 POST /api/device/remove from client
  23:19:37 [DEVICE REMOVE] Successfully cleaned up VXLAN
  23:19:37 [DHCP] Stopping DHCP client before removing device …
  (…never returns…)

`stop_dhcp_client` hung indefinitely. The client's 10s HTTP
timeout gave up, but the server thread kept blocking. The
`device_db.remove_device` call at the END of remove_device()
was NEVER reached, so the DB row survived. Next `refresh_dhcp_status`
re-fetched the row and put it back in the UI.

Root cause (utils/dhcp.py `_run_command`):
  container.exec_run() has NO timeout enforcement. The `timeout`
  parameter was ONLY honored on the subprocess.run() branch. When
  dhclient's `-r` release blocks (e.g., waiting for DHCPRELEASE
  ack from an unreachable server on a stuck-in-Requesting client),
  the entire request thread freezes.

Fix (this ship):
- `_run_command` container path: run exec_run() in a
  threading.Thread and enforce `timeout` on `thread.join()`.
  Return exit_code=124 (conventional shell "timeout") on
  expiry so callers can move on. The lingering exec inside the
  container continues to run on its own — cheap price vs. a
  hung request.
- Client-side `_remove_device_from_server`: timeout bumped
  10s → 60s so even a slow-but-not-hanging server-side remove
  fits. Failure paths (timeout, non-200, "status:partial")
  now surface a QMessageBox instead of silent logger.debug —
  the operator sees WHY the row reappeared, not just that
  it did.

Same bug affected DHCP server Remove: same `_run_command`
container path, same missing timeout.
"""

from pathlib import Path
import re

import requests

REPO = Path(__file__).resolve().parents[1]
DHCP = (REPO / "utils" / "dhcp.py").read_text()
TAB = (REPO / "widgets" / "devices_tab.py").read_text()


# --- Server-side timeout enforcement ---------------------------------


def test_run_command_container_path_uses_threading():
    """The container path must wrap exec_run in a thread so we can
    enforce a timeout via thread.join()."""
    assert "import threading" in DHCP
    idx = DHCP.find("def _run_command(")
    end = DHCP.find("\ndef ", idx + 1)
    body = DHCP[idx:end if end > 0 else idx + 6000]
    # The v0.5.241 marker.
    assert "v0.5.241" in body
    # Thread-based enforcement.
    assert "threading.Thread(" in body
    assert "_t.join(timeout=" in body
    assert "if _t.is_alive():" in body


def test_run_command_container_timeout_returns_124():
    """On timeout, return exit_code=124 (shell's `timeout` exit
    convention) so callers can detect this without raising."""
    idx = DHCP.find("def _run_command(")
    end = DHCP.find("\ndef ", idx + 1)
    body = DHCP[idx:end if end > 0 else idx + 6000]
    assert "returncode=124" in body
    # Timeout is surfaced in stderr for downstream logging.
    assert 'stderr=f"docker exec timed out after {timeout}s"' in body


def test_run_command_container_check_true_raises_on_timeout():
    """When called with check=True, timeout should raise
    TimeoutExpired so caller can catch normally."""
    idx = DHCP.find("def _run_command(")
    end = DHCP.find("\ndef ", idx + 1)
    body = DHCP[idx:end if end > 0 else idx + 6000]
    assert "subprocess.TimeoutExpired(exec_cmd, timeout)" in body


# --- Client-side timeout + error surfacing ---------------------------


def _remove(answer):
    """What the client says about a Remove that the server answers with
    `answer`, and [(path, timeout)] of its requests."""
    from types import SimpleNamespace
    from unittest.mock import patch
    from widgets.devices_tab import DevicesTab
    asked = []

    def post(url, json=None, timeout=None):
        asked.append((url.rsplit("/", 1)[1], timeout))
        if url.endswith("/remove") and isinstance(answer, Exception):
            raise answer
        code, body = answer if url.endswith("/remove") else (200, {})
        return SimpleNamespace(status_code=code, json=lambda: body, text=str(body))

    with patch("widgets.devices_tab.requests.post", post):
        try:
            problem = DevicesTab._remove_device_from_server(
                SimpleNamespace(_normalize_iface_label=lambda s: s), "http://127.0.0.1:1",
                {"Interface": "TG 0 - p0", "protocols": ["DHCP"]}, "id-1", "dev1")
        except requests.exceptions.RequestException as exc:
            problem = exc
    return problem, asked


def test_client_waits_60_s_for_cleanup_and_remove():
    """10 s was not enough: the server stops DHCP and containers first."""
    problem, asked = _remove((200, {"status": "removed", "database_removed": True}))
    assert problem == ""
    assert [(path, limit[1]) for path, limit in asked] == [("cleanup", 60), ("remove", 60)]


def test_client_remove_surfaces_partial_status():
    """HTTP 200 with status "partial" or database_removed False is no removal."""
    for body in ({"status": "partial", "database_removed": True},
                 {"status": "removed", "database_removed": False}):
        assert "only a part" in _remove((200, body))[0]


def test_client_remove_surfaces_timeout_explicitly():
    """A timeout reaches the worker, which tells the user what happened."""
    from widgets.devices_tab import request_error_reason
    problem, _ = _remove(requests.exceptions.ReadTimeout("read timed out"))
    assert request_error_reason(problem) == "the server did not answer in time"
    worker = TAB[TAB.index("class DeviceRemoveWorker("):]
    assert "problem = request_error_reason(exc)" in worker[:worker.index("\nclass ")]


def test_client_remove_surfaces_non_200_error():
    """The user sees why the server refused, or at least its HTTP status."""
    assert _remove((500, {"error": "the container does not stop"}))[0] == "the container does not stop"
    assert "HTTP 502" in _remove((502, None))[0]


# --- Metadata --------------------------------------------------------


def test_version_bumped():
    src = (REPO / "pyproject.toml").read_text()
    m = re.search(r'^version = "(\d+)\.(\d+)\.(\d+)"', src, re.MULTILINE)
    assert m and (int(m.group(1)), int(m.group(2)), int(m.group(3))) >= (0, 5, 241)
