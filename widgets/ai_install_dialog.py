"""Install → Install Netgen AI…: Ollama and a language model on a netgen
server, so that Netgen AI has somebody who answers. And the line in its window
that says when the server has none."""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, Optional

from PyQt5.QtCore import pyqtSignal
from PyQt5.QtWidgets import QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton

from utils import ai_server
from utils import telemetry_client as tc
from utils.devices_tab_background import in_background
from utils.server_probe import is_older
from widgets.ai_worker import NO_SERVER, server_of
from widgets.tool_install_dialog import Stand, ToolInstallDialog, open_install, watch_of

TITLE = "Install Netgen AI"


class AiInstallDialog(ToolInstallDialog):
    KIND, THEN, WHAT, TITLE = "ollama", "model", "Netgen AI", TITLE
    THEN_WHAT = "language model"
    ABOUT = ("Netgen AI answers questions about your devices and streams, writes test plans, pytest and "
             "other code. It runs <b>on the netgen server</b> you choose, not on this computer: Ollama "
             "with the language model llama3.2. It needs no cloud service and no key, and what you ask "
             "stays on that server. Install it on each server you "
             "work with. About 4 GB are downloaded, but nothing that a server has already. Other models can be added "
             "in the admin console of the server.")
    READY = ("Ready to install. First comes the program, then the language model in the background. It takes 1 to "
             "20 minutes, depending on the internet line. You can go on working meanwhile.")
    STARTS = "Installs Netgen AI…"
    DONE = "Open Netgen AI"

    def stands(self, server: str) -> Stand:
        own = ai_server.own(server)
        if own.installed:
            models = " and ".join(filter(None, (", ".join(own.models[:-1]), *own.models[-1:])))
            short = ", ".join(own.models[:2]) + (f" and {len(own.models) - 2} more" if len(own.models) > 2 else "")
            return Stand(True, f"Installed: {short}" if short else "Installed", "Netgen AI is on this server already" + (
                f", with the language model{'s' if len(own.models) > 1 else ''} {models}" if models else "") +
                ". There is nothing to install.")
        if own.ollama:
            return Stand(False, "Its language model is missing", (
                "Ollama is on this server already. Only its language model is missing (2 GB): it comes in the "
                "background, and you can go on working meanwhile."))
        return Stand(False)

    def too_old(self, server: str) -> str:
        """Before 0.5.435 Ollama could wait for an IPv6 address for half an
        hour, where IPv6 leads nowhere."""
        said = tc.ask(server, "/api/health").data
        runs = str(said.get("running_version") or "") if isinstance(said, dict) else ""
        if not is_older(runs, "0.5.435"):
            return ""
        return (f"This server runs netgen {runs}. There the download of the language model can stand still for a long "
                "time, and it can't be cancelled. Upgrade the server first, then install Netgen AI here.")

    @classmethod
    def done_text(cls, log: str) -> str:
        # The script asked it a question. With a reason it has no answer to that.
        if re.search(r"^(OLLAMA|MODEL)-RESULT \S+ reason=\S", log, re.M):
            return ""
        # A server with an older netgen doesn't ask.
        if "It answers. " not in log:
            return "Netgen AI is installed."
        runs = re.search(r"^\[INFO\] (.* on the [GC]PU\b.*)$", log, re.M)
        return f"Netgen AI is installed and answers. {runs[1] if runs else ''}".strip()

    @classmethod
    def cancelled_text(cls, kind: str, said: Dict[str, Any]) -> str:
        if kind == cls.THEN and said.get("model_here"):
            return "Cancelled, but the language model had come already. It is installed, so Netgen AI can be used."
        if kind == cls.THEN:
            return ("Cancelled. The program Ollama is installed, its language model is not, so Netgen AI can't "
                    "answer yet. The next install only gets what is missing.")
        return super().cancelled_text(kind, said)

    @classmethod
    def open_for(cls, client, server: str) -> None:
        install_ai(client, server)

    @classmethod
    def ended_behind(cls, client, server: str, good: bool) -> None:
        window = getattr(client, "_ai_window", None)
        if window is not None:
            window.no_ai.look()

    @classmethod
    def after(cls, client, server: str) -> None:
        from widgets.ai_window import open_for
        open_for(client, server=server)


class InstallFromAssistant(AiInstallDialog):
    DONE = "Done"       # the window of Netgen AI is open behind it


def install_ai(window, first: str = "", kind=AiInstallDialog, above=None,
               closed: Optional[Callable[[], None]] = None) -> None:
    """For one of the servers that are online. window: the client. above: a
    window that waits for it. closed: afterwards, instead of opening Netgen AI."""
    from widgets.l2_emulation_tab import server_name
    servers = [s for s in getattr(window, "server_interfaces", None) or () if s.get("address")]
    online = [s["address"].rstrip("/") for s in servers if s.get("online", True)]
    if not online:
        QMessageBox.information(above or window, TITLE, "No server is online." if servers else
                                "There is no server yet. Add one: Server → Add TGEN Chassis…")
        return
    first = (first or server_of(window)).rstrip("/")

    def over(dialog, agreed: bool) -> None:
        if closed:
            closed()
        elif agreed:
            kind.after(window, dialog.server)
    open_install(window, kind, online, {s: server_name(window, s) for s in online},
                 first if first in online else online[0], over, above)


class NoAiLine(QFrame):
    """In the window of Netgen AI: the server has nobody who answers, or only
    general answers, and what to do about it"""
    looked = pyqtSignal(str)        # who answers, "" when nobody does or it is not known

    def __init__(self, client, server: Callable[[], str], open_settings):
        super().__init__()
        self._client, self._server = client, server
        self.setObjectName("noAi")
        self.setStyleSheet("QFrame#noAi {background: #fffbeb; border: 1px solid #f59e0b; border-radius: 6px;}")
        self.text = QLabel()
        self.text.setWordWrap(True)
        self.text.setStyleSheet("color: #78350f;")
        self.install = QPushButton("Install Netgen AI…")
        self.install.clicked.connect(lambda _on=False: self._install())
        self.settings = QPushButton("Use a Cloud AI…")
        self.settings.setProperty("quiet", True)
        self.settings.clicked.connect(lambda _on=False: open_settings())
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 6, 8, 6)
        row.addWidget(self.text, 1)
        for button in (self.install, self.settings):
            button.setAutoDefault(False)
            row.addWidget(button)
        self.hide()

    def look(self) -> None:
        server = self._server()
        if not server:
            self.text.setText(NO_SERVER)
            self.install.hide()
            self.settings.hide()
            self.show()
            return
        in_background(self, lambda: ai_server.look(server),
                      lambda look, error: self._looked(look, error) if server == self._server() else None)

    def _looked(self, look, error) -> None:
        """Shown only when it is known that nobody would answer, or not well"""
        missing = not error and look.state in ("none", "no_model", "no_key", "older", "old", "comes")
        if missing:
            self.text.setText(look.text)
            self.install.setVisible(look.state in ("none", "no_model", "comes"))
            self.install.setText("Show" if look.state == "comes" else "Install Netgen AI…")
            self.settings.setVisible(look.state != "old")
            if look.state == "comes" and "ollama" not in self._client.__dict__.get("_tool_installs", {}):
                from widgets.l2_emulation_tab import server_name
                server = self._server()     # so that the user hears of its end
                watch_of(self._client).follow(AiInstallDialog, server, look.kind, server_name(self._client, server))
            self.settings.setText("Settings…" if look.state == "no_key" else "Use a Cloud AI…")
        self.setVisible(missing)
        self.looked.emit(look.text if not error and look.state == "ready" else "")

    def _install(self) -> None:
        install_ai(self._client, self._server(), InstallFromAssistant, closed=self.look)
