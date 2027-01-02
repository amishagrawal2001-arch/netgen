"""The menu Netgen AI, in the Tools menu: each entry opens the window of
Netgen AI on one of its tabs."""
import logging

from PyQt5.QtWidgets import QAction, QMenu, QMessageBox

logger = logging.getLogger(__name__)
# (what it says, shortcut, tab, what it is for)
ENTRIES = (("&Chat...", "Ctrl+Shift+A", "chat", "Ask about your devices, streams or netgen itself"),
           ("&Troubleshooting...", "Ctrl+T", "troubleshooting", "What is wrong with a device, and what helps"),
           ("Test &Plans...", "", "plan", "Test cases and a pytest script from what has to work"),
           ("&Run Tests...", "Ctrl+Shift+T", "tests", "Run a pytest script on a netgen server"),
           ("Code &Generator...", "Ctrl+Shift+C", "code", "A script from a description"))


class TrafficGenClientAIMenuActions:
    @staticmethod
    def setup_ai_menu(client):
        client.ai_menu = QMenu("Netgen &AI", client.menuBar())
        client.ai_menu.setToolTipsVisible(True)
        (getattr(client, "tools_menu", None) or client.menuBar()).addMenu(client.ai_menu)
        for text, keys, tab, what in ENTRIES:
            action = QAction(text, client)
            if keys:
                action.setShortcut(keys)
            action.setToolTip(what)
            action.setStatusTip(what)
            action.triggered.connect(lambda _on=False, t=tab: TrafficGenClientAIMenuActions.open_ai(client, t))
            client.ai_menu.addAction(action)
        client.ai_menu.addSeparator()
        settings = QAction("&Settings...", client)
        settings.setToolTip("Who answers: the AI of the server, or a cloud AI")
        settings.triggered.connect(lambda _on=False: TrafficGenClientAIMenuActions.open_ai_settings(client))
        client.ai_menu.addAction(settings)

    @staticmethod
    def open_ai(client, tab="", device=None, server="", name=""):
        from widgets import license_gate
        if not license_gate.may_use(client, license_gate.AI):
            return
        try:
            from widgets.ai_window import open_for
            open_for(client, tab, device, server, name)
        except Exception as exc:  # noqa: BLE001 - never takes the client with it
            logger.exception("[AI] The window of Netgen AI could not be opened")
            QMessageBox.critical(client, "Netgen AI", f"The window could not be opened:\n{exc}")

    @staticmethod
    def open_ai_settings(client):
        from widgets import license_gate
        from widgets.ai_settings_dialog import AISettingsDialog
        if not license_gate.may_use(client, license_gate.AI):
            return
        AISettingsDialog(client).exec_()
        window = getattr(client, "_ai_window", None)
        if window is not None:
            window.no_ai.look()
