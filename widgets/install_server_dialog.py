"""Install / Upgrade Server dialog — drives both paths from the client GUI.

Tab 1 — "Upgrade running server": uploads a wheel to /api/admin/upgrade_wheel
on a running server. Server pip-installs it and restarts itself via systemd.
Pure HTTP; no SSH.

Tab 2 — "Fresh install via SSH": SSHes (paramiko) into a bare Linux host,
puts the server package there, installs it as root, streams the output
back. Covers the green-field provisioning case. The package is the newest
GitHub release (downloaded by the server, or by this computer and copied
over) or a file on this computer (server tarball, or the older wheel +
install_ostg_complete.py).

Both tabs use background QThreads so the UI stays responsive while long
operations (pip install ~30 s, full install_ostg_complete.py ~15-45 min)
run. Output is appended into a read-only log pane as it arrives.

Several servers can be at work at the same time, each with a Run of its own
(widgets/server_runs.py). The window shows one of them.
"""

from __future__ import annotations

import atexit
import codecs
import contextlib
import functools
import html as _html
import os
import re
import shutil
import socket
import tempfile
import threading
import time
from shlex import quote as _shquote
from typing import Optional

from utils import install_log, package_lock, server_login, server_probe, server_release
from utils.qthread_keepalive import keep as _keep_thread
from utils.server_errors import response_reason
from utils.wide_form import WideForm
from widgets.install_check_dialog import CANCEL, DPDK_ONLY, InstallCheckDialog, SeveralCheckDialog
from widgets.install_log_view import InstallLogView, InstallLogWindow
from widgets.scroll_body import wheel_scrolls
from widgets.server_runs import (
    INSTALL, TEST, UPGRADE, Batch, PickServers, Result, Run, RunList, host_of, name_of, split_names, url_of,
)

from PyQt5.QtCore import QElapsedTimer, QObject, Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QRadioButton,
    QScrollArea, QSizePolicy, QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)


class _FitScrollArea(QScrollArea):
    """v0.5.428: scroll area whose height hint is the whole form's while
    its tab is showing, and its minimum while hidden.

    Qt's own QScrollArea hint stops at ~24 text lines, and a hidden
    tab's hint still sizes the shared QTabWidget. With the dialog's
    tabs taking only their hint (log takes the rest), this lets the
    Fresh install form get exactly the height it needs while it is
    showing, and the Upgrade tab hand that height to the log."""

    def sizeHint(self):  # noqa: N802 - Qt override
        hint = super().sizeHint()
        form = self.widget()
        if form is None:
            return hint
        if self.isVisibleTo(self.window()):
            hint.setHeight(form.sizeHint().height() + 2 * self.frameWidth())
        else:
            hint.setHeight(self.minimumSizeHint().height())
        return hint


class _DialogTabWidget(QTabWidget):
    """v0.5.428: tab widget that doesn't report height-for-width.

    QBoxLayout treats a height-for-width child's height as its
    *minimum*. The Fresh install page has a word-wrapped footer label,
    so the tabs would demand the whole form's height as a minimum and,
    on a short dialog, squeeze the log box below its floor (clipping
    its bottom). Pages still wrap their own labels; at the dialog's
    900px minimum width their size hints already cover what those
    labels need."""

    def hasHeightForWidth(self):  # noqa: N802 - Qt override
        return False


# ---------------------------------------------------------------------------
# Background workers
# ---------------------------------------------------------------------------


def _can_force(response) -> bool:
    """The server refuses because something runs, and would go on if told to."""
    try:
        return response.json().get("can_force") is True
    except Exception:  # noqa: BLE001
        return False


def _new_part(before: str, now: str) -> str:
    """What is new in a log of which the server sends only the last 64 KB."""
    if now.startswith(before):
        return now[len(before):]
    at = now.rfind(before[-200:]) if before else -1
    return now[at + len(before[-200:]):] if at >= 0 else now


class _Upgrades:
    """What both ways to upgrade a server do first. Their wheel_path may be a
    NewestWheel: this computer gets it from GitHub, as many a server has no
    way there. Or a LockedFile, which this computer opens."""

    fetching = False        # this computer looks or downloads; the server
                            # knows of nothing yet
    not_fetched = False     # there is no wheel, so nothing will be changed
    not_opened = False      # there is one, but this computer can't open it

    def _get_ready(self) -> bool:
        """Ask what must be asked, and have the wheel as a file. False when
        this ends here: a question, no wheel, or stopped."""
        newest = None if isinstance(self.wheel_path, str) else self.wheel_path
        if newest is not None:
            self.fetching = True
            if newest.release is None:
                self.status.emit("Checking the newest release...")
                if not self._from_github(newest.look_up):
                    return False
                self.log_chunk.emit("[client] The newest release on GitHub is "
                                    f"{newest.release.version}\n")
        name = newest.release.name if newest else os.path.basename(self.wheel_path)
        from_github = newest is not None and not newest.chosen
        wanted, here = self._parse_wheel_version(name) or "", self._running_version()
        if self._stop:
            return False
        if "older" not in self.agreed and server_probe.is_older(wanted, here):
            what = "newest release on GitHub" if from_github else "wheel"
            self.question = ("older", f"This server runs netgen {here}. The {what} has the "
                                      f"older version {wanted}. Install it anyway?")
        elif from_github and here == wanted and "same" not in self.agreed:
            self.question = ("same", f"This server runs netgen {here} already. That is the "
                                     f"newest version. Install it again?")
        if self.question[0]:
            self.finished_ok.emit(False)
            return False
        if here:
            self.log_chunk.emit(f"[client] The server runs netgen {here}\n")
        if newest is not None:
            if not newest.path:
                self.log_chunk.emit(f"[client] GET {newest.release.url}\n" if from_github else
                                    f"[client] Opening {name}\n")
                if not self._from_github(newest.download, self._show_download(newest.release),
                                         lambda: self._stop):
                    return False
                if from_github:
                    self.log_chunk.emit(f"[client] Downloaded {name}, its checksum is right\n")
                if newest.release.locked:
                    self.log_chunk.emit("[client] Opened it with the key for your license\n")
            self.wheel_path, self.fetching = newest.path, False
        return True

    def _from_github(self, work, *args) -> bool:
        """work(*args), a call of the NewestWheel or LockedFile. False after
        saying why it failed, or when the window was closed meanwhile, which
        says it."""
        try:
            work(*args)
        except Exception as e:  # noqa: BLE001 - one that nobody catches ends the client
            if not self._stop:
                self.reason = str(e) if isinstance(e, server_release.ServerReleaseError) else (
                    f"This computer could not get the new version: {str(e) or repr(e)}")
                self.not_fetched = True
                self.not_opened = isinstance(e, server_release.CantOpen)
                self.log_chunk.emit(f"[client] [ERROR] {self.reason}\n")
                if getattr(e, "detail", ""):
                    self.log_chunk.emit(f"[client] {e.detail}\n")
                self.status.emit("Not upgraded. Nothing was changed.")
                self.finished_ok.emit(False)
            return False
        return not self._stop

    def _show_download(self, release):
        """progress(done, total): one status update per MB."""
        shown = [-1]

        def progress(done: int, total: int) -> None:
            mb = done // (1024 * 1024)
            if mb != shown[0]:
                shown[0] = mb
                self.status.emit(f"This computer is downloading v{release.version}: "
                                 f"{mb} of {server_release.megabytes(total)} MB")
        return progress

    def _running_version(self) -> str:
        """What the server runs now; "" when it does not say."""
        try:
            import requests
            body = requests.get(f"{self.server_url}/api/health", timeout=5).json()
            return str(body.get("running_version") or body.get("netgen_version") or "")
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _parse_wheel_version(wheel_filename: str):
        """Extract the version from a wheel filename per PEP 427.
        Returns None when the filename doesn't follow the pattern.

        Example: ostg_trafficgen-0.5.23-py3-none-any.whl → '0.5.23'
        """
        import re as _re
        # PEP 427: name-version-...-platform.whl
        # Match the second segment between the first two hyphens.
        m = _re.match(r"^[A-Za-z0-9_.+]+-([0-9][^-]*)-", wheel_filename)
        return m.group(1) if m else None


class WheelUploadWorker(_Upgrades, QThread):
    """POST /api/admin/upgrade_wheel + poll /log until restart completes."""

    log_chunk = pyqtSignal(str)
    status = pyqtSignal(str)        # human-readable status updates
    finished_ok = pyqtSignal(bool)  # True = upgrade succeeded + restart OK
    # Distinct signal for "HTTP endpoint is broken or unreachable" so the
    # dialog can offer the SSH fallback (uses pip directly via paramiko,
    # bypassing the busted endpoint). Carries a short reason string for
    # the operator-facing prompt. Emitted IN ADDITION to finished_ok(False).
    http_endpoint_broken = pyqtSignal(str)

    def __init__(self, server_url: str, wheel_path: str, auth_token: str = "", agreed=()):
        super().__init__()
        self.server_url = server_url.rstrip("/")
        self.wheel_path = wheel_path
        self.auth_token = (auth_token or "").strip()
        self.agreed = tuple(agreed)
        self._stop = False
        # For the window, once this has ended. question: nothing was changed,
        # the user must agree first, and to what ("older", "same" or "running").
        self.question = ("", "")
        self.reason = ""    # why it failed, or what did not work besides
        self.runs = ""      # the version that runs afterwards

    def stop(self) -> None:
        self._stop = True

    def _auth(self, request):
        """The token of the window. As `auth` and not as a header, because
        the login that the client has for this server would replace that."""
        if self.auth_token:
            request.headers["Authorization"] = f"Bearer {self.auth_token}"
        return request

    def run(self) -> None:
        try:
            import requests
        except Exception as e:
            self.log_chunk.emit(f"[client] [ERROR] requests import failed: {e}\n")
            self.finished_ok.emit(False)
            return

        if not self._get_ready():
            return
        wheel_name = os.path.basename(self.wheel_path)
        wheel_size = os.path.getsize(self.wheel_path)

        # 1. Upload
        self.status.emit(f"Uploading {wheel_name} ({wheel_size/1024:.0f} KB)...")
        self.log_chunk.emit(f"[client] POST {self.server_url}/api/admin/upgrade_wheel\n")
        try:
            with open(self.wheel_path, "rb") as fh:
                r = requests.post(
                    f"{self.server_url}/api/admin/upgrade_wheel",
                    auth=self._auth,
                    files={"wheel": (wheel_name, fh, "application/octet-stream")},
                    # Older servers do not know "ask" and stop the traffic at once.
                    data={"force": "1"} if "running" in self.agreed else {"ask": "1"},
                    timeout=120,
                )
        except Exception as e:
            self.log_chunk.emit(f"[client] [ERROR] upload failed: {e}\n")
            # Network-level failure → SSH fallback could still reach the
            # box if the operator has SSH creds. Emit the broken-endpoint
            # signal so the dialog knows to offer it.
            self.http_endpoint_broken.emit(f"network error: {e}")
            self.finished_ok.emit(False)
            return

        if r.status_code != 200:
            self.reason = response_reason(r)
            if r.status_code == 409 and _can_force(r):
                self.question = ("running", self.reason)
                self.finished_ok.emit(False)
                return
            self.log_chunk.emit(
                f"[client] [ERROR] server rejected upload: {r.status_code} {self.reason}\n"
            )
            # Which HTTP failures are SSH-recoverable?
            #   • 404 / 501 → the /api/admin/upgrade_wheel endpoint does
            #     NOT EXIST on this server (it predates the in-GUI upgrade
            #     feature). This is the classic "old server" case and is
            #     exactly what the SSH path (pip + systemctl restart) is
            #     for — so OFFER it.
            #   • 5xx → endpoint exists but errored (e.g. the latent
            #     v0.2.6-v0.2.10 NameError); SSH bypasses it.
            #   • other 4xx (400/409/413…) → genuine client/input error
            #     (bad filename, conflict, too large); SSH won't help, so
            #     don't offer it — the operator should fix the input.
            if r.status_code in (404, 501):
                self.http_endpoint_broken.emit(
                    f"server returned HTTP {r.status_code} — this server predates the "
                    f"in-GUI upgrade endpoint (/api/admin/upgrade_wheel). Falling back "
                    f"to SSH (pip install + service restart) to upgrade it."
                )
            elif r.status_code >= 500:
                self.http_endpoint_broken.emit(
                    f"server returned HTTP {r.status_code} — endpoint may have the "
                    f"latent v0.2.6-v0.2.10 NameError bug. Falling back to SSH "
                    f"would bypass it."
                )
            self.finished_ok.emit(False)
            return
        body = r.json()
        self.log_chunk.emit(f"[client] pip pid={body.get('pid')} log={body.get('log_path')}\n")

        # 2. Poll log
        self.status.emit("The server installs the new version...")
        log_text = ""
        # Fetching packages and building the DPDK programs again can take
        # a while on a slow server.
        deadline = time.time() + 1800
        restart_seen = no_answer = False
        while time.time() < deadline and not self._stop:
            try:
                lr = requests.get(
                    f"{self.server_url}/api/admin/upgrade_wheel/log",
                    auth=self._auth,
                    timeout=10,
                )
                if lr.status_code != 200:
                    self.log_chunk.emit(f"[client] [warn] log poll: HTTP {lr.status_code}\n")
                    time.sleep(2)
                    continue
                lb = lr.json()
                no_answer = False
                new = _new_part(log_text, lb.get("log") or "")
                log_text = lb.get("log") or log_text
                if new:
                    self.log_chunk.emit(new)

                if not lb.get("running", False):
                    rc = lb.get("return_code")
                    self.reason = install_log.upgrade_reason(log_text)
                    if rc == 0:
                        if lb.get("restart_scheduled") and not restart_seen:
                            restart_seen = True
                            self.status.emit("pip ok — server restarting via systemd...")
                        break
                    # v0.5.24: rc=None has two meanings:
                    #
                    #   (a) PIP REALLY FAILED with no recorded exit
                    #       code (killed by signal, etc.)
                    #   (b) THE SERVER GOT RESTARTED MID-UPGRADE and
                    #       lost in-memory _ADMIN_UPGRADE_STATE — so
                    #       /log returns {"running": false,
                    #       "log_path": null, "return_code": null}.
                    #       This is what every v0.5.21→v0.5.23+
                    #       upgrade hits because the source server
                    #       (pre-v0.5.23) had no state persistence.
                    #
                    # The (b) case might be a SUCCESSFUL upgrade —
                    # the server restarted because netgen-upgrade
                    # finished pip + import-check + systemctl restart.
                    # Aborting here mis-reports it as failure.
                    #
                    # Differentiator: when log_path is null too, the
                    # server has no record of THIS upgrade at all —
                    # almost certainly the "state forgotten" case.
                    # Fall through to /api/health polling and let the
                    # version check arbitrate.
                    #
                    # (rc == None with log_path != null is a real
                    # signal-kill — keep the old abort behavior.)
                    elif rc is None and lb.get("log_path") is None:
                        self.log_chunk.emit(
                            "[client] server lost upgrade state (probably "
                            "restarted) — checking /api/health to see if "
                            "the upgrade actually succeeded...\n"
                        )
                        restart_seen = True
                        break
                    else:
                        if not self.reason:     # an older netgen-upgrade
                            self.log_chunk.emit(
                                f"[client] [ERROR] The upgrade ended with code {rc}\n"
                            )
                        self.finished_ok.emit(False)
                        return
            except Exception as e:
                # Server probably restarting — log poll will fail mid-restart.
                # Don't bail; the health probe below will reconfirm.
                if restart_seen:
                    break
                if not no_answer:
                    self.log_chunk.emit("[client] The server does not answer. It does that "
                                        "while it restarts. Trying again...\n")
                    self.status.emit("The server restarts...")
                no_answer = True
            time.sleep(2)
        if self._stop:
            return  # the user, who stopped it, is told by the window

        # 3. Wait for /api/health to come back (server reboot)
        #
        # v0.5.24: parse the expected version from the wheel
        # filename so we can verify the running server actually
        # picked up the new code. Two failure modes this catches:
        #   - server restarted but loaded an OLDER version (e.g. wheel
        #     install actually failed, systemd auto-restart loaded
        #     the previous cached install)
        #   - server is "healthy" on /api/health but still on the old
        #     version (the upgrade silently no-op'd somewhere)
        #
        # When wheel filename doesn't parse (operator picked an
        # unusual filename), we fall back to the pre-v0.5.24 "any
        # 200 OK = success" semantic so we don't false-fail on
        # operators with non-standard filenames.
        expected_version = self._parse_wheel_version(wheel_name)
        self.status.emit("Waiting for server to come back...")
        self.log_chunk.emit(
            f"[client] polling /api/health for restart"
            + (f" (expecting version {expected_version})..." if expected_version else "...")
            + "\n"
        )
        health_deadline = time.time() + 90
        last_seen_version = None
        while time.time() < health_deadline and not self._stop:
            try:
                hr = requests.get(f"{self.server_url}/api/health", timeout=4)
                if hr.status_code == 200:
                    # Parse the server version when we can; tolerate
                    # any payload shape — older servers return just
                    # {"status": "ok"} with no version field.
                    try:
                        hb = hr.json()
                    except Exception:
                        hb = {}
                    server_version = (
                        # What runs. The next one is what is on the disk.
                        hb.get("running_version")
                        or hb.get("netgen_version")
                        or hb.get("version")
                        or hb.get("ostg_version")
                    )
                    last_seen_version = server_version
                    if expected_version and server_version:
                        if server_version == expected_version:
                            self.runs = server_version
                            self.log_chunk.emit(
                                f"[client] server healthy at v{server_version} — "
                                f"upgrade verified\n"
                            )
                            self.status.emit(
                                f"Upgrade complete — server at v{server_version}"
                            )
                            self.finished_ok.emit(True)
                            return
                        # Server is up but reporting a different
                        # version. It may still be mid-restart; keep
                        # polling until the deadline. Don't spam the
                        # log — just record we've seen it.
                    elif expected_version and not server_version:
                        # /api/health doesn't expose version (very old
                        # server, or different shape). Trust the 200 OK
                        # as success — caller can manually verify.
                        self.log_chunk.emit(
                            f"[client] server healthy but /api/health doesn't "
                            f"expose version field — assuming upgrade succeeded\n"
                        )
                        self.status.emit("Upgrade complete — server back online")
                        self.finished_ok.emit(True)
                        return
                    else:
                        # No expected version parsed; legacy behavior.
                        self.log_chunk.emit("[client] server healthy — upgrade complete\n")
                        self.status.emit("Upgrade complete — server back online")
                        self.finished_ok.emit(True)
                        return
            except Exception:
                pass
            time.sleep(2)
        if self._stop:
            return

        # Deadline passed. If the server came up but is on the
        # WRONG version, say so explicitly — the operator's biggest
        # confusion is "was it a no-op or a real failure?"
        if last_seen_version and expected_version and \
                last_seen_version != expected_version:
            self.log_chunk.emit(
                f"[client] [ERROR] server healthy at v{last_seen_version} but "
                f"expected v{expected_version} — upgrade did NOT take "
                f"effect (server may have rolled back, or installed a "
                f"different wheel than uploaded). Check "
                f"/var/log/netgen-upgrade.log on the server.\n"
            )
            self.status.emit(
                f"Upgrade failed — server still on v{last_seen_version}"
            )
        else:
            self.log_chunk.emit("[client] [ERROR] server did not return to health within 90s\n")
            self.status.emit("Upgrade finished but server is not responding")
        self.finished_ok.emit(False)


class SshUpgradeWorker(_Upgrades, QThread):
    """Fallback path for the Upgrade tab when /api/admin/upgrade_wheel is
    broken (v0.2.6-v0.2.10 servers had a latent NameError there).

    Runs the Install Guide section 9a one-liner via paramiko:

      scp wheel.whl root@host:/tmp/
      ssh root@host 'pip3 install --upgrade --force-reinstall --no-deps wheel.whl
        && systemctl restart netgen-server
        && curl /api/health'

    Distinct from SshInstallWorker (which is for fresh installs and
    runs the full install_ostg_complete.py end-to-end). This worker
    just does the bare minimum to upgrade a running server: one
    sftp put, one pip install, one systemctl restart, one health
    probe. ~10 s round-trip vs the Fresh Install tab's 5-45 min.
    """

    log_chunk = pyqtSignal(str)
    status = pyqtSignal(str)
    finished_ok = pyqtSignal(bool)

    def __init__(
        self,
        host: str,
        user: str,
        password: Optional[str],
        key_path: Optional[str],
        wheel_path: str,
        port: int = 22,
        server_url: str = "",
        agreed=(),
    ):
        super().__init__()
        # `host` is the SSH target; `server_url` is the http URL the
        # client uses to probe /api/health post-restart. Usually
        # derived from host but the operator might be using a
        # bastion / port-forward, so we accept both.
        self.host = host
        self.user = user
        self.port = int(port) if port else 22
        self.password = password
        self.key_path = key_path
        self.wheel_path = wheel_path
        self.server_url = (server_url or f"http://{host}:5050").rstrip("/")
        self._stop = False
        self.agreed = tuple(agreed)     # these four: see WheelUploadWorker
        self.question = ("", "")
        self.reason = ""
        self.runs = ""

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        try:
            self._upgrade()
        finally:
            self.password = None  # as in SshInstallWorker.run()

    def _upgrade(self) -> None:
        try:
            import paramiko
        except Exception as e:
            self.log_chunk.emit(f"[ssh-upgrade] [ERROR] paramiko import failed: {e}\n")
            self.finished_ok.emit(False)
            return

        if not self._get_ready():
            return

        self.status.emit(f"SSH connect to {self.user}@{self.host}:{self.port}...")
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            kw = {
                "hostname": self.host, "username": self.user,
                "port": self.port, "timeout": 15,
            }
            if self.key_path:
                kw["key_filename"] = self.key_path
                self.log_chunk.emit(f"[ssh-upgrade] auth: key {self.key_path}\n")
            else:
                kw["password"] = self.password or ""
                self.log_chunk.emit("[ssh-upgrade] auth: password\n")
            client.connect(**kw)
        except Exception as e:
            self.log_chunk.emit(f"[ssh-upgrade] [ERROR] SSH connect failed: {e}\n")
            self.finished_ok.emit(False)
            return

        try:
            try:
                sftp = client.open_sftp()
            except Exception as e:
                self.log_chunk.emit(f"[ssh-upgrade] [ERROR] SFTP open failed: {e}\n")
                self.finished_ok.emit(False)
                return

            # Stage the wheel under /tmp (writeable by any user; pip
            # only needs read access to the file)
            wheel_name = os.path.basename(self.wheel_path)
            remote_wheel = f"/tmp/{wheel_name}"
            try:
                self.status.emit(f"Copying wheel to {remote_wheel}...")
                self.log_chunk.emit(
                    f"[ssh-upgrade] sftp put {self.wheel_path} → {remote_wheel} "
                    f"({os.path.getsize(self.wheel_path)} bytes)\n"
                )
                sftp.put(self.wheel_path, remote_wheel)
            except Exception as e:
                self.log_chunk.emit(f"[ssh-upgrade] [ERROR] SFTP put failed: {e}\n")
                self.finished_ok.emit(False)
                return
            finally:
                try:
                    sftp.close()
                except Exception:
                    pass

            # Build the section-9a one-liner. sudo'd when user != root
            # so pip can write under the system Python's dist-packages.
            # Restart whichever service this host actually runs. New
            # installs use `netgen-server`; legacy/old servers (the exact
            # case this SSH path serves — they predate the HTTP upgrade
            # endpoint) often still run `ostg-server`. Try the new name
            # first, fall back to the legacy unit so the restart doesn't
            # fail on an old box.
            # v0.5.1: dispatch through the v0.5.0 tarball-install's
            # bin/netgen-upgrade if present. The hardcoded
            # `pip3 install` path WORKED on v0.4.x system installs
            # (pip3 writes to /usr/lib/python3.X/dist-packages,
            # systemd unit's ExecStart resolves via that path).
            # On v0.5.0+ tarball installs the systemd unit's
            # ExecStart points at /opt/netgen-server/netgen-venv/
            # bin/ostg-server — a DIFFERENT Python. System pip3
            # would install the wheel to /usr/lib/python3.12/...
            # and the server would keep running the OLD version
            # silently. The shell test below picks the right path
            # at SSH-execution time without needing version
            # detection in the client.
            #
            # netgen-upgrade itself runs pip in the bundled venv +
            # systemctl restart + /api/health verify, so we don't
            # need any of the cmd-tail steps when it's available.
            quoted = _shquote(remote_wheel)
            cmd_payload = (
                f"if [ -x /opt/netgen-server/bin/netgen-upgrade ]; then "
                f"  echo '[v0.5.0] dispatching via /opt/netgen-server/bin/netgen-upgrade'; "
                f"  /opt/netgen-server/bin/netgen-upgrade {quoted}; "
                f"  rc=$?; rm -f {quoted}; exit $rc; "
                f"else "
                f"  echo '[v0.4.x] legacy system-pip upgrade path'; "
                f"  pip3 install --upgrade --force-reinstall --no-deps "
                f"{remote_wheel} && "
                f"  (systemctl restart netgen-server 2>/dev/null || "
                f"   systemctl restart ostg-server) && "
                f"  sleep 2 && "
                # grep (not `head -2`): grep consumes pip's whole stdout so
                # pip never gets SIGPIPE. `head -2` closed the pipe early,
                # making pip print a harmless-but-alarming
                # "ERROR: Pipe to stdout was broken / BrokenPipeError" in
                # the upgrade log even on a fully successful upgrade.
                f"  pip3 show ostg-trafficgen 2>/dev/null | "
                f"  grep -E '^(Name|Version):' && "
                f"  curl -fsS http://127.0.0.1:5050/api/health && echo; "
                f"fi"
            )
            cmd = (
                f"sudo sh -c {_shquote(cmd_payload)}"
                if self.user != "root" else cmd_payload
            )

            self.status.emit("Running pip install + systemctl restart...")
            self.log_chunk.emit(f"[ssh-upgrade] exec: {cmd_payload}\n")

            try:
                # PTY OK here — we WANT the install to die if the SSH
                # disconnects, since the round-trip is ~10s. The
                # tradeoff that drove SshInstallWorker to nohup
                # (15+ min installs surviving client exit) doesn't
                # apply to a 10-second upgrade.
                #
                # Seconds without a word: fetching a package is silent.
                _, stdout, _ = client.exec_command(cmd, get_pty=True, timeout=900)
                stdout.channel.set_combine_stderr(True)
                for line in iter(stdout.readline, ""):
                    self.reason = install_log.upgrade_reason(line) or self.reason
                    if self._stop:
                        self.log_chunk.emit("[ssh-upgrade] cancelled by user\n")
                        break
                    self.log_chunk.emit(line)
                rc = stdout.channel.recv_exit_status()
                self.log_chunk.emit(f"[ssh-upgrade] {'' if rc == 0 else '[ERROR] '}exit rc={rc}\n")
                if rc == 0:
                    self.runs = self._running_version()
                    self.status.emit("Upgrade complete — server back online")
                    self.finished_ok.emit(True)
                else:
                    self.status.emit(f"SSH upgrade failed (rc={rc})")
                    self.finished_ok.emit(False)
            except Exception as e:
                self.log_chunk.emit(f"[ssh-upgrade] [ERROR] exec failed: {e}\n")
                self.finished_ok.emit(False)
        finally:
            try:
                client.close()
            except Exception:
                pass


# Prints the pid of an install that is still running on the server, else
# NONE. The installer runs as root: for a non-root login `kill -0` is
# refused even though the process is alive, so also look in /proc.
_RUNNING_PID_CMD = (
    "p=$(cat /var/run/netgen-install.pid 2>/dev/null); "
    "if [ -n \"$p\" ] && { kill -0 \"$p\" 2>/dev/null || [ -d \"/proc/$p\" ]; }; "
    "then echo \"$p\"; else echo NONE; fi"
)


def _read_running_pid(answer: str) -> str:
    """_RUNNING_PID_CMD's answer: the pid, or "" when nothing runs. Only
    the last word counts: a login shell may print something first."""
    word = (answer.split() or [""])[-1]
    return word if word.isdigit() else ""


class _PackageError(Exception):
    """str(error) is the plain reason the install could not start."""


class _Stopped(Exception):
    """The dialog was closed while the package was being fetched."""


# Package directories that could not be removed because the connection was
# gone: (host, port, user) -> paths. The next install with that login
# removes them, else they could fill the server's /tmp. (After a restart
# of the client, server_release.LEFTOVER_AGE applies.)
_LEFT_BEHIND: dict = {}

# The copy to the server is given up when nothing arrives there for this
# many seconds, and sooner once the dialog is closed.
COPY_SILENT_LIMIT = 30
COPY_SILENT_LIMIT_CLOSED = 5

# Following an install after the connection was lost: the longest pause (in
# seconds) between two tries, and how many refused logins in a row end it. A
# server that is starting may refuse one, but some block who goes on trying.
RETRY_PAUSE = 30
REFUSED_LOGINS = 3
# So many looks in a row that find neither the installer nor its exit code
# mean that it was killed, or that the server restarted.
GONE_LOOKS = 4


class SshInstallWorker(QThread):
    """SSH into a bare host, put the server package there, install it."""

    log_chunk = pyqtSignal(str)
    status = pyqtSignal(str)
    finished_ok = pyqtSignal(bool)

    def __init__(
        self,
        host: str,
        user: str,
        password: Optional[str],
        key_path: Optional[str],
        wheel_path: str,
        installer_path: str,
        extra_flags: list,
        resume_mode: bool = False,
        port: int = 22,
        # v0.5.0: when set, install via tarball instead of the
        # legacy wheel + install_ostg_complete.py path. The tarball
        # ships its own bundled Python + venv + install scripts —
        # the entire system-pip / apt-package surface that bit us
        # through v0.4.7 / v0.4.8 / v0.4.9 disappears. Mutually
        # exclusive with wheel_path / installer_path; if both are
        # supplied, tarball_path wins.
        tarball_path: Optional[str] = None,
        # v0.5.428: when set (a utils.server_release.ServerRelease), the
        # package comes from GitHub and wheel/installer/tarball paths
        # are unused. server_downloads=True: the server downloads it,
        # and this computer only steps in when that doesn't work.
        # False: this computer downloads it and copies it over; the
        # server is never asked to contact GitHub.
        release: Optional[server_release.ServerRelease] = None,
        server_downloads: bool = True,
        # Packages only: True / False = install DPDK or not, None = leave
        # it to the package. (The older wheel takes its extra_flags.)
        dpdk: Optional[bool] = None,
        # Touch nothing but DPDK, with the installer already on the server.
        dpdk_only: bool = False,
        # For several servers: this computer downloads the package once. Or
        # the locked package that the user picked (a LockedFile).
        shared: Optional[server_release.SharedDownload] = None,
    ):
        super().__init__()
        self.host = host
        self.user = user
        self.port = int(port) if port else 22
        self.password = password
        self.key_path = key_path
        self.wheel_path = wheel_path
        self.installer_path = installer_path
        self.tarball_path = tarball_path
        self.extra_flags = extra_flags or []
        # When True, skip wheel/installer sftp + nohup spawn — assume an
        # install is already running on the target and jump straight to
        # the log-poll loop. Used by the dialog's reattach flow when a
        # previous SshInstallWorker died (client crash / WiFi blip /
        # operator closed the window).
        self.resume_mode = bool(resume_mode)
        self.release = release
        self.server_downloads = bool(server_downloads)
        self.dpdk = dpdk
        self.dpdk_only = bool(dpdk_only)
        self.shared = shared
        # What the installer said at its end (install_log.Results).
        self.results: Optional[install_log.Results] = None
        self._stop = False
        # Plain reason for the failure dialog ("" = see the log lines).
        self.failure_reason = ""
        self.failure_title = "Install failed"
        # True while the package is being downloaded or copied. Until it
        # turns False, stop() cancels the install and nothing was changed
        # on the server.
        self.fetching = not self.resume_mode
        # True once the start command is on its way: too late for stop().
        self.starting = False
        # True once the detached installer was started on the server.
        self.spawned = False
        # True once this only watches an install that runs by itself.
        self.following = False
        self._tarball_remote_for_spawn: Optional[str] = None
        # Private directory on the server that holds the fetched package.
        self._package_dir: Optional[str] = None
        # True once the connection was given up during the copy.
        self._cut_off = False
        # Why the server could not download it itself ("" = not tried).
        self._server_problem = ""
        # The server's host key from the first login (expect_host_key). Every
        # later login must find the same one.
        self.host_key: list = []

    def stop(self) -> None:
        self._stop = True

    # -- the connection ---------------------------------------------------

    def _log_in(self):
        """A new connection to the server, logged in."""
        import paramiko
        client = paramiko.SSHClient()
        server_probe.expect_host_key(client, self.host_key)
        login = dict(hostname=self.host, username=self.user,
                     port=self.port, timeout=15)
        if self.key_path:
            login["key_filename"] = self.key_path
        else:
            login["password"] = self.password
        try:
            client.connect(**login)
        except Exception:
            self._hang_up(client)
            raise
        try:
            # Shows when the connection is gone, and keeps firewalls from
            # dropping one that is quiet for minutes.
            client.get_transport().set_keepalive(20)
        except Exception:
            pass
        return client

    @staticmethod
    def _hang_up(client) -> None:
        try:
            client.close()
        except Exception:
            pass

    @staticmethod
    def _is_open(client) -> bool:
        transport = client.get_transport()
        return transport is not None and transport.is_active()

    def _ask(self, client, command: str) -> bytes:
        """The whole output of a short command. Raises when the connection
        was lost on the way: the output then just ends early."""
        _, out, _ = client.exec_command(command, timeout=15)
        data = out.read()
        deadline = time.monotonic() + 15
        while not out.channel.exit_status_ready():
            if time.monotonic() > deadline:
                raise TimeoutError("no answer")
            time.sleep(0.01)
        if out.channel.recv_exit_status() == -1:
            raise ConnectionError("the connection was lost")
        return data

    # -- package from GitHub (v0.5.428) ----------------------------------

    def _fail(self, reason: str) -> None:
        self.failure_reason = reason
        self.log_chunk.emit(f"[client] [ERROR] {reason}\n")
        self.status.emit("Install failed")

    def _running_pid(self, client) -> Optional[str]:
        """pid of an install still running on the server, "" if none,
        None if the server gave no answer."""
        try:
            _, out, _ = client.exec_command(_RUNNING_PID_CMD, timeout=10)
            return _read_running_pid(out.read().decode(errors="replace"))
        except Exception as e:
            self.log_chunk.emit(f"[client] pre-flight pid check failed: {e}\n")
            return None

    def _refuse_if_running(self, client) -> bool:
        """True (after saying so) when an install is already running."""
        existing = self._running_pid(client)
        if not existing:
            return False
        self.failure_reason = (
            f"An install is already running on {self.host}. "
            f"Click Install again to follow it.")
        self.log_chunk.emit(
            f"[client] an install is already running on {self.host} (pid={existing}). "
            f"Click Install again to follow it.\n"
        )
        self.status.emit(f"Install already in progress on {self.host}")
        return True

    def _sh(self, client, script: str, on_answer=None, stoppable=True) -> list:
        """Run a utils.server_release script on the server and return its
        "ng-..." answers without the prefix. Reacts to stop() within a
        fraction of a second (unless stoppable=False: a short script whose
        answer is needed to clean up). on_answer sees each answer as it
        arrives."""
        try:
            _, out, _ = client.exec_command(f"sh -c {_shquote(script)}", timeout=15)
            channel = out.channel
        except Exception as e:
            why = f": {e}" if str(e) else "."
            raise _PackageError(f"Lost the connection to {self.host}{why}") from e
        answers: list = []
        pending = b""
        quiet_since = time.monotonic()
        try:
            while True:
                if stoppable and self._stop:
                    raise _Stopped()
                ended = channel.exit_status_ready()
                if channel.recv_ready() or ended:
                    # The exit status can overtake the last output, so
                    # after it read on until the output really ends.
                    channel.settimeout(2.0)
                    try:
                        data = channel.recv(32768)
                    except socket.timeout:
                        data = b""
                    if not data and ended:
                        if channel.recv_exit_status() == -1:
                            raise _PackageError(f"Lost the connection to {self.host}.")
                        return answers
                    pending += data
                    *lines, pending = pending.split(b"\n")
                    for raw in lines:
                        line = raw.decode("utf-8", errors="replace").strip()
                        if line.startswith("ng-"):
                            answers.append(line[3:])
                            if on_answer:
                                on_answer(line[3:])
                    quiet_since = time.monotonic()
                elif time.monotonic() - quiet_since > 60:
                    raise _PackageError(f"{self.host} stopped answering.")
                else:
                    time.sleep(0.05)
        finally:
            # For a download still running this is what ends it: its next
            # progress line hits a closed pipe.
            channel.close()

    def _mb_progress(self, text: str):
        """progress(done, total) callback: one status update per MB."""
        shown = [-1]

        def update(done: int, total: int) -> None:
            if self._stop:
                raise _Stopped()
            mb = done // (1024 * 1024)
            if mb != shown[0]:
                shown[0] = mb
                self.status.emit(
                    f"{text}: {mb} of {server_release.megabytes(total)} MB")
        return update

    def _fetch_package(self, client) -> bool:
        """Put the release's package, checked, into a private directory
        on the server. False = failed or stopped, with the directory
        removed again and nothing else changed on the server."""
        try:
            self._prepare_server(client)
            # A server can't open a locked package.
            if self.release.locked or not (
                    self.server_downloads and self._server_download(client)):
                try:
                    self._client_download_and_copy(client)
                except _PackageError as e:
                    if not self._server_problem:
                        raise
                    raise _PackageError(
                        f"The server could not download the package: "
                        f"{self._server_problem}. This computer could not "
                        f"put it there either. {e}") from e
            self._tarball_remote_for_spawn = f"{self._package_dir}/{self.release.name}"
            return True
        except _Stopped:
            self._say_stopped()
        except _PackageError as e:
            self._fail(str(e))
        except Exception as e:
            self._fail(f"Could not get the server package ready: {str(e) or repr(e)}")
        self._remove_package_dir(client)
        return False

    def _say_stopped(self) -> None:
        self.log_chunk.emit("[client] stopped. Nothing was installed.\n")
        self.status.emit("Stopped. Nothing was installed.")

    def _prepare_server(self, client) -> None:
        if self._stop:
            raise _Stopped()
        self.status.emit("Checking the server...")
        answers = self._sh(
            client, server_release.prepare_script(need_sudo=self.user != "root"),
            stoppable=False)
        if not answers:
            raise _PackageError(f"Could not run commands on {self.host}.")
        found = {}
        for a in answers:
            key, _, value = a.partition(" ")
            found[key] = value.strip()
        arch = found.get("arch", "")
        if arch and arch != "x86_64":
            raise _PackageError(
                f"{self.host} has a {arch} processor. The server package "
                f"only runs on x86_64.")
        if found.get("need") == "sudo":
            raise _PackageError(
                f"User {self.user} needs sudo without a password on {self.host}. "
                f"Set that up, or log in as root.")
        if found.get("need") == "sum":
            raise _PackageError(
                f"{self.host} has no sha256sum, so the package can't be checked.")
        path = found.get("dir", "")
        if not server_release.REMOTE_DIR_RX.fullmatch(path):
            raise _PackageError(f"Could not create a folder in /tmp on {self.host}.")
        self._package_dir = path
        if self._stop:
            raise _Stopped()
        self._check_space(found)

    def _check_space(self, found: dict) -> None:
        """Room for the package in /tmp, and for the unpacked files in
        /opt. An answer that makes no sense is no reason to refuse."""
        def space(key: str):
            free, _, mount = found.get(key, "").partition(" ")
            return (int(free) * 1024 if free.isdigit() else float("inf")), mount

        in_tmp, tmp_mount = space("free")
        in_opt, opt_mount = space("opt")
        package = self.release.size
        # On one disk, the package is still there while it is unpacked.
        both = package if tmp_mount and tmp_mount == opt_mount else 0
        for place, free, least, what, needs in (
                ("/tmp", in_tmp, package, "the package needs", package),
                ("/opt", in_opt, package * server_release.UNPACKED_AT_LEAST + both,
                 "the install needs about",
                 package * server_release.UNPACKED_ABOUT + both)):
            if free < least:
                raise _PackageError(
                    f"Not enough disk space in {place} on {self.host}: {what} "
                    f"{server_release.megabytes(needs)} MB, "
                    f"{free // (1024 * 1024)} MB is free.")

    def _server_download(self, client) -> bool:
        """Let the server download and check the package itself. False =
        it could not, and the client should copy it over instead."""
        rel = self.release
        self.log_chunk.emit(f"[client] the server downloads {rel.url}\n")
        self.status.emit(f"The server is downloading {rel.label}...")
        progress = self._mb_progress(f"The server is downloading v{rel.version}")

        def on_answer(answer: str) -> None:
            word, _, value = answer.partition(" ")
            if word == "bytes" and value.isdigit():
                progress(int(value), rel.size)

        answers = self._sh(
            client, server_release.download_script(rel, self._package_dir), on_answer)
        last = answers[-1] if answers else ""
        if last == "ok":
            self.log_chunk.emit("[client] package downloaded, checksum matches\n")
            return True
        why = server_release.server_download_problem(
            last[len("fail "):] if last.startswith("fail ") else "")
        self._server_problem = why
        self.log_chunk.emit(
            f"[client] [warn] The server could not download the package: {why}. "
            f"This computer will download it and copy it over.\n")
        return False

    def _client_download_and_copy(self, client) -> None:
        rel, folder = self.release, ""
        chosen = self.shared is not None and self.shared.chosen
        try:
            if self.shared is None:
                folder = tempfile.mkdtemp(prefix="netgen-server-")
            local = os.path.join(folder, rel.plain_name) if folder else ""
            if chosen:
                self.log_chunk.emit(f"[client] this computer opens {rel.name}\n")
                self.status.emit(f"Opening {rel.name}...")
            else:
                self.log_chunk.emit(f"[client] this computer downloads {rel.url}\n")
                self.status.emit(f"This computer is downloading {rel.label}...")
            try:
                self._download_here(local)
            except server_release.DownloadStopped:
                raise _Stopped()
            except server_release.ServerReleaseError as e:
                if e.detail:
                    self.log_chunk.emit(f"[client] {'open' if chosen else 'download'}: {e.detail}\n")
                raise _PackageError(str(e)) from e
            if rel.locked:
                self.log_chunk.emit("[client] package opened with the key for your license\n")
            self._copy_and_check(client, local or self.shared.path)
        finally:
            self.shared = None      # the last one that needs it is gone, then it is deleted
            if folder:
                shutil.rmtree(folder, ignore_errors=True)

    def _download_here(self, local: str) -> None:
        """Download to ``local`` on a helper thread, and open it if it is
        locked: then ``release`` is what was in it. A connection that hangs
        answers nothing for up to 15 s; stop() must not wait for that, so the
        helper is then left to end by itself."""
        rel, shared, done, result = self.release, self.shared, [0], []

        def work() -> None:
            how = dict(should_stop=lambda: self._stop,
                       progress=lambda n, _total: done.__setitem__(0, n))
            try:
                if shared is not None:
                    shared.download(**how)
                    result.append(shared.got)
                else:
                    result.append(server_release.fetch(rel, local, **how))
            except BaseException as e:  # noqa: BLE001 - raised again below
                result.append(e)

        show = self._mb_progress(
            f"Opening v{rel.version}" if shared is not None and shared.chosen else
            f"This computer is downloading v{rel.version}")
        helper = threading.Thread(target=work, name="package-download", daemon=True)
        helper.start()
        while helper.is_alive():
            helper.join(0.1)
            show(done[0], rel.size)  # raises _Stopped
        if isinstance(result[0], BaseException):
            raise result[0]
        self.release = result[0]

    def _copy_and_check(self, client, local: str) -> None:
        rel = self.release
        self.log_chunk.emit(
            f"[client] copying the package to {self.host}:{self._package_dir}\n")
        try:
            self._copy(client, local)
        except _Stopped:
            raise
        except Exception as e:
            if self._stop:
                raise _Stopped() from e
            transport = client.get_transport()
            if self._cut_off:
                why = "the connection went silent"
            elif transport is None or not transport.is_active() or not str(e):
                why = "the connection was lost"
            else:
                why = str(e)
            self.log_chunk.emit(f"[client] copy: {e!r}\n")
            raise _PackageError(
                f"Could not copy the package to {self.host}: {why}.") from e
        self.status.emit("Checking the package...")
        answers = self._sh(
            client, server_release.verify_script(rel, self._package_dir))
        if answers != ["ok"]:
            raise _PackageError(
                f"The package was damaged on the way to {self.host}. Try again.")
        self.log_chunk.emit("[client] package copied, checksum matches\n")

    def _copy_problem(self, client, error: Exception) -> str:
        """Why the files did not get there. SFTP only says "Failure" when the
        disk is full."""
        why = str(error) or "the connection was lost"
        try:
            free = self._ask(client, "df -Pk /tmp | awk 'NR==2 {print $4}'").split()[-1:]
            if free and free[0].isdigit() and int(free[0]) < 1024:
                why = "there is no room in /tmp"
        except Exception:
            why = "the connection was lost"
        return (f"Could not copy the package to {self.host}: {why.rstrip('.')}. "
                f"Nothing was installed.")

    def _copy(self, client, local: str) -> None:
        """SFTP the package over. paramiko waits forever on a connection
        that went silent, so a second thread watches and closes it."""
        rel = self.release
        show = self._mb_progress(f"Copying v{rel.version} to the server")
        copied, channel, ended = [0], [None], threading.Event()

        def on_progress(done: int, total: int) -> None:
            copied[0] = done
            show(done, total)

        def state():
            # Data handed over does not mean data on the way: paramiko and
            # the system buffer some MB. The server's window and answers
            # move as long as it really receives something.
            c = channel[0]
            return copied[0], c and (c.out_window_size, len(c.in_buffer))

        def watch() -> None:
            seen, since = state(), time.monotonic()
            while not ended.wait(0.2):
                now = state()
                if now != seen:
                    seen, since = now, time.monotonic()
                limit = COPY_SILENT_LIMIT_CLOSED if self._stop else COPY_SILENT_LIMIT
                if time.monotonic() - since > limit:
                    self._cut_off = True
                    client.close()
                    return

        threading.Thread(target=watch, name="package-copy-watch", daemon=True).start()
        try:
            sftp = client.open_sftp()
            channel[0] = sftp.get_channel()
            try:
                sftp.put(local, f"{self._package_dir}/{rel.name}", callback=on_progress)
            finally:
                sftp.close()
        finally:
            ended.set()

    def _remove_package_dir(self, client) -> None:
        path, self._package_dir = self._package_dir, None
        if path:
            self._remove_dir(client, path)

    def _remove_dir(self, client, path: str) -> None:
        """Remove a package directory, or remember it for the next time."""
        try:
            if self._cut_off:
                raise ConnectionError("the connection is closed")
            _, out, _ = client.exec_command(
                f"sh -c {_shquote(server_release.cleanup_script(path))}", timeout=10)
            deadline = time.monotonic() + 5
            while (not out.channel.exit_status_ready()
                   and time.monotonic() < deadline):
                time.sleep(0.05)
            if (out.channel.exit_status_ready()
                    and out.channel.recv_exit_status() == 0):
                self._left_behind().discard(path)
                return
            why = "no answer"
        except Exception as e:
            why = str(e) or "the connection was lost"
        self._leave_dir(path, why)

    def _drop_before_start(self, client) -> None:
        """Stopped before anything ran on the server: leave no package."""
        self._say_stopped()
        self._remove_package_dir(client)
        if self.tarball_path:  # up to some 200 MB in /tmp
            self._remove_file(
                client, f"/tmp/netgen_install/{os.path.basename(self.tarball_path)}")
        client.close()
        self.fetching = False

    def _remove_file(self, client, path: str) -> None:
        try:
            _, out, _ = client.exec_command(f"rm -f {_shquote(path)}", timeout=10)
            out.channel.settimeout(5.0)
            out.channel.recv_exit_status()
        except Exception as e:
            self.log_chunk.emit(f"[client] [warn] could not remove {path}: {e}\n")

    def _left_behind(self) -> set:
        return _LEFT_BEHIND.setdefault((self.host, self.port, self.user), set())

    def _leave_dir(self, path: str, why: str) -> None:
        self._left_behind().add(path)
        self.log_chunk.emit(
            f"[client] [warn] could not remove {path} on {self.host}: {why}. "
            f"The next install from here removes it.\n")

    def _clear_left_behind(self, client) -> None:
        # An install that is running may be using one of them.
        if self._left_behind() and self._running_pid(client) == "":
            for path in sorted(self._left_behind()):
                self._remove_dir(client, path)

    # -- the installer inside the package ---------------------------------

    def _run_installer(self, flags: str) -> str:
        """Shell for /opt/netgen-server/bin/netgen-install. Only now that
        the package is unpacked can it be seen whether it knows about DPDK;
        older ones would ignore the option without a word."""
        run = "/opt/netgen-server/bin/netgen-install"
        plain = f"sudo {run} {flags}".strip()
        if self.dpdk is None:
            return plain
        flag = "--with-dpdk" if self.dpdk else "--no-dpdk"
        without = plain
        if self.dpdk:
            reason = install_log.UNSUPPORTED_REASON
            without = (
                f"echo '[WARNING] DPDK will not be installed: '{_shquote(reason)}; "
                f"{plain}; "
                f"echo 'NETGEN-RESULT dpdk=failed reason='{_shquote(reason)}")
        return (f"if grep -q -e {flag} {run}; then {plain} {flag}; "
                f"else {without}; fi")

    def _dpdk_only_command(self) -> str:
        run = "/opt/netgen-server/bin/netgen-install"
        return (f"set -e; "
                f"command -v sudo >/dev/null 2>&1 || sudo() {{ \"$@\"; }}; "
                f"grep -q -e --dpdk-only {run} || "
                f"{{ echo '[ERROR] The installed netgen can not add DPDK on its own.'; exit 3; }}; "
                f"echo '[INFO] {install_log.ONLY_DPDK_MARK}'; "
                f"sudo {run} --dpdk-only")

    def _read_results(self, client, log_path: str) -> None:
        """What the installer said about its parts. Read from the file: one
        who follows an install may not have seen it from the start."""
        patterns = " ".join(f"-e {_shquote(p)}" for p in install_log.RESULT_PATTERNS)
        text = self._ask(client, f"grep -a {patterns} {log_path} | tail -n 400")
        self.results = install_log.parse_results(text.decode("utf-8", errors="replace"))

    def _finish(self, rc: int) -> None:
        """The installer ended and its results were read: say how. What
        became of DPDK is told by the window, which knows what was asked for
        and what was there before."""
        dpdk = self.results.dpdk
        if self.resume_mode and self.results.only_dpdk:
            self.dpdk_only = True  # that is what was started back then
        if self.dpdk_only:
            if rc == 0:
                self.status.emit("DPDK installed")
                self.finished_ok.emit(True)
                return
            why = dpdk.reason if dpdk is not None and dpdk.reason else f"error {rc}"
            self.failure_reason = f"DPDK is not ready on {self.host}: {why}."
            self.status.emit("DPDK is not ready")
            self.finished_ok.emit(False)
        elif rc == 0 and not self.results.server_failed:
            self.status.emit("Server installed")
            self.finished_ok.emit(True)
        else:
            # Older packages give no reason: the window then quotes the log.
            if self.results.server_reason:
                # What became of the old version is a paragraph of its own.
                why = re.sub(r" (?=The version before\b)", "\n\n",
                             self.results.server_reason, count=1)
                self.failure_reason = f"netgen was not installed on {self.host}.\n\n{why}"
            elif 128 < rc < 160:
                # Killed. The errors in the log are then not the reason.
                self.failure_reason = (
                    f"The install on {self.host} was stopped on the server before "
                    f"it was done (signal {rc - 128}). To try again, click Install.")
            self.status.emit(f"Install failed (rc={rc})")
            self.finished_ok.emit(False)

    def _is_gone(self, client) -> bool:
        """No installer runs. Some servers hide the processes of others, so
        a user without root rights has to look again with them."""
        def none(command: str) -> bool:
            return self._ask(client, command).split()[-1:] == [b"NONE"]
        return none(_RUNNING_PID_CMD) and (self.user == "root" or none(
            f"sudo -n sh -c {_shquote(_RUNNING_PID_CMD)}"))

    def _ended_without_result(self, client, log_path: str, last_step: str) -> None:
        """Neither the installer nor its exit code is there any more. The code
        is lost when the server restarts; the log may still know the end."""
        self._read_results(client, log_path)
        said, dpdk = self.results, self.results.dpdk
        if said.server_ok:
            failed = said.only_dpdk and (
                dpdk is None or dpdk.state != install_log.DPDK_OK)
            self._finish(1 if failed else 0)
            return
        self._remove_package_dir(client)  # nobody else does it now
        reason = (f"The install on {self.host} ended without a result. It was "
                  f"stopped, or the server restarted.")
        if last_step:
            reason += f" Its last step was: {last_step}."
        self._fail(f"{reason} To try again, click Install.")
        self.finished_ok.emit(False)

    def _login_refused(self, error: Exception) -> None:
        """While following: the server is there, but lets us in no more."""
        self.failure_title = "Install not followed any more"
        self.failure_reason = (
            f"{self.host} does not accept the login any more: "
            f"{str(error).rstrip('.')}. An install "
            f"that is running there goes on. To follow it, click Install.")
        self.log_chunk.emit(f"[client] [ERROR] {self.failure_reason}\n")
        self.status.emit(self.failure_title)
        self.finished_ok.emit(False)

    def _other_computer(self) -> None:
        """Another host key than at the login before. On another network the
        same address can be another computer, and it must not get the
        password."""
        reason = (f"{self.host} answers with another host key than before, so this "
                  f"may be another computer. The login was not sent to it.")
        if self.following:
            self.failure_title = "Install not followed any more"
            reason += (" The install goes on on the server. To follow it, click "
                       "Install once you know why the key is another one.")
        self.failure_reason = reason
        self.log_chunk.emit(f"[client] [ERROR] {reason}\n")
        self.status.emit(self.failure_title)
        self.finished_ok.emit(False)

    # -- file on this computer -------------------------------------------

    def _sftp_makedirs(self, sftp, remote_dir: str) -> None:
        """``mkdir -p`` equivalent for SFTP — create remote_dir and any
        missing ancestors.

        ``paramiko.SFTPClient.mkdir`` has no -p semantics; calling
        ``mkdir('/tmp/netgen_install/resources/dpdk')`` when
        ``/tmp/netgen_install/resources`` doesn't exist yet raises
        ``IOError`` / ``FileNotFoundError`` — and the caller's
        ``except IOError: pass`` swallows it silently. Subsequent
        ``sftp.put`` calls into the non-existent dir then fail with
        ``[Errno 2] No such file``, which is exactly the symptom an
        operator reported on Fresh Install (recursive upload of
        ``resources/dpdk/`` failed because its parent
        ``resources/`` was never created).

        Walks the path components one at a time, calling mkdir on
        each. Swallowing IOError on each one preserves the
        "already-exists is fine" semantics while ensuring missing
        ancestors get created.
        """
        # Normalise: strip duplicate / and trailing slash; force
        # absolute (relative SFTP paths land in the SSH user's $HOME
        # which silently breaks the layout the installer expects).
        parts = [p for p in remote_dir.split("/") if p]
        if not remote_dir.startswith("/"):
            # Defensive — every caller in this file passes an
            # absolute /tmp/... path but ensure we don't accidentally
            # split a relative path differently.
            parts = parts
        current = "/" if remote_dir.startswith("/") else ""
        for part in parts:
            current = (current + "/" + part) if current and current != "/" \
                      else current + part
            try:
                sftp.mkdir(current)
            except IOError:
                # Already exists OR permission denied — let the next
                # iteration's mkdir (or the eventual put) be the
                # authoritative failure signal. IOError covers both
                # paramiko's old-style and Python-3's
                # FileExistsError/PermissionError (subclasses of OSError
                # which is aliased to IOError in Py3).
                pass

    def _sftp_put_tree(self, sftp, local_dir: str, remote_dir: str) -> None:
        """Recursively sftp-upload `local_dir` to `remote_dir`.

        Creates remote_dir + every subdirectory. Skips files starting
        with '.' (no .DS_Store, no .git/) and Python bytecode caches
        (no __pycache__ / *.pyc). Files are uploaded one at a time —
        paramiko's sftp.put doesn't have a recursive mode.

        v0.3.16-fix: uses ``_sftp_makedirs`` for parent-aware mkdir
        so a deeply-nested remote_dir like
        ``/tmp/netgen_install/resources/dpdk/tx_worker/build`` lands
        even when no ancestor exists yet. Pre-fix, only the leaf
        mkdir was attempted; if the parent didn't exist, mkdir
        raised IOError → caught and ignored → subsequent
        ``sftp.put`` failed with ``[Errno 2] No such file``.

        Helper used by the Fresh Install upload pass to ship
        resources/dpdk/, ostg_docker/, etc. alongside the wheel +
        install_ostg_complete.py — without these the installer
        warned-and-skipped DPDK + FRR Docker setup.
        """
        self._sftp_makedirs(sftp, remote_dir)
        for entry in sorted(os.listdir(local_dir)):
            if entry.startswith(".") or entry == "__pycache__":
                continue
            local_path = os.path.join(local_dir, entry)
            remote_path = f"{remote_dir}/{entry}"
            if os.path.isdir(local_path):
                self._sftp_put_tree(sftp, local_path, remote_path)
            elif os.path.isfile(local_path):
                if entry.endswith((".pyc", ".pyo")):
                    continue
                sftp.put(local_path, remote_path)
                # Preserve executable bit on .sh / .py scripts so the
                # installer can invoke them directly without an
                # explicit chmod step on each.
                if entry.endswith((".sh", ".py")):
                    try:
                        sftp.chmod(remote_path, 0o755)
                    except IOError:
                        pass

    def run(self) -> None:
        try:
            self._install()
        finally:
            # "Not stored", says the window, and it keeps this object until
            # the next install.
            self.password = None

    def _install(self) -> None:
        try:
            import paramiko
        except Exception as e:
            self.log_chunk.emit(
                f"[client] [ERROR] paramiko import failed: {e}\n"
                f"[client] install paramiko in the client env: pip install paramiko\n"
            )
            self.finished_ok.emit(False)
            return

        self.status.emit(f"Connecting to {self.user}@{self.host}...")
        self.log_chunk.emit(f"[client] auth: key {self.key_path}\n" if self.key_path
                            else "[client] auth: password\n")
        try:
            client = self._log_in()
        except paramiko.BadHostKeyException:
            self._other_computer()
            return
        except Exception as e:
            self.log_chunk.emit(f"[client] SSH connect failed: {e!r}\n")
            self._fail(f"Can't log in to {self.user}@{self.host}:{self.port}: "
                       f"{server_probe.login_problem(e)}")
            self.finished_ok.emit(False)
            return

        remote_dir = "/tmp/netgen_install"
        wheel_remote = f"{remote_dir}/{os.path.basename(self.wheel_path or 'wheel.whl')}"
        installer_remote = f"{remote_dir}/install_ostg_complete.py"

        # Resume-mode skips the entire upload + spawn flow; the install
        # is already running. We just need to attach to its log file.
        if self.resume_mode:
            self.log_chunk.emit(
                f"[client] resume mode: attaching to /var/log/netgen-install.log "
                f"on {self.host}\n"
            )
            self.status.emit("Resuming monitoring...")
        elif self.dpdk_only:
            self._clear_left_behind(client)
        elif self.release is not None:
            refused = self._refuse_if_running(client)
            if not refused:
                self._clear_left_behind(client)
            if refused or not self._fetch_package(client):
                self.fetching = False
                client.close()
                if not self._stop:
                    self.finished_ok.emit(False)
                return
            remote_dir = self._package_dir
        else:
            self._clear_left_behind(client)
            try:
                sftp = client.open_sftp()
            except Exception as e:
                self.fetching = False
                self.log_chunk.emit(f"[client] SFTP open failed: {e!r}\n")
                self._fail(f"Files can't be copied to {self.host}: its SSH server does not "
                           f"offer SFTP. Nothing was changed there.")
                client.close()
                self.finished_ok.emit(False)
                return

            try:
                try:
                    sftp.mkdir(remote_dir)
                except IOError:
                    pass  # exists

                # v0.5.0 tarball path: ship ONE file, extract on the
                # target, run the bundled install script. Way less
                # SFTP surface than the legacy wheel + installer +
                # resources tree.
                if self.tarball_path:
                    tarball_remote = f"{remote_dir}/{os.path.basename(self.tarball_path)}"
                    self.status.emit(f"Copying tarball to {tarball_remote}...")
                    tb_size = os.path.getsize(self.tarball_path)
                    self.log_chunk.emit(
                        f"[client] sftp put {self.tarball_path} → "
                        f"{tarball_remote} ({tb_size:,} bytes)\n"
                    )
                    sftp.put(self.tarball_path, tarball_remote,
                             callback=self._mb_progress("Copying the package to the server"))
                    # Done with sftp — the tarball is the only thing
                    # the install scripts need. Everything else
                    # (resources, Docker assets, install scripts) is
                    # inside the tarball.
                    sftp.close()
                    # Jump past the legacy wheel+installer+resources
                    # upload — those don't apply to tarball installs.
                    # The spawn step below detects tarball_path and
                    # builds the right invocation.
                    self._tarball_remote_for_spawn = tarball_remote
                else:
                    self._tarball_remote_for_spawn = None
                    self.status.emit(f"Copying wheel to {wheel_remote}...")
                    self.log_chunk.emit(f"[client] sftp put {self.wheel_path} → {wheel_remote}\n")
                    sftp.put(self.wheel_path, wheel_remote)
                    self.log_chunk.emit(f"[client] sftp put {self.installer_path} → {installer_remote}\n")
                    sftp.put(self.installer_path, installer_remote)
                    sftp.chmod(installer_remote, 0o755)

                # Legacy supporting-files upload — only for the wheel
                # path. The v0.5.0 tarball already ships these inside
                # itself under share/netgen/, so we skip when
                # tarball_path is set.
                if self.tarball_path:
                    src_root = None
                    top_files: list = []
                    tree_uploads: list = []
                else:
                    # install_ostg_complete.py expects these files
                    # alongside itself. Without them the installer
                    # prints "WARNING: resources/dpdk/ not found" and
                    # "ERROR: Dockerfile.frr: no such file or
                    # directory" — install still succeeds but DPDK +
                    # FRR Docker image never get deployed. Source
                    # paths resolved relative to the installer's
                    # parent dir (same shape as the git checkout
                    # layout).
                    src_root = os.path.dirname(os.path.abspath(self.installer_path))
                    # Top-level files: name → optional. Anything
                    # missing logs a [warn] but doesn't abort —
                    # operator may not need all features on a given
                    # install.
                    top_files = [
                        "Dockerfile.frr",
                        "requirements.txt",
                    ]
                    # Recursive directory uploads: (local_dir, remote_dir)
                    tree_uploads = [
                        (os.path.join(src_root, "resources", "dpdk"),
                         f"{remote_dir}/resources/dpdk"),
                        (os.path.join(src_root, "ostg_docker"),
                         f"{remote_dir}/ostg_docker"),
                    ]

                for fname in top_files:
                    if self._stop:
                        raise _Stopped()
                    local = os.path.join(src_root, fname)
                    if not os.path.isfile(local):
                        self.log_chunk.emit(
                            f"[client] [warn] {fname} not found at {local} "
                            f"— some install steps will be skipped\n"
                        )
                        continue
                    remote = f"{remote_dir}/{fname}"
                    self.log_chunk.emit(f"[client] sftp put {local} → {remote}\n")
                    sftp.put(local, remote)

                for local_dir, rem_dir in tree_uploads:
                    if self._stop:
                        raise _Stopped()
                    if not os.path.isdir(local_dir):
                        self.log_chunk.emit(
                            f"[client] [warn] {local_dir} not found "
                            f"— skipping that subtree\n"
                        )
                        continue
                    self.log_chunk.emit(
                        f"[client] sftp put {local_dir}/ → {rem_dir}/ "
                        f"(recursive)\n"
                    )
                    self._sftp_put_tree(sftp, local_dir, rem_dir)
                if self._stop:
                    raise _Stopped()
            except _Stopped:
                self._drop_before_start(client)
                return
            except Exception as e:
                self.fetching = False
                self.log_chunk.emit(f"[client] SFTP upload failed: {e!r}\n")
                self._fail(self._copy_problem(client, e))
                try:
                    sftp.close()
                except Exception:
                    pass
                client.close()
                self.finished_ok.emit(False)
                return
            finally:
                try:
                    sftp.close()
                except Exception:
                    pass

        # Detached-install design: spawn the installer with nohup, redirect
        # stdout/stderr to a shared log file, exit immediately. The client
        # then polls the log file (incremental tail by byte offset) and the
        # process status until the install finishes.
        #
        # Why: get_pty=True + line-buffered stdout (what we had before)
        # streams the install live, but the PTY also means the remote
        # process gets SIGHUP when the SSH connection drops. Close the
        # dialog mid-install → install dies → leaves apt half-configured
        # on a 15-min DPDK build. With nohup + log polling:
        #   • Install survives client exit / WiFi blip / laptop close.
        #   • Operator can re-open the dialog later; we detect the live
        #     install and offer to resume monitoring.
        #   • The log file is also a permanent record on the target.
        log_path = "/var/log/netgen-install.log"
        pid_path = "/var/run/netgen-install.pid"
        exit_path = "/var/run/netgen-install.exit"

        # In normal mode, refuse to start a new install if one is
        # already running on the target. In resume mode, this check
        # is the precondition (the dialog already prompted the user
        # to attach instead of starting new).
        if not self.resume_mode:
            if self._refuse_if_running(client):
                self.fetching = False
                self._remove_package_dir(client)
                client.close()
                self.finished_ok.emit(False)
                return

        cmd_flags = " ".join(self.extra_flags)
        # The installer is sudo'd when not running as root. The whole
        # invocation runs under a single `sudo sh -c '...'` so sudo
        # owns the nohup chain and writes the pid/exit files with
        # root privileges (matching /var/log + /var/run conventions).
        # python3 -u: force unbuffered stdout/stderr. Critical for the
        # poll-loop UX:
        #
        # install_ostg_complete.py uses print(...) for its [INFO] /
        # [WARNING] / [ERROR] lines. When stdout is redirected to a
        # file (which the wrapper does via `>> /var/log/netgen-
        # install.log 2>&1`), Python detects "not a tty" and switches
        # from line-buffered to FULL-buffered (typically 4 KB / 8 KB
        # chunks). Result: print() output doesn't actually reach the
        # log file until the buffer fills OR Python exits.
        #
        # Meanwhile subprocess.run() output bypasses Python's stdout
        # buffer entirely — it writes directly to the inherited fd.
        # So `systemctl stop / docker rmi` errors appeared instantly
        # while [INFO] lines stayed invisible for 5-10 minutes until
        # the installer exited and flushed.
        #
        # Operators saw the dialog log apparently "stuck" at the last
        # subprocess error line and concluded the install had failed.
        # In reality it was progressing fine; they just couldn't see it.
        # `python3 -u` makes stdout unbuffered so each [INFO] print()
        # lands in /var/log/netgen-install.log immediately, and the
        # poll loop surfaces it within ~1-5 s.
        # v0.5.0 tarball install: extract to /opt and run the
        # bundled bin/netgen-install. No system pip touched.
        # Legacy wheel install: python3 -u install_ostg_complete.py
        # as before. install_ostg_complete.py is unchanged — we
        # just don't invoke it for tarball installs.
        if self.resume_mode:
            installer_invocation = ""  # already running; nothing to spawn
        elif self.dpdk_only:
            installer_invocation = self._dpdk_only_command()
        elif self.tarball_path or self.release is not None:
            tarball_remote = self._tarball_remote_for_spawn
            tb_name = _shquote(os.path.basename(tarball_remote))
            # tar's --strip-components=0 + a separate mv handles the
            # `netgen-server-<VERSION>` versioned dir-name the
            # tarball expands to. Result is always /opt/netgen-server
            # regardless of which version the operator's installing.
            # Idempotent: if /opt/netgen-server exists, we move it to
            # .bak first so re-installs don't merge with prior state.
            #
            # v0.5.8 fix: --warning=no-timestamp suppresses GNU tar's
            # future-timestamp warnings AND the non-zero exit that
            # comes with them. Operator-reported on srv06 where the
            # host clock was ~15 s behind UTC: tar emitted
            #   "time stamp ... is 12.5 s in the future"
            # for every file, set -e aborted, install never ran.
            # The v0.5.8 CI bakes a deterministic past mtime into
            # every tarball (SOURCE_DATE_EPOCH), so future tarballs
            # don't trip the warning even if the host clock is way
            # off. This client-side flag is belt-and-braces: protects
            # operators using a v0.5.8+ client to install OLDER
            # tarballs that were packed with "now" mtimes.
            #
            # v0.5.428: this already runs as root. A minimal server where
            # you log in as root may have no sudo: run the commands
            # without it. And when unpacking fails (disk full), don't
            # leave the partial tree behind.
            installer_invocation = (
                f"set -e; "
                f"command -v sudo >/dev/null 2>&1 || sudo() {{ \"$@\"; }}; "
                f"cd {_shquote(remote_dir)}; "
                f"# Stage extract to a temp dir, then rename so the "
                f"# final /opt/netgen-server appears atomic — operator "
                f"# never sees a half-extracted tree.\n"
                f"# Both there and no /opt/netgen-server: the last install was\n"
                f"# ended between the two renames below. Take the first back. But\n"
                f"# not when it was renamed before the package was unpacked: then\n"
                f"# somebody has removed the server and wants an empty one.\n"
                f"if [ -d /opt/netgen-server.new ] && [ -d /opt/netgen-server.bak ] && "
                f"[ ! -e /opt/netgen-server ] && [ ! -e /opt/netgen-server.bak/.data-taken-over ] && "
                f"n=$(stat -c %Z /opt/netgen-server.new/bin/netgen-install 2>/dev/null || "
                f"stat -f %c /opt/netgen-server.new/bin/netgen-install 2>/dev/null) && "
                f"t=$(stat -c %Z /opt/netgen-server.bak 2>/dev/null || "
                f"stat -f %c /opt/netgen-server.bak) && [ \"$t\" -ge \"$n\" ]; then "
                f"  sudo mv /opt/netgen-server.bak /opt/netgen-server; "
                f"fi; "
                f"sudo rm -rf /opt/netgen-server.new /opt/netgen-server.deleting "
                f"/opt/netgen-server.failed; "
                f"sudo mkdir -p /opt/netgen-server.new; "
                f"sudo tar --warning=no-timestamp --strip-components=1 -xzf {tb_name} -C /opt/netgen-server.new || "
                f"{{ rc=$?; "
                f"  free=$(df -Pk /opt 2>/dev/null | awk 'NR==2 {{print $4}}'); "
                f"  sudo rm -rf /opt/netgen-server.new; "
                f"  why='The package could not be unpacked in /opt on the server.'; "
                f"  if [ \"${{free:-99999}}\" -lt 10240 ]; then "
                f"why='The disk of the server is full: there is no room in /opt.'; fi; "
                f"  echo \"[INFO] NETGEN-RESULT server=failed  reason=$why "
                f"What was installed before is unchanged.\"; "
                f"  exit $rc; }}; "
                f"# Back up any prior install (v0.4.x system install OR "
                f"# previous v0.5.x tarball); the netgen-install script "
                f"# below will write a fresh systemd unit anyway.\n"
                f"# netgen-install takes the devices and settings over from\n"
                f"# .bak and then puts the same number into two files. Without\n"
                f"# that, .bak can be the only folder that has them: keep them\n"
                f"# under a name that netgen-install knows. It says when the\n"
                f"# folder stopped being the server: when it was renamed.\n"
                f"if [ -d /opt/netgen-server ] && [ -d /opt/netgen-server.bak ]; then "
                f"  n=$(sudo cat /opt/netgen-server.bak/.data-taken-over 2>/dev/null || true); "
                f"  if [ -z \"$n\" ] || "
                f"! sudo grep -qxF -e \"$n\" /opt/netgen-server/.data-taken-from 2>/dev/null; then "
                f"    t=$(stat -c %Z /opt/netgen-server.bak 2>/dev/null || "
                f"stat -f %c /opt/netgen-server.bak); "
                f"    # A new name changes one of its two times, a new file in it both.\n"
                f"    # Somebody who looks into the database makes one, and the folder\n"
                f"    # seems to be younger than the version that came after it.\n"
                f"    if [ \"$(stat -c %.9Z /opt/netgen-server.bak 2>/dev/null || "
                f"stat -f %Fc /opt/netgen-server.bak)\" = "
                f"\"$(stat -c %.9Y /opt/netgen-server.bak 2>/dev/null || "
                f"stat -f %Fm /opt/netgen-server.bak)\" ]; then "
                f"      u=$(stat -c %Z /opt/netgen-server/bin/netgen-install 2>/dev/null || "
                f"stat -f %c /opt/netgen-server/bin/netgen-install 2>/dev/null || echo \"$t\"); "
                f"      [ \"$u\" -ge \"$t\" ] || t=$u; "
                f"    fi; "
                f"    while :; do "
                f"      a=/opt/netgen-server.data-$(date -d \"@$t\" +%Y%m%d-%H%M%S 2>/dev/null || "
                f"date -r \"$t\" +%Y%m%d-%H%M%S); "
                f"      [ -e \"$a\" ] || [ -L \"$a\" ] || break; "
                f"      t=$((t+1)); "
                f"    done; "
                f"    sudo mv /opt/netgen-server.bak \"$a\"; "
                f"    # The program is not needed, and it is large.\n"
                f"    [ -L \"$a\" ] || sudo rm -rf \"$a/netgen-venv\" \"$a/share/netgen/frr-image\"; "
                f"  fi; "
                f"fi; "
                f"if [ -s /opt/netgen-server/database.db ] && "
                f"! grep -q data-taken-over /opt/netgen-server.new/bin/netgen-install; then "
                f"  echo '[WARNING] This version can not take the devices, streams and settings over. "
                f"It starts empty. They stay on the server: install a newer version soon to get them back.'; "
                f"fi; "
                f"if [ -d /opt/netgen-server ]; then "
                f"  # Another name first: if deleting it ends halfway, the rest\n"
                f"  # must not look like the version before.\n"
                f"  if [ -d /opt/netgen-server.bak ]; then "
                f"    sudo mv /opt/netgen-server.bak /opt/netgen-server.deleting; "
                f"  fi; "
                f"  sudo rm -rf /opt/netgen-server.deleting /opt/netgen-server.bak "
                f"/opt/netgen-server/.data-taken-over /opt/netgen-server/.data-missing; "
                f"  sudo mv /opt/netgen-server /opt/netgen-server.bak; "
                f"fi; "
                f"sudo mv /opt/netgen-server.new /opt/netgen-server; "
                f"{self._run_installer(cmd_flags)}"
            ).strip()
        else:
            installer_invocation = (
                f"cd {remote_dir} && "
                f"python3 -u install_ostg_complete.py "
                f"--wheel {wheel_remote} {cmd_flags}"
            ).strip()
        # Wrapper script that:
        #   1. Writes its own pid to pid_path
        #   2. Runs the installer, captures its exit code
        #   3. Removes the pid file, then writes the code to exit_path: the
        #      client takes that as the end, and the next install may start
        # The log and exit code of the install before this one are removed
        # in front of it, not by it: it runs in the background, and the
        # first look at the log must not find the old result.
        # A package fetched from GitHub is removed here, by the server,
        # whether the install worked or not: the client may be gone by then.
        # Wrapped in `nohup sh -c '...' < /dev/null > /dev/null 2>&1 &`
        # so it survives the SSH disconnect.
        remove_package = (
            f"rm -rf {_shquote(self._package_dir)}; " if self._package_dir else "")
        wrapper = (
            f"echo $$ > {pid_path} && "
            f"({installer_invocation}) >> {log_path} 2>&1; "
            f"rc=$?; "
            f"{remove_package}"
            f"rm -f {pid_path}; "
            f"echo $rc > {exit_path}"
        )
        spawn_cmd = (
            f"rm -f {log_path} {exit_path}; "
            f"nohup sh -c {_shquote(wrapper)} < /dev/null > /dev/null 2>&1 & "
            f"echo $!"
        )
        if self.user != "root":
            spawn_cmd = f"sudo sh -c {_shquote(spawn_cmd)}"

        if not self.resume_mode:
            # Last chance to stop: from here on nothing that happens in the
            # client ends the install (see _wait_for_stopped).
            if self._stop:
                self._drop_before_start(client)
                return
            self.starting = True
            self.fetching = False
            self.status.emit("Starting the installer on the server...")
            self.log_chunk.emit(
                f"[client] starting the installer on {self.host}. It runs on the "
                f"server by itself: closing this window does not stop it.\n"
                f"[client] its log on the server: {log_path}\n"
            )

            try:
                stdin1, stdout1, stderr1 = client.exec_command(spawn_cmd, timeout=15)
                launcher_rc = stdout1.channel.recv_exit_status()
                spawn_out = stdout1.read().decode(errors="replace").strip()
                spawn_err = stderr1.read().decode(errors="replace").strip()
                if launcher_rc != 0:
                    self.log_chunk.emit(
                        f"[client] [ERROR] spawn failed rc={launcher_rc} "
                        f"stdout={spawn_out!r} stderr={spawn_err!r}\n"
                    )
                    self._remove_package_dir(client)
                    self.finished_ok.emit(False)
                    client.close()
                    return
                self.spawned = True
                if spawn_out:
                    self.log_chunk.emit(f"[client] spawned pid={spawn_out}\n")
            except Exception as e:
                self.log_chunk.emit(f"[client] [ERROR] spawn exception: {str(e) or repr(e)}\n")
                # No answer doesn't mean it didn't start. If it did, it
                # still needs the package and removes it itself.
                if self._package_dir:
                    running = self._running_pid(client)
                    if running == "":
                        self._remove_package_dir(client)
                    elif running is None:
                        self._leave_dir(self._package_dir, "no answer")
                self.finished_ok.emit(False)
                client.close()
                return

        # Poll loop: read log incrementally + check process state.
        # v0.3.16+: emit a periodic heartbeat + parse the latest
        # [INFO]/[WARNING] line so the operator can see what step is
        # running. Pre-fix the popup looked frozen during legitimate
        # quiet stretches (DPDK build, FRR docker image build, apt with
        # many large packages can each be 5–15 min with no log output);
        # operator reported "popup doesn't show full install progress
        # and something wrong" but the install was actually fine.
        self.following = True
        self.status.emit("Install running on server — streaming log...")
        log_offset = 0
        failed = 0   # looks in a row without an answer
        refused = 0  # logins in a row that were refused
        gone = 0     # looks in a row that found no installer and no result
        decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        idle_polls = 0
        install_started_at = time.time()
        last_emit_at = install_started_at
        last_heartbeat_at = install_started_at
        last_step_label = ""
        _HEARTBEAT_SECS = 30  # emit a "still alive" line every N idle s

        def _update_step_from(chunk: str) -> None:
            """Scan a freshly-read chunk for the most recent [INFO]/etc
            line and update the status label so the operator sees the
            current step even when the log popup is auto-scrolled away."""
            nonlocal last_step_label
            best = None
            for raw in chunk.splitlines():
                best = install_log.step_of(raw) or best
            if best and best != last_step_label:
                last_step_label = best
                # 80-char cap so the status bar doesn't wrap weirdly.
                trimmed = best if len(best) <= 80 else best[:77] + "..."
                self.status.emit(f"Install: {trimmed}")

        while not self._stop:
            try:
                # One look without an answer can be chance (sshd restarts
                # during apt). A second one, or a closed connection, means
                # that this connection is of no use any more: the computer
                # slept, or has another network now.
                if failed and (failed > 1 or not self._is_open(client)):
                    self._hang_up(client)
                    client = self._log_in()
                    refused = 0
                # First whether it has ended, then the log: so nothing that
                # it wrote before its end is missed. Only the last word
                # counts, a login shell may print something first.
                answer = self._ask(
                    client, f"if [ -s {exit_path} ]; then cat {exit_path}; "
                            f"else echo RUNNING; fi").decode(errors="replace")
                word = (answer.split() or ["RUNNING"])[-1]
                # Read new bytes since last offset. tail -c +N starts at
                # byte N (1-indexed in tail's syntax, hence +1).
                data = self._ask(
                    client, f"tail -c +{log_offset + 1} {log_path} 2>/dev/null")
                if failed:
                    failed = 0
                    self.log_chunk.emit(f"[client] {self.host} answers again\n")
                    self.status.emit(f"Install: {last_step_label}" if last_step_label
                                     else "Install running on server — streaming log...")
                # A character can be cut in two at the end. Count the bytes
                # as they came, or the next read starts at the wrong place.
                log_offset += len(data)
                new = decode(data, word != "RUNNING")
                now = time.time()
                if new:
                    gone = 0
                    self.log_chunk.emit(new)
                    idle_polls = 0
                    last_emit_at = now
                    last_heartbeat_at = now
                    _update_step_from(new)
                else:
                    idle_polls += 1
                    # Heartbeat: prove the poll loop is alive during
                    # legitimate quiet stretches. The user's reported
                    # symptom — "popup doesn't show full progress and
                    # something wrong" — was a fully-working install
                    # that LOOKED frozen because no log line landed for
                    # several minutes (the DPDK meson+ninja build is
                    # the worst offender; perftest auto-install + FRR
                    # image build are other examples).
                    if now - last_heartbeat_at >= _HEARTBEAT_SECS:
                        elapsed_total = int(now - install_started_at)
                        idle_secs = int(now - last_emit_at)
                        em = f"{elapsed_total//60}m{elapsed_total%60:02d}s"
                        im = f"{idle_secs//60}m{idle_secs%60:02d}s"
                        heartbeat_lines = [
                            f"[client] ⏱  poll heartbeat — install still "
                            f"running (elapsed {em}, no new log for {im})\n"
                        ]
                        if last_step_label:
                            heartbeat_lines.append(
                                f"[client]    last step: {last_step_label}\n"
                            )
                        # Some steps are KNOWN slow — name the usual
                        # suspects so the operator doesn't think it's
                        # frozen.
                        if idle_secs >= 60:
                            heartbeat_lines.append(
                                "[client]    (long quiet stretches are "
                                "normal for: DPDK meson+ninja build "
                                "[~10–15m], FRR Alpine docker image "
                                "build [~3–5m], apt install of large "
                                "packages [~2–5m].)\n"
                            )
                        for ln in heartbeat_lines:
                            self.log_chunk.emit(ln)
                        last_heartbeat_at = now

                if word != "RUNNING":
                    # Before anything is said: without the connection it
                    # starts over, with a new one.
                    self._read_results(client, log_path)
                    try:
                        rc = int(word)
                    except ValueError:
                        rc = -1
                    self.log_chunk.emit(f"[client] installer exit rc={rc}\n")
                    self._finish(rc)
                    break
                if not new:
                    # Quiet: is the installer still there?
                    gone = gone + 1 if self._is_gone(client) else 0
                    if gone >= GONE_LOOKS:
                        self._ended_without_result(client, log_path, last_step_label)
                        break
            except paramiko.BadHostKeyException:
                self._other_computer()
                break
            except Exception as e:
                failed += 1
                if isinstance(e, paramiko.AuthenticationException):
                    refused += 1
                    if refused >= REFUSED_LOGINS:
                        self._login_refused(e)
                        break
                else:
                    refused = 0  # "in a row"
                if failed == 1:  # once, not with every try
                    self.log_chunk.emit(
                        f"[client] [warn] Lost the connection to {self.host}: "
                        f"{str(e) or repr(e)}. The install runs there by itself. "
                        f"Trying again...\n")
                    self.status.emit(
                        f"Lost the connection to {self.host}. Trying again...")
            # Adaptive backoff: poll fast (1s) while output is flowing,
            # slow down to 5s when idle to reduce SSH churn, and wait
            # longer and longer for a server that does not answer. In short
            # steps, so that closing the dialog doesn't wait for it.
            pause = 1 if idle_polls < 3 else 5
            if failed:
                pause = RETRY_PAUSE if refused else min(RETRY_PAUSE, 2 ** (failed - 1))
            for _ in range(int(pause * 10)):
                if self._stop:
                    break
                time.sleep(0.1)
        else:
            # User stopped — the install keeps running on the target.
            # Don't emit finished_ok(False) here; emit a neutral status.
            self.log_chunk.emit(
                "[client] monitoring stopped — install continues on target.\n"
                "[client] To follow it again, click Install for this server.\n"
            )
            self.status.emit("Monitoring stopped — install still running on target")
        self._hang_up(client)


# ---------------------------------------------------------------------------
# Dialog
# ---------------------------------------------------------------------------


class _ReleaseLookup(QObject):
    """Looks up the newest GitHub release off the UI thread.

    A plain daemon thread on purpose: the lookup can hang for a while on
    a dead network, and unlike a QThread it can be left behind when the
    dialog or the whole client closes."""

    done = pyqtSignal(object)  # ServerRelease | ServerReleaseError

    def __init__(self, wheel: bool = False):
        super().__init__()
        self._wheel = wheel     # for an upgrade, not the full package

    def start(self) -> None:
        threading.Thread(target=self._run, name="release-lookup", daemon=True).start()

    def _run(self) -> None:
        try:
            result = (server_release.fetch_latest_wheel() if self._wheel
                      else server_release.fetch_latest())
        except server_release.ServerReleaseError as e:
            result = e
        except Exception as e:  # noqa: BLE001 - must always answer
            result = server_release.BadReleaseData(repr(e))
        try:
            self.done.emit(result)
        except RuntimeError:
            pass  # Qt side already gone (client is closing)


class _ServerCheck(QObject):
    """Logs in and looks at the server off the UI thread: behind a firewall
    that silently drops the traffic that takes many seconds."""

    # (this check, ServerState | ProbeError). The answer brings the check
    # along: it can be from an earlier one that nobody waits for any more.
    done = pyqtSignal(object, object)

    def start(self, login: dict) -> None:
        threading.Thread(target=self._run, args=(login,),
                         name="server-check", daemon=True).start()

    def _run(self, login: dict) -> None:
        try:
            result = server_probe.check(**login)
        except server_probe.ProbeError as e:
            result = e
        except Exception as e:  # noqa: BLE001 - must always answer
            result = server_probe.ProbeError(
                f"Could not check {login.get('host')}: {str(e) or repr(e)}")
        try:
            self.done.emit(self, result)
        except RuntimeError:
            pass  # Qt side already gone (client is closing)


class _QuitWatch(QObject):
    """Knows whether the whole client is quitting (Cmd+Q). Qt then closes
    all windows, in no fixed order, and a window can't see why it is closed.
    Only on while the install window is open: it looks at every event."""

    # QEvent.Quit, which PyQt5 has no name for.
    _QUIT = 20

    def __init__(self, parent=None):
        super().__init__(parent)
        self.quitting = False
        self._level = 0

    def start(self) -> None:
        QApplication.instance().installEventFilter(self)
        # PyQt deletes what is left when Python ends. A filter written in
        # Python that still sees the events of that crashes it.
        atexit.register(self.stop)

    def stop(self) -> None:
        atexit.unregister(self.stop)
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)

    def eventFilter(self, watched, event):  # noqa: N802 - Qt override
        if event.type() == self._QUIT and watched is QApplication.instance():
            self.quitting = True
            self._level = QThread.currentThread().loopLevel()
            QTimer.singleShot(0, self._over)
        return False

    def _over(self) -> None:
        # A question about quitting runs a loop of its own, and may be on
        # the screen for long.
        if QThread.currentThread().loopLevel() > self._level:
            QTimer.singleShot(50, self._over)
        else:
            self.quitting = False


def _typed_path(field: QLineEdit) -> str:
    """The path in ``field``. A shell would turn "~" into the home folder,
    and the key fields suggest such a path: opening it needs the real one."""
    return os.path.expanduser((field.text() or "").strip())


def _of_run(name: str) -> property:
    """What belongs to one server is kept in its Run."""
    return property(lambda self: getattr(self._run, name),
                    lambda self, value: setattr(self._run, name, value))


def _for_its_run(slot):
    """A slot for the signals of a worker: it works for the run of that
    worker. One that nobody waits for any more has no say."""
    @functools.wraps(slot)
    def wrapped(self, *args):
        run = self._run_of(self.sender())
        if run is not None:
            with self._for(run):
                slot(self, *args)
    return wrapped


def _for_the_shown(slot):
    """For the buttons above the log. The question they ask can stay on the
    screen for long, while others have something to say."""
    @functools.wraps(slot)
    def wrapped(self, *_args):
        with self._for(self._shown):
            slot(self)
    return wrapped


class InstallServerDialog(QDialog):
    """Two-tab window: upgrade running server (HTTP) | fresh install (SSH).

    The main window keeps one of these and shows it without waiting for
    it. Closing it hides it; an install goes on and is there again when
    the window is opened the next time."""

    # "Installing netgen on <host>...", "" when nothing runs any more.
    install_state = pyqtSignal(str)

    _worker, _told_worker, _stopped_worker, _stopping = map(
        _of_run, ("worker", "told_worker", "stopped_worker", "stopping"))
    _pending_install, _pending_test, _check, _plan, _before = map(
        _of_run, ("pending_install", "pending_test", "check", "plan", "before"))
    _pending_upgrade, _http_broken, _http_broken_reason, _reader = map(
        _of_run, ("pending_upgrade", "http_broken", "http_broken_reason", "reader"))

    def __init__(
        self,
        parent=None,
        default_server_url: str = "",
        owner=None,
    ):
        super().__init__(parent)
        # A window like any other: other windows may come in front of it.
        # That is also why the main window is its owner, not its parent.
        self.setWindowFlags(
            Qt.Window | Qt.WindowTitleHint | Qt.WindowSystemMenuHint
            | Qt.WindowMinimizeButtonHint | Qt.WindowMaximizeButtonHint
            | Qt.WindowCloseButtonHint)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self._owner = owner
        self._default_url = default_server_url or ""
        self.setWindowTitle("Install / Upgrade Server")
        # It opens as high as the screen allows, for a long log, but can
        # be made small enough for a laptop.
        self.setMinimumSize(900, 600)
        # v0.5.428: open taller when the screen has room, so the whole
        # Fresh install form (flags included) fits without scrolling.
        # The minimum is for small screens; there the form
        # scrolls, but Install stays visible (fixed footer) and a
        # "More options below" cue shows that more is hidden.
        try:
            from PyQt5.QtWidgets import QApplication as _QApp
            _scr = (self.screen() if hasattr(self, "screen") else None) or _QApp.primaryScreen()
            _avail = _scr.availableGeometry().height() if _scr else 0
            self.resize(900, self._default_height(_avail))
        except Exception:
            pass

        # One for each server that is or was at work. All that was started
        # together, or while another one still ran.
        self._runs = [Run()]
        self._shown = self._runs[0]             # its log is on the screen
        self._speaks: Optional[Run] = None      # see _for()
        self._said_state = ""
        # v0.5.428: newest GitHub release for the Fresh install tab.
        # Looked up when that tab is first shown, and again on Install
        # while there is no good result.
        self._release: Optional[server_release.ServerRelease] = None
        self._release_text = ""
        self._release_recheck = False
        self._release_lookup: Optional[_ReleaseLookup] = None  # running one
        self._release_looked_up = False
        # The same for the Upgrade tab, which says what it would install. An
        # upgrade itself looks again: this window can be open for days.
        self._up_lookup: Optional[_ReleaseLookup] = None  # running one
        self._up_looked_up = 0.0                          # when it last worked
        self._up_newest = ""                              # and what it said
        self._up_locked = False                           # that one needs a key
        # The question that is on screen (does not block other windows), and
        # those that wait for their turn.
        self._question: Optional[QDialog] = None
        self._questions: list = []
        self._boxes: list = []
        self._closed = False
        self._quitting = False
        self._quit_watch = _QuitWatch(self)

        layout = QVBoxLayout(self)

        intro = QLabel(
            "Upgrade running netgen servers, or install netgen on Linux "
            "servers over SSH. Separate several names with commas."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.tabs = _DialogTabWidget()
        self.tabs.addTab(self._build_upgrade_tab(default_server_url),
                         "Upgrade running server")
        self.tabs.addTab(self._build_fresh_install_tab(), "Fresh install via SSH")
        for area in (self._up_scroll, self._fresh_scroll):
            wheel_scrolls(area)
        # v0.5.428: the tabs take the height their current page asks
        # for (the whole Fresh install form, see _FitScrollArea) and
        # the log takes every pixel beyond that, so the log grows with
        # the dialog. On a short dialog the form shrinks first (it
        # scrolls; Install stays visible) and the log keeps its floor.
        layout.addWidget(self.tabs, 0)
        self.tabs.currentChanged.connect(self._relayout_for_tab)
        self.tabs.currentChanged.connect(self._lookup_on_first_view)

        # Shared log pane (each tab writes here)
        log_box = QGroupBox("Log")
        log_layout = QVBoxLayout(log_box)
        # v0.5.41: tighten internal margins so the header row
        # doesn't eat ~30px of useless padding. Pre-fix the
        # QGroupBox's default (11px) + QVBoxLayout's default
        # (9px) added ~40px of empty gray above the Pop out button.
        log_layout.setContentsMargins(8, 14, 8, 8)
        log_layout.setSpacing(4)

        # v0.5.41: combine the status label and Pop out button into
        # ONE compact header row. Pre-fix there was a separate
        # log_header row at top (just Pop out) AND a status_lbl row
        # at the bottom of the group box. The status_lbl row sat
        # immediately below log_view's bottom border, so "Ready."
        # rendered visually INSIDE the white text area — operator-
        # reported confusion.
        #
        # New layout:
        #   [ status_lbl (left-grow) ] [ Pop out ↗ ]
        #   [           log_view                  ]
        #
        # status_lbl stays read-only ("Ready." → "Uploading…" →
        # "pip running on server…" etc.), Pop out keeps its
        # tooltip and width, and the log_view gets ~30px more
        # vertical space because the second row is gone.
        log_header = QHBoxLayout()
        log_header.setContentsMargins(0, 0, 0, 0)
        self.status_lbl = QLabel("Ready.")
        self.status_lbl.setStyleSheet("font-size:11px;")
        # Truncate long lines with an ellipsis — installation
        # progress messages can run long.
        self.status_lbl.setTextInteractionFlags(
            Qt.TextSelectableByMouse,
        )
        log_header.addWidget(self.status_lbl, 1)
        self.cancel_btn = QPushButton("Cancel Install")
        self.cancel_btn.setAutoDefault(False)
        self.cancel_btn.setMaximumHeight(28)
        self.cancel_btn.clicked.connect(self._cancel_work)
        self.cancel_btn.hide()
        log_header.addWidget(self.cancel_btn)
        self.unfollow_btn = QPushButton("Stop following")
        self.unfollow_btn.setToolTip(
            "The install goes on on the server. To follow it again, click Install.")
        self.unfollow_btn.setMaximumHeight(28)
        self.unfollow_btn.clicked.connect(self._stop_following)
        self.unfollow_btn.hide()
        log_header.addWidget(self.unfollow_btn)
        self.popout_btn = QPushButton("Pop out ↗")
        self.popout_btn.setToolTip("Show this log in a window of its own.")
        self.popout_btn.setMaximumWidth(110)
        self.popout_btn.setMaximumHeight(28)  # don't blow up the row
        self.popout_btn.clicked.connect(self._toggle_log_popout)
        log_header.addWidget(self.popout_btn)
        log_layout.addLayout(log_header)
        self.run_list = RunList()
        self.run_list.chosen.connect(self._show_run)
        log_layout.addWidget(self.run_list)

        self.log_view = InstallLogView()
        # v0.5.40: setMinimumHeight floor + Expanding policy so the
        # log area doesn't collapse when the dialog is small (the
        # floor is in resizeEvent). The widget expands beyond
        # that as the operator resizes the dialog (log_layout adds
        # it with stretch=1 via layout.addWidget(log_box, 1) below).
        self.log_view.setSizePolicy(
            QSizePolicy.Expanding, QSizePolicy.Expanding,
        )
        # v0.5.41: status_lbl moved into the header row above (see
        # log_header construction). The previous separate row below
        # log_view caused "Ready." to render visually inside the
        # log text area's bottom border. log_view now occupies all
        # space inside log_box below the single header row.
        log_layout.addWidget(self.log_view, 1)
        layout.addWidget(log_box, 1)

        # Holder for the popout window — created lazily on first click.
        self._log_popout: Optional[InstallLogWindow] = None

        btn_box = QDialogButtonBox(QDialogButtonBox.Close)
        btn_box.rejected.connect(self.reject)
        btn_box.accepted.connect(self.accept)
        layout.addWidget(btn_box)

        # v0.3.7: Ctrl+Return = run the active tab's primary action.
        # Standard modal shortcut every other dialog in the app
        # supports (Stream dialog v0.2.96, RFC 2544 v0.3.0, DPDK
        # Status v0.2.97, Stats dock Pause-toggle, etc.). Without
        # it operators have to click between fields and the button
        # every time they tweak the URL or wheel path.
        try:
            from PyQt5.QtWidgets import QShortcut
            from PyQt5.QtGui import QKeySequence
            _go_sc = QShortcut(QKeySequence(Qt.CTRL + Qt.Key_Return), self)
            _go_sc.setContext(Qt.WindowShortcut)
            _go_sc.activated.connect(self._on_ctrl_return)
        except Exception:
            pass  # shortcut is convenience; never block dialog open
        for combo in (self.up_server, self.ssh_host):
            combo.currentTextChanged.connect(self._refresh)

    # v0.3.7: dispatch helper — the dialog has two tabs with
    # different primary buttons. Ctrl+Return needs to fire whichever
    # one is active. If the operator is mid-install (the busy flag
    # has disabled both buttons), this is a no-op — same behaviour
    # as clicking the disabled button itself.
    @staticmethod
    def _default_height(available_height: int) -> int:
        """v0.5.428: opening height for a screen with this much usable
        height: 980 when it fits (whole Fresh install form plus a log
        taller than its floor), never below the 600 minimum."""
        return max(600, min(980, int(available_height or 0) - 40))

    def resizeEvent(self, event):  # noqa: N802 - Qt override
        """The log keeps 280 pixels (about 25 lines). Below a height of
        830 it leaves the longest form of an upgrade its room, down to
        about 10 lines."""
        super().resizeEvent(event)
        self._floor_of_log()

    def _floor_of_log(self) -> None:
        listed = self.run_list.maximumHeight() if len(self._runs) > 1 else 0
        self.log_view.setMinimumHeight(max(110 if listed else 140, min(280, self.height() - 550 - listed)))

    def _relayout_for_tab(self, _index=None) -> None:
        """v0.5.428: re-ask the tab pages for their height hints (see
        _FitScrollArea) after a tab switch or a form row appearing, so
        the space between the form and the log is shared again."""
        for name in ("_up_scroll", "_fresh_scroll"):
            w = getattr(self, name, None)
            while w is not None:
                w.updateGeometry()
                if w is self.tabs:
                    break
                w = w.parentWidget()
        self.tabs.updateGeometry()

    def _on_ctrl_return(self):
        try:
            current = self.tabs.currentIndex()
        except Exception:
            return
        if current == 0:
            # Upgrade tab — prefer the HTTP path; the SSH manual
            # path has its own button the operator can still click.
            btn = getattr(self, "up_btn", None)
        else:
            # Fresh-install tab.
            btn = (getattr(self, "fresh_install_btn", None)
                   or getattr(self, "install_btn", None)
                   or getattr(self, "ssh_btn", None))
        try:
            if btn is not None and btn.isEnabled():
                btn.click()
        except Exception:
            pass

    # -- Tab 1: HTTP upgrade -------------------------------------------------

    def _build_upgrade_tab(self, default_url: str) -> QWidget:
        # As on the other tab: the fields scroll when the window is short,
        # the buttons below them stay.
        self._up_scroll = _FitScrollArea()
        self._up_scroll.setWidgetResizable(True)
        self._up_scroll.setFrameShape(self._up_scroll.NoFrame)
        w = QWidget()
        self._up_scroll.setWidget(w)
        w.setAutoFillBackground(False)
        self._up_scroll.viewport().setAutoFillBackground(False)
        form = WideForm(w)
        form.setContentsMargins(0, 0, 0, 0)

        # Server URL — editable combobox seeded from ~/.netgen/chassis_history.json
        # (the same store Add TGEN Chassis uses). Operators who've already
        # added their lab boxes there can pick from the dropdown instead
        # of retyping. Typing a new address still works — combobox is
        # editable. Each item carries the full chassis dict as user
        # data so we can react to selection with port-aware fill-in.
        self.up_server = QComboBox()
        self.up_server.setEditable(True)
        self.up_server.setInsertPolicy(QComboBox.NoInsert)
        self.up_server.lineEdit().setPlaceholderText("http://lab-box:5050")
        self._populate_chassis_dropdown(self.up_server, default_url, full_url=True)
        self.up_server.currentIndexChanged.connect(
            lambda i: self._on_chassis_picked(self.up_server, i, full_url=True)
        )
        self.up_several = self._several_button(UPGRADE)
        server_row = QHBoxLayout()
        server_row.addWidget(self.up_server, 1)
        server_row.addWidget(self.up_several)
        form.addRow("Server URL:", server_row)

        self.up_token = QLineEdit()
        self._offered_token = ""
        self._used_token = ("", "")     # (server, token) of the last upgrade
        self.up_token.setEchoMode(QLineEdit.Password)
        self.up_token.setPlaceholderText("(only if NETGEN_AUTH_TOKEN is set on server)")
        self.up_server.currentTextChanged.connect(self._offer_token)
        self._offer_token()
        form.addRow("Auth token:", self.up_token)

        # Where the new version comes from, as on the other tab.
        self.up_grp = QButtonGroup(self)
        self.up_github_rb = QRadioButton("Newest version from GitHub (recommended)")
        self.up_github_rb.setToolTip(
            "This computer downloads the wheel of the newest release, checks "
            "it and sends it to the server.\nThe server needs internet only when "
            "the new version needs other packages, too.")
        self.up_file_rb = QRadioButton("File on this computer")
        self.up_file_rb.setToolTip(
            "The wheel (ostg_trafficgen-...-py3-none-any.whl) of a release or "
            "of your own build.\nThe server needs internet only when the new "
            "version needs other packages, too.")
        self.up_github_rb.setChecked(True)
        from_row = QHBoxLayout()
        for rb in (self.up_github_rb, self.up_file_rb):
            self.up_grp.addButton(rb)
            from_row.addWidget(rb)
        from_row.addStretch(1)
        form.addRow("New version:", from_row)
        self._up_wheel_box = QWidget()
        wheel_row = QHBoxLayout(self._up_wheel_box)
        wheel_row.setContentsMargins(0, 0, 0, 0)
        self.up_wheel = QLineEdit()
        self.up_wheel.setPlaceholderText("/path/to/ostg_trafficgen-<v>-py3-none-any.whl")
        wheel_browse = QPushButton("Browse...")
        wheel_browse.clicked.connect(lambda: self._browse_wheel(self.up_wheel))
        wheel_row.addWidget(self.up_wheel, 1)
        wheel_row.addWidget(wheel_browse)
        self._up_wheel_lbl = QLabel("Wheel file:")
        form.addRow(self._up_wheel_lbl, self._up_wheel_box)
        self.up_wheel.textChanged.connect(
            lambda text: self.up_file_rb.setChecked(True) if text.strip() else None)

        # What the newest version is, then what an upgrade does.
        self._up_release_text = ""
        self._up_info_text = (
            "The server installs it and restarts, which takes about a "
            "minute. Devices, streams and settings stay; running traffic "
            "stops. If the new version does not start, the one before comes "
            "back.")
        self._up_info_lbl = QLabel()
        self._up_info_lbl.setTextFormat(Qt.RichText)
        self._up_info_lbl.setWordWrap(True)
        self._up_info_lbl.setStyleSheet("color:#475569; font-size:11px;")
        form.addRow(self._up_info_lbl)
        self.up_file_rb.toggled.connect(self._show_upgrade_source)
        self._show_upgrade_source()

        # ──────────── SSH fallback (used only if HTTP fails) ────────────
        #
        # The /api/admin/upgrade_wheel endpoint had a latent NameError on
        # v0.2.6–v0.2.10 servers that returned a bare HTTP 500 — the
        # Upgrade tab couldn't fix the bug because the endpoint that
        # would do the fixing was the very thing that's broken. Operators
        # had to do one manual SSH upgrade before subsequent HTTP
        # upgrades would work.
        #
        # This section closes that gap: when the operator fills in SSH
        # credentials here, the dialog automatically falls back to a
        # paramiko-based pip-install on HTTP failure. The fallback runs
        # the exact section-9a one-liner: scp wheel + pip install +
        # systemctl restart + health check. ~10s round-trip.
        # The SSH-fallback group used to be checkable-but-always-visible.
        # That made the dialog too tall — the fields rendered (just
        # greyed out) even when the operator wasn't using them, and
        # the bottom row clipped the Upload button on smaller screens.
        # Now the group has a separate checkbox header; the form body
        # only mounts when checked, so the dialog stays compact in the
        # "I don't need SSH fallback" common case.
        ssh_box = QGroupBox()
        ssh_box.setStyleSheet("QGroupBox{border:1px solid #e2e8f0; border-radius:4px; margin-top:4px; padding-top:6px;}")
        ssh_outer = QVBoxLayout(ssh_box)
        ssh_outer.setContentsMargins(8, 4, 8, 4)
        ssh_outer.setSpacing(4)

        # Header row: checkbox + one-line description. Tightened from
        # the 3-sentence paragraph that was clipping.
        self.up_ssh_enable_cb = QCheckBox("Use SSH fallback if HTTP upgrade fails")
        self.up_ssh_enable_cb.setToolTip(
            "On HTTP 500 (e.g. v0.2.6-v0.2.10 NameError) or connect "
            "failure, sftp the wheel + run pip + systemctl restart via "
            "SSH. Install Guide §9a."
        )
        ssh_outer.addWidget(self.up_ssh_enable_cb)

        # Inner form — wrapped in a container widget we can show/hide
        # cleanly when the checkbox toggles. Hiding the container
        # reclaims its vertical space; just disabling children would
        # leave the dialog the same height.
        ssh_form_wrap = QWidget()
        ssh_layout = WideForm(ssh_form_wrap)
        ssh_layout.setContentsMargins(0, 4, 0, 0)
        ssh_layout.setSpacing(4)

        ssh_row = QHBoxLayout()
        self.up_ssh_user = QLineEdit("root")
        self.up_ssh_user.setMaximumWidth(120)
        self.up_ssh_port = QSpinBox()
        self.up_ssh_port.setRange(1, 65535)
        self.up_ssh_port.setValue(22)
        self.up_ssh_port.setMaximumWidth(80)
        ssh_row.addWidget(QLabel("user:"))
        ssh_row.addWidget(self.up_ssh_user)
        ssh_row.addWidget(QLabel("port:"))
        ssh_row.addWidget(self.up_ssh_port)
        ssh_row.addStretch(1)
        ssh_layout.addRow("SSH:", ssh_row)

        self.up_ssh_pw_rb = QRadioButton("Password")
        self.up_ssh_key_rb = QRadioButton("SSH key")
        self.up_ssh_pw_rb.setChecked(True)
        self._up_ssh_auth_grp = QButtonGroup(self)
        self._up_ssh_auth_grp.addButton(self.up_ssh_pw_rb)
        self._up_ssh_auth_grp.addButton(self.up_ssh_key_rb)
        auth_row = QHBoxLayout()
        auth_row.addWidget(self.up_ssh_pw_rb)
        auth_row.addWidget(self.up_ssh_key_rb)
        auth_row.addStretch(1)
        ssh_layout.addRow("Auth:", auth_row)

        # Wrap each auth row's label + field so we can toggle the
        # whole row's visibility. Without this the inactive row stays
        # rendered (just disabled) and operators saw the same overlap
        # in the Upgrade tab's SSH fallback as on the Fresh Install
        # tab — Password and Key file both visible at once.
        self.up_ssh_password = QLineEdit()
        self.up_ssh_password.setEchoMode(QLineEdit.Password)
        self.up_ssh_password.setPlaceholderText("SSH password (not stored)")
        self._up_pw_lbl = QLabel("Password:")
        ssh_layout.addRow(self._up_pw_lbl, self.up_ssh_password)

        self.up_ssh_key = QLineEdit()
        self.up_ssh_key.setPlaceholderText("~/.ssh/id_ed25519")
        key_browse = QPushButton("Browse...")
        key_browse.clicked.connect(lambda: self._browse_file(self.up_ssh_key, "SSH key files (*)"))
        up_key_wrap = QWidget()
        up_key_row = QHBoxLayout(up_key_wrap)
        up_key_row.setContentsMargins(0, 0, 0, 0)
        up_key_row.addWidget(self.up_ssh_key, 1)
        up_key_row.addWidget(key_browse)
        self._up_key_lbl = QLabel("Key file:")
        self._up_key_wrap = up_key_wrap
        ssh_layout.addRow(self._up_key_lbl, up_key_wrap)

        self.up_ssh_pw_rb.toggled.connect(self._update_up_auth_visibility)
        self._update_up_auth_visibility()

        ssh_outer.addWidget(ssh_form_wrap)
        ssh_form_wrap.setVisible(False)  # hidden by default

        # Toggle: showing/hiding the form wrap collapses the group
        # cleanly. The dialog's overall layout shrinks to match,
        # eliminating the overlap the operator reported.
        self.up_ssh_enable_cb.toggled.connect(ssh_form_wrap.setVisible)
        self._up_ssh_form = ssh_form_wrap
        self.up_ssh_enable_cb.toggled.connect(
            lambda: QTimer.singleShot(0, self._ssh_fields_toggled))
        self._up_bottom = 0
        self._up_scroll.verticalScrollBar().rangeChanged.connect(self._up_form_grew)

        form.addRow(ssh_box)
        # Used downstream to decide whether to actually invoke the SSH
        # fallback worker on HTTP failure.
        self.up_ssh_box = self.up_ssh_enable_cb

        # Two ways to upgrade, side by side:
        #   • "Upgrade" — HTTP path (POST /api/admin/upgrade_wheel),
        #     auto-falls back to SSH on 404/5xx/network when the SSH box is on.
        #   • "Upgrade via SSH (manual)" — skips HTTP entirely and goes
        #     straight to pip-over-SSH. The right choice for OLD servers
        #     that don't have the HTTP endpoint at all (don't wait for a
        #     404 round-trip), or when you just prefer the direct path.
        btn_row = QHBoxLayout()
        self.up_btn = QPushButton("Upgrade")
        self.up_btn.setToolTip(
            "Upgrade via the server's HTTP endpoint (/api/admin/upgrade_wheel). "
            "Falls back to SSH automatically if that endpoint is missing/erroring "
            "and the SSH option above is enabled."
        )
        self.up_btn.clicked.connect(self._start_upgrade)
        self.up_ssh_manual_btn = QPushButton("Upgrade via SSH (manual)")
        self.up_ssh_manual_btn.setToolTip(
            "Skip the HTTP endpoint and upgrade directly over SSH: sftp the wheel, "
            "pip install --upgrade --force-reinstall --no-deps, then restart the "
            "service. Use this for OLD servers that don't have the "
            "/api/admin/upgrade_wheel endpoint. Fill in the SSH credentials above."
        )
        self.up_ssh_manual_btn.clicked.connect(self._start_ssh_upgrade_manual)
        btn_row.addWidget(self.up_btn)
        btn_row.addWidget(self.up_ssh_manual_btn)

        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.addWidget(self._up_scroll, 1)
        page_layout.addLayout(btn_row)
        return page

    def _ssh_fields_toggled(self) -> None:
        """A moment later, as the page knows its new height only then."""
        self._relayout_for_tab()
        self.layout().activate()
        if self._up_ssh_form.isVisible():
            self._up_scroll.ensureWidgetVisible(self._up_ssh_form, 0, 4)

    def _up_form_grew(self, _low: int, high: int) -> None:
        """The answer of GitHub can make the text above the SSH fields longer.
        They stay in view then."""
        bar = self._up_scroll.verticalScrollBar()
        # The fields end a few pixels above the end of the form.
        if self._up_bottom and bar.value() >= self._up_bottom - 8 and self._up_ssh_form.isVisible():
            bar.setValue(high)
        self._up_bottom = high

    @staticmethod
    def _wrap_row(layout) -> QWidget:
        """Wrap a QLayout in a QWidget so it can be added via QFormLayout.addRow."""
        holder = QWidget()
        holder.setLayout(layout)
        layout.setContentsMargins(0, 0, 0, 0)
        return holder

    def _update_up_auth_visibility(self) -> None:
        # Hide rather than disable: setEnabled left both rows visible
        # (just greyed). Toggling visibility of label+field together
        # makes QFormLayout reclaim the row, matching what
        # _update_auth_visibility does on the Fresh Install tab.
        use_pw = self.up_ssh_pw_rb.isChecked()
        self.up_ssh_password.setVisible(use_pw)
        self._up_pw_lbl.setVisible(use_pw)
        self._up_key_wrap.setVisible(not use_pw)
        self._up_key_lbl.setVisible(not use_pw)

    def _populate_chassis_dropdown(
        self, combo: QComboBox, default_text: str, *, full_url: bool
    ) -> None:
        """Seed an editable QComboBox with entries from chassis_history.json.

        Used by both the Upgrade tab's Server URL field (full_url=True,
        items show "http://host:port — label") and the Fresh Install
        tab's Host field (full_url=False, items show "host — label").
        Each item carries the full chassis dict as user data so
        _on_chassis_picked can fill the form fields with port etc.

        Adds a blank "(type a new address, or pick from history below)"
        sentinel as index 0 so the dropdown opens with the placeholder
        showing instead of auto-selecting the first chassis. default_text
        wins over the sentinel when provided (operator already has a
        connection — pre-fill it).
        """
        try:
            from widgets.add_tgen_dialog import _load_history
            entries = _load_history()
        except Exception:
            entries = []

        # Sentinel — empty text so the placeholder shows through
        combo.addItem("", None)

        for e in entries:
            address = e.get("address", "")
            if not address:
                continue
            port = int(e.get("port", 5050))
            scheme = e.get("scheme", "http")
            label = e.get("label", "") or ""
            if full_url:
                display = f"{scheme}://{address}:{port}"
            else:
                display = address
            if label:
                display = f"{display}  —  {label}"
            combo.addItem(display, e)

        if default_text:
            # Try to match an existing item; if not found, just type it
            # in (combobox stays editable so this works).
            idx = combo.findText(default_text)
            if idx >= 0:
                combo.setCurrentIndex(idx)
            else:
                combo.setEditText(default_text)
        else:
            combo.setCurrentIndex(0)
            combo.setEditText("")  # show placeholder

    def _on_chassis_picked(
        self, combo: QComboBox, index: int, *, full_url: bool
    ) -> None:
        """Handler for chassis-dropdown selection.

        Index 0 is the sentinel — ignore. For real picks, extract the
        chassis dict via itemData and fill in:
          • full_url=True  (Upgrade tab): leave the combobox showing
            the scheme://host:port URL it already has (no extra work
            — addItem text IS the URL).
          • full_url=False (Fresh Install tab): strip back to just the
            hostname (combobox display might include " — label"). The
            SSH port is left alone: the stored "port" is the server's
            HTTP port (v0.5.428), not SSH.
        """
        if index <= 0:
            return
        entry = combo.itemData(index)
        if not isinstance(entry, dict):
            return
        address = entry.get("address", "")
        port = int(entry.get("port", 5050))
        if full_url:
            scheme = entry.get("scheme", "http")
            combo.setEditText(f"{scheme}://{address}:{port}")
        else:
            combo.setEditText(address)
            # v0.5.428: chassis history stores the netgen-server HTTP
            # port (5050), not the SSH port. Copying it here made the
            # fresh install SSH to port 5050. Only an explicit ssh_port
            # in the entry changes the SSH port field.
            ssh_port = entry.get("ssh_port")
            if ssh_port and hasattr(self, "ssh_port"):
                try:
                    self.ssh_port.setValue(int(ssh_port))
                except (TypeError, ValueError):
                    pass

    @staticmethod
    def _stale_artifact_note(path: str) -> str:
        """v0.5.428: "⚠ v0.5.416 is older than this client (v0.5.427)"
        when the picked wheel/tarball predates the running client, else
        "". The Wheel field auto-fills from the newest file in dist/,
        which on a dev tree can be many releases behind."""
        import re as _re
        m = _re.search(r"-(\d+(?:\.\d+)+)(?:-|\.tar\.gz$)", os.path.basename(path or ""))
        if not m:
            return ""
        try:
            from utils.license_online import _app_version
            client = _app_version()
        except Exception:
            client = None
        if not client:
            return ""
        def _key(v):
            return tuple(int(x) for x in _re.findall(r"\d+", v)[:4])
        if _key(m.group(1)) >= _key(client):
            return ""
        return (f"<b style='color:#b45309;'>⚠ v{m.group(1)} is older than "
                f"this client (v{client})</b>")

    def _refresh_install_mode_indicator(self) -> None:
        """v0.5.1 (#2 + #4): update the install-mode label AND
        gate the installer-path field based on the current
        wheel/tarball path's extension.

        The label is the operator's at-a-glance feedback about
        which install path will run — no guessing mid-install
        about whether the legacy installer is in play. The
        installer-path field gets disabled when a tarball is
        picked (tarball ships its own install scripts; the
        install_ostg_complete.py field is irrelevant)."""
        if not hasattr(self, "_fresh_install_mode_label"):
            return
        path = package_lock.plain_name(_typed_path(self.ssh_wheel)).lower()
        is_tarball = path.endswith(".tar.gz")
        is_wheel = path.endswith(".whl")
        if is_tarball:
            self._fresh_install_mode_label.setText(
                "<b>→ Full package (tarball install)</b>: needs no internet "
                "on the server"
            )
        elif is_wheel:
            self._fresh_install_mode_label.setText(
                "<b>→ Legacy wheel install</b>: needs internet on the server, "
                "takes 15 to 45 minutes"
            )
        else:
            self._fresh_install_mode_label.setText(
                "<i>Pick a wheel or tarball above.</i>"
            )
        stale = self._stale_artifact_note(path) if (is_wheel or is_tarball) else ""
        if hasattr(self, "_fresh_stale_label"):
            if self._fresh_stale_label.isHidden() == bool(stale):
                self._fresh_stale_label.setVisible(bool(stale))
                if hasattr(self, "_fresh_scroll"):
                    self._relayout_for_tab()
            self._fresh_stale_label.setText(stale)
        # #4: hide / disable the installer-path field when a tarball
        # is selected — it doesn't apply. We don't fully HIDE so
        # the dialog layout doesn't jump; setEnabled(False) greys
        # it out and a tooltip explains why.
        if hasattr(self, "ssh_installer"):
            self.ssh_installer.setEnabled(not is_tarball)
        if hasattr(self, "_fresh_installer_browse_btn"):
            self._fresh_installer_browse_btn.setEnabled(not is_tarball)
        if hasattr(self, "ssh_installer"):
            self.ssh_installer.setToolTip(
                "Not used for tarball installs — the install scripts "
                "ship inside the tarball."
                if is_tarball else
                "Path to install_ostg_complete.py (only used for "
                "legacy wheel installs)."
            )
        # Only the older wheel installer knows this option.
        if hasattr(self, "flag_skip_dpdk_build"):
            applies = is_wheel and self.pkg_file_rb.isChecked()
            if self.flag_skip_dpdk_build.isHidden() == applies:
                self.flag_skip_dpdk_build.setVisible(applies)
                if hasattr(self, "_fresh_scroll"):
                    self._relayout_for_tab()

    def _browse_wheel(self, line_edit: QLineEdit,
                      prefer_tarball: bool = False) -> None:
        # v0.5.0: file picker accepts both wheel AND server-tarball.
        # The dispatcher downstream (SshInstallWorker) detects the
        # file extension and chooses the install path automatically:
        #   .whl     → legacy install_ostg_complete.py
        #   .tar.gz  → v0.5.0 tarball install (extract + netgen-install)
        #
        # v0.5.1 (#5): prefer_tarball=True selects the tarball filter
        # as the dialog's default — wheel-vs-tarball default depends
        # on whether the operator is on the Fresh Install tab (tarball
        # is the recommended fresh-install path) or the Upgrade tab
        # (wheel is the routine upgrade artifact).
        wheel_filter = "Python wheels (*.whl *.whl.locked)"
        tarball_filter = ("Server tarballs (netgen-server-*-linux-*.tar.gz "
                          "netgen-server-*-linux-*.tar.gz.locked)")
        all_filter = "All files (*)"
        if prefer_tarball:
            filt_str = f"{tarball_filter};;{wheel_filter};;{all_filter}"
            selected = tarball_filter
        else:
            filt_str = f"{wheel_filter};;{tarball_filter};;{all_filter}"
            selected = wheel_filter
        path, _ = QFileDialog.getOpenFileName(
            self, "Select wheel or server tarball", "", filt_str, selected,
        )
        if path:
            line_edit.setText(path)
            # v0.3.7: warn (don't block) when the chosen file isn't a
            # wheel. The file dialog filter is set to *.whl but the
            # "All files" option is reachable; operators have picked
            # tarballs / source dirs by accident, then waited 5 minutes
            # for the upload to finish before pip rejected it
            # downstream with a less-friendly "not a valid wheel"
            # error. Surface it now while the path is still on
            # screen.
            #
            # v0.5.0: relaxed to accept .tar.gz tarballs too — that's
            # the new install path. Only warn for files that are
            # NEITHER .whl NOR a server tarball.
            try:
                import os as _os
                if not package_lock.plain_name(path).lower().endswith((".whl", ".tar.gz")):
                    QMessageBox.warning(
                        self,
                        "Not a .whl or .tar.gz file",
                        f"The selected file doesn't have a .whl or "
                        f".tar.gz extension:\n\n"
                        f"  {_os.path.basename(path)}\n\n"
                        "Pick one of:\n"
                        "  • A wheel (ostg_trafficgen-*.whl) for routine "
                        "upgrades — pip will install it on the target.\n"
                        "  • A server tarball "
                        "(netgen-server-*-linux-*.tar.gz) for "
                        "fresh installs — extracts into /opt/netgen-server.\n\n"
                        "Both are attached to each GitHub release."
                    )
            except Exception:
                pass

    def _show_upgrade_source(self, *_args) -> None:
        """The file field belongs to "File on this computer" only, and what
        GitHub has to the other choice."""
        for part in (self._up_wheel_lbl, self._up_wheel_box):
            part.setVisible(self.up_file_rb.isChecked())
        first = self._up_release_text if self.up_github_rb.isChecked() else ""
        self._up_info_lbl.setText(first + (" " if first else "") + self._up_info_text)
        if hasattr(self, "log_view"):       # not while the window is built
            QTimer.singleShot(0, self._relayout_for_tab)

    def _look_up_wheel(self) -> None:
        """What "Newest version" is now, for the line below it. Each time the
        tab is shown, but not again within ten minutes."""
        if self._up_lookup is not None or (
                self._up_looked_up and time.time() - self._up_looked_up < 600):
            return
        self._up_lookup = lookup = _ReleaseLookup(wheel=True)
        self._up_release_text = "Checking the newest release..."
        self._show_upgrade_source()
        lookup.done.connect(self._on_wheel_looked_up)
        lookup.start()

    def _on_wheel_looked_up(self, result) -> None:
        self._up_lookup = None
        if isinstance(result, server_release.ServerRelease):
            self._up_looked_up, self._up_newest = time.time(), result.version
            self._up_locked = result.locked
            stale = self._stale_artifact_note(result.name)
            text = (f"<b>{_html.escape(result.label)}.</b> This computer downloads it and "
                    f"sends it to the server.") + (f" &nbsp;{stale}" if stale else "")
        else:
            text = f"<span style='color:#b45309;'>{_html.escape(str(result))}</span>"
        self._up_release_text = text
        self._show_upgrade_source()

    def _picked_wheel(self):
        """What to upgrade with: the path of a file, a LockedFile or a
        NewestWheel. None after saying what is missing."""
        if self.up_github_rb.isChecked():
            if self._up_locked and not self._may_open(self._up_newest):
                return None
            return server_release.NewestWheel()
        wheel = _typed_path(self.up_wheel)
        if not wheel or not os.path.isfile(wheel):
            QMessageBox.warning(self, "Missing", (
                f"There is no file {wheel}." if wheel else "No wheel file is picked.")
                + "\n\nPick one, or choose \"Newest version from GitHub\".")
            return None
        if not package_lock.is_locked(wheel):
            return wheel
        locked = server_release.LockedFile(wheel)
        try:
            release = locked.look_up()
        except server_release.CantOpen as e:
            QMessageBox.warning(self, "Can't open this file", str(e))
            return None
        if not release.plain_name.endswith(".whl"):
            QMessageBox.warning(self, "Not a wheel", (
                f"{os.path.basename(wheel)} is the full package. An upgrade takes the wheel "
                "(ostg_trafficgen-...-py3-none-any.whl.locked).\n\nPick that one, or use the "
                "full package on the Fresh install tab."))
            return None
        return locked if self._may_open(release.version) else None

    def _may_open(self, version: str) -> bool:
        """A locked package opens with the key for the user's license. Who is
        not signed in can do that here. False when it can't be opened."""
        from utils import license_online
        if license_online.can_ask_for_keys(version):
            return True
        box = QMessageBox(QMessageBox.Information, "Sign in first", (
            f"The package of netgen v{version} is locked, and your license opens it. "
            "Sign in with your Tyllink account once, then this happens by itself."),
            QMessageBox.NoButton, self)
        sign_in = box.addButton("Sign In…", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(sign_in)
        box.exec_()
        if box.clickedButton() is sign_in:
            from widgets.license_activation_dialog import LicenseActivationDialog
            done = LicenseActivationDialog(self).exec_()
            if license_online.can_ask_for_keys(version):
                return True
            if done:    # a trial was started, or an offline license pasted
                QMessageBox.warning(self, "Still locked", (
                    f"This license works, but it does not open the package of netgen v{version}. "
                    "Sign in with your Tyllink account, or ask for an offline license that "
                    "includes this version."))
        return False

    def _set_upgrade_busy(self, busy: bool) -> None:
        self._run.upgrading = busy
        if not busy:
            self._pending_upgrade.pop("ssh", None)      # it can hold a password
        self._refresh()

    def _several_button(self, what: str) -> QPushButton:
        button = QPushButton("Several…")
        button.setToolTip("Pick several servers. They are done at the same time.")
        button.setAutoDefault(False)
        button.clicked.connect(lambda _c=False: self._pick_several(what))
        return button

    def _pick_several(self, what: str) -> None:
        from widgets.add_tgen_dialog import _load_history
        combo = self.up_server if what == UPGRADE else self.ssh_host
        known = {}
        for e in _load_history():
            url = f"{e.get('scheme', 'http')}://{e['address']}:{int(e.get('port', 5050))}"
            label = e.get("label") or ""
            known.setdefault(name_of(url).lower(), (
                url if what == UPGRADE else e["address"], name_of(url) + (f"  —  {label}" if label else "")))
        box = PickServers(list(known.values()), split_names(combo.currentText()), what, self._up_newest, self)
        box.accepted.connect(lambda: combo.setEditText(", ".join(box.names())))
        box.open()

    def _offer_token(self, _url: str = "") -> None:
        """Fill in the login of the server in the URL field, unless the user
        typed another one. One that did its work on another server is not for
        this one."""
        names = split_names(self.up_server.currentText())
        # For several, each one gets its own login (see _start_upgrades).
        url = url_of(names[0]) if len(names) == 1 else ""
        server, token = self._used_token
        if (token and self.up_token.text().strip() == token
                and not server_login.same_server(server, url)):
            self._offered_token = self.up_token.text()
        if self.up_token.text() == self._offered_token:
            self._offered_token = server_login.suggested_for(url) if url else ""
            self.up_token.setText(self._offered_token)
        self.up_token.setPlaceholderText(
            "(each server's own one, if this client knows it)" if len(names) > 1 else
            "(only if NETGEN_AUTH_TOKEN is set on server)")

    def _start_ssh_upgrade_manual(self) -> None:
        """Direct SSH upgrade — skip the HTTP endpoint entirely.

        For OLD servers that lack /api/admin/upgrade_wheel (no 404
        round-trip needed), or whenever the operator prefers the direct
        pip-over-SSH path. Reuses the SSH credentials entered on this tab.
        """
        self._start_upgrades(over_ssh=True)

    def _start_upgrade(self) -> None:
        self._start_upgrades(over_ssh=False)

    def _start_upgrades(self, over_ssh: bool) -> None:
        names = split_names(self.up_server.currentText())
        urls = self._free([url_of(name) for name in names], UPGRADE)
        if names and not urls:
            return
        token = (self.up_token.text() or "").strip()
        if not urls:
            QMessageBox.warning(self, "Missing", "Server URL is required" + (
                " (used to derive the SSH host)." if over_ssh else "."))
            return
        wheel = self._picked_wheel()
        if wheel is None:
            return
        fault = "" if over_ssh else server_login.fault_in(token)
        if fault:
            QMessageBox.warning(self, "Auth token", fault)
            return
        # As it is filled in now: the next server can need another one.
        ssh = self._up_ssh_login() if over_ssh or self.up_ssh_box.isChecked() else None
        if len(urls) > 1 and ssh and ssh[1]:
            QMessageBox.warning(self, *ssh[1])
            return

        for run in self._new_runs(urls, UPGRADE):
            with self._for(run):
                url = run.host
                # One that was typed for several does not replace the login
                # that this client has for one of them.
                own = server_login.token_for(url) if len(urls) > 1 else ""
                self._pending_upgrade = {
                    "url": url, "wheel": wheel, "ssh": ssh,
                    "token": own or token or (server_login.suggested_for(url) if len(urls) > 1 else "")}
                self._set_upgrade_busy(True)
                if over_ssh:
                    self._set_status("Starting manual SSH upgrade...")
                    self._try_ssh_fallback(manual=True)
                else:
                    self._set_status("Starting upgrade...")
                    self._launch_upgrade()

    def _launch_upgrade(self, agreed=()) -> None:
        """agreed: the questions that the user has said yes to."""
        up = self._pending_upgrade
        self._worker = WheelUploadWorker(up["url"], up["wheel"], up["token"],
                                         **({"agreed": agreed} if agreed else {}))
        self._worker.log_chunk.connect(self._on_worker_log)
        self._worker.status.connect(self._on_worker_status)
        self._worker.http_endpoint_broken.connect(self._on_http_endpoint_broken)
        self._worker.finished_ok.connect(self._upgrade_finished)
        _keep_thread(self._worker)
        self._worker.start()
        self._show_following()

    @_for_its_run
    def _on_http_endpoint_broken(self, reason: str) -> None:
        """WheelUploadWorker says the HTTP endpoint can't be used (5xx
        or network error). Flag for the finish handler to trigger the
        SSH fallback (or show a tailored prompt if SSH creds weren't
        provided)."""
        self._http_broken = True
        self._http_broken_reason = reason

    @_for_its_run
    def _upgrade_finished(self, ok: bool) -> None:
        if not self._is_current(self.sender()):
            return  # stopped by the user, who knows
        self._told_worker = worker = self._worker
        self._show_following()
        up = self._pending_upgrade
        reason = getattr(worker, "reason", "")
        if ok:
            # Clean success — clear fallback state and report.
            self._http_broken = False
            self._http_broken_reason = ""
            self._used_token = (up["url"], up["token"])
            self._set_upgrade_busy(False)
            runs = getattr(worker, "runs", "")
            said = f"The server runs netgen {runs} now." if runs else "Server has restarted with the new wheel."
            self._end_run("warning" if reason else "information", "Upgrade complete",
                          said + (reason and f"\n\n{reason}"), good=True,
                          short=(f"Runs netgen {runs} now" if runs else "Upgraded") + (reason and f". {reason}"))
            return

        about, question = getattr(worker, "question", ("", ""))
        if question and about != "running" and self._run.batch.several:
            # Nothing to do on this one is no reason to stop and ask.
            self._set_upgrade_busy(False)
            self._end_run("information", "Not upgraded", "Nothing was changed.", good=about == "same",
                          short="Not changed. " + question.rsplit(". ", 1)[0] + ".")
            return
        if question:
            self._ask_to_go_on(about, question)
            return

        # Failure path. Try SSH fallback if:
        #   (1) the failure was an HTTP-recoverable one (5xx / network), AND
        #   (2) the operator enabled the SSH fallback group with creds
        if self._http_broken and up.get("ssh"):
            self._try_ssh_fallback(agreed=getattr(worker, "agreed", ()))
            return

        # No fallback available — show the captured errors.
        self._set_upgrade_busy(False)
        if self._http_broken:
            self._show_failure_dialog(
                "Upgrade failed (HTTP endpoint broken)",
                f"The HTTP upgrade endpoint failed: {self._http_broken_reason}\n\n"
                f"Enable 'SSH fallback' in the Upgrade tab and provide "
                f"SSH credentials — the dialog will then automatically "
                f"fall back to a paramiko-based pip install (Install "
                f"Guide §9a) when this happens.",
                short=f"Not upgraded: {self._http_broken_reason}",
            )
        elif getattr(worker, "not_opened", False):
            self._end_run("critical", "Upgrade failed",
                          "This computer can't open the new version. Nothing was changed on the "
                          f"server.\n\n{reason}", short=f"Not upgraded: {reason}")
        elif getattr(worker, "not_fetched", False):
            self._end_run("critical", "Upgrade failed",
                          "The new version could not be downloaded. Nothing was changed on the "
                          f"server.\n\n{reason}{self._way_round_github()}", short=f"Not upgraded: {reason}")
        elif reason:
            self._end_run("critical", "Upgrade failed",
                          f"The wheel upgrade did not complete.\n\n{reason}", short=f"Upgrade failed: {reason}")
        else:
            self._show_failure_dialog(
                "Upgrade failed",
                "The wheel upgrade did not complete.",
            )

    @staticmethod
    def _way_round_github() -> str:
        """How to upgrade when this computer can't get the wheel."""
        return ("\n\nOn a computer with internet, download the wheel "
                "(ostg_trafficgen-...-py3-none-any.whl) from "
                f"https://github.com/{server_release.REPO}/releases and bring it here. "
                "Then pick \"File on this computer\".")

    def _ask_to_go_on(self, about: str, question: str) -> None:
        """Nothing was changed yet. The server runs traffic, or has this
        version already, or a newer one."""
        asked = self._worker
        if len(self._runs) > 1:
            question = question.replace("This server", self._run.name, 1) if "This server" in question else (
                f"{self._run.name}: {question}")
        box = QMessageBox(QMessageBox.Warning, "Upgrade", question, QMessageBox.NoButton, self)
        box.setTextFormat(Qt.PlainText)
        yes = box.addButton({"older": "Install it anyway", "same": "Install it again"}.get(
            about, "Upgrade anyway"), QMessageBox.AcceptRole)
        box.setDefaultButton(box.addButton(QMessageBox.Cancel))

        def answered(_result: int) -> None:
            if self._worker is not asked:
                return
            if box.clickedButton() is yes:
                self._set_status("Starting upgrade...")
                agreed = (*asked.agreed, about)
                if isinstance(asked, SshUpgradeWorker):
                    self._try_ssh_fallback(manual=True, agreed=agreed)
                else:
                    self._launch_upgrade(agreed)
            else:
                self._set_upgrade_busy(False)
                self._give_up("Not upgraded. Nothing was changed.")
        self._open_question(box, answered)

    def _try_ssh_fallback(self, manual: bool = False, agreed=()) -> None:
        """Kick off SshUpgradeWorker against the server the upgrade tab
        was targeting. Reuses host from the http URL, creds from the
        SSH fallback group.

        `manual=True` when invoked directly via the "Upgrade via SSH
        (manual)" button (no preceding HTTP attempt) — only changes the
        log wording so it doesn't claim "HTTP endpoint failed".
        """
        url = self._pending_upgrade.get("url", "")
        wheel = self._pending_upgrade.get("wheel", "")
        login, problem = self._pending_upgrade["ssh"]
        if problem:
            self._set_upgrade_busy(False)
            if self._run.batch.several:
                self._end_run("critical", *problem)
            else:
                QMessageBox.warning(self, *problem)
            return
        host = host_of(url)

        if manual:
            self._append_log(
                "\n[client] Manual SSH upgrade (skipping the HTTP endpoint)...\n"
                "[client] sftp wheel → pip install --upgrade --force-reinstall "
                "--no-deps → restart service (Install Guide §9a)...\n"
            )
        else:
            self._append_log(
                f"\n[client] HTTP endpoint failed: {self._http_broken_reason}\n"
                f"[client] Falling back to SSH-based pip install + restart "
                f"(Install Guide §9a)...\n"
            )
        self._set_status(f"SSH fallback: connecting to {login['user']}@{host}:{login['port']}...")
        # Reset for the new worker
        self._http_broken = False
        self._http_broken_reason = ""

        self._worker = SshUpgradeWorker(
            host=host, wheel_path=wheel, server_url=url, agreed=agreed, **login,
        )
        self._worker.log_chunk.connect(self._on_worker_log)
        self._worker.status.connect(self._on_worker_status)
        self._worker.finished_ok.connect(self._upgrade_finished)
        _keep_thread(self._worker)
        self._worker.start()
        self._show_following()

    def _up_ssh_login(self) -> tuple:
        """The SSH login on the Upgrade tab, and what is missing: (title,
        text) or None"""
        login = dict(user=(self.up_ssh_user.text() or "root").strip(), port=int(self.up_ssh_port.value()),
                     password=None, key_path=None)
        if self.up_ssh_pw_rb.isChecked():
            login["password"] = self.up_ssh_password.text() or ""
            return login, None if login["password"] else (
                "SSH fallback: missing password",
                "The HTTP endpoint failed and SSH fallback was "
                "enabled, but no password was provided. Either "
                "fill in the password / pick a key, or disable "
                "the fallback to see the original error.")
        login["key_path"] = _typed_path(self.up_ssh_key)
        return login, None if login["key_path"] and os.path.isfile(login["key_path"]) else (
            "SSH fallback: missing key",
            "Pick a valid SSH key file or switch to password auth.")

    # -- Tab 2: SSH fresh install -------------------------------------------

    def _build_fresh_install_tab(self) -> QWidget:
        # v0.5.185: wrap the form in a QScrollArea so a narrow /
        # small dialog window scrolls the fields instead of visually
        # overlapping them (operator screenshot showed the Wheel /
        # Installer / flags-box rows painting on top of each other
        # at 900px width). The scroll area only kicks in when the
        # form's sizeHint exceeds the tab; at the design width the
        # form fills naturally and no scrollbar shows.
        scroll = _FitScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(scroll.NoFrame)
        w = QWidget()
        scroll.setWidget(w)
        form = WideForm(w)
        # v0.5.185: without explicit spacing the form inherits the
        # style default (0-6px on some platforms), which is what
        # caused the Wheel / Installer row overlap in the screenshot.
        # 10px vertical + 12px horizontal gives every row breathing
        # room without inflating the whole dialog.
        form.setVerticalSpacing(10)
        form.setHorizontalSpacing(12)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        # Fields (right column) grow to consume slack width; the
        # label column stays sized to its longest label. Without
        # this the label column was eating half the dialog width
        # on macOS, squeezing "Browse..." partially behind the
        # QLineEdit and producing the visual overlap.
        form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)

        host_row = QHBoxLayout()
        host_row.setSpacing(8)
        # Host — editable combobox seeded from chassis_history.json.
        # Same story as the Upgrade tab's Server URL field, but here we
        # pull just the hostname (no scheme, no port — those live in
        # separate fields on this tab). Picking a row also bumps the
        # port spinbox to whatever was stored with the chassis entry.
        self.ssh_host = QComboBox()
        self.ssh_host.setEditable(True)
        self.ssh_host.setInsertPolicy(QComboBox.NoInsert)
        self.ssh_host.lineEdit().setPlaceholderText("lab-box.example.com")
        self._populate_chassis_dropdown(self.ssh_host, "", full_url=False)
        self.ssh_host.currentIndexChanged.connect(
            lambda i: self._on_chassis_picked(self.ssh_host, i, full_url=False)
        )
        self.ssh_user = QLineEdit("root")
        self.ssh_user.setMaximumWidth(120)
        # SSH port — defaults to 22, but lab boxes behind jump hosts /
        # alternate sshd configs often use 2222 / 22000 / etc. Without
        # this field the dialog was unusable on those boxes.
        self.ssh_port = QSpinBox()
        self.ssh_port.setRange(1, 65535)
        self.ssh_port.setValue(22)
        self.ssh_port.setMaximumWidth(80)
        self.ssh_port.setToolTip("SSH port (default 22)")
        self.ssh_several = self._several_button(INSTALL)
        host_row.addWidget(self.ssh_host, 1)
        host_row.addWidget(self.ssh_several)
        host_row.addWidget(QLabel("user:"))
        host_row.addWidget(self.ssh_user)
        host_row.addWidget(QLabel("SSH port:"))
        host_row.addWidget(self.ssh_port)
        form.addRow("Host:", host_row)

        # Auth toggle
        self.auth_grp = QButtonGroup(self)
        self.auth_pw_rb = QRadioButton("Password")
        self.auth_key_rb = QRadioButton("SSH key")
        self.auth_pw_rb.setChecked(True)
        self.auth_grp.addButton(self.auth_pw_rb)
        self.auth_grp.addButton(self.auth_key_rb)
        auth_row = QHBoxLayout()
        auth_row.addWidget(self.auth_pw_rb)
        auth_row.addWidget(self.auth_key_rb)
        auth_row.addStretch(1)
        form.addRow("Auth:", auth_row)

        # Password + Key file rows wrapped in container widgets so we
        # can hide the inactive one entirely (reclaims vertical space).
        # Previously _update_auth_visibility only setEnabled() which
        # left both rows visible / greyed — wasted ~30px and added
        # to the overlap operators reported.
        self.ssh_password = QLineEdit()
        self.ssh_password.setEchoMode(QLineEdit.Password)
        self.ssh_password.setPlaceholderText("SSH password (not stored)")
        self._pw_row_lbl = QLabel("Password:")
        form.addRow(self._pw_row_lbl, self.ssh_password)

        self.ssh_key = QLineEdit()
        self.ssh_key.setPlaceholderText("~/.ssh/id_ed25519")
        key_browse = QPushButton("Browse...")
        key_browse.clicked.connect(lambda: self._browse_file(self.ssh_key, "SSH key files (*)"))
        key_row_wrap = QWidget()
        key_row = QHBoxLayout(key_row_wrap)
        key_row.setContentsMargins(0, 0, 0, 0)
        key_row.addWidget(self.ssh_key, 1)
        key_row.addWidget(key_browse)
        self._key_row_lbl = QLabel("Key file:")
        self._key_row_wrap = key_row_wrap
        form.addRow(self._key_row_lbl, key_row_wrap)

        self.auth_pw_rb.toggled.connect(self._update_auth_visibility)
        self._update_auth_visibility()

        # v0.5.428: where the server package comes from. The two GitHub
        # options need nothing from the user; the file rows below only
        # show for "File on this computer".
        self.pkg_grp = QButtonGroup(self)
        self.pkg_auto_rb = QRadioButton(
            "Automatic (recommended): newest version from GitHub")
        self.pkg_auto_rb.setToolTip(
            "Checks first whether the server can reach GitHub. If it can, the "
            "server downloads the package. If not, this computer downloads it "
            "and copies it over.")
        self.pkg_copy_rb = QRadioButton(
            "Copy from this computer (server has no internet): full package "
            "from GitHub")
        self.pkg_file_rb = QRadioButton("File on this computer")
        self.pkg_auto_rb.setChecked(True)
        pkg_box = QWidget()
        pkg_col = QVBoxLayout(pkg_box)
        pkg_col.setContentsMargins(0, 0, 0, 0)
        pkg_col.setSpacing(0)
        self._pkg_about_lbl = self._small_print(
            "Full package: netgen server, Python and the protocol engine (FRR) "
            "image. No internet needed on the server.")
        for row in (self.pkg_auto_rb, self.pkg_copy_rb, self._pkg_about_lbl,
                    self.pkg_file_rb):
            pkg_col.addWidget(row)
        for rb in (self.pkg_auto_rb, self.pkg_copy_rb, self.pkg_file_rb):
            self.pkg_grp.addButton(rb)
        form.addRow("Server package:", pkg_box)

        # The rows for "File on this computer" get a form of their own:
        # hidden rows in the outer form would each leave a gap behind.
        outer_form = form
        self._pkg_file_box = QWidget()
        form = WideForm(self._pkg_file_box)
        form.setContentsMargins(0, 0, 0, 0)
        form.setVerticalSpacing(outer_form.verticalSpacing())
        form.setHorizontalSpacing(outer_form.horizontalSpacing())
        form.setLabelAlignment(outer_form.labelAlignment())
        form.setFieldGrowthPolicy(outer_form.fieldGrowthPolicy())
        outer_form.addRow(self._pkg_file_box)

        # Wheel + installer paths
        wheel_row = QHBoxLayout()
        # v0.3.16+: auto-fill from the wheel bundled into the .dmg/.exe
        # (or the dist/ dir in a working-tree dev checkout). Mirrors
        # _guess_installer_path's behaviour for install_ostg_complete.py.
        # Empty string when no wheel is found anywhere — operator still
        # uses Browse... in that case.
        self.ssh_wheel = QLineEdit(self._guess_wheel_path())
        # v0.5.1: placeholder updated to mention the tarball flow
        # since the field accepts both .whl and .tar.gz now.
        self.ssh_wheel.setPlaceholderText(
            "/path/to/ostg_trafficgen-<v>-py3-none-any.whl "
            "OR netgen-server-<v>-linux-x86_64.tar.gz"
        )
        wb = QPushButton("Browse...")
        # v0.5.1: route to the new fresh-install browse helper that
        # defaults the file-filter to the tarball (Fresh Install is
        # almost always a tarball-install in v0.5.0+).
        wb.clicked.connect(
            lambda: self._browse_wheel(self.ssh_wheel, prefer_tarball=True)
        )
        wheel_row.addWidget(self.ssh_wheel, 1)
        wheel_row.addWidget(wb)
        form.addRow("Wheel / tarball:", wheel_row)

        # v0.5.1: install-mode indicator (#2). One line under the
        # file picker that updates whenever the path changes.
        # Operator sees AT A GLANCE which install path will run:
        #   .whl     → Legacy wheel install via install_ostg_complete.py
        #   .tar.gz  → v0.5.0 tarball install (bundled venv)
        # No surprise mid-install about which flow is active.
        self._fresh_install_mode_label = QLabel(
            "<i>Pick a wheel or tarball above.</i>"
        )
        self._fresh_install_mode_label.setTextFormat(Qt.RichText)
        form.addRow("", self._fresh_install_mode_label)
        # v0.5.428: own short row (hidden unless relevant) for "the
        # picked wheel/tarball is older than this client". Kept off the
        # mode label so that line never wraps or widens the form.
        self._fresh_stale_label = QLabel("")
        self._fresh_stale_label.setTextFormat(Qt.RichText)
        self._fresh_stale_label.setVisible(False)
        form.addRow("", self._fresh_stale_label)

        installer_row = QHBoxLayout()
        self.ssh_installer = QLineEdit(self._guess_installer_path())
        self.ssh_installer.setPlaceholderText("/path/to/install_ostg_complete.py")
        ib = QPushButton("Browse...")
        ib.clicked.connect(lambda: self._browse_file(self.ssh_installer, "Python (*.py)"))
        installer_row.addWidget(self.ssh_installer, 1)
        installer_row.addWidget(ib)
        # Keep a handle on the installer-row widgets so we can disable
        # them when a tarball is picked (item #4 — the tarball ships
        # its own install scripts, no install_ostg_complete.py needed).
        self._fresh_installer_label_row = installer_row
        self._fresh_installer_browse_btn = ib
        form.addRow("Installer:", installer_row)

        # v0.5.1: live-update the install-mode label AND the
        # installer-field enabled state whenever the wheel/tarball
        # path changes.
        self.ssh_wheel.textChanged.connect(self._refresh_install_mode_indicator)
        # Run once now to pick up the initial guess_wheel_path value.
        self._refresh_install_mode_indicator()

        # One choice for every kind of package. On: that is what a server
        # for line-rate traffic needs, and leaving it out must be a decision.
        self.dpdk_cb = QCheckBox("Install DPDK (line-rate traffic)")
        self.dpdk_cb.setChecked(True)
        self.dpdk_cb.setToolTip(
            "Without DPDK streams still work, but slower. It can be added "
            "later with Tools > DPDK > Setup DPDK.")
        dpdk_box = QWidget()
        dpdk_col = QVBoxLayout(dpdk_box)
        dpdk_col.setContentsMargins(0, 0, 0, 0)
        dpdk_col.setSpacing(0)
        dpdk_col.addWidget(self.dpdk_cb)
        dpdk_col.addWidget(self._small_print(
            "10 to 30 minutes, needs internet on the server, reserves memory "
            "(hugepages)."))
        # The older wheel's own option; hidden for every other package.
        self.flag_skip_dpdk_build = QCheckBox(
            "Only its Linux packages, without building DPDK (--skip-dpdk-build)")
        dpdk_col.addWidget(self.flag_skip_dpdk_build)
        outer_form.addRow("DPDK:", dpdk_box)
        self._refresh_install_mode_indicator()
        self.dpdk_cb.toggled.connect(
            lambda on: self.flag_skip_dpdk_build.setEnabled(on))

        # Line the two forms up: same width for each one's longest label.
        labels = (outer_form.labelForField(pkg_box), form.labelForField(wheel_row),
                  outer_form.labelForField(dpdk_box))
        width = max(lbl.sizeHint().width() for lbl in labels)
        for lbl in labels:
            lbl.setMinimumWidth(width)
            lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        # Action row: Test connection + Install side by side. Test is a
        # 2-3 s probe that catches credential typos / wrong port / dead
        # host before kicking off a 15-min install. Pre-flight checks
        # (Python version, sudo, disk) also run as part of Install,
        # but Test lets the operator verify SSH alone first.
        action_row = QHBoxLayout()
        self.ssh_test_btn = QPushButton("Test Connection")
        self.ssh_test_btn.setToolTip(
            "Log in and show what is on the server and what is missing. "
            "Changes nothing."
        )
        self.ssh_test_btn.clicked.connect(self._start_ssh_test)
        self.ssh_btn = QPushButton("Install")
        self.ssh_btn.clicked.connect(self._start_ssh_install)
        action_row.addWidget(self.ssh_test_btn)
        action_row.addWidget(self.ssh_btn)
        # Info — one short line next to the buttons.
        # v0.5.428: for a package from GitHub it is the release status:
        # here it stays in view on short screens, unlike a form row.
        info = QLabel("")
        info.setTextFormat(Qt.RichText)
        info.setWordWrap(True)
        info.setStyleSheet("font-size:11px;")
        action_row.addWidget(info, 1)
        self._fresh_info_lbl = info

        # v0.5.428: the form scrolls, the actions don't. Pre-fix the
        # Test Connection / Install row was the last row INSIDE the
        # scroll area: at the default size it sat below the fold, and
        # macOS hides scroll bars until you scroll, so operators could
        # not find Install at all. Now the tab is
        #   [ scrollable form            ]
        #   [ More options below ↓       ]  (only while rows are hidden)
        #   [ Test Connection | Install  ]  (always visible)
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(4)
        page_layout.addWidget(scroll, 1)
        self._fresh_scroll = scroll
        self._fresh_more_hint = QPushButton("More options below ↓")
        self._fresh_more_hint.setFlat(True)
        self._fresh_more_hint.setCursor(Qt.PointingHandCursor)
        self._fresh_more_hint.setToolTip("Scroll to the rest of the install options")
        self._fresh_more_hint.setStyleSheet(
            "QPushButton{color:#1d4ed8; font-size:11px; text-align:left; padding:0 4px;}"
        )
        # Keep the cue's row reserved while hidden: otherwise showing it
        # shrinks the form's viewport, which itself creates overflow.
        _sp = self._fresh_more_hint.sizePolicy()
        _sp.setRetainSizeWhenHidden(True)
        self._fresh_more_hint.setSizePolicy(_sp)
        self._fresh_more_hint.setVisible(False)
        vbar = scroll.verticalScrollBar()
        self._fresh_more_hint.clicked.connect(lambda: vbar.setValue(vbar.maximum()))
        vbar.rangeChanged.connect(lambda *_: self._update_fresh_more_hint())
        vbar.valueChanged.connect(lambda *_: self._update_fresh_more_hint())
        page_layout.addWidget(self._fresh_more_hint, 0, Qt.AlignLeft)
        page_layout.addLayout(action_row)
        self.pkg_grp.buttonToggled.connect(self._on_package_choice)
        self._show_package_choice()
        return page

    @staticmethod
    def _small_print(text: str) -> QLabel:
        """A line that explains the option above it, under its text."""
        label = QLabel(text)
        label.setStyleSheet("font-size:11px; padding:0 0 2px 22px;")
        return label

    # v0.5.428: package from GitHub ------------------------------------------

    def _on_package_choice(self, _button, checked: bool) -> None:
        if not checked:
            return  # each switch toggles two buttons; act once
        self._cancel_pending_install()
        self._show_package_choice()
        self._relayout_for_tab()
        # On a short dialog the file rows start below the fold. Later: the
        # form gets its new size when the event loop runs.
        QTimer.singleShot(0, self._show_file_field)

    def _show_file_field(self) -> None:
        """Scroll until the file field and the line under it, which says
        what Install will do with the file, are in view."""
        if self.pkg_file_rb.isChecked():
            self._fresh_scroll.ensureWidgetVisible(self._fresh_install_mode_label, 0, 4)

    def _show_package_choice(self) -> None:
        """Show the rows and texts that belong to the picked option."""
        self._pkg_file_box.setVisible(self.pkg_file_rb.isChecked())
        self._refresh_install_mode_indicator()
        self._refresh_info_line()

    def _refresh_info_line(self) -> None:
        """The line next to Install."""
        if self.pkg_file_rb.isChecked():
            text = "The file is copied to the server and installed there. The log is below."
        else:
            text = _html.escape(self._release_text)
            if self._release is not None:
                stale = self._stale_artifact_note(self._release.name)
                text += f"&nbsp; {stale}" if stale else ""
            elif self._release_lookup is None:
                text = f"<span style='color:#b45309;'>{text}</span>"
        self._fresh_info_lbl.setText(text)

    def _set_release(self, release, text: str) -> None:
        self._release = release
        self._release_text = text
        self._refresh_info_line()

    def _lookup_on_first_view(self, *_args) -> None:
        """Look up the newest release the first time the tab is on screen
        (never just because the dialog was built)."""
        if not self.isVisible():
            return
        if self.tabs.currentIndex() == 0:
            self._look_up_wheel()
        elif not self._release_looked_up:
            self._start_release_lookup()

    def showEvent(self, e):  # noqa: N802 - Qt override
        super().showEvent(e)
        self._closed = False
        self._quit_watch.start()
        self._lookup_on_first_view()

    def hideEvent(self, e):  # noqa: N802 - Qt override
        super().hideEvent(e)
        if not e.spontaneous():  # that would be: minimized
            self._quit_watch.stop()

    def _start_release_lookup(self) -> None:
        if self._release_lookup is not None:
            return  # already on its way
        self._release_looked_up = True
        self._release_recheck = False
        lookup = _ReleaseLookup()
        self._release_lookup = lookup
        self._set_release(None, "Checking the newest release...")
        lookup.done.connect(self._on_release_lookup_done)
        lookup.start()

    def _on_release_lookup_done(self, result) -> None:
        self._release_lookup = None
        ok = isinstance(result, server_release.ServerRelease)
        self._set_release(result if ok else None,
                          result.label if ok else str(result))
        for run in list(self._runs):
            with self._for(run):
                if not ok and result.detail and (self._pending_install or self._pending_test):
                    self._append_log(f"[client] release lookup: {result.detail}\n")
                self._finish_ssh_test()
                self._continue_install()

    def _cancel_pending_install(self) -> None:
        """Install was clicked but nothing has started yet: call it off."""
        if self._pending_install is None:
            return
        self._pending_install = None
        self._check = None  # its answer is of no interest any more
        self._set_status("Ready.")

    def _update_fresh_more_hint(self) -> None:
        """Show "More options below" only while form rows are hidden
        below the fold (the scroll bar itself is invisible on macOS
        until the operator scrolls)."""
        scroll = getattr(self, "_fresh_scroll", None)
        hint = getattr(self, "_fresh_more_hint", None)
        if scroll is None or hint is None:
            return
        bar = scroll.verticalScrollBar()
        # > 12px: ignore the form's own bottom margin peeking out.
        hint.setVisible(bar.maximum() - bar.value() > 12)

    def _update_auth_visibility(self) -> None:
        # Hide rather than disable: setEnabled left both rows visible
        # (just greyed), and on the Fresh Install tab that contributed
        # to the overlap operators reported. Toggling the wrappers'
        # visibility makes QFormLayout reclaim the row's vertical
        # space instead of leaving a greyed-out gap.
        use_pw = self.auth_pw_rb.isChecked()
        self.ssh_password.setVisible(use_pw)
        self._pw_row_lbl.setVisible(use_pw)
        self._key_row_wrap.setVisible(not use_pw)
        self._key_row_lbl.setVisible(not use_pw)

    def _browse_file(self, line_edit: QLineEdit, filt: str) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Select file", "", filt)
        if path:
            line_edit.setText(path)

    def _guess_installer_path(self) -> str:
        """Find install_ostg_complete.py relative to the running client."""
        here = os.path.dirname(os.path.abspath(__file__))
        for candidate in (
            os.path.join(here, "..", "install_ostg_complete.py"),
            "/opt/netgen/install_ostg_complete.py",
            "/opt/OSTG/install_ostg_complete.py",
        ):
            if os.path.isfile(candidate):
                return os.path.abspath(candidate)
        return ""

    def _guess_wheel_path(self) -> str:
        """Find a bundled ``ostg_trafficgen-*.whl`` to default the
        Wheel field to.

        Search order (most specific first):
          1. ``<bundle root>/ostg_trafficgen-*.whl`` — PyInstaller
             drops the wheel here via the spec's
             ``BUNDLED_WHEEL_DATA`` (v0.3.16+). This is the path
             that works on a stock .dmg / .exe install.
          2. ``<repo root>/dist/ostg_trafficgen-*.whl`` — developer
             working tree.
          3. ``/opt/netgen/`` and ``/opt/OSTG/`` — legacy install
             locations.

        Picks the most recently-modified wheel when multiple match
        (e.g. dev tree with several version artifacts in dist/).
        Returns ``""`` when nothing found — operator falls back to
        the Browse... button.

        v0.3.16+: closes the last gap in the new-user Fresh Install
        flow. Without a bundled wheel + this helper, the Wheel field
        was empty on every .dmg / .exe install and the operator had
        to download the wheel manually from GitHub releases.
        """
        import glob
        here = os.path.dirname(os.path.abspath(__file__))
        # `here` is widgets/. The PyInstaller frozen bundle puts
        # widgets/ at .app/Contents/Resources/widgets/, so the wheel
        # lands at .app/Contents/Resources/ — one level up. Same
        # one-level-up resolves to the repo root in a working-tree
        # checkout. The "dist" subdir catches a freshly-built wheel
        # in the dev tree.
        candidate_dirs = [
            os.path.join(here, ".."),               # bundle / repo root
            os.path.join(here, "..", "dist"),       # dev-tree dist/
            "/opt/netgen",
            "/opt/OSTG",
        ]
        # Union across all candidates + pick the most recently modified.
        # Dir-by-dir scan would surface a stale wheel sitting at repo
        # root (e.g. an old v0.1.52 leftover from PyPI download) ahead
        # of a freshly-built wheel in dist/ — operator then ships a
        # version-mismatched wheel to the target host. Picking by
        # mtime across the full union avoids the trap.
        all_wheels = []
        for d in candidate_dirs:
            all_wheels.extend(
                glob.glob(os.path.join(d, "ostg_trafficgen-*.whl"))
            )
        if not all_wheels:
            return ""
        return os.path.abspath(max(all_wheels, key=os.path.getmtime))

    # -- Install and Test Connection: look at the server first ---------------

    def _login(self) -> Optional[dict]:
        """The login that was filled in, the same for all servers, or None
        after saying what is missing."""
        password = key_path = None
        if self.auth_pw_rb.isChecked():
            password = self.ssh_password.text() or ""
            if not password:
                QMessageBox.warning(self, "Missing", "Enter the SSH password.")
                return None
        else:
            key_path = _typed_path(self.ssh_key)
            if not key_path or not os.path.isfile(key_path):
                QMessageBox.warning(self, "Missing", "Pick a valid SSH key file.")
                return None
        return dict(user=(self.ssh_user.text() or "root").strip(),
                    port=int(self.ssh_port.value()),
                    password=password, key_path=key_path)

    def _look_at_servers(self, what: str) -> None:
        """Install or Test Connection was clicked: look at each server off
        the UI thread before anything is done."""
        names = split_names(self.ssh_host.currentText())
        hosts = self._free([host_of(name) for name in names], what)
        if names and not hosts:
            return
        if not hosts:
            QMessageBox.warning(self, "Missing", "Host is required.")
            return
        login = self._login()
        if login is None:
            return
        problem = self._file_problem() if len(hosts) > 1 and self.pkg_file_rb.isChecked() else ""
        if problem:
            QMessageBox.warning(self, "Missing", problem)
            return
        locked = self._locked_version() if what == INSTALL else ""
        if locked and not self._may_open(locked):
            return
        for run in self._new_runs(hosts, what):
            with self._for(run):
                pending = dict(login=dict(host=run.host, **login), state=None)
                if what == INSTALL:
                    self._pending_install = pending
                else:
                    self._pending_test = pending
                self._start_check(pending["login"],
                                  self._on_install_check if what == INSTALL else self._on_test_check)

    def _start_check(self, login: dict, on_done) -> None:
        self._set_status(f"Checking {login['host']}...")
        self._append_log(
            f"[check] looking at {login['user']}@{login['host']}:{login['port']} "
            f"(nothing is changed)\n")
        # Without a good result about the newest release, or after a failed
        # install, ask GitHub at the same time.
        if not self.pkg_file_rb.isChecked() and (
                self._release is None or self._release_recheck):
            self._start_release_lookup()
        check = _ServerCheck()
        self._check = check
        check.done.connect(on_done)
        check.start(login)

    def _awaited(self, check) -> Optional[Run]:
        """The run in which Install or Test Connection waits for this check"""
        run = next((run for run in self._runs if run.check is check), None)
        if run is not None:
            run.check = None
        return run

    def _log_checks(self, state) -> None:
        for check in server_probe.checks(state):
            self._append_log(check.log_line + "\n")

    def _picked_source(self) -> server_probe.Source:
        """What the picked option would install."""
        if not self.pkg_file_rb.isChecked():
            release = self._release
            return server_probe.Source(
                "release", release.version if release else "",
                release.label if release else "",
                self.pkg_auto_rb.isChecked() and not (release and release.locked))
        path = package_lock.plain_name(_typed_path(self.ssh_wheel))
        return server_probe.Source(
            "package" if path.lower().endswith(".tar.gz") else "wheel",
            server_probe.version_in_name(path), os.path.basename(path))

    def _file_problem(self) -> str:
        """Why the file on this computer can't be installed, or ""."""
        wheel = _typed_path(self.ssh_wheel)
        installer = _typed_path(self.ssh_installer)
        if not wheel or not os.path.isfile(wheel):
            return ("Pick a wheel (.whl) or server tarball "
                    "(netgen-server-*-linux-*.tar.gz).")
        if package_lock.is_locked(wheel):
            try:
                name = server_release.LockedFile(wheel).look_up().plain_name
            except server_release.CantOpen as e:
                return str(e)
            return "" if name.endswith(".tar.gz") else (
                "This is the locked package for an upgrade. An install takes the full package "
                "(netgen-server-...-linux-x86_64.tar.gz.locked).")
        _is_tarball_check = wheel.lower().endswith(".tar.gz")
        if not _is_tarball_check:
            # Legacy wheel install needs install_ostg_complete.py
            if not installer or not os.path.isfile(installer):
                return ("Pick install_ostg_complete.py from the repo "
                        "checkout. (Not needed for server-tarball "
                        "installs — the install scripts ship inside "
                        "the tarball.)")
        return ""

    def _locked_version(self) -> str:
        """The version that needs a key before it can be installed, or ""."""
        if not self.pkg_file_rb.isChecked():
            return self._release.version if self._release and self._release.locked else ""
        path = _typed_path(self.ssh_wheel)
        if not package_lock.is_locked(path) or self._file_problem():
            return ""
        return server_release.LockedFile(path).look_up().version

    def _release_problem(self) -> str:
        """Why there is no package from GitHub, and what to do about it."""
        text = self._release_text
        if text == str(server_release.GitHubUnreachable()):
            text += ("\n\nOn a computer with internet, download the full package "
                     "(netgen-server-...-linux-x86_64.tar.gz) from "
                     f"https://github.com/{server_release.REPO}/releases and bring "
                     "it here. Then pick \"File on this computer\".")
        return text

    def _start_ssh_install(self) -> None:
        self._look_at_servers(INSTALL)

    def _on_install_check(self, check, answer) -> None:
        run = self._awaited(check)
        if run is not None and run.pending_install is not None:
            with self._for(run):
                self._go_on_with(answer)

    def _go_on_with(self, answer) -> None:
        """answer: what is on the server, or why nobody could look"""
        if isinstance(answer, server_probe.ProbeError):
            self._append_log(f"[check] [ERROR] {answer}\n")
            self._cancel_pending_install()
            self._not_started(f"{answer}\n\nCheck the host, the SSH port, the user and "
                              f"the password or key.")
            return
        self._log_checks(answer)
        self._pending_install["state"] = answer
        if answer.install_pid and self._run.batch.several:
            self._run.ready = (None, answer)
            self._set_status("An install is running there already.")
            self._go_on_together(self._run.batch)
        elif answer.install_pid:
            self._ask_resume(answer)
        else:
            self._continue_install()

    def _ask_resume(self, state) -> None:
        box = QMessageBox(QMessageBox.Question, "Install already running",
                          f"An install is still running on {state.host} "
                          f"(process {state.install_pid}).\n\n"
                          f"Follow its log? It goes on either way.",
                          QMessageBox.Yes | QMessageBox.No, self)
        box.setDefaultButton(QMessageBox.Yes)

        def answered(result: int) -> None:
            pending = self._pending_install
            self._cancel_pending_install()
            if pending is not None and result == QMessageBox.Yes:
                self._plan, self._before = None, state
                self._launch_install(resume_mode=True, **pending["login"])
        self._open_question(box, answered)

    def _continue_install(self) -> None:
        """Once every answer is in: say what will be done, and ask."""
        pending = self._pending_install
        if pending is None or pending["state"] is None or self._run.question or self._run.ready:
            return
        from_file = self.pkg_file_rb.isChecked()
        if not from_file and self._release_lookup is not None:
            self._set_status("Checking the newest release...")
            return
        problem = self._file_problem() if from_file else ""
        if problem:
            self._cancel_pending_install()
            QMessageBox.warning(self, "Missing", problem)
            return
        if not from_file and self._release is None:
            self._cancel_pending_install()
            self._append_log(f"[check] [ERROR] {self._release_text}\n")
            self._not_started(self._release_problem())
            return
        locked = self._locked_version()
        if locked:      # it may not have been known yet when Install was clicked
            from utils import license_online
            if not license_online.can_ask_for_keys(locked):
                self._cancel_pending_install()
                self._append_log(f"[check] [ERROR] {license_online.SIGN_IN_FIRST}\n")
                self._not_started(license_online.SIGN_IN_FIRST)
                return
        state = pending["state"]
        plan = server_probe.make_plan(state, self._picked_source(), self.dpdk_cb.isChecked())
        if plan.blockers:
            self._cancel_pending_install()
            for blocker in plan.blockers:
                self._append_log(f"[check] [ERROR] {blocker}\n")
            self._not_started("\n\n".join(plan.blockers))
            return
        self._say_plan(plan, state)
        if self._run.batch.several:
            self._run.ready = (plan, state)
            self._set_status(f"Can start. {plan.title}")
            self._go_on_together(self._run.batch)
            return
        box = InstallCheckDialog(plan, server_probe.checks(state), self)

        def answered(_result: int) -> None:
            waiting = self._pending_install
            self._cancel_pending_install()
            if waiting is None or box.choice == CANCEL:
                self._append_log("[client] cancelled. Nothing was changed.\n")
                self._set_status("Cancelled. Nothing was changed.")
            elif box.choice == DPDK_ONLY:
                self._plan, self._before = plan, state
                self._launch_install(dpdk_only=True, resume_mode=False, **waiting["login"])
            else:
                self._plan, self._before = plan, state
                self._start_planned(plan, waiting["login"])
        self._open_question(box, answered)

    def _not_started(self, why: str) -> None:
        self._set_status("Install not started")
        self._end_run("warning", "Install not started", why, result=False)

    def _ask_together(self, batch: Batch) -> None:
        """The one question for several, now that each one was looked at"""
        ready = [run for run in batch.runs if run.ready]
        box = SeveralCheckDialog([(run.name, run.ready[0]) for run in ready],
                                 [(run.name, run.result.short) for run in batch.runs if run.result], self)

        def answered(_result: int) -> None:
            plans = [(run, *run.ready) for run in ready]
            for run in ready:
                run.ready = None
            for run, plan, state in plans:
                with self._for(run):
                    waiting = self._pending_install
                    self._cancel_pending_install()
                    if waiting is None or run.name not in box.chosen:
                        self._append_log("[client] cancelled. Nothing was changed.\n")
                        self._give_up("Cancelled. Nothing was changed.")
                        continue
                    self._plan, self._before = plan, state
                    if plan is None:
                        self._launch_install(resume_mode=True, **waiting["login"])
                    else:
                        self._start_planned(plan, waiting["login"])
        with self._for(ready[0]):
            self._open_question(box, answered)

    def _say_plan(self, plan, state) -> None:
        self._append_log(f"[check] {plan.title}\n")
        if self.pkg_auto_rb.isChecked():
            if self._release is not None and self._release.locked:
                text = ("This computer downloads the package, opens it with the key for your "
                        "license and copies it over.")
            elif state.internet:
                text = "The server can reach GitHub: it downloads the package itself."
            elif plan.server_downloads:
                text = ("It is not known whether the server can reach GitHub: it tries, "
                        "and this computer helps out if that fails.")
            else:
                text = ("The server can't download from GitHub: this computer downloads "
                        "the package and copies it over.")
            self._append_log(f"[check] {text}\n")
            self._set_status(text)
        else:
            self._set_status("Waiting for your answer...")
        for warning in plan.warnings:
            self._append_log(f"[check] [warn] {warning}\n")

    def _start_planned(self, plan, login: dict) -> None:
        if not self.pkg_file_rb.isChecked():
            batch, more = self._run.batch, {}
            if batch.several:
                batch.package = batch.package or server_release.SharedDownload(self._release)
                more = dict(shared=batch.package)
            self._launch_install(
                release=self._release, server_downloads=plan.server_downloads,
                dpdk=plan.dpdk, resume_mode=False, **more, **login)
            return
        # The file field carries a wheel or a server tarball; the worker
        # takes a different way for each.
        wheel = _typed_path(self.ssh_wheel)
        if package_lock.is_locked(wheel):
            batch = self._run.batch
            shared = batch.package or server_release.LockedFile(wheel)
            if batch.several:
                batch.package = shared
            try:
                release = shared.look_up()
            except server_release.CantOpen as e:
                self._not_started(str(e))
                return
            self._launch_install(release=release, shared=shared, server_downloads=False,
                                 dpdk=plan.dpdk, resume_mode=False, **login)
            return
        is_tarball = wheel.lower().endswith(".tar.gz")
        flags = []
        if not is_tarball:
            if not plan.dpdk:
                flags.append("--no-dpdk")
            elif self.flag_skip_dpdk_build.isChecked():
                flags.append("--skip-dpdk-build")
        self._launch_install(
            wheel_path=("" if is_tarball else wheel),
            installer_path=("" if is_tarball else _typed_path(self.ssh_installer)),
            tarball_path=(wheel if is_tarball else None),
            extra_flags=flags, dpdk=(plan.dpdk if is_tarball else None),
            resume_mode=False, **login)

    def _launch_install(self, *, host, user, port, password, key_path,
                        resume_mode, wheel_path="", installer_path="",
                        tarball_path=None, extra_flags=(), dpdk_only=False,
                        **package_args) -> None:
        """Start the worker. package_args (release, server_downloads, dpdk)
        are only given where they apply."""
        self._run.installing = True
        self._set_status("Resuming monitoring..." if resume_mode else "Connecting...")
        self._worker = SshInstallWorker(
            host=host, user=user, port=port,
            password=password, key_path=key_path,
            wheel_path=wheel_path, installer_path=installer_path,
            tarball_path=tarball_path,
            extra_flags=list(extra_flags),
            resume_mode=resume_mode, dpdk_only=dpdk_only,
            **package_args,
        )
        self._worker.log_chunk.connect(self._on_worker_log)
        self._worker.status.connect(self._on_worker_status)
        self._worker.finished_ok.connect(self._ssh_install_finished)
        self._worker.finished.connect(self._on_worker_ended)
        # Only the server that was looked at just now.
        self._worker.host_key = list(getattr(self._before, "host_key", None) or [])
        # It may outlive this window (see _request_close).
        _keep_thread(self._worker)
        self._worker.start()
        self._say_state()
        self._show_following()

    def _say_state(self) -> None:
        """For the status bar of the main window"""
        at_work = [run for run in self._runs if run.installing]
        text = f"Installing netgen on {len(at_work)} servers..." if len(at_work) > 1 else ""
        for run in at_work if len(at_work) == 1 else ():
            what = "DPDK" if getattr(run.worker, "dpdk_only", False) else "netgen"
            text = f"Installing {what} on {run.host}..."
        if text != self._said_state:
            self._said_state = text
            self.install_state.emit(text)

    def _start_ssh_test(self) -> None:
        """Test Connection: log in and show what is on the server and what
        is missing, as Install does before it starts. Changes nothing."""
        self._look_at_servers(TEST)

    def _on_test_check(self, check, answer) -> None:
        run = self._awaited(check)
        if run is None or run.pending_test is None:
            return
        with self._for(run):
            if isinstance(answer, server_probe.ProbeError):
                self._append_log(f"[check] [ERROR] {answer}\n")
                self._end_test("Test failed")
                self._end_run("warning", "Test failed",
                              f"{answer}\n\nCheck the host, the SSH port, the user and "
                              f"the password or key.", result=False)
                return
            self._log_checks(answer)
            self._pending_test["state"] = answer
            self._finish_ssh_test()

    def _end_test(self, status: str) -> None:
        self._pending_test = None
        self._set_status(status)

    def _finish_ssh_test(self) -> None:
        """Show Test Connection's result, once every answer is in."""
        test = self._pending_test
        if test is None or test["state"] is None:
            return
        from_file = self.pkg_file_rb.isChecked()
        if not from_file and self._release_lookup is not None:
            self._set_status("Checking the newest release...")
            return
        state = test["state"]
        lines = [f"{server_probe.MARKS[c.mark]}  {c.name}: {c.text}"
                 for c in server_probe.checks(state)]
        problems, notes = [], []
        if state.install_pid:
            notes.append("An install is running on this server right now. "
                         "Click Install to follow it.")
        if not from_file and self._release is None:
            self._append_log(f"[check] [ERROR] {self._release_text}\n")
            problems.append(self._release_text)
        else:
            plan = server_probe.make_plan(
                state, self._picked_source(), self.dpdk_cb.isChecked())
            problems += plan.blockers
            if not from_file or not self._file_problem():
                notes.append(f"Install would do this: {plan.title}.")
            notes += plan.warnings
        text = (f"Logged in to {state.host}.\n\n" + "\n".join(lines)
                + "".join(f"\n\n{note}" for note in notes))
        if problems:
            self._end_test("Test: Install can't start yet, see below")
            self._end_run("warning", "Test Connection",
                          "Install can't start yet:\n\n• " + "\n• ".join(problems)
                          + "\n\n" + text, short=problems[0], result=False)
        else:
            self._end_test("Test: the server is ready for Install")
            self._end_run("information", "Test Connection",
                          text + "\n\nYou can click Install.", good=True, result=False,
                          short=" ".join(notes[:1]) if state.install_pid else f"Ready. {plan.title}")

    # -- the end of an install -----------------------------------------------

    @_for_its_run
    def _on_worker_ended(self) -> None:
        """The thread is over, however it ended."""
        if self._is_current(self.sender()):
            self._run.installing = False
            self._say_state()
            self._show_following()
            if self._run.batch.several and self._run.result is None:
                # The others wait for how this one ended.
                self._show_failure_dialog(
                    "Install failed", f"The install on {self._run.name} did not complete.")

    @_for_its_run
    def _ssh_install_finished(self, ok: bool) -> None:
        if not self._is_current(self.sender()):
            return  # stopped by the user, who knows
        self._told_worker = self._worker
        self._run.installing = False
        self._show_following()
        self._say_state()
        if self._quitting:
            return
        worker, plan = self._worker, self._plan
        host = getattr(worker, "host", "")
        reason = getattr(worker, "failure_reason", "")
        if ok and getattr(worker, "dpdk_only", False):
            results = getattr(worker, "results", None)
            result = results.dpdk if results else None
            note = result.reason if result else ""  # a card it can't use
            if note:
                self._append_log(f"[client] [warn] {note}.\n")
            self._end_run(
                "warning" if note else "information", "DPDK installed",
                f"DPDK is installed on {host}. netgen itself was not changed."
                + (f"\n\nBut {note}." if note else ""), good=True)
        elif ok:
            results = getattr(worker, "results", None)
            result = results.dpdk if results else None
            wanted = None
            if plan is not None:
                wanted = plan.dpdk or bool(plan.dpdk_not_asked)
            before = self._before
            already = before is not None and before.dpdk_ready
            dpdk = install_log.dpdk_sentence(
                result, wanted, plan.dpdk_not_asked if plan else "", already,
                before is not None and before.dpdk_partly)
            short = install_log.dpdk_shortfall(result, wanted, already)
            for line in dpdk:
                self._append_log(f"[client] {'[warn] ' if short else ''}{line}\n")
            shown = f"[{host}]" if ":" in host else host
            # For a new server: netgen runs, but not yet everything in it.
            todo = server_probe.missing_for_protocols(before)
            for line in todo:
                self._append_log(f"[client] [warn] {line}\n")
            title = f"Server installed, {short}" if short else "Server installed"
            self._set_status(title)
            self._end_run(
                "warning" if short or todo else "information", title,
                f"Server installed. It runs at http://{shown}:5050\n\n"
                + "".join(f"{line}\n" for line in dpdk) + ("\n" if dpdk else "")
                + "".join(f"{line}\n\n" for line in todo)
                + "To use the server, add it with Server → Add TGEN Chassis.",
                short=" ".join([f"{title}.", *todo]), good=True)
        elif reason:
            # The release may have been replaced meanwhile: the next
            # Install looks it up again.
            self._release_recheck = True
            title = getattr(worker, "failure_title", "Install failed")
            self._end_run("critical", title, reason, short=f"{title}: " + reason.split("\n\n")[0])
        else:
            self._show_failure_dialog(
                "Install failed", f"The install on {host} did not complete.")

    def _show_failure_dialog(self, title: str, lead: str, short: str = "") -> None:
        """Name the cause, so that nobody has to search the log for it."""
        causes = self._reader.causes()
        if causes:
            what = ("Errors in the log:" if self._reader.errors
                    else "The log has no error line. It ends with:")
            text = f"{lead}\n\n{what}\n• " + "\n• ".join(c[:200] for c in causes)
        else:
            text = f"{lead}\n\nThe log does not say why."
        self._end_run("critical", title, text,
                      short=short or f"{title}: {causes[0][:200] if causes else 'the log does not say why'}")

    # -- Several servers -----------------------------------------------------

    @property
    def _run(self) -> Run:
        """The one that everything here works for: the one that has something
        to say, or else the one that is on the screen."""
        return self._speaks or self._shown

    @contextlib.contextmanager
    def _for(self, run: Run):
        before, self._speaks = self._speaks, run
        try:
            yield
        finally:
            self._speaks = before

    def _run_of(self, worker) -> Optional[Run]:
        if worker is None:
            return self._run
        return next((run for run in self._runs if worker in (run.worker, run.stopped_worker)), None)

    def _startable(self, hosts: list, what: str, busy) -> list:
        """Each one once, without those at work. One on which this is done is
        not offered again as long as others still run."""
        at = {run.key: run for run in self._runs}
        named = {name_of(host).lower(): host for host in reversed(hosts)}
        free = [(host, at.get(key)) for key, host in reversed(named.items()) if key not in at or not busy(at[key])]
        if any(run.active() for run in self._runs):
            free = [(host, run) for host, run in free
                    if not (run and run.result and run.result.good and run.batch.what == what)] or free
        return [host for host, _run in free]

    def _free(self, hosts: list, what: str) -> list:
        """Those to start now. None are left after saying so."""
        free = self._startable(hosts, what, lambda run: run.active())
        if hosts and not free:
            at_work = {run.key: run for run in self._runs}
            with self._for(at_work[name_of(hosts[0]).lower()]):
                self._say_busy()
        return free

    def _new_runs(self, hosts: list, what: str) -> list:
        """Start with an empty log for each. What ended before stays in the
        list only as long as another one still runs."""
        batch = Batch(what, hosts)
        new, any_active = {run.key for run in batch.runs}, any(run.active() for run in self._runs)
        self._runs = [run for run in self._runs
                      if any_active and run.host and run.key not in new] + batch.runs
        self._show_run(batch.runs[0])
        self._say_state()
        return batch.runs

    def _show_run(self, run: Run) -> None:
        """Its log and its buttons"""
        if run is not self._shown:
            self._shown = run
            self.log_view.clear()
            self.log_view.add_lines(run.lines)
        if self._log_popout is not None:
            self._log_popout.setWindowTitle(self._popout_title())
        self._show_following()
        self._floor_of_log()

    def _refresh(self, *_args) -> None:
        """The list, the line above the log, and what can be clicked. A
        server that is at work can't be started again, others can."""
        shown, several = self._shown, len(self._runs) > 1
        self.status_lbl.setText(f"{shown.name}: {shown.status}" if several and shown.host else shown.status)
        self.run_list.draw(self._runs, shown)

        def free(combo, what: str, busy) -> list:
            names = split_names(combo.currentText())
            if not names:
                return [] if any(busy(run) for run in self._runs) else [""]
            return self._startable([host_of(name) for name in names] if combo is self.ssh_host else names, what, busy)

        def say(button, one: str, many: str, combo, names: list) -> None:
            button.setEnabled(bool(names))
            typed = len(split_names(combo.currentText()))
            button.setText(many.format(len(names)) if len(names) > 1 else
                           f"{one} {name_of(names[0])}" if names and typed > 1 else one.split()[0])

        looked = (lambda run: run.pending_install or run.pending_test)
        say(self.ssh_btn, "Install on", "Install on {} Servers", self.ssh_host,
            free(self.ssh_host, INSTALL, lambda run: run.installing or looked(run)))
        say(self.up_btn, "Upgrade", "Upgrade {} Servers", self.up_server,
            free(self.up_server, UPGRADE, lambda run: run.upgrading))
        self.ssh_test_btn.setEnabled(bool(free(self.ssh_host, TEST, looked)))
        self.up_ssh_manual_btn.setEnabled(self.up_btn.isEnabled())

    def _end_run(self, kind: str, title: str, text: str, *, short: str = "", good: bool = False,
                 result: bool = True) -> None:
        """How it ended on this server. Of several, all are told together."""
        run = self._run
        run.result = Result(kind, title, text, " ".join((short or text.split("\n\n")[0]).split()), good)
        if run.batch is None or not run.batch.several:
            (self._tell_result if result else self._tell)(kind, title, text)
        else:
            self._go_on_together(run.batch)
        self._refresh()

    def _give_up(self, status: str) -> None:
        """The user does not want it any more, on this server."""
        self._set_status(status)
        run = self._run
        run.result = Result("", "", status, status, False)
        if run.batch is not None and run.batch.several:
            self._go_on_together(run.batch)
        self._refresh()

    def _go_on_together(self, batch: Batch) -> None:
        """Another one of several got to where it has to wait for the rest:
        it is known what will be done there, or it is over."""
        if self._quitting or any(run.result is None and run.ready is None for run in batch.runs):
            return
        if any(run.ready for run in batch.runs):
            if not batch.asked:
                batch.asked = True
                self._ask_together(batch)
        elif not batch.told:
            batch.told, batch.package = True, None
            if any(run.result.kind for run in batch.runs):
                self._tell_result(*batch.summary())

    # -- Shared helpers ------------------------------------------------------

    def _append_log(self, text: str) -> None:
        """Add a piece of streamed text to the log. It may start and end in
        the middle of a line."""
        if not text:
            return
        run, lines = self._run, self._reader.feed(text)
        run.lines += lines
        del run.lines[:-self.log_view.MAX_LINES]
        if run is self._shown:
            self.log_view.add_lines(lines)

    # Slots of the worker's signals. A worker that the user has stopped can
    # still have something to say.

    def _is_current(self, worker) -> bool:
        return worker is self._worker

    def _may_speak(self, worker) -> bool:
        """A stopped one may say how it ended, but not into the log of the
        next one."""
        return self._is_current(worker) or (
            self._worker is None and worker is self._stopped_worker)

    @_for_its_run
    def _on_worker_log(self, text: str) -> None:
        if self._may_speak(self.sender()):
            self._append_log(text)

    @_for_its_run
    def _on_worker_status(self, text: str) -> None:
        # Not from a stopped one: how far its download was can still be on its
        # way, and would stand there in place of "Cancelled".
        if self._is_current(self.sender()):
            self._set_status(text)
            self._show_following()

    def _set_status(self, text: str) -> None:
        self._run.status = text
        self._refresh()

    # -- Questions and messages that leave the other windows usable ----------

    def _box_parent(self):
        """A message must be seen while this window is hidden, too."""
        return self if self.isVisible() else self._owner

    def _tell(self, kind: str, title: str, text: str) -> QMessageBox:
        """A message box that nobody has to answer before going on."""
        icon = {"information": QMessageBox.Information,
                "warning": QMessageBox.Warning,
                "critical": QMessageBox.Critical}[kind]
        lead, _, rest = text.partition("\n\n")
        box = QMessageBox(icon, title, lead, QMessageBox.Ok, self._box_parent())
        box.setTextFormat(Qt.PlainText)
        box.setInformativeText(rest)  # macOS shows only the lead in bold
        # The texts name commands to run on the server: let people copy them.
        box.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.setWindowModality(Qt.NonModal)
        self._boxes.append(box)
        box.finished.connect(lambda _r: self._boxes.remove(box)
                             if box in self._boxes else None)
        box.show()
        return box

    def _tell_result(self, kind: str, title: str, text: str) -> None:
        """How an install or upgrade ended. That must be read: closing this
        window does not close it (see _put_away)."""
        box = self._tell(kind, title, text)
        if box is not None:
            box.setProperty("result", True)

    def _say_busy(self) -> None:
        text = (f"An operation is already in progress on {self._run.name}. "
                f"Other servers can be started meanwhile.")
        if self._is_following():
            text = (f"This window is following the install on {self._worker.host}. "
                    f"To do something else, click \"Stop following\" above the log. "
                    f"The install itself goes on.")
        QMessageBox.information(self, "Busy", text)

    def _open_question(self, box, answered) -> None:
        """Show ``box`` without waiting, after those that came before it.
        Only this window is blocked by it."""
        run = self._run
        run.question = box

        def finished(result: int) -> None:
            self._question = run.question = None
            with self._for(run):
                answered(result)
            self._refresh()
            self._next_question()
        box.finished.connect(finished)
        box.setWindowModality(Qt.WindowModal)
        self._questions.append((run, box))
        self._next_question()

    def _next_question(self) -> None:
        if self._question is None and self._questions:
            run, self._question = self._questions.pop(0)
            if self._closed:
                self._question.reject()
                return
            self._show_run(run)
            self._question.open()

    def _ask(self, title: str, text: str, buttons, default: str, stay: str) -> str:
        """Ask and wait. buttons: (answer, label, role); ``stay`` is what Esc
        and closing the box mean."""
        box = QMessageBox(QMessageBox.Question, title, text,
                          QMessageBox.NoButton, self._box_parent())
        box.setTextFormat(Qt.PlainText)
        box.setWindowModality(Qt.WindowModal)
        made = {}
        for answer, label, role in buttons:
            made[answer] = box.addButton(label, role)
        box.setDefaultButton(made[default])
        box.setEscapeButton(made[stay])
        box.exec_()
        clicked = box.clickedButton()
        return next((a for a, b in made.items() if b is clicked), stay)

    # -- an install that runs on the server by itself ------------------------

    def _busy_worker(self) -> Optional[QThread]:
        """The one that is at work and has not told its result yet."""
        return self._run.busy_worker()

    def _is_following(self) -> bool:
        return bool(getattr(self._busy_worker(), "following", False))

    def _show_following(self) -> None:
        """The buttons above the log"""
        self._refresh()
        worker = self._shown.busy_worker()
        self.unfollow_btn.setVisible(bool(getattr(worker, "following", False)))
        self.cancel_btn.setVisible(worker is not None)
        if worker is None:
            return
        install = isinstance(worker, SshInstallWorker)
        self.cancel_btn.setText("Cancel Install" if install else "Cancel Upgrade")
        early = bool(getattr(worker, "fetching", False))
        self.cancel_btn.setEnabled(early)
        self.cancel_btn.setToolTip("" if early else (
            "The installer works on the server now. It is not cut off, so that the server isn't left "
            "half installed. You can close this window meanwhile." if install else
            "The server gets the new version now. That is not cut off, so that it isn't left "
            "without a working netgen."))

    @_for_the_shown
    def _cancel_work(self) -> None:
        """Only while this has not begun to change the server."""
        worker = self._busy_worker()
        if worker is None or not worker.fetching:
            self._show_following()
            return
        install = isinstance(worker, SshInstallWorker)
        what = "install" if install else "upgrade"
        answer = self._ask(
            f"Cancel {what.capitalize()}",
            (self._not_started_text([worker]) if install else
             "The new version is still being downloaded to this computer.")
            + f" Cancel the {what}?\n\nNothing is changed on the server.",
            (("cancel", f"Cancel {what.capitalize()}", QMessageBox.DestructiveRole),
             ("stay", "Let It Go On", QMessageBox.RejectRole)),
            default="stay", stay="stay")
        if answer != "cancel" or worker is not self._busy_worker():
            return      # or it ended while the question was open
        if not worker.fetching:
            self._show_following()
            self._set_status(f"The {what} works on the server now and can't be cancelled any more.")
            return
        self._stop_worker(worker, install)
        self._stopping = None       # nothing waits for it
        self._append_log(f"[client] [warn] {what} cancelled.\n")
        if not install:
            self._give_up("Cancelled. Nothing was changed.")
            return
        self._set_status(f"Cancels the {what}…")
        run = self._run
        worker.finished.connect(lambda: self._cancelled_install(run, worker))
        if not worker.isRunning():
            self._cancelled_install(run, worker)

    def _cancelled_install(self, run: Run, worker) -> None:
        with self._for(run):
            if run not in self._runs or run.result or worker is not run.stopped_worker or run.worker is not None:
                return
            if worker.spawned or worker.starting:
                self._just_started()
            else:
                self._give_up("Cancelled. Nothing was installed.")

    def _just_started(self) -> None:
        """It was stopped in the moment in which the installer began."""
        self._append_log(
            "[client] [warn] The install had just started and goes on. "
            "To follow it, click Install again.\n")
        self._give_up("The install had just started and goes on. To follow it, click Install again.")

    @_for_the_shown
    def _stop_following(self) -> None:
        """Leave the install alone and be ready for something else. The only
        way out when the server can't be reached any more."""
        if not self._is_following():
            return
        worker = self._worker
        self._stop_worker(worker, False)
        self._stopping = None  # nothing to wait for
        self._give_up(f"Not followed any more. The install on {worker.host} goes on.")

    # -- Log popout window ---------------------------------------------------

    def _toggle_log_popout(self) -> None:
        """Show the log in a window of its own, or bring that forward."""
        if self._log_popout is None:
            self._log_popout = InstallLogWindow(self.log_view, "Install log")
        window = self._log_popout
        window.setWindowTitle(self._popout_title())
        if window.isMinimized():
            window.showNormal()
        window.show()
        window.raise_()
        window.activateWindow()

    def _popout_title(self) -> str:
        return f"Install log: {self._shown.name}" if len(self._runs) > 1 else "Install log"

    # -- Opening, closing, quitting ------------------------------------------

    def bring_forward(self) -> None:
        """Show the window, or put it in front when it is open already."""
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def choose_upgrade(self, servers: str) -> None:
        """Another window wants these upgraded."""
        self.tabs.setCurrentIndex(0)
        self.up_server.setEditText(servers)

    def update_defaults(self, server_url: str) -> None:
        """Before it is shown again: servers added meanwhile, and the one
        selected now, unless the user typed another one."""
        if self.isVisible() or self._busy_runs():
            return
        typed = self.up_server.currentText() or ""
        host = self.ssh_host.currentText() or ""
        if server_url and typed in ("", self._default_url):
            typed = server_url
            self._default_url = server_url
        for combo, text, full_url in ((self.up_server, typed, True),
                                      (self.ssh_host, host, False)):
            combo.blockSignals(True)
            combo.clear()
            self._populate_chassis_dropdown(combo, text, full_url=full_url)
            combo.blockSignals(False)
        self._offer_token()

    def _busy_runs(self, install: Optional[bool] = None) -> list:
        """Those at work: all of them, or only installs or upgrades"""
        return [run for run in self._runs if run.busy_worker() is not None and install in (
            None, isinstance(run.worker, SshInstallWorker))]

    def _request_close(self) -> bool:
        """The window is about to be closed: ask where that would stop
        something. False = the user wants to stay."""
        for run in self._runs:
            run.stopping = None
        # An install that runs on its server goes on; this window just hides.
        loading = [run for run in self._busy_runs(True) if run.worker.fetching]
        upgrades = self._busy_runs(False)
        if not loading and not upgrades:
            return True
        stop = False
        if loading:
            answer = self._ask(
                "Install in progress", self._not_started_text([run.worker for run in loading]),
                (("background", "Keep going in the background", QMessageBox.AcceptRole),
                 ("stop", "Stop the install" + ("s" if len(loading) > 1 else ""), QMessageBox.DestructiveRole),
                 ("stay", "Stay", QMessageBox.RejectRole)),
                default="background", stay="stay")
            if answer == "stay":
                return False
            stop = answer == "stop"
        # Tab 1: the upload is a request of this client; it can't go on
        # without it.
        if upgrades and not self._may_stop_upgrades(upgrades):
            return False
        # The question may have been on the screen for long: an upload that
        # failed may go on over SSH, with another worker.
        if not self._busy_runs():
            return False  # it ended meanwhile, and that is still to be read
        for run in self._busy_runs(False) + [run for run in self._busy_runs(True) if stop and run in loading]:
            with self._for(run):
                self._stop_worker(run.worker, run in loading)
        return True

    def _not_started_text(self, workers: list) -> str:
        if len(workers) > 1:
            return (f"The packages for {', '.join(w.host for w in workers)} are still being "
                    f"downloaded or copied.")
        if workers[0].dpdk_only:
            return f"The DPDK install on {workers[0].host} has not started yet."
        return f"The package for {workers[0].host} is still being downloaded or copied."

    def _may_stop_upgrades(self, runs: list) -> bool:
        """While this computer only downloads, the server knows of nothing."""
        return all(getattr(run.worker, "fetching", False) for run in runs) or self._confirm_abort_upgrade()

    def _confirm_abort_upgrade(self) -> bool:
        ret = QMessageBox.question(
            self._box_parent(), "Operation in progress",
            "The upgrade is mid-flight (uploading wheel / waiting "
            "for systemd restart). Closing now will abort it and "
            "may leave the server in an inconsistent state.\n\n"
            "Close anyway?",
            QMessageBox.Yes | QMessageBox.No)
        return ret == QMessageBox.Yes

    def _stop_worker(self, worker, fetching: bool) -> None:
        """Tell it to stop and forget it. It may need a while to notice, on
        a dead connection; that must not keep the next install waiting."""
        try:
            worker.stop()
        except Exception:
            pass
        self._stopping = (worker, fetching)
        self._worker = None
        self._stopped_worker = worker
        self._run.installing = False
        self._set_upgrade_busy(False)
        self._say_state()
        self._show_following()

    def _wait_for_stopped(self) -> None:
        """After the window is off the screen: give the worker a moment to
        end and clean up, in case the whole client is being closed. Short,
        because this blocks the main window. On a dead connection the
        worker needs longer and ends by itself (see _keep_thread)."""
        clock, started = QElapsedTimer(), []
        clock.start()
        for run in self._runs:
            worker, fetching = run.stopping or (None, False)
            run.stopping = None
            if worker is None:
                continue
            install = isinstance(worker, SshInstallWorker)
            left = 2000 - clock.elapsed()
            try:
                worker.wait(max(10, min(left, 1500 if install else 2000)))
            except Exception:
                pass
            with self._for(run):
                if fetching and (worker.spawned or worker.starting):
                    self._just_started()
                    started.append(run)
                elif fetching:
                    self._give_up("Stopped. Nothing was installed.")
                elif not install:
                    self._append_log("[client] [warn] upgrade stopped by closing the window.\n")
                    self._give_up("Upgrade stopped.")
        if started:
            where = f" on {', '.join(run.name for run in started)}" if len(self._runs) > 1 else ""
            QMessageBox.information(
                self._box_parent(), "Install already started",
                f"The download had just finished, so the install has started{where} "
                "and goes on without this window. To follow it, open "
                "Install → Install / Upgrade Server again and click Install."
            )

    def _put_away(self) -> None:
        """Everything that must not stay on the screen without the window."""
        self._closed = True
        if self._question is not None:
            self._question.reject()     # and those that wait behind it
        for run in list(self._runs):
            with self._for(run):
                if run.pending_install is not None:
                    self._cancel_pending_install()
                    run.ready, run.result = None, Result("", "", "Ready.", "Ready.", False)
                if run.pending_test is not None:
                    self._check = None
                    self._end_test("Ready.")
                    run.result = Result("", "", "Ready.", "Ready.", False)
        for box in list(self._boxes):
            if self._quitting or not box.property("result"):
                box.close()
            elif box.parentWidget() is self:
                box.setParent(self._owner, box.windowFlags())
                box.show()  # it is hidden by getting another parent
        if self._log_popout is not None:
            self._log_popout.close()
        # The fields say "not stored".
        self.ssh_password.clear()
        self.up_ssh_password.clear()

    def prepare_quit(self) -> bool:
        """The client is about to quit. False = the user wants to stay.

        An install that already runs on the server goes on there; after a
        restart Install offers to follow it."""
        loading = [run for run in self._busy_runs(True) if run.worker.fetching]
        if loading:
            answer = self._ask(
                "Install in progress",
                f"{self._not_started_text([run.worker for run in loading])} Quitting now stops that, "
                f"and nothing gets installed.",
                (("quit", "Quit anyway", QMessageBox.DestructiveRole),
                 ("stay", "Stay", QMessageBox.RejectRole)),
                default="stay", stay="stay")
            if answer != "quit":
                return False
        upgrades = self._busy_runs(False)
        if upgrades and not self._may_stop_upgrades(upgrades):
            return False
        self._quitting = True
        for run in self._busy_runs():   # may have changed meanwhile
            with self._for(run):
                self._stop_worker(run.worker, run in loading)
        self._quitting = True
        self._put_away()
        self.hide()
        self._wait_for_stopped()
        return True

    def reject(self):
        # Close button and Esc. Qt hides the window here without a
        # closeEvent. (closeEvent ends up here too, with _closed already set.)
        if not self._closed:
            if not self._request_close():
                return
            self._put_away()
        super().reject()
        self._wait_for_stopped()

    def closeEvent(self, e):
        if (not self._closed and self._quit_watch.quitting
                and self._owner is not None and self._owner.isVisible()):
            # The client is quitting: its main window comes first. It asks
            # everything there is to ask, for this window too (prepare_quit).
            if not self._owner.close():
                e.ignore()
                return
        if not self._closed:
            if not self._request_close():
                e.ignore()
                return
            self._put_away()
        super().closeEvent(e)  # calls reject() while the window is shown
        self._wait_for_stopped()
