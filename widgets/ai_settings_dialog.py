"""Settings of Netgen AI: who answers, with which model. The netgen server
asks the model, not this client, so the models of the server are listed."""
from __future__ import annotations

import html
from typing import Any, Dict, List

from PyQt5.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QDialog, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QRadioButton, QVBoxLayout,
)

from utils import ai_client
from utils import telemetry_client as tc
from utils.devices_tab_background import in_background, side_by_side
from utils.wide_form import WideForm
from widgets.ai_style import light_fields
from widgets.ai_worker import NO_SERVER, server_of
from widgets.scroll_body import scroll_body

ANSWERS = (("local", "The AI of the netgen server. What you ask stays on that server."),
           ("cloud", "A cloud AI, with your key. What you ask goes to that company."),
           ("hybrid", "The cloud AI, and the AI of the server when the cloud does not answer."))
# Those that a netgen server accepts from a client.
SERVICES = (("OpenAI", "", ("gpt-4o", "gpt-4o-mini", "gpt-4.1")),
            ("Groq", "https://api.groq.com/openai/v1", ("llama-3.3-70b-versatile", "llama-3.1-8b-instant")),
            ("OpenRouter", "https://openrouter.ai/api/v1", ()),
            ("Azure OpenAI", None, ()))
BEST = "Choose for me"
OF_THE_SERVER = "The active one of the server"


class AISettingsDialog(QDialog):
    def __init__(self, parent=None, server_url: str = "", client=None):
        super().__init__(parent)
        self.setWindowTitle("Netgen AI Settings")
        self.setMinimumSize(620, 420)
        self.resize(720, 660)
        self._client = client or parent
        self.server_url = server_url or server_of(self._client)
        self.settings = ai_client.settings()
        self._kept = dict(self.settings)
        self._build()
        scroll_body(self)
        light_fields(self)
        self._look()

    # ------------------------------------------------------------- the window

    def _build(self) -> None:
        kept = self.settings
        who = QGroupBox("Who Answers")
        rows = QVBoxLayout(who)
        self.modes = QButtonGroup(self)
        self.mode = {}
        for value, text in ANSWERS:
            button = self.mode[value] = QRadioButton(text)
            button.setChecked(value == kept["preferred_ai_mode"])
            self.modes.addButton(button)
            rows.addWidget(button)
        self.modes.buttonClicked.connect(lambda _b: self._mode_changed())

        self.here = QGroupBox("AI of the Server")
        form = WideForm(self.here)
        self.model = QComboBox()
        self.model.addItem(OF_THE_SERVER, "")
        if kept["ollama_model"]:
            self.model.addItem(kept["ollama_model"], kept["ollama_model"])
            self.model.setCurrentIndex(1)
        form.addRow("Model:", self.model)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.install = QPushButton("Install Netgen AI…")
        self.install.setAutoDefault(False)
        self.install.clicked.connect(lambda _on=False: self._install())
        self.install.hide()
        row = QHBoxLayout()
        row.addWidget(self.note, 1)
        row.addWidget(self.install)
        form.addRow("", row)

        self.cloud = QGroupBox("Cloud AI")
        form = WideForm(self.cloud)
        self.service = QComboBox()
        for name, address, _models in SERVICES:
            self.service.addItem(name, address)
        self.address = QLineEdit(kept["openai_api_base"])
        self.address.setPlaceholderText("https://…openai.azure.com/…")
        base = kept["openai_api_base"].rstrip("/")
        self.service.setCurrentIndex(next((i for i, s in enumerate(SERVICES) if s[1] == base), len(SERVICES) - 1))
        self.key = QLineEdit(kept["openai_api_key"])
        self.key.setEchoMode(QLineEdit.Password)
        self.key.setPlaceholderText("The API key that you got from this service")
        self.cloud_model = QComboBox()
        self.cloud_model.setEditable(True)
        self.sees = QCheckBox("It may see the names, addresses and states of my devices and streams")
        self.sees.setToolTip("Without this it gets only what you type and its own answers. netgen itself "
                             "still shows what it measures.")
        self.sees.setChecked(kept["cloud_sees_devices"] is True)
        servers = [s["address"] for s in getattr(self._client, "server_interfaces", None) or () if s.get("address")]
        self._servers = [a.rstrip("/") for a in servers]
        where = QLabel("Your servers ask the cloud AI, so the key is saved on them too"
                       + (f" ({len(servers)} in your list)" if servers else "") + ". Empty the field and save to "
                       "remove it there.")
        where.setWordWrap(True)
        where.setStyleSheet("color: #5a6472;")
        form.addRow("Service:", self.service)
        form.addRow("Address:", self.address)
        form.addRow("API key:", self.key)
        form.addRow("Model:", self.cloud_model)
        form.addRow("", self.sees)
        form.addRow("", where)
        self.service.currentIndexChanged.connect(lambda _i: self._service_changed())
        self._service_changed(kept["cloud_model"])

        self.result = QLabel()
        self.result.setWordWrap(True)
        self.save_btn = QPushButton("Save")
        self.save_btn.setDefault(True)
        self.save_btn.clicked.connect(lambda _on=False: self.save_and_close())
        self.cancel = QPushButton("Cancel")
        self.cancel.setAutoDefault(False)
        self.cancel.setProperty("quiet", True)
        self.cancel.clicked.connect(self.reject)
        buttons = QHBoxLayout()
        buttons.addWidget(self.result, 1)
        buttons.addWidget(self.save_btn)
        buttons.addWidget(self.cancel)
        layout = QVBoxLayout(self)
        for box in (who, self.here, self.cloud):
            layout.addWidget(box)
        layout.addStretch()
        layout.addLayout(buttons)
        self._mode_changed()

    def chosen_mode(self) -> str:
        return next(value for value, button in self.mode.items() if button.isChecked())

    def _mode_changed(self) -> None:
        self.cloud.setEnabled(self.chosen_mode() != "local")
        self.here.setEnabled(self.chosen_mode() != "cloud")

    def _service_changed(self, model: str = "") -> None:
        name, address, models = SERVICES[self.service.currentIndex()]
        self.address.setEnabled(address is None)
        if address is not None:
            self.address.setText(address or "https://api.openai.com/v1")
        elif self.address.text().rstrip("/") in [s[1] for s in SERVICES] + ["https://api.openai.com/v1"]:
            self.address.clear()
        self.cloud_model.clear()
        self.cloud_model.addItems([BEST, *models])
        if model and model not in models:
            self.cloud_model.addItem(model)
        self.cloud_model.setCurrentText(model or BEST)

    # -------------------------------------------------------- what the server has

    def _look(self) -> None:
        if not self.server_url:
            self.note.setText(NO_SERVER)
            return
        self.note.setText("Asking the server for its models…")
        in_background(self, lambda: ai_client.status(self.server_url), self._looked)

    def _looked(self, said, error) -> None:
        from widgets.l2_emulation_tab import server_name
        name = html.escape(server_name(self._client, self.server_url))
        if error or said.error or "local" not in said.data:
            older = not error and said.code == 404
            self.note.setText(f"{name}: " + (
                "its netgen is older and does not say which models it has. Upgrade it." if older
                else tc.sentence(html.escape(str(error or said.error or "the answer can't be read")))))
            return
        here = said.data["local"]
        chosen = self.model.currentData()
        self.model.clear()
        active = here.get("active") or here["model"]        # an older server has only the second
        self.model.addItem(f"{OF_THE_SERVER} ({active})" if active else OF_THE_SERVER, "")
        for model in here["models"]:
            self.model.addItem(model, model)
        if chosen and self.model.findData(chosen) < 0:
            self.model.addItem(f"{chosen} (not on this server)", chosen)
        self.model.setCurrentIndex(max(0, self.model.findData(chosen)))
        self.install.setVisible(not here["models"])
        runs = html.escape((here.get("runs_on") or {}).get("text") or "")
        self.note.setText(f"{name} has {len(here['models'])} model{'s' if len(here['models']) != 1 else ''}. {runs}"
                          if here["models"] else
                          f"{name} has no language model yet." if here["running"] else f"{name} has no AI yet.")
        offered = said.data["cloud"]["models"]
        if offered and said.data["cloud"]["address"].rstrip("/") == self.address.text().rstrip("/"):
            now = self.cloud_model.currentText()
            self.cloud_model.clear()
            self.cloud_model.addItems([BEST, *offered])
            self.cloud_model.setCurrentText(now)

    def _install(self) -> None:
        from widgets.ai_install_dialog import InstallFromAssistant, install_ai
        install_ai(self._client, self.server_url, InstallFromAssistant, self, lambda: None)
        self._look()

    # ---------------------------------------------------------------- to save

    def _wanted(self) -> Dict[str, Any]:
        address = SERVICES[self.service.currentIndex()][1]
        model = self.cloud_model.currentText().strip()
        mode = self.chosen_mode()
        return {**self.settings, "preferred_ai_mode": mode, "use_ai_api": mode != "local",
                "openai_api_key": self.key.text().strip(),
                "openai_api_base": address if address is not None else self.address.text().strip(),
                "cloud_model": "" if model == BEST else model,
                "ollama_model": self.model.currentData() or "", "cloud_sees_devices": self.sees.isChecked()}

    def _say(self, text: str, color: str = "#b42318") -> None:
        self.result.setText(text)
        self.result.setStyleSheet(f"color: {color};")

    def save_and_close(self) -> None:
        wanted = self._wanted()
        if wanted["preferred_ai_mode"] != "local":
            if not wanted["openai_api_key"] and not self._kept["openai_api_key"]:
                self._say("Enter the API key of the cloud AI, or choose the AI of the server.")
                self.key.setFocus()
                return
            if not wanted["openai_api_base"] and SERVICES[self.service.currentIndex()][1] is None:
                self._say("Enter the address of the cloud AI.")
                self.address.setFocus()
                return
        why = ai_client.save(wanted)
        if why:
            self._say(why)
            return
        before, self._kept = self._kept, wanted
        cloud = wanted["preferred_ai_mode"] != "local" and wanted["openai_api_key"]
        removed = before["openai_api_key"] and not wanted["openai_api_key"]
        if not (cloud or removed) or not self._servers:
            self.accept()
            return
        self.save_btn.setEnabled(False)
        self.cancel.setText("Close")
        self._say("Saved here. Telling your servers…" if cloud else "Removed here. Telling your servers…", "#5a6472")
        body = {"openai_api_key": wanted["openai_api_key"], "openai_api_base": wanted["openai_api_base"]}

        def tell():
            answers = side_by_side(lambda s: tc.ask(s, "/api/ai/settings", body, seconds=15), self._servers)
            asked = self.server_url or self._servers[0]
            return answers, ai_client.status(asked) if cloud else None
        in_background(self, tell, lambda said, error: self._told(said, error, bool(cloud)))

    def _told(self, said, error, cloud: bool) -> None:
        from widgets.l2_emulation_tab import server_name
        self.save_btn.setEnabled(True)
        if error:
            self._say(tc.sentence(str(error)))
            return
        answers, now = said
        bad: List[str] = []
        for server, answer in zip(self._servers, answers):
            why = answer.error or (answer.data.get("message") if answer.data.get("persisted") is False else "")
            if why:
                bad.append(f"{server_name(self._client, server)}: {tc.sentence(why)}")
        if cloud and not bad and now and not now.error and not now.data["cloud"]["models"]:
            bad.append("The server can't use the cloud AI: the key is wrong, or the server has no way to the internet.")
        if not bad:
            self.accept()
            return
        good = len(answers) - len(bad)
        self._say(("Saved here" + (f" and on {good} servers" if good > 1 else " and on 1 server" if good == 1 else "")
                   + ". But: " if cloud else "Not everywhere: ") + " ".join(bad))
