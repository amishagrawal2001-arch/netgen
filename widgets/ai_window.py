"""The window of Netgen AI. There is one for the client: it stays open beside
the main window, and what was asked in it is still there after it was closed."""
from __future__ import annotations

from typing import Optional

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QKeySequence
from PyQt5.QtWidgets import (
    QApplication, QComboBox, QHBoxLayout, QLabel, QPushButton, QShortcut, QTabWidget, QVBoxLayout, QWidget,
)

from widgets.ai_chat import ChatTab
from widgets.ai_code import CodeTab
from widgets.ai_diagnosis import DiagnosisTab
from widgets.ai_install_dialog import NoAiLine
from widgets.ai_plan import PlanTab
from widgets.ai_tests import TestsTab
from widgets.ai_worker import server_of
from widgets.scroll_body import in_scroll_area

STYLE = """
QWidget#netgenAi, QWidget#netgenAi QDialog { background: #f4f6f9; color: #1f2933; }
QLabel, QComboBox, QSpinBox, QCheckBox, QRadioButton, QGroupBox { font-size: 13px; }
QLabel, QCheckBox, QRadioButton, QGroupBox { color: #1f2933; }
QCheckBox:disabled, QRadioButton:disabled, QGroupBox:disabled, QLabel:disabled { color: #a3acba; }
QLineEdit, QPlainTextEdit, QTextBrowser {
    background: #ffffff; border: 1px solid #d0d6df; border-radius: 6px; padding: 5px 8px; font-size: 13px;
    color: #1f2933; }
QComboBox QLineEdit { border: none; padding: 0 2px; }
QLineEdit:focus, QPlainTextEdit:focus { border: 1px solid #2563eb; }
QComboBox QLineEdit:focus { border: none; }
QLineEdit:disabled { background: #eef1f5; color: #8a94a5; }
QPushButton { background: #2563eb; color: #ffffff; border: 1px solid #1d4ed8; border-radius: 6px; padding: 5px 14px;
    font-size: 13px; font-weight: 600; min-height: 18px; }
QPushButton:hover { background: #1d4ed8; }
QPushButton:pressed { background: #153e9f; }
QPushButton:disabled { background: #dfe4eb; color: #8a94a5; border-color: #dfe4eb; }
QPushButton[quiet="true"] { background: #ffffff; color: #1f2933; border: 1px solid #d0d6df; font-weight: 500; }
QPushButton[quiet="true"]:hover { background: #eef2f8; }
QPushButton[quiet="true"]:disabled { color: #a3acba; background: #f4f6f9; }
QPushButton[menu="true"] { padding-right: 26px; }
QPushButton::menu-indicator { subcontrol-origin: padding; subcontrol-position: right center; right: 8px; }
QTabWidget::pane { border: 1px solid #d0d6df; border-radius: 6px; background: #ffffff; top: -1px; }
QTabBar::tab { background: #e9edf3; color: #5a6472; border: 1px solid #d0d6df; border-bottom: none; padding: 6px 11px;
    margin-right: 2px; border-top-left-radius: 6px; border-top-right-radius: 6px; font-size: 12px; font-weight: 600; }
QTabBar::tab:selected { background: #ffffff; color: #2563eb; }
QTabBar::tab:hover:!selected { background: #ffffff; color: #1f2933; }
QSplitter::handle { background: transparent; height: 6px; }
"""
CHAT, DIAGNOSIS, PLAN, TESTS, CODE = "chat", "troubleshooting", "plan", "tests", "code"


class AiWindow(QWidget):
    def __init__(self, client):
        super().__init__(None, Qt.Window)
        self.client = client
        self.setObjectName("netgenAi")
        self.setWindowTitle("Netgen AI")
        self.setAttribute(Qt.WA_QuitOnClose, False)     # the client ends with its own window
        self.setStyleSheet(STYLE)
        self._picked = ""       # the server that the user chose in this window

        self.server_box = QComboBox()
        self.server_box.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.server_box.setToolTip("Netgen AI runs on this server, and knows its devices, streams and ports.")
        self.server_box.activated.connect(self._pick)
        self.who = QLabel()
        self.who.setStyleSheet("color: #5a6472; font-size: 12px;")
        self.settings_button = QPushButton("Settings…")
        self.settings_button.setProperty("quiet", True)
        self.settings_button.setAutoDefault(False)
        self.settings_button.clicked.connect(lambda _on=False: self.open_settings())
        top = QHBoxLayout()
        top.addWidget(QLabel("Server:"))
        top.addWidget(self.server_box)
        top.addSpacing(8)
        top.addWidget(self.who, 1)
        top.addWidget(self.settings_button)

        self.no_ai = NoAiLine(client, self.server, self.open_settings, self)
        self.no_ai.looked.connect(self.who.setText)
        self.chat = ChatTab(self.server, self.server_box.currentText)
        self.diagnosis = DiagnosisTab(self.server)
        self.plan = PlanTab(self.server)
        self.tests = TestsTab(self.server)
        self.code = CodeTab(self.server)
        self.plan.made_script.connect(self._run_script)
        self.tabs = QTabWidget()
        self.tabs.tabBar().setExpanding(False)
        self.tabs.tabBar().setElideMode(Qt.ElideNone)
        self._tab = {}
        for name, title, tab in ((CHAT, "💬 Chat", self.chat), (DIAGNOSIS, "🔍 Troubleshooting", self.diagnosis),
                                 (PLAN, "📋 Test Plans", self.plan), (TESTS, "🧪 Run Tests", self.tests),
                                 (CODE, "💻 Code Generator", self.code)):
            self._tab[name] = self.tabs.addTab(in_scroll_area(tab), title)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(8)
        layout.addLayout(top)
        layout.addWidget(self.no_ai)
        layout.addWidget(self.tabs, 1)
        QShortcut(QKeySequence.Close, self, self.close)
        room = (self.screen() if hasattr(self, "screen") else QApplication.primaryScreen()).availableGeometry()
        self.resize(min(980, room.width() - 40), min(740, room.height() - 60))
        self._server_now = None

    # ------------------------------------------------------------- the server

    def server(self) -> str:
        return str(self.server_box.currentData() or "")

    def look_for_servers(self, wanted: str = "") -> None:
        """The list of the client can have changed. Asked is `wanted`, else the
        one that was picked here, else the one the client works with."""
        from widgets.l2_emulation_tab import server_name
        servers = [s for s in getattr(self.client, "server_interfaces", None) or ()
                   if str(s.get("address") or "").startswith(("http://", "https://"))]
        listed = [s["address"].rstrip("/") for s in servers]
        self.server_box.clear()
        for server, address in zip(servers, listed):
            self.server_box.addItem(server_name(self.client, address) +
                                    ("" if server.get("online", True) else " (offline)"), address)
        choice = next((a.rstrip("/") for a in (wanted, self._picked, server_of(self.client))
                       if a and a.rstrip("/") in listed), "")
        if wanted and choice != self._picked:
            self._picked = ""
        self.server_box.setCurrentIndex(self.server_box.findData(choice) if choice else -1)
        self.server_box.setEnabled(len(listed) > 1)
        self._other_server()

    def _pick(self, _index: int) -> None:
        self._picked = self.server()
        self._other_server()

    def _other_server(self) -> None:
        if self.server() != self._server_now:
            if self._server_now is not None:
                self.chat.other_server()
            self._server_now = self.server()
        self.who.clear()
        self.no_ai.look()
        self.chat.look_for_devices(self.diagnosis.device, self.tests)

    # -------------------------------------------------------------- the tabs

    def show_tab(self, name: str) -> None:
        if name in self._tab:
            self.tabs.setCurrentIndex(self._tab[name])

    def about(self, device: str, name: str = "") -> None:
        """The device that the questions are about"""
        self.chat.device.choose(device, name)
        self.diagnosis.device.choose(device, name)

    def _run_script(self, script: str, name: str) -> None:
        self.tests.set_script(script, name)
        self.show_tab(TESTS)

    def open_settings(self) -> None:
        from widgets.ai_settings_dialog import AISettingsDialog
        dialog = AISettingsDialog(self, self.server(), self.client)
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        dialog.exec_()
        self.no_ai.look()

    def shutdown(self) -> None:
        """The client ends."""
        for tab in (self.chat, self.diagnosis, self.plan, self.tests, self.code):
            tab.stop()
        self.close()


def open_for(client, tab: str = "", device: Optional[str] = None, server: str = "", name: str = "") -> AiWindow:
    """The window of this client, in front. device: its id, the questions are
    about it; None leaves the choice as it is."""
    window = getattr(client, "_ai_window", None)
    if window is None:
        window = client._ai_window = AiWindow(client)
    window.look_for_servers(server)
    if device is not None:
        window.about(device, name)
    window.show_tab(tab)
    window.setWindowState(window.windowState() & ~Qt.WindowMinimized)
    window.show()
    window.raise_()
    window.activateWindow()
    if tab in ("", CHAT) and window.tabs.currentIndex() == window._tab[CHAT]:
        window.chat.input.setFocus()
    return window
