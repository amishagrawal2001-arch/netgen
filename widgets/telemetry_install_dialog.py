"""Install telemetry on a netgen server. One without internet gets the
programs through this computer."""
from __future__ import annotations

from utils.server_release import DownloadStopped
from widgets.tool_install_dialog import ToolInstallDialog


class TelemetryInstallDialog(ToolInstallDialog):
    KIND, WHAT, TITLE = "telemetry", "Telemetry", "Install Telemetry"
    ABOUT = ("Two programs come onto this server: <b>Telegraf</b> collects from your switches, "
             "<b>Prometheus</b> stores the values and answers queries on port 9090, with a user and "
             "a password. One netgen server is enough, it can read the others as well. The data "
             "stays for 7 days, at most 10 GB; both can be changed in the server console. Nothing runs "
             "until you press Start in the Telemetry tab.")
    READY = "Ready to install. It takes about a minute, the download included."
    NO_INTERNET = ("This server has no internet. This computer can download both programs "
                   "(210 MB) and copy them there.")
    STARTS = "Installs telemetry…"

    @classmethod
    def open_for(cls, client, server: str) -> None:
        client.telemetry_tab.install(server)

    @classmethod
    def ended_behind(cls, client, server: str, good: bool) -> None:
        client.telemetry_tab.installed_behind(server, good)

    @classmethod
    def done_text(cls, log: str) -> str:
        if "Telegraf and Prometheus run again" in log:
            return "Telemetry is installed again and runs."
        return "Telemetry is installed. Add your switches in the Telemetry tab, and press Start there."

    def _bring(self) -> None:
        from utils.telemetry_bring import bring
        self._working(True)
        self._show_doing("Downloads both programs", 0)
        server = self.server
        self._in_turn(lambda: bring(server, lambda what: self.doing.emit(what, -1),
                                    lambda percent: self.doing.emit("", percent),
                                    self._stop.is_set), self._brought)

    def _brought(self, _answer, error) -> None:
        if error is None:
            self._install()
            return
        self._working(False)
        if not isinstance(error, DownloadStopped):
            self._say(str(error), "bad")
        self._show_step("bring", "Try Again")
