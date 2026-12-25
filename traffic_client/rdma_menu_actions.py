"""RDMA menu actions for the traffic-gen client — v0.3.12.

Companion to traffic_client/dpdk_menu_actions.py. Hosts the entry
points for the new RDMA submenu under Tools:

  * Blast a RDMA Flow…   — RdmaBlastFlowDialog (two-TG perftest)
  * RDMA Devices…        — per-server /api/rdma/devices viewer
  * RDMA Jobs…           — per-server /api/rdma/perftest/jobs viewer

The windows are in widgets/rdma_*.py; what they share, the requests as
well, is in widgets/rdma_run.py.

Held as a mixin (class with no __init__) the same way TrafficGen-
ClientDPDKMenuActions is mixed into the main window — keeps menu
plumbing close to the rest of the menu code while letting the main
window own state like `self._get_selected_servers`.
"""

from __future__ import annotations

import logging
from typing import List, Optional, Tuple

from PyQt5.QtWidgets import QMessageBox

logger = logging.getLogger(__name__)


class TrafficGenClientRDMAMenuActions:
    """RDMA menu actions for the traffic-gen client.

    Mixed into the main window class alongside TrafficGenClient-
    DPDKMenuActions. Expects the host to provide:
        self._get_selected_servers() -> list[dict-or-str]
    """

    # ─────────────────────────────────────────── single + dual TG helpers

    def _resolve_two_servers_for_rdma(
        self, action_name: str,
    ) -> Tuple[Optional[dict], Optional[dict]]:
        """Pick (server-TG, client-TG) for a two-sided RDMA test.

        Rules:
          * 0 selected → ask the operator to pick.
          * 1 selected → loopback (returns (only, only)).
          * 2 selected → first = server, second = client (selection
            order). Operator can pre-swap by reselecting if they
            care about which is which.
          * >2 selected → ask the operator to narrow to 1 or 2.
        """
        servers = self._get_selected_servers()
        if not servers:
            QMessageBox.information(
                self, action_name,
                f"Select 1 server (for a loopback test) or 2 servers "
                f"(server then client) in the server tree, then open "
                f"{action_name}.",
            )
            return None, None
        if len(servers) == 1:
            return servers[0], servers[0]
        if len(servers) == 2:
            return servers[0], servers[1]
        QMessageBox.information(
            self, action_name,
            f"{len(servers)} servers selected. {action_name} runs "
            f"between 1 (loopback) or 2 (server + client) TGs only — "
            f"narrow the selection and try again.",
        )
        return None, None

    def _selected_rdma_servers(self) -> List[Tuple[str, str]]:
        """(url, label) of each selected server."""
        servers = map(self._server_url_label, self._get_selected_servers() or [])
        return [(url.rstrip("/"), label) for url, label in servers if url]

    @staticmethod
    def _server_url_label(server) -> Tuple[Optional[str], str]:
        """Return (url, display-label). Display label includes the
        TG id so the operator can tell which side is which in the
        Endpoints box of the Blast RDMA dialog."""
        if isinstance(server, dict):
            url = server.get("address")
            tg_id = server.get("tg_id", "?")
            return url, f"TG {tg_id}"
        return server, f"TG {server}"

    # ─────────────────────────────────────────── Setup RDMA (v0.5.27)

    def show_setup_rdma_dialog(self):
        """Open the Setup RDMA installer dialog for the selected server.

        v0.5.27: operator-requested separation from DPDK install. The
        RDMA stack (libibverbs-dev, rdma-core, perftest, ibverbs-utils,
        infiniband-diags + optional libmlx5-dev) is now an independent
        wizard rather than a side-effect of Setup DPDK. Drives
        /api/admin/install_rdma on the selected server and tails the
        log via /api/admin/install_rdma/log.

        Single-server only (same shape as Make DPDK Ready) — pops a
        warning if multiple TGs are selected.
        """
        servers = self._get_selected_servers()
        if not servers:
            QMessageBox.information(
                self, "Setup RDMA",
                "Select a server (TG) in the server tree first, then "
                "open the dialog.",
            )
            return
        if len(servers) > 1:
            QMessageBox.information(
                self, "Setup RDMA",
                "Multiple servers selected. Setup RDMA operates on one "
                "server at a time — please select a single TG in the "
                "server tree and try again.",
            )
            return
        server = servers[0]
        server_url, _label = self._server_url_label(server)
        if not server_url:
            QMessageBox.warning(
                self, "Setup RDMA",
                "Could not resolve the selected server's URL.",
            )
            return

        from widgets.setup_rdma_dialog import SetupRdmaDialog
        dlg = SetupRdmaDialog(server_url, parent=self)
        dlg.exec_()

    # ─────────────────────────────────────────── Blast a RDMA Flow

    def show_rdma_blast_flow_dialog(self):
        """Open the Blast a RDMA Flow orchestrator dialog.

        Non-blocking via show() so the operator can fan out multiple
        RDMA blasts across NIC pairs in parallel — same shape as
        Blast a DPDK Flow.
        """
        server_tg, client_tg = self._resolve_two_servers_for_rdma(
            "Blast a RDMA Flow",
        )
        if server_tg is None:
            return
        server_url, server_label = self._server_url_label(server_tg)
        client_url, client_label = self._server_url_label(client_tg)
        if not server_url or not client_url:
            QMessageBox.warning(
                self, "Blast a RDMA Flow",
                "Could not resolve the selected servers' URLs.",
            )
            return

        from widgets.rdma_blast_flow_dialog import RdmaBlastFlowDialog
        dlg = RdmaBlastFlowDialog(
            server_url, client_url,
            server_tg_label=server_label,
            client_tg_label=client_label,
            parent=self,
        )

        # Same multi-dialog bookkeeping pattern as Blast DPDK Flow.
        if not hasattr(self, "_rdma_blast_dialogs"):
            self._rdma_blast_dialogs = []
        cascade_step = 36
        idx = len(self._rdma_blast_dialogs)
        if idx > 0:
            try:
                anchor = self.geometry().topLeft()
                dlg.move(
                    anchor.x() + 80 + cascade_step * idx,
                    anchor.y() + 80 + cascade_step * idx,
                )
            except Exception:
                pass

        # Sibling-device conflict guard — surface (tg_url, device)
        # pairs already claimed by other RDMA blast dialogs.
        #
        # v0.5.178: Only claim from siblings that have a CURRENTLY
        # RUNNING perftest. Pre-fix, an idle dialog window with the
        # HCA still selected (e.g. after the operator clicked Stop)
        # tripped the warning on every subsequent Start in another
        # dialog. Operators reported the false alarm as a bug — the
        # tracker was over-eagerly conflating "dialog window open"
        # with "HCA is busy".
        #
        # A dialog is actively contending iff at least one side has
        # a job_id (Start fired) AND that side hasn't yet flipped
        # to finished. Both sides idle / closed / both finished =
        # the dialog is no longer competing for HCA resources, so
        # we don't claim its selection.
        def _is_live(d):
            srv_live = (getattr(d, "_server_job_id", None)
                        and not getattr(d, "_server_finished", False))
            cli_live = (getattr(d, "_client_job_id", None)
                        and not getattr(d, "_client_finished", False))
            return bool(srv_live or cli_live)

        def _siblings(excluding=dlg):
            claimed = set()
            for d in self._rdma_blast_dialogs:
                if d is excluding:
                    continue
                if not _is_live(d):
                    continue
                # Server side
                sd = d._server_device_combo.currentData() if hasattr(d, "_server_device_combo") else None
                if sd:
                    claimed.add((d._server_tg_url, sd))
                # Client side
                cd = d._client_device_combo.currentData() if hasattr(d, "_client_device_combo") else None
                if cd:
                    claimed.add((d._client_tg_url, cd))
            return claimed
        dlg.set_sibling_iface_provider(_siblings)

        self._rdma_blast_dialogs.append(dlg)

        def _on_closed(_result, _dlg=dlg):
            try:
                self._rdma_blast_dialogs.remove(_dlg)
            except ValueError:
                pass

        dlg.finished.connect(_on_closed)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    # ─────────────────────────────────────────── RDMA Topology Test

    def show_rdma_topology_dialog(self):
        """Open the v0.4.0 RDMA Topology Test dialog — N×M perftest
        orchestrator (fan-in, fan-out, mesh, pairwise).

        Unlike Blast a RDMA Flow (which is 1:1), this dialog manages
        endpoint GROUPS + a topology shape, expanding to the right
        cross-product of perftest pairs. Aggregates stats across all
        pairs. See Help → Install Guide §10d for the Ixia comparison
        that motivates this feature.

        Non-blocking via show() — operator can run a topology stress
        test in parallel with other RDMA / DPDK dialogs."""
        from widgets.rdma_topology_dialog import RdmaTopologyDialog

        # v0.5.143: pass the full registered-TG set into the dialog so
        # its new "Pick from servers…" buttons can offer every known
        # endpoint, not just the ones currently highlighted in the
        # server tree. Falls back to an empty list if the host hasn't
        # populated server_interfaces yet (the picker buttons gray out).
        known_servers = []
        for srv in getattr(self, "server_interfaces", []) or []:
            url, label = self._server_url_label(srv)
            if url:
                known_servers.append((url, label))

        dlg = RdmaTopologyDialog(parent=self, known_servers=known_servers)

        # Pre-populate the endpoint editors with sensible starter
        # text using the currently-selected servers' URLs (if any) +
        # an mlx5_0 placeholder. Operator usually adjusts; this just
        # saves them from typing the very first line by hand.
        # (v0.5.143: fixed latent typo — was self._selected_servers().)
        try:
            selected = self._get_selected_servers() or []
            if selected:
                lines = []
                for srv in selected:
                    url, _label = self._server_url_label(srv)
                    if url:
                        lines.append(f"{url} mlx5_0")
                if lines:
                    dlg._server_edit.setPlainText("\n".join(lines))
                    # And mirror for the client side as a starting
                    # point (loopback) — operator can edit.
                    dlg._client_edit.setPlainText("\n".join(lines))
        except Exception:
            # Pre-population is convenience, not contract — silently
            # skip if the selection API doesn't exist on this build.
            pass

        if not hasattr(self, "_rdma_topology_dialogs"):
            self._rdma_topology_dialogs = []
        self._rdma_topology_dialogs.append(dlg)

        def _on_closed(_result, _dlg=dlg):
            try:
                self._rdma_topology_dialogs.remove(_dlg)
            except ValueError:
                pass
        dlg.finished.connect(_on_closed)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    # ─────────────────────────────────────────── RDMA Devices

    def show_rdma_devices_dialog(self):
        """List /api/rdma/devices on each selected server.

        Doesn't require a 1-or-2 selection — happy to enumerate
        across as many TGs as the operator selected. Useful pre-
        flight check before opening Blast a RDMA Flow.
        """
        servers = self._get_selected_servers()
        if not servers:
            QMessageBox.warning(
                self, "RDMA Devices",
                "Select one or more servers (TGs) in the server tree "
                "first, then open RDMA Devices.",
            )
            return

        from widgets.rdma_server_lists import RdmaDevicesDialog
        # Not modal: a test window can be used next to it.
        RdmaDevicesDialog(self._selected_rdma_servers(), parent=self).show()

    # ─────────────────────────────────────────── RDMA Jobs

    def show_rdma_jobs_dialog(self):
        """List /api/rdma/perftest/jobs on each selected server."""
        servers = self._get_selected_servers()
        if not servers:
            QMessageBox.warning(
                self, "RDMA Jobs",
                "Select one or more servers (TGs) in the server tree "
                "first, then open RDMA Jobs.",
            )
            return

        from widgets.rdma_server_lists import RdmaJobsDialog
        RdmaJobsDialog(self._selected_rdma_servers(), parent=self).show()
