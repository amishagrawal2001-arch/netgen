# packet_capture.py #
import os
from PyQt5 import sip
from PyQt5.QtCore import QThread, pyqtSignal
from PyQt5.QtWidgets import QMessageBox, QFileDialog, QLabel

from capture_client import PacketCaptureClient
from widgets.captures_window import CapturesWindow
from widgets.port_picker import port_key


class _CaptureWorker(QThread):
    """One request of the capture client, beside the window."""
    done = pyqtSignal(object)

    def __init__(self, call, *args):
        super().__init__()
        self._call, self._args = call, args

    def run(self):
        try:
            result = self._call(*self._args)
        except Exception as exc:
            result = {"error": str(exc) or type(exc).__name__}
        self.done.emit(result)


class TrafficGenClientPacketCapture():
    def _capture_request(self, then, call, *args):
        """Ask the server, and give its answer to ``then``. Until then no
        entry of the menu can be used."""
        for action in (self.start_capture_action, self.stop_capture_action,
                       self.save_capture_action):
            action.setEnabled(False)

        def answered(result):
            if not getattr(self, "_is_closing", False):
                self.statusBar().clearMessage()
                then(result)
        worker = _CaptureWorker(call, *args)
        worker.done.connect(answered)
        self._keepalive_worker(worker)
        worker.start()

    def _capture_entries(self, can_start=False):
        """Switch the entries of the menu for what is going on."""
        capturing = bool(self.capturing_interface)
        self.start_capture_action.setEnabled(not capturing or can_start)
        self.stop_capture_action.setEnabled(capturing)
        self.stop_capture_action.setText(
            f"Stop Packet Capture ({self.capturing_interface})" if capturing
            else "Stop Packet Capture")
        self.save_capture_action.setEnabled(not capturing and bool(self.capture_filepath))

    def open_captures(self, _checked=False, ports=()):
        """The window with the captures of all servers"""
        window = getattr(self, "_captures_window", None)
        if window is None or sip.isdeleted(window):
            window = self._captures_window = CapturesWindow(self, ports)
        elif ports:
            window.ports.choose(ports)
        window.show()
        window.raise_()
        window.activateWindow()

    def start_packet_capture(self):
        selected_items = self.server_tree.selectedItems()
        if not selected_items:
            QMessageBox.warning(self, "No Port Selected",
                                "Select the port to capture in the list on the left.")
            return

        ports = [item for item in selected_items if item.parent() is not None]
        if len(ports) > 1:
            return self.open_captures(ports=[port_key(self, item) for item in ports])
        if not ports:
            QMessageBox.warning(self, "Select a Port",
                                "Select the port to capture on the left, not a server.")
            return
        selected_item = ports[0]
        parent_item = selected_item.parent()

        # Resolve TG ID. The TG node in the server tree no longer puts
        # text into text(0) — update_server_tree wires a custom itemWidget
        # (pixmap-only status icon + a separate "TG N" QLabel). The old
        # `parent_item.text(0)` returned "", so the server_url lookup
        # below ("TG " + tg_id == "TG ") never matched and packet capture
        # silently bailed with "Could not determine server URL". Mirror
        # the 3-tier resolution paste_stream_to_interface uses.
        tg_id = ""
        try:
            tg_widget = self.server_tree.itemWidget(parent_item, 0)
            if tg_widget:
                for lbl in tg_widget.findChildren(QLabel):
                    txt = (lbl.text() or "").strip()
                    if txt:
                        tg_id = txt
                        break
        except Exception:
            pass
        if not tg_id:
            try:
                idx = self.server_tree.indexOfTopLevelItem(parent_item)
                if 0 <= idx < len(getattr(self, "server_interfaces", [])):
                    srv = self.server_interfaces[idx]
                    tg_id = f"TG {srv.get('tg_id', '0')}"
            except Exception:
                pass
        if not tg_id:
            tg_id = parent_item.text(0).strip()

        port_name = selected_item.text(0).strip()  # No longer need to remove "Port:" prefix
        full_interface = f"{tg_id} - {port_name}"
        server_url = next((s["address"] for s in self.server_interfaces if f"TG {s['tg_id']}" == tg_id), None)
        if not server_url:
            QMessageBox.critical(self, "Error", f"Could not determine server URL for {tg_id!r}. "
                                                f"Re-select the port from the server tree and try again.")
            return

        # Its own client: a capture on another server may still be running.
        client = PacketCaptureClient(server_url)
        self.statusBar().showMessage(f"Starting the capture on {full_interface}…")
        self._capture_request(
            lambda result: self._on_capture_started(client, port_name, result),
            client.start_capture, port_name)

    def _on_capture_started(self, client, port_name, result):
        error = result.get("error")
        running = bool(error) and "already running" in error
        if error and not running:
            self._capture_entries(can_start=True)
            QMessageBox.critical(self, "Capture Failed",
                                 f"The capture on {port_name} did not start: {error.rstrip('.')}.")
            return

        self.capture_client = client
        self.capturing_interface = self.capture_port = port_name
        self.capture_filepath = result.get("filepath")
        self._capture_entries()
        if running:
            QMessageBox.information(
                self, "Capture Already Running",
                f"The server is already capturing on {port_name}: the capture was "
                f"started earlier or by another client. Stop Packet Capture ends "
                f"it and saves what it has.")
        else:
            QMessageBox.information(
                self, "Capture Started",
                f"Capture started on {port_name}. Capture → Stop Packet Capture "
                f"ends it and saves the file.")

    def stop_packet_capture(self):
        if not self.capturing_interface:
            QMessageBox.warning(self, "No Capture Running", "No interface is currently capturing.")
            return

        self.statusBar().showMessage(f"Stopping the capture on {self.capturing_interface}…")
        self._capture_request(self._on_capture_stopped,
                              self.capture_client.stop_capture, self.capturing_interface)

    def _on_capture_stopped(self, result):
        error = result.get("error")
        if error and "No capture running" not in error:
            # Start as well: the server may never come back.
            self._capture_entries(can_start=True)
            QMessageBox.critical(
                self, "Stop Failed",
                f"The capture on {self.capturing_interface} could not be stopped: {error.rstrip('.')}.")
            return

        self.capturing_interface = None
        self.capture_filepath = result.get("filepath") or self.capture_filepath
        self._capture_entries()
        if error:
            QMessageBox.warning(
                self, "Capture Ended",
                f"The server is not capturing on {self.capture_port} any more, for "
                f"example because it was restarted. You can start a new capture."
                + ("\n\nSave Last Capture tries to fetch what it had until then."
                   if self.capture_filepath else ""))
        elif result.get("packets") == 0:
            why = (f" It had ended by itself: {result['ended']}." if result.get("ended") else "")
            QMessageBox.warning(
                self, "Nothing Captured",
                f"The capture on {self.capture_port} has no packets.{why}\n\n"
                f"Streams that send or receive with DPDK do not pass Linux, so a "
                f"capture cannot see them.")
        elif self.capture_filepath:
            if result.get("dropped"):
                QMessageBox.warning(
                    self, "Packets Lost",
                    f"The capture on {self.capture_port} has {result.get('packets') or 0:,} packets. "
                    f"{result['dropped']:,} more came too fast for the server and are missing.\n\n"
                    f"Capture → All Captures… can keep only some packets, or only their beginning.")
            if result.get("ended"):
                QMessageBox.warning(
                    self, "Capture Ended",
                    f"The capture on {self.capture_port} had ended by itself: "
                    f"{result['ended']}. The file has everything until then.")
            self.save_last_capture()

    def save_last_capture(self):
        """Fetch the file of the last capture from the server."""
        save_path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Capture File",
            os.path.join(os.path.expanduser("~/Downloads"),
                         os.path.basename(self.capture_filepath) or f"{self.capture_port}.pcap"),
            "PCAP Files (*.pcap)"
        )
        if not save_path:
            self.statusBar().showMessage(
                "The capture is not saved. Capture → Save Last Capture fetches it.", 10000)
            return

        def saved(result):
            self._capture_entries()
            if "error" in result:
                QMessageBox.warning(
                    self, "Download Failed",
                    f"The capture could not be saved: {result['error']}.\n\n"
                    f"Capture → Save Last Capture tries it again.")
            else:
                QMessageBox.information(self, "Download Complete", f"File saved to: {save_path}")
        self.statusBar().showMessage("Fetching the capture…")
        self._capture_request(saved, self.capture_client.download_capture,
                              self.capture_filepath, save_path)
