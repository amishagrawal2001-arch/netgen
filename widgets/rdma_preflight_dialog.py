"""RDMA Pre-flight check of the Blast and Topology windows.

Asks each server about the cards of a test (port state, addresses, GIDs) and
about perftest, says what would keep the test from working, and can give the
cards temporary test addresses. Each address goes to the server that has the
card. Nothing is written to the configuration of a server: a restart, or
"Clean up applied", takes the addresses away.
"""
from __future__ import annotations

from html import escape
from itertools import combinations
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from PyQt5 import sip
from PyQt5.QtCore import QTimer
from PyQt5.QtGui import QColor, QFont
from PyQt5.QtWidgets import (
    QCheckBox, QDialogButtonBox, QGroupBox, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMessageBox, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from utils.rdma_results import best_gid, gid_rows, gid_text, network
from widgets.rdma_run import (
    GROUP_STYLE, CardPort, Tinted, address_between, answer_error, bar_style,
    card_problem, colour, hint, is_overlap, pick_test_addresses, removal_error,
    remove_addresses, request, set_errors, tint,
)

# Endpoint shape passed in by parent dialogs. Tuple of
# (label, tg_url, hca, ib_port). label is "Server"/"Client" or a
# topology pair index ("pair 0 server", etc.) — purely display.
Endpoint = Tuple[str, str, str, int]


# ─────────────────────────────────────────── async helpers


def _api_worker():
    """Reuse the QThread worker the other RDMA dialogs use so we
    don't multiply HTTP primitives."""
    from traffic_client.dpdk_menu_actions import _DpdkApiWorker
    return _DpdkApiWorker


def _request_async(parent, method: str, url: str, body: Optional[dict],
                   on_done, *, timeout: float = 8.0) -> None:
    from widgets.rdma_blast_flow_dialog import unless_gone
    W = _api_worker()
    kwargs: Dict[str, Any] = {"timeout": timeout}
    if body is not None:
        kwargs["json"] = body
    w = W(method, url, **kwargs)
    w.done.connect(unless_gone(parent, on_done))
    if not hasattr(parent, "_rdma_workers"):
        parent._rdma_workers = set()
    parent._rdma_workers.add(w)
    w.done.connect(lambda *_a, _w=w: parent._rdma_workers.discard(_w))
    w.start()


# ─────────────────────────────────────────── dialog


_HEADERS = ("Endpoint", "HCA", "Iface", "Port state", "Test CIDR", "Notes",
            "Existing IPs", "Link", "RoCE v2 GIDs")
_CIDR, _NOTE = _HEADERS.index("Test CIDR"), _HEADERS.index("Notes")


# What RoCE v2 can need for its headers, as Linux counts them.
ROCE_4096_MTU = 4096 + 96


def roce_mtu(mtu: int) -> int:
    """The bytes that one RDMA packet carries on a card with this MTU."""
    return next((size for size in (4096, 2048, 1024, 512) if size + 96 <= mtu), 256)


class RdmaPreflightDialog(Tinted):
    """Checks the cards of a test and can give them test addresses.

    ``gid_indexes`` has the chosen GID index of each endpoint, None for the
    automatic one. ``pairs`` says which card tests with which, and
    ``addresses`` which test addresses the caller has set before. After it is
    closed, the caller takes ``applied_state_ids()`` and ``applied_addresses()``
    and removes them when its test is over."""

    def __init__(
        self,
        endpoints: List[Endpoint],
        *,
        gid_indexes: Optional[Sequence[Optional[int]]] = None,
        pairs: Optional[Sequence[Tuple[CardPort, CardPort]]] = None,
        addresses: Optional[Dict[Tuple[str, str], str]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("RDMA Pre-flight Check")
        self.setMinimumSize(820, 560)
        self._endpoints = [(label, url.rstrip("/"), hca, port)
                           for label, url, hca, port in endpoints]
        self._gid_indexes = list(gid_indexes or [None] * len(self._endpoints))
        cards = [tuple(card) for _label, *card in self._endpoints]
        self._pairs = list(combinations(cards, 2)) if pairs is None else [
            tuple((url.rstrip("/"), hca, port) for url, hca, port in pair) for pair in pairs]
        self._closed = False
        self._round = 0                 # answers of an older round are late
        # What the servers said, by (server, card, port). Two rows can have
        # the same card, so this can have fewer entries than the table.
        self._probes: Dict[Tuple[str, str, int], Dict[str, Any]] = {}
        self._probe_errors: List[str] = []
        self._perftest_missing: List[str] = []
        # Set here and not removed yet: {server: {state_id}}
        self._state_ids: Dict[str, Set[str]] = {}
        self._addresses: Dict[Tuple[str, str], str] = {}        # "10.142.0.1/24"
        self._set_before = dict(addresses or {})

        self._build_ui()
        QTimer.singleShot(0, self._probe_all)

    # ──────────────────────────── UI

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)
        self.setStyleSheet(GROUP_STYLE)

        hdr = QLabel("<span style='font-size:13px; font-weight:600;'>"
                     "RDMA Pre-flight Check</span>")
        root.addWidget(hdr)
        about = hint("Looks at each side of the test, and can set temporary "
                     "addresses. They are not written to the configuration of "
                     "the server.")
        about.setWordWrap(True)
        root.addWidget(about)

        probe_box = QGroupBox("Endpoints")
        pl = QVBoxLayout(probe_box)
        pl.setContentsMargins(6, 4, 6, 6)
        how = hint("Write an address into <b>Test CIDR</b> to set it for the time "
                   "of the test, for example 10.142.0.1/24. Netgen marks the "
                   "addresses that it sets and removes only those.")
        how.setWordWrap(True)
        pl.addWidget(how)
        self._probe_table = QTableWidget()
        self._probe_table.setColumnCount(len(_HEADERS))
        self._probe_table.setHorizontalHeaderLabels(_HEADERS)
        self._probe_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self._probe_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.Interactive)
        self._probe_table.horizontalHeader().setStretchLastSection(True)
        # The first column has two lines: the side and its server.
        self._probe_table.verticalHeader().setDefaultSectionSize(
            2 * self.fontMetrics().lineSpacing() + 12)
        self._probe_table.setRowCount(len(self._endpoints))
        for r, (label, url, hca, ib_port) in enumerate(self._endpoints):
            self._set_text(r, 0, f"{label}\n{url}")
            self._set_text(r, 1, f"{hca} (port {ib_port})")
        self._probe_table.resizeColumnsToContents()
        pl.addWidget(self._probe_table)
        root.addWidget(probe_box, 1)

        # What the check found.
        self._verdict = QLabel("")
        self._verdict.setWordWrap(True)
        root.addWidget(self._verdict)

        self._config_rows: List[Dict[str, Any]] = []

        opts_row = QHBoxLayout()
        self._rp_check = QCheckBox(
            "Also disable rp_filter on these ifaces"
        )
        self._rp_check.setChecked(True)
        self._rp_check.setToolTip(
            "Linux's reverse-path filter (net.ipv4.conf.<iface>."
            "rp_filter=1) drops packets that arrive on an iface "
            "whose route table says they should have come in "
            "elsewhere. Same-host loopback testing routinely "
            "trips this. Cleanup restores the prior value."
        )
        opts_row.addWidget(self._rp_check)
        opts_row.addStretch(1)
        root.addLayout(opts_row)

        btn_row = QHBoxLayout()
        self._validate_btn = QPushButton("Validate")
        self._validate_btn.setToolTip(
            "Ask the servers whether these addresses can be set, without "
            "setting them. What they say is shown under Notes."
        )
        self._validate_btn.clicked.connect(self._on_validate)
        btn_row.addWidget(self._validate_btn)

        self._apply_btn = QPushButton("Apply (temporary)")
        self._apply_btn.setStyleSheet(
            "QPushButton { background-color: #0369a1; color: white; "
            "padding: 4px 10px; border-radius: 3px; font-weight: 600; }"
            "QPushButton:disabled { background-color: #64748b; }"
        )
        self._apply_btn.setToolTip(
            "Check the addresses, then set them until the test window is "
            "closed. Each address is set on the server of its row."
        )
        self._apply_btn.clicked.connect(self._on_apply)
        btn_row.addWidget(self._apply_btn)

        self._cleanup_btn = QPushButton("Clean up applied")
        self._cleanup_btn.setEnabled(False)
        self._cleanup_btn.setToolTip(
            "Remove all addresses that were set in this window, and put "
            "rp_filter back."
        )
        self._cleanup_btn.clicked.connect(self._on_cleanup)
        btn_row.addWidget(self._cleanup_btn)

        btn_row.addStretch(1)
        root.addLayout(btn_row)

        # When ticked, the parent does not remove the addresses at its end.
        keep_row = QHBoxLayout()
        self._keep_check = QCheckBox(
            "📌 Keep these test IPs after this dialog closes"
        )
        self._keep_check.setToolTip(
            "When checked, the Blast/Topology window will NOT remove these "
            "test IPs when it is closed. They stay until you click 'Clean up "
            "applied' here or restart the server.\n\n"
            "Useful to try several settings without setting the addresses "
            "for each test."
        )
        keep_row.addWidget(self._keep_check)
        keep_row.addStretch(1)
        root.addLayout(keep_row)

        self._status = QLabel("")
        self._status.setStyleSheet("font-size: 11px;")
        self._status.setWordWrap(True)
        root.addWidget(self._status)

        close_btns = QDialogButtonBox(QDialogButtonBox.Close)
        close_btns.rejected.connect(self.accept)
        root.addWidget(close_btns)

    def _set_text(self, row: int, column: int, text: str) -> None:
        item = QTableWidgetItem(text)
        item.setToolTip(text)
        self._probe_table.setItem(row, column, item)

    def _say(self, kind: str, html: str) -> None:
        tint(self._status, kind, html)

    def _gone(self) -> bool:
        return sip.isdeleted(self) or self._closed

    # ──────────────────────────── probe phase

    def _probe_all(self) -> None:
        self._round += 1
        this = self._round
        self._probes.clear()
        self._probe_errors.clear()
        self._perftest_missing.clear()
        self._verdict.setText("Checking the servers…")
        self._verdict.setStyleSheet("")
        waiting = {(url, hca, port) for _label, url, hca, port in self._endpoints}
        waiting |= {(url,) for url, _hca, _port in waiting}

        def answered(key, data, err):
            if this != self._round or self._closed:
                return
            waiting.discard(key)
            error = answer_error(data, err)
            if len(key) == 3:
                if error:
                    self._probe_errors.append(
                        f"Could not check {key[1]} on {key[0]}: {error}")
                else:
                    self._probes[key] = data
                self._fill_rows(key, error)
            elif error:
                self._probe_errors.append(
                    f"Could not check perftest on {key[0]}: {error}")
            elif not data.get("installed"):
                self._perftest_missing.append(key[0])
            if not waiting:
                self._render_verdict_and_populate()

        for key in list(waiting):
            path = (f"probe?device={key[1]}&port={key[2]}" if len(key) == 3
                    else "perftest/installed")
            _request_async(self, "GET", f"{key[0]}/api/rdma/{path}", None,
                           lambda d, e, key=key: answered(key, d, e), timeout=6.0)

    def _rows_of(self, card: Tuple[str, str, int]) -> List[int]:
        return [r for r, ep in enumerate(self._endpoints) if tuple(ep[1:]) == card]

    def _fill_rows(self, card: Tuple[str, str, int], error: str) -> None:
        """What a server said about a card, in every row that has this card."""
        probe = self._probes.get(card) or {}
        v2 = [row for row in gid_rows(probe.get("gids")) if row[1] == "RoCE v2"]
        for row in self._rows_of(card):
            self._set_text(row, 2, "?" if error else probe.get("kernel_iface") or "(unknown)")
            self._set_text(row, 3, "not checked" if error else probe.get("state") or "?")
            self._set_text(row, 6, ", ".join(probe.get("ip_addresses") or []) or
                           ("" if error else "(none)"))
            self._set_text(row, 7, probe.get("link_layer") or "")
            self._set_text(row, 8, ", ".join(
                f"{index}: {address}" for index, _kind, address in v2) or
                ("" if error else "(none)"))
            state = probe.get("state")
            if state:
                self._probe_table.item(row, 3).setForeground(QColor(
                    colour(self, "good" if state == "ACTIVE" else "bad")))

    def _render_verdict_and_populate(self) -> None:
        said = self._verdict_lines()
        kinds = [kind for kind, _text in said]
        worst = next((k for k in ("bad", "warn") if k in kinds), "good")
        self._verdict.setText("<br>".join(text for _kind, text in said))
        self._verdict.setStyleSheet(bar_style(worst))
        self._populate_config_rows()

    def _verdict_lines(self) -> List[Tuple[str, str]]:
        if self._probe_errors:
            return [("bad", escape(e)) for e in self._probe_errors]
        said: List[Tuple[str, str]] = []
        for url in self._perftest_missing:
            said.append(("bad", f"<b>perftest is not installed</b> on {escape(url)}."))
        unusable = {card: card_problem(probe) for card, probe in self._probes.items()
                    if card_problem(probe) and not self._is_infiniband(probe)}
        said += [("bad", f"<b>Can't test with {escape(card[1])}</b> of {escape(card[0])}: "
                         f"{escape(problem)}.") for card, problem in unusable.items()]
        down = [f"{card[1]} ({probe.get('state') or 'state unknown'})"
                for card, probe in self._probes.items()
                if probe.get("state") != "ACTIVE" and card not in unusable]
        if down:
            said.append(("bad", f"<b>BLOCKER:</b> port DOWN on: {escape(', '.join(down))}. "
                                "The test can't connect. Check the cable and the switch "
                                "port first."))
        if self._trapped():
            said.append(("warn",
                         "<b>Same-subnet trap detected.</b> Two cards of one server have "
                         "addresses in the same network. Linux then sends their traffic "
                         "through <code>lo</code>, not out of the port. Give the cards "
                         "Test CIDRs in different networks."))
        no_address = [card[1] for card, probe in self._probes.items()
                      if self._needs_address(probe) and card not in unusable]
        if no_address:
            said.append(("warn", f"<b>IP missing</b> on: {escape(', '.join(no_address))}. "
                                 "RoCE v2 needs an address on the card. Apply the Test "
                                 "CIDRs below."))
        apart = self._apart()
        if apart:
            said.append(("warn", "<b>No common network</b> for "
                                 f"{escape('; '.join(apart[:4]))}"
                                 f"{f' and {len(apart) - 4} more' if len(apart) > 4 else ''}. "
                                 "Such a pair can fail. Give both cards Test CIDRs of one "
                                 "network, or test the pair alone."))
        said += [("warn", text) for text in self._gid_problems()]
        said += [("warn", text) for text in self._different_mtus()]
        if not said:
            said.append(("good", "<b>Pre-flight OK.</b> The ports are active, each side has "
                                 "an address and a RoCE v2 GID, and perftest is installed. "
                                 "perftest should start cleanly."))
        said += [("good", text) for text in self._small_mtus()]
        if len(self._probes) < len(self._endpoints) and any(
                len(self._rows_of(card)) > 1 for card in self._probes):
            said.append(("good", "The same card is used for both ends: this measures the "
                                 "card, not the cable."))
        return said

    def _different_mtus(self) -> List[str]:
        """Pairs where one card sends what the other one may not take."""
        said = []
        for pair in self._pairs:
            one, other = (self._probes.get(card) or {} for card in pair)
            if one.get("mtu") and other.get("mtu") and one["mtu"] != other["mtu"] \
                    and not self._is_infiniband(one):
                said.append(f"<b>Different MTU:</b> {escape(pair[0][1])} has {one['mtu']}, "
                            f"{escape(pair[1][1])} has {other['mtu']}. The larger packets of "
                            "one side can get lost. Set the same MTU on both.")
        return list(dict.fromkeys(said))

    def _small_mtus(self) -> List[str]:
        """The largest RDMA packets need a larger MTU than the usual 1500."""
        cards: Dict[int, List[str]] = {}
        for card, probe in self._probes.items():
            if 0 < (probe.get("mtu") or 0) < ROCE_4096_MTU and not self._is_infiniband(probe):
                cards.setdefault(probe["mtu"], []).append(card[1])
        return [f"The MTU of {escape(', '.join(dict.fromkeys(names)))} is {mtu}: one RDMA packet "
                f"carries {roce_mtu(mtu)} B there, and 4096 B with an MTU of 9000. For the full "
                "rate of a fast card set 9000 on both cards and on the switch ports."
                for mtu, names in cards.items()]

    @staticmethod
    def _is_infiniband(probe: Dict[str, Any]) -> bool:
        return "infiniband" in str(probe.get("link_layer") or "").lower()

    def _needs_address(self, probe: Dict[str, Any]) -> bool:
        return not self._is_infiniband(probe) and not any(
            not str(a).lower().startswith("fe80") for a in probe.get("ip_addresses") or [])

    def _between(self, card: CardPort, other: CardPort) -> str:
        return address_between(card, other, self._probes,
                               {**self._set_before, **self._addresses})

    def _trapped(self) -> Set[CardPort]:
        """Cards of one server that would test with each other over one network."""
        from widgets.rdma_blast_flow_dialog import _detect_same_subnet_trap
        return {card for pair in self._pairs
                if pair[0][0] == pair[1][0] and not self._between(*pair)
                and _detect_same_subnet_trap(*map(self._probes.get, pair))[0]
                for card in pair}

    def _apart(self) -> List[str]:
        """Pairs of two servers that have no network together, where a card has
        nothing but its test address. Other addresses can have a router."""
        names: Dict[CardPort, str] = {}
        for label, *card in self._endpoints:
            names.setdefault(tuple(card), f"{label} ({card[1]})")
        known = {**self._set_before, **self._addresses}

        def only_test_address(card):
            probe = self._probes.get(card) or {}
            mine = known.get((card[0], probe.get("kernel_iface")), "").split("/")[0]
            others = [a for a in probe.get("ip_addresses") or [] if a.split("/")[0] != mine]
            return self._needs_address({**probe, "ip_addresses": others})
        return [" and ".join(names.get(c, c[1]) for c in pair) for pair in self._pairs
                if pair[0][0] != pair[1][0] and not self._between(*pair)
                and any(map(only_test_address, pair))
                and not any(self._needs_address(self._probes.get(c) or {}) for c in pair)]

    def _gid_problems(self) -> List[str]:
        """The GID index that the test will use, on each side."""
        said = []
        for (label, *card), index in zip(self._endpoints, self._gid_indexes):
            probe = self._probes.get(tuple(card)) or {}
            if self._is_infiniband(probe) or self._needs_address(probe):
                continue
            rows = gid_rows(probe.get("gids"))
            if index is None:
                index = best_gid(rows, probe.get("ip_addresses") or [])
            row = next((r for r in rows if r[0] == index), None)
            where = escape(f"{label} ({card[1]})")
            if row is None:
                there = ", ".join(str(r[0]) for r in rows if r[0] is not None)
                said.append(f"{where}: " + (
                    f"there is no GID index {index}. The card has {there}."
                    if index is not None and there else "the card has no GID."))
            elif row[1] != "RoCE v2":
                said.append(f"{where}: GID index {escape(gid_text(row))} is not RoCE v2.")
        return said

    # ──────────────────────────── test addresses

    def _populate_config_rows(self) -> None:
        """A field for a test address in each row. Cards that need an address
        get a proposal that their server has checked."""
        self._config_rows.clear()
        trapped = self._trapped()
        by_card: Dict[Tuple[str, str], int] = {}
        for row_idx, (_label, *card) in enumerate(self._endpoints):
            probe = self._probes.get(tuple(card)) or {}
            iface = probe.get("kernel_iface") or ""
            self._probe_table.removeCellWidget(row_idx, _CIDR)
            self._probe_table.removeCellWidget(row_idx, _NOTE)
            if not iface:
                continue
            cidr_edit = QLineEdit()
            cidr_edit.setFont(QFont("Menlo"))
            cidr_edit.setPlaceholderText("(leave empty to skip)")
            note_lbl = QLabel("")
            note_lbl.setStyleSheet("font-size:11px; padding: 2px 4px;")
            note_lbl.setWordWrap(True)
            note_lbl.setMinimumWidth(220)
            row = {"url": card[0], "iface": iface, "row_idx": row_idx,
                   "cidr_edit": cidr_edit, "note": note_lbl}
            existing = [a for a in probe.get("ip_addresses") or [] if network(a)]
            first = by_card.setdefault((card[0], iface), row_idx)
            if first != row_idx:
                self._note(row, "info", "same card as "
                                        f"{escape(self._endpoints[first][0])}")
            elif tuple(card) in trapped:
                self._note(row, "info", "has an address in the network of the other card")
            elif existing:
                self._note(row, "info", f"already has IPv4 ({escape(existing[0])}); "
                                        "leave empty to skip")
            self._border(row, "")
            self._probe_table.setCellWidget(row_idx, _CIDR, cidr_edit)
            self._probe_table.setCellWidget(row_idx, _NOTE, note_lbl)
            self._config_rows.append(row)
        self._fit_columns()
        self._propose()

    def _fit_columns(self) -> None:
        self._probe_table.resizeColumnsToContents()
        self._probe_table.setColumnWidth(_CIDR, max(
            [self._probe_table.columnWidth(_CIDR)] +
            [r["cidr_edit"].fontMetrics().horizontalAdvance(r["cidr_edit"].placeholderText()) + 24
             for r in self._config_rows]))
        self._probe_table.setColumnWidth(_NOTE, 230)
        # Long lists of addresses are in the tool tip.
        self._probe_table.setColumnWidth(6, min(200, self._probe_table.columnWidth(6)))

    def _propose(self) -> None:
        """Free networks for the cards without an address, and for two cards
        of one server in one network. When one side needs an address, the
        other side gets one of the same network."""
        def ifaces(cards):
            return {(card[0], self._probes[card].get("kernel_iface")) for card in cards}
        missing = ifaces(card for card, probe in self._probes.items()
                         if probe.get("kernel_iface") and self._needs_address(probe))
        need = missing | ifaces(self._trapped())
        if not need:
            if not self._status.text() and self._probes and not self._probe_errors:
                self._say("info", "Each card has an address already. Apply is only "
                                  "needed to add one.")
            return
        servers = list(dict.fromkeys(r["url"] for r in self._config_rows))
        cards = [(r["url"], r["iface"]) for r in self._config_rows]
        cards = [c for c in dict.fromkeys(cards)
                 if (missing and len(servers) > 1) or c in need]
        this = self._round

        def picked(error, addresses):
            if self._gone() or this != self._round:
                return
            if error:
                self._say("warn", f"No test address to propose: {escape(error)}")
                return
            filled = set()
            for r in self._config_rows:
                card = (r["url"], r["iface"])
                if card in filled:
                    continue
                filled.add(card)
                if card in addresses and not r["cidr_edit"].text():
                    r["cidr_edit"].setText(addresses[card])
        pick_test_addresses(cards, picked)

    @staticmethod
    def _note(row: Dict[str, Any], kind: str, html: str) -> None:
        tint(row["note"], kind, html)
        row["note"].setToolTip(html)

    def _border(self, row: Dict[str, Any], kind: str) -> None:
        line = colour(self, kind) if kind else "palette(mid)"
        row["cidr_edit"].setStyleSheet(
            f"QLineEdit {{ border: 1px solid {line}; padding: 2px 4px; "
            "border-radius: 3px; }")

    def _collect_entries(self) -> Dict[str, List[Dict[str, str]]]:
        """The addresses in the fields, for each server: {url: [entries]}."""
        out: Dict[str, List[Dict[str, str]]] = {}
        for r in self._config_rows:
            cidr = r["cidr_edit"].text().strip()
            if cidr:
                out.setdefault(r["url"], []).append({"name": r["iface"], "cidr": cidr})
        return out

    def _clear_notes(self) -> None:
        for r in self._config_rows:
            self._note(r, "hint", "")
            self._border(r, "")

    def _apply_issues_to_rows(self, url: str, issues: List[Dict[str, str]]) -> None:
        for r in self._config_rows:
            mine = [i for i in issues if r["url"] == url and i.get("iface") == r["iface"]]
            if not mine or not r["cidr_edit"].text().strip():
                continue
            kind = "bad" if any(i.get("severity") == "error" for i in mine) else "warn"
            self._note(r, kind, "<br>".join(escape(str(i.get("message"))) for i in mine))
            self._border(r, kind)

    def _set_busy(self, busy: bool) -> None:
        self._validate_btn.setEnabled(not busy)
        self._apply_btn.setEnabled(not busy)
        self._cleanup_btn.setEnabled(not busy and bool(self._state_ids))

    def _post_all(self, path: str, bodies: Dict[str, List[Dict[str, Any]]], then,
                  each=None) -> None:
        """One request per body; ``then({url: [(data, error)]})`` after the
        last answer, ``each(url, data)`` with every one, also after the end."""
        waiting = sum(map(len, bodies.values()))
        answers: Dict[str, List[Tuple[dict, str]]] = {}

        def answered(url, data, err):
            nonlocal waiting
            if each:
                each(url, data or {})
            if self._gone():
                return
            answers.setdefault(url, []).append((data or {}, answer_error(data, err)))
            waiting -= 1
            if not waiting:
                then(answers)
        for url, items in bodies.items():
            for body in items:
                request("POST", f"{url}/api/rdma/test_ifaces/{path}", body,
                        lambda d, e, url=url: answered(url, d, e))

    # ──────────────────────────── Validate

    def _check_entries(self, then) -> None:
        """Ask each server about its addresses. ``then(entries, issues)`` when
        none was refused."""
        entries = self._collect_entries()
        if not entries:
            self._say("bad", "There is nothing to set. Fill in at least one Test CIDR.")
            return
        self._clear_notes()
        for url, items in entries.items():
            nets = [(e["name"], network(e["cidr"])) for e in items]
            twice = next((x for x in nets if x[1] and nets.count(x) > 1), None)
            if twice:
                self._say("bad", f"Two addresses of {twice[1]} on {escape(twice[0])} do not "
                                 "make two ends. Use another network for one of them.")
                return
        self._say("hint", "Asking the servers…")
        self._set_busy(True)

        def answered(answers):
            self._set_busy(False)
            errors, issues = [], []
            for url, items in answers.items():
                for data, error in items:
                    found = data.get("issues") or []
                    self._apply_issues_to_rows(url, found)
                    issues += found
                    bad = sum(i.get("severity") == "error" for i in found)
                    if error or bad or not data.get("ok"):
                        errors.append(f"{url}: {error or f'refused {bad or 1} address(es)'}")
            if errors:
                self._say("bad", "Nothing was set. " + escape("; ".join(errors)))
                return
            then(entries, issues)
        self._post_all("validate", {u: [{"ifaces": e}] for u, e in entries.items()}, answered)

    def _on_validate(self) -> None:
        def ok(_entries, issues):
            if issues:
                self._say("warn", "The addresses can be set, but look at the notes.")
            else:
                self._say("good", "The addresses can be set.")
        self._check_entries(ok)

    # ──────────────────────────── Apply

    def _on_apply(self) -> None:
        self._check_entries(self._apply_checked)

    def _apply_checked(self, entries, issues) -> None:
        overlaps = [f"{i.get('cidr')} {i.get('message')}" for i in issues if is_overlap(i)]
        if overlaps and QMessageBox.question(
                self, "Network already in use",
                "The server already uses this network:\n\n" + "\n".join(overlaps) +
                "\n\nWhile the address is set, that network may stop working. "
                "Set it anyway?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            self._say("hint", "Nothing was set.")
            return
        if self._closed:
            return
        self._say("hint", "Setting the addresses…")
        self._set_busy(True)
        body = {"disable_rp_filter": self._rp_check.isChecked()}

        def answered(answers):
            count, errors, warnings = 0, [], []
            for url, items in answers.items():
                for data, error in items:
                    self._apply_issues_to_rows(url, data.get("issues") or [])
                    for entry in data.get("applied") or []:
                        count += 1
                        self._addresses[(url, entry.get("iface"))] = str(entry.get("cidr"))
                    failed, warning = set_errors(data)
                    if error or failed:
                        errors.append(f"{url}: {error or failed}")
                    if warning:
                        warnings.append(f"{url}: {warning}")
            self._set_busy(False)
            text = (f"{count} test address(es) set. They are removed when the test "
                    "window is closed, or with <b>Clean up applied</b>.")
            if errors or warnings:
                self._say("bad" if errors else "warn", escape("; ".join(errors + warnings))
                          + (f". {text}" if count else ""))
            else:
                self._say("good", text)
            if count:
                # The new GIDs come a moment later.
                QTimer.singleShot(400, self._probe_again)

        def each(url, data):
            if not data.get("state_id"):
                return
            if not self._gone():
                self._state_ids.setdefault(url, set()).add(data["state_id"])
            elif sip.isdeleted(self) or not self.keep_applied():
                remove_addresses(url, data["state_id"])
        self._post_all("configure", {u: [{"ifaces": e, **body}] for u, e in entries.items()},
                       answered, each)

    def _probe_again(self) -> None:
        if not self._closed:
            self._probe_all()

    # ──────────────────────────── Cleanup

    def _on_cleanup(self) -> None:
        if not self._state_ids:
            self._cleanup_btn.setEnabled(False)
            return
        # The caller must not test over them when this window is closed now.
        # It keeps the ids, and removes what is still there.
        before, self._addresses = self._addresses, {}
        self._say("hint", "Removing the addresses…")
        self._set_busy(True)

        def answered(answers):
            removed, errors = 0, []
            for url, items in answers.items():
                gone = [(url, x.get("iface"), x.get("cidr"))
                        for data, _error in items for x in data.get("removed") or []]
                removed += len(gone)
                failed = [e for e in (error or removal_error(data, "")
                                      for data, error in items) if e]
                if failed:
                    # Try all of this server again with the next click.
                    errors.append(f"{url}: {failed[0]}")
                    self._addresses.update({card: cidr for card, cidr in before.items()
                                            if card[0] == url and (*card, cidr) not in gone})
                else:
                    self._state_ids.pop(url, None)
            self._set_busy(False)
            if errors:
                self._say("bad", "Not all addresses were removed. " + escape("; ".join(errors)))
            else:
                self._say("good", f"{removed} test address(es) removed.")
            QTimer.singleShot(400, self._probe_again)
        self._post_all("cleanup", {url: [{"state_id": s} for s in ids]
                                   for url, ids in self._state_ids.items()}, answered)

    # ──────────────────────────── lifecycle

    def answers(self) -> Dict[Tuple[str, str, int], Dict[str, Any]]:
        """What the servers said, by (server, card, port)."""
        return dict(self._probes)

    def applied_state_ids(self) -> Dict[str, Set[str]]:
        """What was set here and not removed again: {server: {state_id}}."""
        return {url: set(ids) for url, ids in self._state_ids.items() if ids}

    def applied_addresses(self) -> Dict[Tuple[str, str], str]:
        """{(server, network card): "10.142.0.1/24"} of what was set here."""
        return dict(self._addresses)

    def keep_applied(self) -> bool:
        """The user wants the addresses to stay after the test."""
        try:
            return bool(self._keep_check.isChecked())
        except (AttributeError, RuntimeError):
            return False

    def _end(self) -> None:
        """The client ends while this window is open. The caller will not take
        the addresses any more, so they are removed here."""
        self._closed = True
        applied, self._state_ids = self._state_ids, {}
        if not self.keep_applied():
            for url, ids in applied.items():
                for state_id in ids:
                    remove_addresses(url, state_id)

    def done(self, result: int) -> None:
        # The caller takes the addresses: the test needs them.
        self._closed = True
        super().done(result)
