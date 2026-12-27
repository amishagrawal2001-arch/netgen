"""What Start and Start All tell the user about the engines that send and
count the streams, one message of each kind for all servers together."""
import logging

from PyQt5.QtWidgets import QMessageBox

logger = logging.getLogger(__name__)
MOST = 12       # lines of a message


def _lines(notes):
    lines = [f"• {name}: {text}" if text else f"• {name}" for _server, name, text in notes]
    more = [f"• and {len(lines) - MOST} more"] if len(lines) > MOST else []
    return "\n".join(lines[:MOST] + more)


class StartNotes:
    def __init__(self, window):
        self._window = window
        # [(address of the server, name of the stream, text), ...]
        self._dpdk, self._scapy, self._left_out, self._receivers = [], [], [], []
        self._uncounted = []
        self._old = []      # addresses of servers whose DPDK programs are old

    def take(self, started, server_url):
        """``started``: the streams that the server says it started"""
        for e in started or []:
            name = e.get("stream_name") or e.get("name") or e.get("stream_id") or "?"
            if e.get("fallback_reason"):
                self._scapy.append((server_url, name, e["fallback_reason"]))
            if e.get("dpdk_leaves_out"):
                self._left_out.append((server_url, name, ", ".join(e["dpdk_leaves_out"])))
            if e.get("dpdk_old_programs") and server_url not in self._old:
                self._old.append(server_url)
            if e.get("tx_cores_auto_picked") and e.get("actual_tx_cores"):
                logger.info(f"[DPDK] Line-Rate auto-picked tx_cores={e['actual_tx_cores']} for "
                            f"'{name}' (set TX Cores explicitly in the editor to override)")
            if e.get("loss_not_measured"):
                self._uncounted.append((server_url, name, e["loss_not_measured"]))
            # A stream without DPDK is slow enough for Scapy to count.
            if e.get("actual_engine", "dpdk") != "dpdk":
                continue
            if e.get("actual_engine"):
                self._dpdk.append((server_url, name, ""))
            if e.get("rx_engine_requested") == "dpdk" and e.get("rx_engine_actual") != "dpdk":
                self._receivers.append((server_url, name, e.get("rx_engine_fallback_reason")
                                        or "rx_worker did not start; the server's log says why"))

    def show(self):
        # Some servers say "dpdk" without having it, and send nothing then.
        without = [url for url in dict.fromkeys(url for url, _name, _ in self._dpdk)
                   if self._window._cannot_send_with_dpdk(url)]
        nothing = [note for note in self._dpdk if note[0] in without]
        left_out, receivers = ([note for note in notes if note[0] not in without]
                               for notes in (self._left_out, self._receivers))
        for what, notes in (("sent by Scapy instead of DPDK", self._scapy),
                            ("not sent, no DPDK there", nothing),
                            ("counted by Scapy instead of DPDK", receivers),
                            ("not counted by the server of its RX port", self._uncounted)):
            for url, name, why in notes:
                logger.info(f"[START] '{name}' on {url}: {what}. {why}")
        if self._scapy:
            self._say(QMessageBox.information, "DPDK fallback",
                      f"{len(self._scapy)} stream(s) requested DPDK but are running on "
                      f"Scapy:\n\n{_lines(self._scapy)}\n\nFix the incompatibility (or "
                      "choose Scapy in Edit) to make the warning go away — the streams "
                      "are sending in the meantime.")
        if nothing:
            servers = " and ".join(self._name_of(url) for url in without)
            self._say(QMessageBox.warning, "Nothing Is Sent",
                      f"These streams are to be sent with DPDK, and {servers} can't do "
                      f"that:\n\n{_lines(nothing)}\n\nEdit the stream and choose Scapy on "
                      "the tab Engine, or install DPDK with Tools → DPDK → Setup DPDK.")
        if left_out:
            self._say(QMessageBox.information, "DPDK leaves something out",
                      "DPDK sends these streams without a part of their settings:\n\n"
                      f"{_lines(left_out)}\n\nChoose Scapy as the engine to send them "
                      "with all of it.")
        if receivers:
            self._say(QMessageBox.information, "DPDK RX fallback",
                      f"{len(receivers)} stream(s) should be received with DPDK, but "
                      f"Scapy counts them:\n\n{_lines(receivers)}\n\nAt high rates Scapy "
                      "can miss packets.\n\nIf netgen doesn't know which card the RX port "
                      "is, bind it with Setup DPDK, or give it back to Linux. If the "
                      "program rx_worker is missing, install DPDK again.")

        if self._uncounted:
            self._say(QMessageBox.information, "Loss not measured",
                      "These streams are sent, but the server of their RX port does not count "
                      f"them:\n\n{_lines(self._uncounted)}")

        # Once for each server: the user may not be the one who can change it.
        told = self._window.__dict__.setdefault("_told_of_old_programs", set())
        old = [url for url in self._old if url not in told and url not in without]
        told.update(old)
        if old:
            servers = " and ".join(self._name_of(url) for url in old)
            self._say(QMessageBox.information, "Older DPDK programs",
                      f"The DPDK programs on {servers} are from an older version of netgen. "
                      "The streams run, but some faults of that version stay, for example in "
                      "the rate of slow streams.\n\nTo update them, open the admin console of "
                      "the server and press Rebuild DPDK.")

    def _say(self, box, title, text):
        box(self._window, title, text)

    def _name_of(self, url):
        return next((f"TG {one.get('tg_id')}" for one in self._window.server_interfaces
                     if one.get("address") == url), url)
