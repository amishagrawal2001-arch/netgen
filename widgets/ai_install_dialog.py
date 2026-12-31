"""Install → Install Netgen AI…: Ollama and a language model on a netgen
server, so that Netgen AI has somebody who answers. And the line in its window
that says when the server has none."""
from __future__ import annotations

from typing import Callable

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton

from utils import ai_server
from utils.devices_tab_background import in_background
from utils.dpdk_orchestrator import install_reason
from widgets.ai_worker import NO_SERVER, server_of
from widgets.tool_install_dialog import ToolInstallDialog

TITLE = "Install Netgen AI"


class AiInstallDialog(ToolInstallDialog):
    KIND, REASON, TITLE = "ollama", "OLLAMA", TITLE
    ABOUT = ("Netgen AI answers questions about your devices and streams, writes test plans, pytest and "
             "other code. It runs <b>on the netgen server</b> you choose, not on this computer: Ollama "
             "with the language model llama3.2. It needs no cloud service and no key, and what you ask "
             "stays on that server. Install it on the server you "
             "work with. About 4 GB are downloaded.")
    READY = ("Ready to install. It takes 5 to 20 minutes, depending on the internet line. You can close this "
             "window meanwhile: the server goes on, and this window shows it again.")
    STARTS = "Installs Netgen AI…"
    DONE = "Open Netgen AI"

    def already_there(self, server: str) -> str:
        return "Netgen AI is on this server already." if ai_server.installed(server) else ""

    def done_text(self, log: str) -> str:
        # The script asked it a question. With a reason it has no answer to that.
        if install_reason(log, self.REASON):
            return ""
        # A server with an older netgen doesn't ask.
        return "Netgen AI is installed and answers." if "It answers. " in log else "Netgen AI is installed."


class InstallFromAssistant(AiInstallDialog):
    DONE = "Done"       # the window of Netgen AI is open behind it


def install_ai(window, first: str = "", kind=AiInstallDialog, above=None) -> bool:
    """For one of the servers that are online. window: the client. above: the
    window that it belongs to, else the client. True when the last button was
    pressed: Netgen AI is there."""
    from widgets.l2_emulation_tab import server_name
    servers = [s for s in getattr(window, "server_interfaces", None) or () if s.get("address")]
    online = [s["address"].rstrip("/") for s in servers if s.get("online", True)]
    if not online:
        QMessageBox.information(above or window, TITLE, "No server is online." if servers else
                                "There is no server yet. Add one: Server → Add TGEN Chassis…")
        return False
    first = (first or server_of(window)).rstrip("/")
    dialog = kind(above or window, online, {s: server_name(window, s) for s in online},
                  first if first in online else online[0])
    dialog.setAttribute(Qt.WA_DeleteOnClose)
    return dialog.exec_() == dialog.Accepted


class NoAiLine(QFrame):
    """In the window of Netgen AI: the server has nobody who answers, or only
    general answers, and what to do about it"""
    looked = pyqtSignal(str)        # who answers, "" when nobody does or it is not known

    def __init__(self, client, server: Callable[[], str], open_settings, above):
        super().__init__()
        self._client, self._server, self._above = client, server, above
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
        missing = not error and look.state in ("none", "no_model", "no_key", "older", "old")
        if missing:
            self.text.setText(look.text)
            self.install.setVisible(look.state in ("none", "no_model"))
            self.settings.setVisible(look.state != "old")
            self.settings.setText("Settings…" if look.state == "no_key" else "Use a Cloud AI…")
        self.setVisible(missing)
        self.looked.emit(look.text if not error and look.state == "ready" else "")

    def _install(self) -> None:
        install_ai(self._client, self._server(), InstallFromAssistant, self._above)
        self.look()
