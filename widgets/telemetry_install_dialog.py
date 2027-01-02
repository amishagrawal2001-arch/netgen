"""Install telemetry on a netgen server. One without internet gets the
programs through this computer."""
from __future__ import annotations

from utils import telemetry_client as tc
from widgets.tool_install_dialog import Stand, ToolInstallDialog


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

    def stands(self, server: str) -> Stand:
        """It can be installed again, to repair it or for newer programs."""
        said = tc.ask(server, "/api/telemetry/status").data
        if not (isinstance(said, dict) and said.get("installed")):
            return Stand(False)
        newer = tc.newer_programs(said)
        if newer:
            return Stand(False, "Installed, newer programs are there",
                         f"This install brings {newer}. Your switches and the stored values stay.",
                         "Installed, ready for the newer programs")
        return Stand(False, "Installed, can be installed again",
                     "Telemetry is on this server already, and its programs are up to date. Installing "
                     "it again repairs it. Your switches and the stored values stay.",
                     "Installed, ready to install again")

    def bring(self, server: str, say, percent, stopped) -> None:
        from utils.telemetry_bring import bring
        bring(server, say, percent, stopped)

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
