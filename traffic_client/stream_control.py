# stream_control.py
import logging

logger = logging.getLogger(__name__)

from PyQt5.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QPushButton, QLineEdit, QComboBox, QTableWidget,
    QTableWidgetItem, QAbstractItemView, QHeaderView, QMessageBox, QDialog, QLabel,
    QFrame, QMenu
)
from PyQt5.QtGui import QIcon
from PyQt5.QtCore import Qt, QSize
from PyQt5.QtCore import QTimer
import uuid
import re
import requests

from widgets.stream_dialog import AddStreamDialog
from utils.qicon_loader import qicon, r_icon


class TrafficGenClientStreamControl:
    def __init__(self):
        pass

    def setup_stream_section(self, parent_widget):
        layout = QVBoxLayout(parent_widget)
        # Tight chrome — the user reported the action-button row felt
        # like a separate window from the table. Cause was layered
        # padding (tab pane border + 4px outer margins + 10px spacing
        # + 8px button-row top margin = ~25px of gap). Pulled all of
        # that flush so the table and the action row read as one
        # continuous panel.
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(2)

        # v0.3.11: Filter input ABOVE the table. The Devices, L2
        # Emulation, and Stateful TCP tabs all surface a filter at the
        # top of their tables; the Streams tab was the lone outlier
        # (its `stream_filter_edit` in statistics_section.py belongs to
        # the Stats dock's secondary streams view, not the main table
        # here). Substring-match runs against the user-meaningful
        # configuration columns — see `_apply_stream_table_filter`.
        filter_row = QHBoxLayout()
        filter_row.setContentsMargins(0, 0, 0, 0)
        filter_row.setSpacing(6)
        filter_label = QLabel("Filter:")
        filter_label.setStyleSheet("color: #6b7280; font-size: 11px;")
        self._stream_filter_input = QLineEdit()
        self._stream_filter_input.setPlaceholderText(
            "Name / Interface / Frame Type / VLAN / L3 / L4 …"
        )
        self._stream_filter_input.setClearButtonEnabled(True)
        self._stream_filter_input.setFixedHeight(22)
        self._stream_filter_input.setMaximumWidth(320)
        self._stream_filter_input.setStyleSheet(
            "QLineEdit { border: 1px solid #cbd5e1; border-radius: 4px;"
            "  padding: 0 6px; font-size: 12px; background: #ffffff; }"
            "QLineEdit:focus { border-color: #2563eb; }"
        )
        self._stream_filter_input.setToolTip(
            "Substring filter — matches on Name / Interface / Frame "
            "Type / VLAN / L3 / L4 / RX Port / Flow Tracking. "
            "Case-insensitive. Empty box shows every stream."
        )
        self._stream_filter_input.textChanged.connect(
            self._apply_stream_table_filter
        )
        filter_row.addWidget(filter_label)
        filter_row.addWidget(self._stream_filter_input)
        filter_row.addStretch(1)
        layout.addLayout(filter_row)

        # --- Stream Table ---
        self.stream_table = QTableWidget()
        self.stream_table.setWordWrap(False)  # else cut at a hyphen or a colon
        # Cap icon size so the Status column's dot doesn't render as a
        # 22+px square block on high-DPI Macs. Matches the 12×12 pixmap
        # the per-cell setIcon callers explicitly produce.
        self.stream_table.setIconSize(QSize(14, 14))
        stream_column_labels = [
            "Status", "Interface", "Name", "Enabled", "Details", "Frame Type",
            "Min Size", "Max Size", "Fixed Size", "L1", "VLAN", "L2", "L3", "L4", "RX Port",
            "Flow Tracking",
        ]
        self.stream_table.setColumnCount(len(stream_column_labels))
        self.stream_table.setHorizontalHeaderLabels(stream_column_labels)
        # Hover tooltip on each column header — useful when the column gets narrow.
        for col, label in enumerate(stream_column_labels):
            header_item = self.stream_table.horizontalHeaderItem(col)
            if header_item is not None:
                header_item.setToolTip(label)
        self.stream_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.stream_table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.SelectedClicked)

        # ✅ ensure multi-select starts/stops work even if user clicks cells
        self.stream_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.stream_table.setSelectionMode(QAbstractItemView.ExtendedSelection)

        # Plain default Qt table chrome — matches the Devices / BGP /
        # OSPF / IS-IS tables. The custom stylesheet this used to carry
        # (coloured/slate header, alternating rows, brightened blue
        # selection, 13px body) made the Streams table the lone outlier;
        # dropped so every data table in the app looks identical. Only
        # don't-highlight-header is kept (cosmetic, harmless). Functional
        # config (edit triggers, row selection, ResizeToContents, icon
        # size, per-column header tooltips) is set above/below.
        self.stream_table.horizontalHeader().setHighlightSections(False)

        self.stream_table.itemChanged.connect(self.handle_inline_edit)
        self.stream_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.stream_table.customContextMenuRequested.connect(
            self._on_stream_table_context_menu)
        self.stream_table.cellDoubleClicked.connect(
            self._on_stream_table_double_click)
        layout.addWidget(self.stream_table)

        # Empty-state overlay shown when there are no streams to display.
        # Parented to the table viewport so it floats above the empty grid.
        self._stream_empty_label = QLabel(
            "No streams configured.\nSelect a port on the left and click ➕ to add a stream.",
            self.stream_table.viewport(),
        )
        self._stream_empty_label.setAlignment(Qt.AlignCenter)
        self._stream_empty_label.setStyleSheet(
            "QLabel { color: #4b5563; font-size: 14px; padding: 32px; "
            "font-weight: 500; background-color: transparent; }"
        )
        self._stream_empty_label.hide()
        # Reposition the overlay whenever the viewport resizes
        self.stream_table.viewport().installEventFilter(self)

        # --- All Buttons in Same Row (Action buttons on left, Control buttons centered) ---
        # Single uniform palette — same border, same hover, same size for all
        # buttons in both action rows. The icons carry the semantic (▶ start,
        # ⬛ stop, etc.); colored fills were too noisy and looked unprofessional
        # next to the muted TGEN row. Only Apply gets a subtle blue accent
        # because it's the primary "commit" action and benefits from being
        # visually distinct from configuration and runtime-control buttons.
        # Wrap the action row in a styled QFrame so it has a subtle grey
        # "footer" background distinguishing it from the table above —
        # matches the visual feel of the TGEN section. Without the
        # frame the row sat on the same pure-white background as the
        # table, with no visual separator.
        action_bar = QFrame()
        action_bar.setStyleSheet(
            "QFrame { background-color: #f3f4f6; "
            "border-top: 1px solid #e5e7eb; border-radius: 0; }"
        )
        button_layout = QHBoxLayout(action_bar)
        button_layout.setAlignment(Qt.AlignLeft)
        button_layout.setSpacing(6)
        # Was (0, 8, 0, 0) — 8px top gap + the parent layout's 10px
        # spacing put the row 18px below the table. Now flush with a
        # single 4px vertical breather inside the bordered footer.
        button_layout.setContentsMargins(6, 4, 6, 4)

        # Universal button style — same as the TGEN section's _tgen_btn so
        # both rows visually match. Neutral white background, thin gray
        # border, gray hover. No fill colors.
        BTN_BASE = (
            "QPushButton {"
            "  border: 1px solid #cbd5e1;"
            "  border-radius: 5px;"
            "  background-color: #ffffff;"
            "  padding: 0px;"
            "}"
            "QPushButton:hover { background-color: #f1f5f9; border-color: #94a3b8; }"
            "QPushButton:pressed { background-color: #e2e8f0; }"
            "QPushButton:disabled { background-color: #f9fafb; border-color: #e5e7eb; }"
        )

        # Apply gets a subtle blue accent — same neutral baseline, but the
        # border is blue and the hover deepens slightly. Reads as "primary"
        # without shouting like the previous all-blue fill did.
        BTN_APPLY = (
            "QPushButton {"
            "  border: 1px solid #2563eb;"
            "  border-radius: 5px;"
            "  background-color: #ffffff;"
            "  padding: 0px;"
            "}"
            "QPushButton:hover { background-color: #eff6ff; border-color: #1d4ed8; }"
            "QPushButton:pressed { background-color: #dbeafe; }"
        )

        # Was 34×30 with 18px icons; pulled down to 28×24 with 14px
        # icons so the action row's vertical footprint shrinks and the
        # streams tab feels lighter. Aligns with the TGEN section's
        # icon row at the matching new size.
        BTN_W, BTN_H, ICON_PX = 28, 24, 14

        def _action_btn(icon_name, tooltip, slot, style=None):
            b = QPushButton()
            b.setIcon(QIcon(r_icon(f"icons/{icon_name}")))
            b.setIconSize(QSize(ICON_PX, ICON_PX))
            b.setFixedSize(BTN_W, BTN_H)
            b.setCursor(Qt.PointingHandCursor)
            b.setToolTip(tooltip)
            b.setStyleSheet(style or BTN_BASE)
            b.clicked.connect(slot)
            return b

        # Configuration buttons (left): neutral border, gray hover.
        add_stream_button = _action_btn("add.png", "Add Stream", self.open_add_stream_dialog)
        button_layout.addWidget(add_stream_button)

        edit_stream_button = _action_btn("edit.png", "Edit Stream", self.edit_selected_stream)
        button_layout.addWidget(edit_stream_button)

        remove_stream_button = _action_btn("Trash.png", "Delete Stream", self.remove_selected_stream)
        button_layout.addWidget(remove_stream_button)

        # Vertical divider between configuration and runtime control groups
        # so the user reads "edit then control" rather than one undifferentiated
        # row of icons.
        sep = QLabel()
        sep.setFixedSize(1, BTN_H)
        sep.setStyleSheet("background-color: #cbd5e1; margin: 0 6px;")
        button_layout.addSpacing(4)
        button_layout.addWidget(sep)
        button_layout.addSpacing(4)

        # Add stretch so control buttons don't crowd the configuration ones.
        button_layout.addStretch(1)

        # Runtime control buttons (centered) — same neutral baseline as the
        # configuration trio. Semantic comes from the icons (▶ vs ⬛), not
        # from button colors.
        self.start_stream_button = _action_btn(
            "start.png", "Start Selected streams", self.start_stream,
        )
        button_layout.addWidget(self.start_stream_button)

        self.stop_stream_button = _action_btn(
            "stop.png", "Stop Selected streams", self.stop_stream,
        )
        button_layout.addWidget(self.stop_stream_button)

        # Start/Stop ALL toggle — same neutral baseline as the rest. The
        # icon swap (start-all vs stop-all) tells the user what state we're in.
        self.all_streams_toggle_btn = QPushButton()
        self.all_streams_toggle_btn.setIconSize(QSize(ICON_PX, ICON_PX))
        self.all_streams_toggle_btn.setFixedSize(BTN_W + 6, BTN_H)
        self.all_streams_toggle_btn.setCursor(Qt.PointingHandCursor)
        self.all_streams_toggle_btn.setToolTip("Start all enabled streams in the table")
        self.all_streams_toggle_btn.setStyleSheet(BTN_BASE)
        self.all_streams_toggle_btn.clicked.connect(self._toggle_all_streams)
        # Both states use the same neutral style — kept as separate names
        # so update_all_streams_toggle_ui doesn't need to change shape.
        self._all_btn_start_style = BTN_BASE
        self._all_btn_stop_style = BTN_BASE

        # 👇 set a default icon right away (so it's visible at first paint)
        _default_icon = QIcon(r_icon("icons/startallstream.png"))
        if _default_icon.isNull():
            # fallback to text if the file isn't found (helps during dev)
            self.all_streams_toggle_btn.setText("Start All")
        else:
            self.all_streams_toggle_btn.setIcon(_default_icon)

        button_layout.addWidget(self.all_streams_toggle_btn)

        # Let the UI settle, then compute the real state (running/not running)
        QTimer.singleShot(0, self.update_all_streams_toggle_ui)

        self.apply_stream_button = _action_btn(
            "apply.png",
            # Clearer description of what Apply actually does (audit found the
            # previous tooltip only described one of three branches).
            "Sync your edits to the server. Restarts streams that are currently "
            "running and still enabled; stops streams you've just disabled.",
            self.apply_stream,
            BTN_APPLY,
        )
        # Track baseline style so the dirty-edit highlight can be reverted cleanly.
        self._apply_button_default_style = self.apply_stream_button.styleSheet()
        button_layout.addWidget(self.apply_stream_button)

        # Stretch pushes the live-count chip to the right edge of the
        # action bar.
        button_layout.addStretch(1)

        # v0.3.11: the bottom "Search..." box + ✕ clear button used to
        # live here. Removed because it filtered the same `stream_table`
        # as the top-of-tab filter (added in the same release for
        # parity with the Devices / L2 Emulation / Stateful TCP tabs).
        # Two filter inputs on one table is the exact inconsistency the
        # user was reporting. The top filter uses in-place row-hide
        # which is also cheaper than the old debounced full rebuild.

        # Live count chip — running / total streams. Mirrors the L2
        # emulation tab's status chip; refreshed every time the table is
        # repopulated (see _do_update_stream_table's finally block).
        button_layout.addSpacing(8)
        self._stream_count_chip = QLabel()
        self._stream_count_chip.setAlignment(Qt.AlignCenter)
        self._set_stream_count_chip(0, 0)
        button_layout.addWidget(self._stream_count_chip)

        layout.addWidget(action_bar)

    def _set_stream_count_chip(self, running: int, total: int):
        """Render the action-bar status chip — green when streams are
        running, slate when idle: '● N running · M total'. Mirrors the
        L2 emulation tab's chip for cross-tab consistency."""
        chip = getattr(self, "_stream_count_chip", None)
        if chip is None:
            return
        if running > 0:
            bg, fg, dot = "#dcfce7", "#166534", "#16a34a"
        elif total > 0:
            bg, fg, dot = "#f1f5f9", "#475569", "#94a3b8"
        else:
            bg, fg, dot = "#f1f5f9", "#94a3b8", "#cbd5e1"
        chip.setTextFormat(Qt.RichText)
        chip.setText(
            f"<span style='color:{dot};'>●</span> "
            f"<b>{running}</b> running · {total} total"
        )
        chip.setStyleSheet(
            f"background: {bg}; color: {fg}; font-size: 11px; "
            f"padding: 2px 10px; border-radius: 9px;"
        )

    def eventFilter(self, watched, event):
        # Keep the empty-state label centred over the table viewport.
        # Returning False lets the event continue to its normal handler.
        if (
            hasattr(self, "_stream_empty_label")
            and hasattr(self, "stream_table")
            and watched is self.stream_table.viewport()
            and event.type() == event.Resize
        ):
            self._stream_empty_label.resize(watched.size())
        return False

    def update_stream_empty_state(self):
        """Show or hide the empty-state placeholder based on the table row count."""
        if not hasattr(self, "_stream_empty_label"):
            return
        if self.stream_table.rowCount() == 0:
            self._stream_empty_label.resize(self.stream_table.viewport().size())
            self._stream_empty_label.raise_()
            self._stream_empty_label.show()
        else:
            self._stream_empty_label.hide()

    # ---------- v0.3.11: streams-table filter (parity with Devices /
    # L2 Emulation / Stateful TCP tabs) ----------

    # Stable column-label allowlist for substring-match. Status icons
    # and numeric-only columns (sizes, L1) are intentionally excluded
    # so a needle like "1500" doesn't match a row's Max Size column
    # by accident — operators filter by config fields, not byte counts.
    _STREAM_FILTER_COLUMNS = (
        "Interface", "Name", "Frame Type", "VLAN",
        "L2", "L3", "L4", "RX Port", "Flow Tracking",
    )

    def _apply_stream_table_filter(self, *_args):
        """Hide stream-table rows whose allowlisted columns don't
        contain the current filter substring (case-insensitive).
        Empty filter → all rows visible.

        Re-invoked from `_do_update_stream_table` after every rebuild
        so the filter survives the periodic stats-driven refresh.
        Defensive — table or filter widget may not yet exist during
        early init / partial mixin construction.
        """
        table = getattr(self, "stream_table", None)
        if table is None:
            return
        edit = getattr(self, "_stream_filter_input", None)
        needle = (edit.text() if edit is not None else "").strip().lower()

        # Resolve allowlisted column names to current indices each
        # call — column order is stable today, but cheap to recompute
        # and survives any future reorder without a separate cache
        # invalidation hook.
        wanted = set(self._STREAM_FILTER_COLUMNS)
        cols = []
        for c in range(table.columnCount()):
            hi = table.horizontalHeaderItem(c)
            if hi is not None and hi.text() in wanted:
                cols.append(c)

        for r in range(table.rowCount()):
            if not needle:
                table.setRowHidden(r, False)
                continue
            match = False
            for c in cols:
                item = table.item(r, c)
                if item is None:
                    # Cell may host a widget (e.g. inline combo for
                    # Enabled / Flow Tracking) — fall back to that
                    # widget's accessible text if present.
                    w = table.cellWidget(r, c)
                    if w is not None:
                        txt = (
                            w.currentText().lower()
                            if hasattr(w, "currentText")
                            else (w.text().lower()
                                  if hasattr(w, "text") else "")
                        )
                        if txt and needle in txt:
                            match = True
                            break
                    continue
                if needle in (item.text() or "").lower():
                    match = True
                    break
            table.setRowHidden(r, not match)

    # ---------- dirty-edit tracking (#8) ----------

    def _dirty_streams(self) -> set:
        """Set of stream_ids with unapplied inline edits (lazy-init for mixin safety)."""
        if not hasattr(self, "_dirty_stream_ids"):
            self._dirty_stream_ids = set()
        return self._dirty_stream_ids

    def mark_stream_dirty(self, stream_id):
        """Flag a stream as having unapplied edits and refresh the Apply button cue."""
        if not stream_id:
            return
        self._dirty_streams().add(stream_id)
        self._refresh_apply_button_state()

    def clear_dirty_streams(self, keep=()):
        """Called from apply_stream after a sync. ``keep``: the stream_ids
        whose server did not get the edits."""
        self._dirty_streams().intersection_update(keep)
        self._refresh_apply_button_state()

    def _refresh_apply_button_state(self):
        """Tint the Apply button when there are unapplied edits."""
        btn = getattr(self, "apply_stream_button", None)
        if btn is None:
            return
        if self._dirty_streams():
            # "Edits pending" — amber border (matches the minimal-accent
            # pattern used elsewhere in the action bar) + a faint amber
            # tint on hover. Border-radius / padding match the baseline so
            # toggling clean<->dirty doesn't shift the button size.
            btn.setStyleSheet(
                "QPushButton { background-color: #ffffff; border: 1px solid #d97706; "
                "border-radius: 5px; padding: 0px; }"
                "QPushButton:hover { background-color: #fffbeb; border-color: #b45309; }"
                "QPushButton:pressed { background-color: #fef3c7; }"
            )
            btn.setToolTip(
                f"You have {len(self._dirty_streams())} unapplied edit(s). "
                "Click to sync them to the server."
            )
        else:
            btn.setStyleSheet(getattr(self, "_apply_button_default_style", ""))
            btn.setToolTip(
                "Sync your edits to the server. Restarts streams that are currently "
                "running and still enabled; stops streams you've just disabled."
            )

    # NOTE: an old setup_stream_start_stop_buttons() method used to live
    # here, hand-rolling a Start/Stop/Apply button row. It was orphaned
    # when setup_stream_section() took over the styled action bar, and
    # if anyone ever called it again it would silently re-bind
    # self.start_stream_button / .stop_stream_button / .apply_stream_button
    # to fresh unstyled QPushButtons, clobbering the action bar's icons
    # and the Apply button's dirty-state tracking. Removed in audit
    # cleanup batch (LOW #12).

    # ---------- table edit handlers ----------
    def handle_inline_edit(self, item):
        """
        Reliable inline edit handler:
          - Locates the stream by stream_id stored on the Name cell (col 2, Qt.UserRole).
          - Falls back to (port, name) if stream_id isn't present.
          - Updates self.streams first (source of truth), then normalizes the cell UI.
          - Avoids re-entrancy with QSignalBlocker and self._populating_table flag.
        """
        # Ignore programmatic changes during table population
        if getattr(self, "_populating_table", False):
            logger.warning(
                f"[INLINE EDIT] Dropped edit at row={item.row()} col={item.column()} "
                f"text={item.text()!r} — table is being populated"
            )
            return

        from PyQt5.QtCore import QSignalBlocker

        row = item.row()
        col = item.column()

        # Retrieve the Name cell (col 2) where we stash stream_id
        name_item = self.stream_table.item(row, 2)
        if not name_item:
            logger.warning(f"[INLINE EDIT] No name_item at row={row}, dropping")
            return

        stream_id = name_item.data(Qt.UserRole)

        # Locate the stream
        port = None
        stream = None
        if stream_id:
            # Preferred: lookup by stream_id
            for p, lst in getattr(self, "streams", {}).items():
                for s in lst:
                    if s.get("stream_id") == stream_id:
                        port, stream = p, s
                        break
                if stream:
                    break
        if not stream:
            # Fallback: use (port, name) — but the table's port column may show
            # "↳" for continuation rows (visual grouping), so resolve it through
            # the canonical port-key normalizer rather than naive equality.
            port_item = self.stream_table.item(row, 1)
            if not port_item:
                logger.warning(f"[INLINE EDIT] row={row} stream_id={stream_id!r} not found, no port_item either")
                return
            port_text = port_item.text().strip()
            port = self._port_key_of_row(name_item, port_text) or port_text
            current_name = name_item.text().strip()
            for s in self.streams.get(port, []):
                if s.get("protocol_selection", {}).get("name") == current_name or s.get("name") == current_name:
                    stream = s
                    break
            if not stream:
                logger.warning(
                    f"[INLINE EDIT] Could not locate stream at row={row} col={col} "
                    f"stream_id={stream_id!r} port={port_text!r} resolved_port={port!r} "
                    f"name={current_name!r}. self.streams keys: {list(self.streams.keys())}"
                )
                return

        ps = stream.setdefault("protocol_selection", {})

        # --- Column-specific updates ---
        if col == 2:
            # Name
            new_name = item.text().strip()
            if not new_name:
                # Revert to previous name if empty
                prev = ps.get("name", stream.get("name", ""))
                with QSignalBlocker(self.stream_table):
                    item.setText(prev)
                logger.info(f"[INLINE EDIT] Empty name rejected, reverted to {prev!r}")
                return
            old_name = stream.get("name") or ps.get("name") or ""
            # Update model first
            ps["name"] = new_name
            stream["name"] = new_name
            # Normalize UI text (no-op for valid name, but keeps things consistent)
            with QSignalBlocker(self.stream_table):
                item.setText(new_name)
            logger.info(
                f"[INLINE EDIT] Renamed stream on {port!r}: {old_name!r} -> {new_name!r} "
                f"(stream_id={stream.get('stream_id')!r})"
            )

        elif col == 3:
            # Enabled (typed Yes/No if not a combo)
            raw = item.text().strip().lower()
            val = raw in ("yes", "true", "1", "on", "y")
            ps["enabled"] = val
            stream["enabled"] = val
            # Normalize UI
            with QSignalBlocker(self.stream_table):
                item.setText("Yes" if val else "No")

        elif col == 8:
            # Fixed Size (must be positive integer)
            text = item.text().strip()
            try:
                size = int(text)
                if size <= 0:
                    raise ValueError
            except Exception:
                prev = int(ps.get("frame_size") or stream.get("frame_size") or 64)
                with QSignalBlocker(self.stream_table):
                    item.setText(str(prev))
                QMessageBox.warning(self, "Invalid Input", "Frame size must be a positive integer.")
                return
            # Update model first
            ps["frame_size"] = str(size)
            stream["frame_size"] = str(size)
            # Normalize UI
            with QSignalBlocker(self.stream_table):
                item.setText(str(size))

        elif col == 15:
            # Flow Tracking (typed Yes/No if not a combo)
            raw = item.text().strip().lower()
            val = raw in ("yes", "true", "1", "on", "y")
            ps["flow_tracking_enabled"] = val
            stream["flow_tracking_enabled"] = val
            # Normalize UI. Audit LOW #15: previous code was
            # `QSignalBlocker(self, )` — the trailing comma + `self`
            # blocked signals on the parent widget (probably the
            # main window) instead of the stream_table, so a Flow
            # Tracking inline edit could re-trigger the table's
            # itemChanged handler and recurse. Fixed to match the
            # other branches of this method (col 2/3/8/15) which
            # all correctly block self.stream_table.
            with QSignalBlocker(self.stream_table):
                item.setText("Yes" if val else "No")

        else:
            # Non-editable/unsupported column; ignore
            return

        # Optional: persist & notify server without repainting the whole table
        if hasattr(self, "send_inline_update_to_server") and port:
            try:
                self.send_inline_update_to_server(port, stream)
            except Exception as e:
                logger.warning(f"send_inline_update_to_server failed: {e}")

        # Flag the row as having unapplied edits so the Apply button highlights.
        if hasattr(self, "mark_stream_dirty"):
            self.mark_stream_dirty(stream.get("stream_id"))

        # Session save removed - only save on explicit user action (Save Session menu or Apply button)



    def handle_flow_tracking_change(self, value, row, port=None):
        """
        Flow Tracking combo change handler.
        Keeps model and UI in sync and updates both protocol_selection and top-level keys.
        """
        from PyQt5.QtCore import QSignalBlocker

        # Normalize input to boolean
        val = str(value).strip().lower() in ("yes", "true", "1", "on", "y")

        # Get stream_id from Name cell (col 2)
        name_item = self.stream_table.item(row, 2)
        if not name_item:
            return
        stream_id = name_item.data(Qt.UserRole)

        # Locate stream by ID (preferred)
        stream = None
        resolved_port = None
        if stream_id:
            for p, lst in getattr(self, "streams", {}).items():
                for s in lst:
                    if s.get("stream_id") == stream_id:
                        stream = s
                        resolved_port = p
                        break
                if stream:
                    break

        # Fallback: locate by (port, name) if no/unknown ID
        if not stream:
            if port is None:
                port_item = self.stream_table.item(row, 1)
                if not port_item:
                    return
                resolved_port = port_item.text().strip()
            else:
                resolved_port = port
            current_name = name_item.text().strip()
            for s in self.streams.get(resolved_port, []):
                if s.get("protocol_selection", {}).get("name") == current_name:
                    stream = s
                    break
            if not stream:
                return

        # Update both protocol_selection and top-level flags
        ps = stream.setdefault("protocol_selection", {})
        ps["flow_tracking_enabled"] = val
        stream["flow_tracking_enabled"] = val

        # Normalize the combo text without re-triggering
        combo = self.stream_table.cellWidget(row, 15)
        if combo is not None:
            combo.blockSignals(True)
            combo.setCurrentText("Yes" if val else "No")
            combo.blockSignals(False)

        # Persist / notify if hooks exist
        if hasattr(self, "send_inline_update_to_server") and resolved_port:
            try:
                self.send_inline_update_to_server(resolved_port, stream)
            except Exception as e:
                logger.warning(f"send_inline_update_to_server failed: {e}")

        # Session save removed - only save on explicit user action (Save Session menu or Apply button)

    def handle_enabled_combo_change(self, value, row):
        """Handle a state change on the row's Enabled checkbox.

        Despite the legacy method name, the cell widget is now a QCheckBox; `value`
        is a Qt.CheckState int from QCheckBox.stateChanged. Older Yes/No string values
        are still tolerated so any straggling combo cells don't crash the handler.
        """
        interface_item = self.stream_table.item(row, 1)
        name_item = self.stream_table.item(row, 2)
        if not interface_item or not name_item:
            return

        # Resolve the row's port via the canonical normalizer + stream_id
        # stash. The previous code did `self.streams.get(port, [])` with
        # the raw cell text — which is the bare iface name like
        # "ens5np0", never the canonical "TG 0 - Port: ens5np0" key. So
        # the loop body never matched any stream, the model was never
        # updated, and the inline-update POST never fired. Audit MED #7.
        stream_name = name_item.text().strip()
        stream_id = name_item.data(Qt.UserRole)
        port = self._port_key_of_row(name_item, interface_item.text().strip())
        if not port:
            logger.warning(
                f"[ENABLED-TOGGLE] Could not resolve port for row={row} "
                f"name={stream_name!r}; click ignored"
            )
            return

        if isinstance(value, str):
            new_enabled = value.strip().lower() in ("yes", "true", "1")
        else:
            new_enabled = bool(value)  # Qt.Checked == 2, Qt.PartiallyChecked == 1, Qt.Unchecked == 0

        # v0.5.408 (audit stream-M8): the K2 fix pattern — match by
        # stream_id when we have it (unique) and only fall back to
        # name-match when no sid is available. Two streams on the
        # same port sharing a name would silently toggle the wrong
        # one otherwise.
        _target_stream = None
        if stream_id:
            for _s in self.streams.get(port, []):
                if _s.get("stream_id") == stream_id:
                    _target_stream = _s
                    break
        if _target_stream is None:
            _candidates = [
                _s for _s in self.streams.get(port, [])
                if _s.get("name") == stream_name
                or _s.get("protocol_selection", {}).get("name") == stream_name
            ]
            if len(_candidates) == 1:
                _target_stream = _candidates[0]
            elif len(_candidates) > 1:
                logger.warning(
                    f"[ENABLED-TOGGLE] Refusing to toggle '{stream_name}' "
                    f"on '{port}' — {len(_candidates)} streams share this "
                    f"name and no stream_id in the row to disambiguate."
                )
                return
        if _target_stream is not None:
            _target_stream["enabled"] = new_enabled
            # Keep protocol_selection.enabled in sync — the server's
            # /traffic/start reads from there too, and a half-synced
            # state was the cause of "Apply doesn't pick up the
            # checkbox change" reports.
            _target_stream.setdefault("protocol_selection", {})["enabled"] = new_enabled
            logger.info(f"Stream '{stream_name}' on {port} enabled set to {new_enabled}")
            self.send_inline_update_to_server(port, _target_stream)
            if hasattr(self, "mark_stream_dirty"):
                self.mark_stream_dirty(_target_stream.get("stream_id"))

    def update_rx_port(self, port, stream, new_rx):
        """Update rx_port value for the stream."""
        stream["rx_port"] = new_rx.strip()
        logger.info(f"Updated rx_port for stream '{stream.get('name')}' on {port} to {new_rx}")

    def update_stream_status(self, row, color, stream_id=None):
        """Update the stream status icon for a specific row.

        Uses status_dot_icon() (inline QPainter circle) so the dot
        stays crisp/circular at any size — the 256×256 PNG sprite
        was anti-aliasing badly at 12-14px and rendering as a
        square block. Matches the initial-render path in
        server_section.py.

        v0.5.392 (audit streams H1): optional `stream_id` re-
        resolves the row against the current table before writing.
        Pre-fix, `start_stream` captured `row_by_id[sid] = row_idx`
        BEFORE pumping local `QEventLoop`s via `_fetch_orphans`
        (`_get_async`) and the reap-confirm `msg.exec_()`. A
        stats-driven `_do_update_stream_table` firing mid-pump
        shifts rows; the later `update_stream_status(r, ...)`
        painted a DIFFERENT stream green/red/yellow. When
        `stream_id` is provided, we walk the current table to
        find the row currently holding that id (Qt.UserRole stash
        on col 2) and use that instead of the stale `row` hint.
        Backwards compat: when `stream_id` is None or the row
        can't be resolved, we fall through to the original `row`.

        v0.5.407 (audit stats-Z1): SINK-level client-stop pin
        gate. Every color paint on the stream table goes through
        this method, so enforce the pin here as a last-resort
        override — no matter which of the six-plus paint call
        sites tries to write green (or blue) for a sid the
        operator just clicked Stop on, force red for the 15 s
        grace window. Start-path clears the pin first (via
        `_clear_client_stop`) so a legitimate restart still
        paints green. This is a belt-and-suspenders on top of
        W1 (poll path), W4 (in-place refresh), and Y1
        (structural rebuild) — any paint that slipped past
        those still gets caught here.
        """
        from utils.qicon_loader import status_dot_icon
        _target_row = row
        if stream_id is not None:
            try:
                for _r in range(self.stream_table.rowCount()):
                    _it = self.stream_table.item(_r, 2)
                    if _it is None:
                        continue
                    if _it.data(Qt.UserRole) == stream_id:
                        _target_row = _r
                        break
            except Exception:
                _target_row = row
        # v0.5.409 (audit stream-diag): log every paint with the
        # requested color, sid, row, whether we resolved to a
        # different row, and whether the Z1 pin gate fired. Grep
        # the log for `[STATE-PAINT]` to trace what turned any
        # given row green/red/yellow — and when.
        _sink_color_before = color
        _sink_pin_hit = False
        if stream_id is not None and color != "red":
            try:
                _pinned = getattr(self, "_client_stopped_streams", None)
                if _pinned:
                    _pin_ts = _pinned.get(stream_id)
                    if _pin_ts is not None:
                        import time as _t_z1
                        # v0.5.410 (audit stream-AA1): indefinite
                        # grace — was 15.0.
                        if _pin_ts is not None:
                            color = "red"
                            _sink_pin_hit = True
            except Exception:
                pass
        try:
            import traceback as _tb_diag
            _caller = ""
            _stack = _tb_diag.extract_stack(limit=3)
            if len(_stack) >= 2:
                _frame = _stack[-2]
                _caller = f"{_frame.name}@{_frame.lineno}"
            logger.debug(
                f"[STATE-PAINT] sid={stream_id} row_hint={row} "
                f"row_used={_target_row} color_req={_sink_color_before} "
                f"color_final={color} pin_hit={_sink_pin_hit} "
                f"caller={_caller}"
            )
        except Exception:
            pass
        status_item = QTableWidgetItem()
        status_item.setIcon(status_dot_icon(color, 14))
        status_item.setFlags(Qt.ItemIsEnabled)  # read-only
        status_item.setToolTip(self._COLOR_TO_LABEL.get(color, ""))
        self.stream_table.setItem(_target_row, 0, status_item)

    # ---------- copy/paste & CRUD ----------

    def _get_stream_by_port_and_name(self, port: str, stream_name: str):
        """Return the stream dict matching (port, name).

        Tolerates `port` being either the full self.streams key
        (``"TG 0 - Port: ens1f0"``) OR just the bare iface name
        (``"ens1f0"``) that the stream table's Interface cell shows. The
        bare-iface case is the one copy_selected_stream hits, since the
        '↳' continuation marker was removed and every row now displays the
        plain iface name. Falls back to find_port_key for normalization —
        same pattern remove_selected_stream uses.
        """
        # Fast path: exact key match.
        for s in self.streams.get(port, []):
            if s.get("protocol_selection", {}).get("name") == stream_name:
                return s
        # Fallback: normalize a bare iface to a full self.streams key.
        try:
            from traffic_client.stream_logic import find_port_key
            resolved = find_port_key(self.streams, port)
            if resolved and resolved != port:
                for s in self.streams.get(resolved, []):
                    if s.get("protocol_selection", {}).get("name") == stream_name:
                        return s
        except Exception:
            pass
        return None

    def _collect_selected_table_rows(self):
        """Return list of distinct integer row indices currently selected in the table."""
        # selectedRows() is already row-based due to SelectRows mode,
        # but make it robust if someone changes selection behavior later.
        rows = {idx.row() for idx in self.stream_table.selectionModel().selectedRows()}
        if not rows:
            # Fallback in case selection behavior changes to cells
            rows = {i.row() for i in self.stream_table.selectionModel().selectedIndexes()}
        # Ctrl+A also selects the rows that the filter hides.
        return sorted(r for r in rows if not self.stream_table.isRowHidden(r))

    def _on_stream_table_context_menu(self, pos):
        """Right-click on the stream table: the actions for the selected
        streams, or for the one under the mouse when it is not selected."""
        row = self.stream_table.rowAt(pos.y())
        if row >= 0 and row not in self._collect_selected_table_rows():
            self.stream_table.selectRow(row)
        menu = QMenu(self.stream_table)
        slots = {}
        for text, slot, needs_row in (
            ("Start", self.start_stream, True),
            ("Stop", self.stop_stream, True),
            (None, None, None),
            ("Edit...", self.edit_selected_stream, True),
            ("Copy", self.copy_selected_stream, True),
            ("Paste", self.paste_stream_to_interface, False),
            (None, None, None),
            ("Delete...", self.remove_selected_stream, True),
        ):
            if text is None:
                menu.addSeparator()
                continue
            action = menu.addAction(text)
            action.setEnabled(row >= 0 if needs_row else bool(
                getattr(self, "copied_streams", None)))
            slots[text] = slot
        chosen = menu.exec_(self.stream_table.viewport().mapToGlobal(pos))
        menu.deleteLater()
        if chosen is not None:
            slots[chosen.text()]()

    def _on_stream_table_double_click(self, row, column):
        """A double-click opens Edit, except on a cell that can be typed in."""
        item = self.stream_table.item(row, column)
        if item is None or item.flags() & Qt.ItemIsEditable:
            return
        self.stream_table.selectRow(row)
        self.edit_selected_stream()

    def _next_global_str_number(self, used_numbers: set) -> int:
        """Find the next available integer for names 'str<N>' across ALL ports."""
        n = 1
        while n in used_numbers:
            n += 1
        return n

    def _gather_used_str_numbers(self) -> set:
        """Scan all stream names across all ports to collect used numbers for 'str<N>'."""
        used = set()
        for stream_list in self.streams.values():
            for s in stream_list:
                nm = s.get("protocol_selection", {}).get("name", "")
                m = re.fullmatch(r"str(\d+)", nm)
                if m:
                    try:
                        used.add(int(m.group(1)))
                    except ValueError:
                        pass
        return used





    def copy_selected_stream(self):
        rows = self._collect_selected_table_rows()
        if not rows:
            QMessageBox.warning(self, "No Selection", "Please select one or more streams to copy.")
            return

        copied = []
        import copy
        for r in rows:
            iface_item = self.stream_table.item(r, 1)
            name_item = self.stream_table.item(r, 2)
            if not iface_item or not name_item:
                continue
            port = iface_item.text().strip()
            stream_name = name_item.text().strip()

            # Same 3-tier resolution remove_selected_stream uses:
            #   1) stream_id from name_item.UserRole — most reliable,
            #      survives renames and duplicate names across ports.
            #   2) (port, name) lookup — the helper now normalizes the
            #      bare iface ("ens1f0") to the full self.streams key
            #      ("TG 0 - Port: ens1f0") via find_port_key.
            src = None
            sid = name_item.data(Qt.UserRole)
            if sid:
                for _p, lst in self.streams.items():
                    for _s in lst:
                        if _s.get("stream_id") == sid:
                            src = _s
                            break
                    if src:
                        break
            if src is None and not sid:
                src = self._get_stream_by_port_and_name(port, stream_name)
            if src:
                c = copy.deepcopy(src)
                # ✅ strip any existing ids to avoid accidental reuse
                c.pop("stream_id", None)
                ps = c.get("protocol_selection", {})
                ps.pop("stream_id", None)
                copied.append(c)

        if not copied:
            QMessageBox.warning(self, "Copy Streams", "Unable to resolve the selected streams to copy.")
            return

        self.copied_streams = copied
        if len(copied) == 1:
            self.copied_stream = copied[0]
        else:
            if hasattr(self, "copied_stream"):
                delattr(self, "copied_stream")

        logger.info(f"[COPY] Prepared {len(self.copied_streams)} stream(s) for paste.")

    def paste_stream_to_interface(self):
        # Accept legacy single-copy clipboard if multi-copy is not present
        if not hasattr(self, 'copied_streams') or not self.copied_streams:
            if hasattr(self, 'copied_stream') and self.copied_stream:
                self.copied_streams = [self.copied_stream]
            else:
                QMessageBox.warning(self, "No Stream Copied", "Please copy one or more streams first.")
                return

        selected_items = self.server_tree.selectedItems()
        if not selected_items:
            QMessageBox.warning(self, "No Selection", "Please select a TG port to paste the stream(s).")
            return

        selected_item = selected_items[0]
        parent_item = selected_item.parent()
        if parent_item is None:
            QMessageBox.warning(self, "Invalid Selection", "Please select a TG port, not a server.")
            return

        # Properly define all names used below.
        # Server tree port items hold the bare iface name in text(0) (no
        # "Port:" prefix; see server_section.py update_server_tree). Other
        # paths in this codebase key self.streams as "TG N - Port: iface"
        # WITH the prefix (Add Stream, the streams DB schema, etc.). The
        # old code built `full_port_name = f"{tg_id} - {port_label}"`
        # which produced "TG 0 - enp13s0f0np0" — a NEW, mismatched key —
        # so pasted streams ended up orphaned from the per-port group
        # the Streams table and stats lookups expected. Rebuild the same
        # canonical "TG N - Port: iface" form Add Stream uses.
        #
        # tg_id resolution: the TG node in the tree no longer puts text
        # into text(0) — it sets a custom itemWidget(parent, 0) holding a
        # status icon + a QLabel with the "TG N" text. parent_item.text(0)
        # therefore returns "", which silently produced full_port_name
        # " - Port: eno8303" and pasted streams went nowhere. Mirror the
        # exact widget→label→server_interfaces fallback that
        # _do_update_stream_table uses.
        tg_id = ""
        try:
            tg_widget = self.server_tree.itemWidget(parent_item, 0)
            if tg_widget:
                from PyQt5.QtWidgets import QLabel
                # The TG node's itemWidget is a pixmap icon QLabel + a
                # text QLabel side by side. findChild(QLabel) returns the
                # FIRST one (the icon), whose text() is "" — so iterate
                # all QLabel children and pick the first with non-empty
                # text. The icon labels are always text-less in
                # update_server_tree, so this is robust today and stays
                # correct if a future tooltip ever lands on the icon.
                for lbl in tg_widget.findChildren(QLabel):
                    txt = (lbl.text() or "").strip()
                    if txt:
                        tg_id = txt
                        break
        except Exception:
            pass
        if not tg_id:
            # Fallback: derive from server_interfaces by parent index.
            try:
                idx = self.server_tree.indexOfTopLevelItem(parent_item)
                if 0 <= idx < len(getattr(self, "server_interfaces", [])):
                    srv = self.server_interfaces[idx]
                    tg_id = f"TG {srv.get('tg_id', '0')}"
            except Exception:
                pass
        # Last-resort fallback: legacy text(0) (in case some build still
        # uses the old plain-text TG node).
        if not tg_id:
            tg_id = parent_item.text(0).strip()
        if not tg_id:
            QMessageBox.warning(
                self, "Paste Streams",
                "Could not determine the TG chassis for the selected port "
                "(the tree's TG node had no resolvable label or index). "
                "Re-select the port and try again."
            )
            return
        raw_port_text = selected_item.text(0).strip()
        # Strip any incidental "Port: " prefix so tx_port_name is just iface
        tx_port_name = raw_port_text.replace("Port: ", "").strip()
        # Strip optional bullet prefix that some tree builds add
        if tx_port_name.startswith("• ") or tx_port_name.startswith("● "):
            tx_port_name = tx_port_name[2:].strip()
        # Sanity-guard: reject the streams-table continuation marker. It
        # should never appear in the server tree, but guarding here means
        # a regression elsewhere can't silently create a "TG 0 - Port: ↳"
        # ghost key in self.streams.
        if not tx_port_name or tx_port_name == "↳":
            QMessageBox.warning(
                self, "Invalid Port",
                f"Could not resolve a port name from the selected tree item "
                f"(got {raw_port_text!r}). Please pick a port from the server "
                f"tree, not a stream row.",
            )
            return
        full_port_name = f"{tg_id} - Port: {tx_port_name}"

        if full_port_name not in self.streams:
            self.streams[full_port_name] = []

        # Global name allocator for str<N> and a local set to prevent same-op ID collisions
        used_numbers = self._gather_used_str_numbers()
        local_used_ids = set()

        import copy

        pasted_count = 0
        for src in self.copied_streams:
            dst = copy.deepcopy(src)

            # Strip any stale IDs in payload
            dst.pop("stream_id", None)
            if "protocol_selection" in dst:
                dst["protocol_selection"].pop("stream_id", None)

            # Allocate a new unique display name (str<N>) across all ports
            n = self._next_global_str_number(used_numbers)
            used_numbers.add(n)
            new_name = f"str{n}"

            ps = dst.setdefault("protocol_selection", {})
            ps["name"] = new_name
            ps["enabled"] = True

            # Set RX port to the full "TG X - Port: iface" label for consistency
            rx_full = f"{tg_id} - Port: {tx_port_name}"
            ps["rx_port"] = rx_full

            # Top-level mirrors
            dst["name"] = new_name
            dst["enabled"] = True
            dst["status"] = "stopped"
            dst["rx_port"] = rx_full

            # Allocate a new stream_id with local collision guard
            new_id = self._alloc_stream_id(extra_used=local_used_ids) if hasattr(self, "_alloc_stream_id") else str(
                uuid.uuid4())
            dst["stream_id"] = new_id
            local_used_ids.add(new_id)

            self.streams[full_port_name].append(dst)
            pasted_count += 1
            logger.info(f"[PASTE] '{new_name}' -> {full_port_name}")

        # Clean up legacy single-copy to avoid stale state
        if hasattr(self, "copied_stream"):
            delattr(self, "copied_stream")

        # Final safety sweep and UI refresh
        if hasattr(self, "ensure_unique_stream_ids"):
            self.ensure_unique_stream_ids()
        self.update_stream_table()
        QMessageBox.information(self, "Paste Complete", f"Pasted {pasted_count} stream(s) to {full_port_name}.")

    def _all_stream_ids(self) -> set:
        ids = set()
        for lst in getattr(self, "streams", {}).values():
            for s in lst:
                sid = s.get("stream_id")
                if sid:
                    ids.add(sid)
        return ids
    def _alloc_stream_id(self, extra_used: set = None) -> str:
        """
        Return a new UUID string not present in current streams nor in extra_used.
        extra_used is a per-operation reservation set (e.g., within one multi-paste).
        """
        import uuid
        existing = set(self._all_stream_ids())
        if extra_used:
            existing |= set(extra_used)
        sid = str(uuid.uuid4())
        while sid in existing:
            sid = str(uuid.uuid4())
        return sid


    def ensure_unique_stream_ids(self, fix: bool = True) -> int:
        """
        Ensures every stream across all ports has a unique stream_id.
        Returns the count of IDs it created/repaired.
        """
        seen = set()
        repaired = 0
        for port, lst in getattr(self, "streams", {}).items():
            for s in lst:
                sid = s.get("stream_id")
                if (not sid) or (sid in seen):
                    if fix:
                        sid = self._alloc_stream_id(extra_used=seen)
                        s["stream_id"] = sid
                        repaired += 1
                seen.add(s.get("stream_id"))
        if repaired:
            logger.info(f"[STREAM-ID] Repaired {repaired} missing/duplicate stream_id(s).")
        return repaired

    def open_add_stream_dialog(self):
        # v0.5.392 (audit streams H3): re-entry guard. Pre-fix,
        # `open_add_stream_dialog` ran `dialog.exec()` without
        # disabling the Add Stream button or otherwise guarding
        # re-entry. A double-click on the button, or triggering
        # via keyboard mnemonic while the modal was already open,
        # could spawn a second AddStreamDialog on top of the
        # first — operator saved from the top dialog and the
        # bottom one lingered until Cancel was clicked, sometimes
        # persisting old-form data on top of the just-saved
        # stream. Fix: track `_add_stream_dialog_open` and refuse
        # a second entry. Cleared in a try/finally below so an
        # exception in the dialog can't leave the guard stuck.
        if getattr(self, "_add_stream_dialog_open", False):
            logger.debug("Add Stream dialog already open — ignoring re-entry")
            return
        self._add_stream_dialog_open = True
        try:
            self._open_add_stream_dialog_body()
        finally:
            self._add_stream_dialog_open = False

    def _open_add_stream_dialog_body(self):
        logger.debug(f"Add stream dialog requested")
        logger.debug(f"Has server_tree: {hasattr(self, 'server_tree')}")
        if hasattr(self, 'server_tree'):
            logger.debug(f"server_tree is not None: {self.server_tree is not None}")

        if not hasattr(self, 'server_tree') or self.server_tree is None:
            QMessageBox.warning(self, "Server Tree Error", "Server tree is not available. Please restart the application.")
            return
            
        selected_items = self.server_tree.selectedItems()
        logger.debug(f"Selected items count: {len(selected_items)}")
        if not selected_items:
            QMessageBox.warning(self, "No Selection", "Please select a TG port to add a stream.")
            return

        selected_item = selected_items[0]
        parent_item = selected_item.parent()

        if parent_item is None:
            QMessageBox.warning(self, "Invalid Selection", "Please select a TG port, not a server.")
            return

        # Extract TG ID from the custom widget in column 0 (not from item text)
        tg_id = ""
        tg_id_widget = self.server_tree.itemWidget(parent_item, 0)
        if tg_id_widget:
            # Find the QLabel containing the TG ID text
            from PyQt5.QtWidgets import QLabel
            tg_id_label = tg_id_widget.findChild(QLabel)
            if tg_id_label:
                tg_id_text = tg_id_label.text()
                tg_id = tg_id_text.replace("TG ", "").strip()
        
        # Fallback: try to get from item text if widget extraction failed
        if not tg_id:
            tg_id = parent_item.text(0).replace("TG ", "").strip()
        
        # If still no TG ID, try to find it from server_interfaces by matching server address
        if not tg_id:
            server_address = parent_item.text(1)  # Server address is in column 1
            for srv in self.server_interfaces:
                if srv.get("address") == server_address:
                    tg_id = str(srv.get("tg_id", "0"))
                    break
        
        port_name = selected_item.text(0).replace("Port: ", "").strip()
        # Remove radio symbol if present
        if port_name.startswith("• ") or port_name.startswith("● "):
            port_name = port_name[2:]  # Remove bullet prefix
        # Sanity-guard against bogus selections. The server tree never
        # holds "↳" — that's the streams-table continuation marker — but
        # reject it explicitly so a regression elsewhere can't silently
        # create a "TG 0 - Port: ↳" ghost key in self.streams. Same guard
        # for an empty selection (which would build "TG 0 - Port: ").
        if not port_name or port_name == "↳":
            QMessageBox.warning(
                self, "Invalid Port",
                f"Could not resolve a port name from the selected tree item "
                f"(got {selected_item.text(0)!r}). Please pick a port from "
                f"the server tree on the left.",
            )
            return
        full_port_name = f"TG {tg_id} - Port: {port_name}"
        logger.debug(f"Selected interface: {port_name}")
        logger.debug(f"Full port name: {full_port_name}")

        # Collect RX ports from online TGs (use cached interfaces to avoid blocking)
        server_interfaces = []
        for srv in self.server_interfaces:
            if not srv.get("online", True):
                continue
            tg = srv.get("tg_id", "0")
            
            # Use cached interfaces if available (fast, non-blocking)
            cached_interfaces = srv.get("interfaces", [])
            if cached_interfaces:
                ports = []
                for iface in cached_interfaces:
                    # Handle both dict and string formats
                    if isinstance(iface, dict):
                        name = iface.get("name", "")
                    else:
                        name = str(iface)
                    
                    if name == "lo":
                        logger.debug(f"Skipping loopback interface: {name}")
                    elif name == port_name:
                        logger.debug(f"Skipping selected TX interface: {name} (same as RX)")
                    else:
                        port_entry = f"TG {tg} - Port: {name}"
                        ports.append(port_entry)
                        logger.debug(f"Adding RX Port: {port_entry}")
                if ports:
                    server_interfaces.append({"tg_id": tg, "ports": ports})
            else:
                # No cached interfaces - try to fetch with short timeout (non-blocking)
                try:
                    # Use connection_manager if available for better timeout handling.
                    # Fall back to _get_async (QThread + local event loop)
                    # rather than bare requests.get so the UI stays
                    # responsive while we wait — same pattern as
                    # _post_traffic_async for /api/traffic/{start,stop}.
                    if hasattr(self, 'connection_manager') and self.connection_manager:
                        r = self.connection_manager.get(f"{srv['address']}/api/interfaces", timeout=1)
                    else:
                        r = self._get_async(f"{srv['address']}/api/interfaces", timeout=1)
                    if r.status_code == 200:
                        interfaces = r.json()
                        # Cache interfaces for future use
                        srv["interfaces"] = interfaces
                        ports = []
                        for iface in interfaces:
                            name = iface.get("name", "") if isinstance(iface, dict) else str(iface)
                            if name == "lo":
                                logger.debug(f"Skipping loopback interface: {name}")
                            elif name == port_name:
                                logger.debug(f"Skipping selected TX interface: {name} (same as RX)")
                            else:
                                port_entry = f"TG {tg} - Port: {name}"
                                ports.append(port_entry)
                                logger.debug(f"Adding RX Port: {port_entry}")
                        if ports:
                            server_interfaces.append({"tg_id": tg, "ports": ports})
                except requests.exceptions.Timeout:
                    logger.warning(f"Timeout fetching RX interfaces from {srv['address']} (using empty list)")
                except requests.exceptions.ConnectionError:
                    logger.warning(f"Connection error fetching RX interfaces from {srv['address']} (using empty list)")
                except Exception as e:
                    logger.warning(f"Failed to fetch RX interfaces from {srv['address']}: {e} (using empty list)")

        new_stream_id = str(uuid.uuid4())
        new_stream_data = {"stream_id": new_stream_id}
        logger.debug(f"Creating dialog for port: {full_port_name}")
        logger.debug(f"Server interfaces count: {len(server_interfaces)}")
        dialog = AddStreamDialog(self, full_port_name, server_interfaces=server_interfaces, stream_data=new_stream_data)
        logger.debug(f"Dialog created, about to show...")

        result = dialog.exec()
        logger.debug(f"Dialog result: {result} (QDialog.Accepted={QDialog.Accepted})")
        if result == QDialog.Accepted:
            stream_details = dialog.get_stream_details()
            if not stream_details.get("rx_port"):
                stream_details["rx_port"] = f"TG {tg_id} - Port: {port_name}"
            #stream_details["stream_id"] = stream_details.get("stream_id") or new_stream_id
            stream_details["stream_id"] = self._alloc_stream_id()

            if full_port_name not in self.streams:
                self.streams[full_port_name] = []

            protocol_section = stream_details.setdefault("protocol_selection", {})
            existing_names = [
                s.get("protocol_selection", {}).get("name", "") for s in self.streams[full_port_name]
            ]
            # v0.5.391 (audit streams G3): warn on auto-suffix.
            # Pre-fix, when the operator typed a name that
            # collided with an existing stream on the same port
            # (e.g. `bgp-flood` twice), the collision was silently
            # rewritten to `Stream_1`, `Stream_2`, ... with no
            # feedback — operator thought their name stuck and
            # the row appeared with the wrong label. Every
            # subsequent reference (Edit, Delete, stats join)
            # went to the ORIGINAL stream. Parity with v0.5.389
            # E3 (device tab name-collision warn). Track whether
            # the collision fired so we can surface a QMessageBox
            # naming the persisted name.
            _requested_name = protocol_section.get("name", "").strip()
            _was_empty = not _requested_name
            _was_collision = (
                (not _was_empty) and (_requested_name in existing_names)
            )
            stream_name = _requested_name
            if _was_empty or _was_collision:
                base = "Stream"
                idx = 1
                while f"{base}_{idx}" in existing_names:
                    idx += 1
                stream_name = f"{base}_{idx}"

            protocol_section["name"] = stream_name
            stream_details["name"] = stream_name

            if _was_collision:
                try:
                    QMessageBox.information(
                        self,
                        "Stream name changed",
                        f"A stream named {_requested_name!r} already "
                        f"exists on {full_port_name}. The new stream "
                        f"was saved as {stream_name!r} instead.\n\n"
                        f"If you meant to edit the existing stream, "
                        f"select it in the Streams table and use Edit "
                        f"— this new stream is separate."
                    )
                except Exception as _warn_exc:
                    logger.debug(f"[STREAM ADD] G3 warn skipped: {_warn_exc}")

            self.streams[full_port_name].append(stream_details)
            self.ensure_unique_stream_ids()
            logger.debug(f"Stream added for {full_port_name}: {stream_details}")
            logger.debug(f"Total streams in self.streams: {sum(len(streams) for streams in self.streams.values())}")
            logger.debug(f"Streams for this port: {len(self.streams[full_port_name])}")
            self.update_stream_table()

    def edit_selected_stream(self):
        selected_rows = self._collect_selected_table_rows()
        if not selected_rows:
            QMessageBox.warning(self, "No Selection", "Please select a stream to edit.")
            return

        try:
            row = selected_rows[0]
            interface_item = self.stream_table.item(row, 1)
            stream_name_item = self.stream_table.item(row, 2)
            if not interface_item or not stream_name_item:
                raise ValueError("The selected row does not contain valid stream data.")

            tx_port_text = interface_item.text().strip()
            stream_name = stream_name_item.text().strip()

            # Resolve the row to a port key in self.streams. The Streams table
            # collapses multiple streams sharing one port into a "header row"
            # with the iface name + a "↳" continuation row for each
            # subsequent stream — see server_section.py setItem(row, 1, "↳").
            # If the user picked a continuation row, interface_item.text() is
            # literally "↳" which never matches any key. Three-tier resolution:
            #
            #   1. Preferred: stream_id stashed on the name cell's UserRole,
            #      then walk self.streams to find which port owns it.
            #   2. Fallback A: continuation row → read iface from tooltip
            #      (server_section sets it to the bare iface name).
            #   3. Fallback B: header row → use the visible text directly.
            #
            # All three feed the canonical find_port_key normalizer instead
            # of reinventing the per-key matching loop.
            from traffic_client.stream_logic import find_port_key
            tx_port = None
            stream_id = stream_name_item.data(Qt.UserRole)
            original = None
            if stream_id:
                for p, lst in self.streams.items():
                    for s in lst:
                        if s.get("stream_id") == stream_id:
                            tx_port, original = p, s
                            break
                    if original:
                        break

            # Not for a row with an id: another server can have the same names.
            if not tx_port and not stream_id:
                resolve_text = tx_port_text
                if resolve_text == "↳":
                    # Continuation row: tooltip has the real iface name.
                    resolve_text = (interface_item.toolTip() or "").strip()
                tx_port = find_port_key(self.streams, resolve_text)

            if not tx_port:
                available_keys = list(self.streams.keys())
                raise KeyError(
                    f"TX Port '{tx_port_text}' could not be resolved to any "
                    f"stream port. Available keys: {available_keys}"
                )

            if original is None:
                original = next(
                    (s for s in self.streams[tx_port]
                     if s.get("protocol_selection", {}).get("name") == stream_name
                     or s.get("name") == stream_name),
                    None
                )
            if not original:
                raise KeyError(f"Stream '{stream_name}' not found under '{tx_port}'.")

            # Cancel any pending duration-expiry auto-stop timer for this
            # stream — its state is about to change (potentially a new
            # duration), and a stale timer firing later would issue an
            # orphan /stop for the old config.
            if hasattr(self, "_cancel_auto_stop_timer"):
                self._cancel_auto_stop_timer(original.get("stream_id"))

            import copy
            stream_data = copy.deepcopy(original)

            # flatten protocol_selection into top-level for dialog convenience
            protocol_section = stream_data.get("protocol_selection", {})
            for k, v in protocol_section.items():
                if k not in stream_data:
                    stream_data[k] = v

            tx_port_name = tx_port.split(" - Port:")[-1].strip()
            server_interfaces = []
            for srv in self.server_interfaces:
                tid = srv.get("tg_id", "0")
                try:
                    # Fast path: cached interfaces. Avoids the per-TG GET
                    # entirely when the server tree has already populated
                    # them — opens the dialog instantly in the common case.
                    cached = srv.get("interfaces") or []
                    if cached:
                        rx_ports = [
                            (iface.get("name") if isinstance(iface, dict) else str(iface))
                            for iface in cached
                        ]
                        rx_ports = [n for n in rx_ports if n and n != "lo" and n != tx_port_name]
                        server_interfaces.append({"tg_id": tid, "ports": rx_ports})
                        continue
                    if not srv.get("online", True):
                        continue
                    # Cold path: fetch via _get_async (QThread + local
                    # event loop) so the UI keeps repainting while we
                    # wait. Previously this was a sync requests.get with
                    # timeout=5 — the dialog took up to 5s to open
                    # whenever any TG was unreachable.
                    r = self._get_async(f"{srv['address']}/api/interfaces", timeout=3)
                    rx_ports = []
                    for iface in r.json():
                        name = iface["name"]
                        if name != "lo" and name != tx_port_name:
                            rx_ports.append(name)
                    server_interfaces.append({"tg_id": tid, "ports": rx_ports})
                except Exception as e:
                    logger.error(f"Failed to fetch RX interfaces from {srv['address']}: {e}")

            dialog = AddStreamDialog(
                parent=self, interface=tx_port, stream_data=stream_data, server_interfaces=server_interfaces
            )

            if dialog.exec() == QDialog.Accepted:
                edited = dialog.get_stream_details()
                edited_rx = edited.get("rx_port")
                if not edited:
                    QMessageBox.warning(self, "Edit Stream", "No changes were made.")
                    return
                if not edited_rx or edited_rx == "Same as TX Port":
                    edited["rx_port"] = tx_port

                # v0.5.112: keys that MUST live at the top level of
                # the stream dict — the server's /api/traffic/start
                # reads them from there. Pre-fix the iteration loop
                # below routed every dialog top-level key into
                # protocol_selection, so the operator's "RX: DPDK
                # (rx_worker)" selection silently degraded to Scapy
                # (server's _maybe_start_dpdk_rx_for_stream reads
                # stream_data.get("rx_engine") at the top level —
                # protocol_selection.rx_engine was invisible to it).
                # Promote all engine + DPDK config keys explicitly.
                _TOP_LEVEL_ENGINE_KEYS = (
                    "engine", "rx_engine", "dpdk_enable",
                    "dpdk_multi_instance", "dpdk_tx_cores",
                    "rx_pci_bdf", "enable_timestamps", "rdma",
                )
                updated = {
                    "stream_id": original.get("stream_id"),
                    "status": original.get("status", "stopped"),
                    "rx_port": edited.get("rx_port", tx_port),
                    "flow_tracking_enabled": edited.get("flow_tracking_enabled", False),
                    "protocol_selection": {},
                    "protocol_data": edited.get("protocol_data", {}),
                    "rocev2": edited.get("rocev2", {}),
                    "uec": edited.get("uec", {}),
                    "override_settings": edited.get("override_settings", {}),
                    "stream_rate_control": edited.get("stream_rate_control", {})
                }
                # Carry over engine/dpdk/rx config when the dialog
                # produced it. Skip absent keys so we don't overwrite
                # legitimately unset values with None.
                for _k in _TOP_LEVEL_ENGINE_KEYS:
                    if _k in edited:
                        updated[_k] = edited[_k]

                for k, v in edited.items():
                    if k not in updated and k not in {
                        "protocol_data", "rocev2", "uec", "override_settings",
                        "stream_rate_control", "rx_port", "stream_id", "status", "flow_tracking_enabled"
                    } and k not in _TOP_LEVEL_ENGINE_KEYS:
                        updated["protocol_selection"][k] = v

                # Preserve protocol_selection fields from the original
                # stream that the dialog didn't surface back. Without
                # this, fields the user inline-edited BEFORE opening
                # Edit Stream (frame_size most commonly) — but didn't
                # touch in the dialog — got silently overwritten by
                # whatever defaults the dialog produced. Audit fix:
                # only pull from original.protocol_selection for keys
                # not already set by the edited form, so the dialog's
                # explicit changes still win.
                original_ps = original.get("protocol_selection", {}) or {}
                for k, v in original_ps.items():
                    if k not in updated["protocol_selection"]:
                        updated["protocol_selection"][k] = v

                # Start looks for the PCAP file at the top level.
                if "pcap_stream" in edited:
                    updated["pcap_stream"] = edited["pcap_stream"]

                if "flow_tracking_enabled" in edited:
                    updated["protocol_selection"]["flow_tracking_enabled"] = edited["flow_tracking_enabled"]
                updated["flow_tracking_enabled"] = edited.get("flow_tracking_enabled", False)

                # v0.5.391 (audit streams G2): persist the dialog's
                # NEW name. Pre-fix, this line unconditionally set
                # `updated["protocol_selection"]["name"] = stream_name`
                # — but `stream_name` was captured from the ORIGINAL
                # table cell at line ~1268, before the dialog opened.
                # Any rename the operator typed in Edit Stream was
                # SILENTLY DISCARDED here (the loop above at ~:1424
                # DID put edited["name"] into protocol_selection, but
                # this line then overwrote it). Also pre-fix, the
                # top-level `updated["name"]` was never set, so
                # `stream.get("name")` returned None on subsequent
                # reads and callers that read the top-level field
                # (server_section stream_id resolver) misbehaved.
                # Fix: prefer the dialog's `edited["name"]`, fall
                # back to the captured cell name only if the dialog
                # somehow didn't return one; write BOTH the top-level
                # `name` AND `protocol_selection.name`.
                _new_name = (
                    (edited.get("name") if isinstance(edited, dict) else None)
                    or updated["protocol_selection"].get("name")
                    or stream_name
                )
                updated["name"] = _new_name
                updated["protocol_selection"]["name"] = _new_name

                # v0.5.391 (audit streams G2): match target row by
                # stream_id, NOT by name — the rename above would
                # otherwise break this lookup (the row's name in
                # `self.streams[tx_port]` still holds the old name
                # until we replace it here). Fall back to the
                # original-name match for legacy rows without a
                # stream_id (which shouldn't exist anymore but the
                # fallback is cheap).
                _orig_sid = original.get("stream_id") if original else None
                _replaced = False
                for i, s in enumerate(self.streams[tx_port]):
                    if _orig_sid and s.get("stream_id") == _orig_sid:
                        self.streams[tx_port][i] = updated
                        _replaced = True
                        break
                if not _replaced:
                    for i, s in enumerate(self.streams[tx_port]):
                        if s.get("protocol_selection", {}).get("name") == stream_name:
                            self.streams[tx_port][i] = updated
                            break

                # As after an edit in the table: Apply has to send it.
                if any(original.get(k) != v for k, v in updated.items()):
                    self.mark_stream_dirty(updated["stream_id"])
                self.update_stream_table()
                logger.info(
                    f"Stream renamed {stream_name!r} → {_new_name!r} "
                    f"(v0.5.391 G2)"
                    if _new_name != stream_name
                    else f"Stream '{_new_name}' updated successfully."
                )

        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to edit the stream: {e}")

    def remove_selected_stream(self):
        selected_rows = self._collect_selected_table_rows()
        if not selected_rows:
            QMessageBox.warning(self, "No Selection", "Please select a stream to remove.")
            return

        # v0.5.372 (audit stream-delete-no-confirm): pre-fix this
        # method iterated selected_rows and deleted each in place
        # with only a post-hoc "Stream Removed" INFORMATION popup
        # — no chance for the operator to abort. Multi-select +
        # accidental button click = silent bulk data loss. Add a
        # QMessageBox.question gate that lists the names + count
        # before doing any work. Follows the pattern of
        # devices_tab.py's proper delete-device confirm.
        #
        # v0.5.391 (audit streams G4 + G5): TWO more bugs on this
        # path:
        #   G4  The delete predicate at ~:1617 filtered
        #       `self.streams[port_key]` by `.protocol_selection.
        #       name == stream_name`. Any TWO streams sharing that
        #       name on the same port (an operator import + a
        #       fresh Add with the same string, or two identical
        #       templates) BOTH got deleted with one row-click.
        #       Fix: delete by stream_id (the row's UserRole stash
        #       is authoritative and unique).
        #   G5  `selected_rows` was captured BEFORE the confirm
        #       QMessageBox at ~:1555. The modal spins the event
        #       loop; a 500 ms-debounced `_do_update_stream_table`
        #       or SSE reload during the confirm rebuilds the
        #       table, and the row indices used at ~:1568 read
        #       Name/Interface cells that now belong to DIFFERENT
        #       streams. Same shape as v0.5.388 D1 (device
        #       multi-delete). Fix: snapshot (stream_id, name,
        #       port_key) up-front BEFORE the confirm modal; act
        #       on the snapshot afterwards.
        from traffic_client.stream_logic import find_port_key
        _targets = []  # [(stream_id, name, port_key)]
        for _r in selected_rows:
            _iface_item = self.stream_table.item(_r, 1)
            _name_item = self.stream_table.item(_r, 2)
            if not _iface_item or not _name_item:
                continue
            _iface_text = _iface_item.text().strip()
            _sname = _name_item.text().strip()
            _sid = _name_item.data(Qt.UserRole)
            # Resolve the port key using the same 3-tier logic as
            # edit_selected_stream. Do it NOW, before the modal.
            _port_key = None
            if _sid:
                for _p, _lst in self.streams.items():
                    if any(_s.get("stream_id") == _sid for _s in _lst):
                        _port_key = _p
                        break
            if not _port_key:
                _resolve_text = _iface_text
                if _resolve_text == "↳":
                    _resolve_text = (_iface_item.toolTip() or "").strip()
                _port_key = find_port_key(self.streams, _resolve_text)
            _targets.append((_sid, _sname, _port_key, _iface_text))
        _count = len(_targets)
        if _count == 0:
            QMessageBox.warning(self, "No Selection", "Nothing valid to remove.")
            return
        # v0.5.408 (audit stream-H4): identify RUNNING streams among
        # the targets so the confirm text is accurate AND so we send
        # a real /api/traffic/stop before dropping them from the
        # local dict. Pre-fix, deleting a running stream orphaned
        # its tx_worker on the server — the exact class of orphan
        # the Start-preflight modal is supposed to warn about — and
        # the confirm dialog LIED ("removes from BOTH desktop AND
        # server"). Now we actually stop first, then delete.
        _running_targets = []  # [(sid, name, port_key, iface_text)]
        for _sid, _sname, _pk, _iface in _targets:
            if not _pk or not _sid:
                continue
            for _s in self.streams.get(_pk, []):
                if _s.get("stream_id") == _sid and _s.get("status") == "running":
                    _running_targets.append((_sid, _sname, _pk, _iface))
                    break
        _preview = "\n".join(f"  - {_t[1]}" for _t in _targets[:8])
        if _count > 8:
            _preview += f"\n  ... and {_count - 8} more"
        _running_note = ""
        if _running_targets:
            _running_note = (
                f"\n\n{len(_running_targets)} of these stream(s) are "
                f"currently RUNNING and will be stopped on the server "
                f"first."
            )
        if QMessageBox.question(
            self,
            "Remove Stream" if _count == 1 else f"Remove {_count} Streams",
            f"Delete {_count} stream(s)?\n\n{_preview}"
            f"{_running_note}\n\n"
            f"This removes the stream from the desktop client. "
            f"It cannot be undone.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        ) != QMessageBox.Yes:
            return

        # v0.5.408 (audit stream-H4): stop any running targets on
        # the server BEFORE we drop them locally. Group by server so
        # we send one batched /stop per server (mirrors stop_stream
        # / stop_all_streams). If the stop fails we surface it and
        # still proceed with the local delete (the user's intent was
        # clear); the server may have orphans afterward but at least
        # they were told.
        _delete_errors = []
        if _running_targets:
            _by_server = {}  # server_url -> [ {interface, stream_id, stream_name} ]
            for _sid, _sname, _pk, _iface in _running_targets:
                # Extract TG id + interface from the port_key.
                try:
                    _tg_id = _pk.split(" - ")[0].strip().replace("TG ", "")
                    _wire_iface = _pk.split(" - ")[-1].strip()
                    if "Port:" in _wire_iface:
                        _wire_iface = _wire_iface.replace("Port:", "").strip()
                except Exception:
                    continue
                _server = next(
                    (s for s in getattr(self, "server_interfaces", [])
                     if str(s.get("tg_id")) == _tg_id),
                    None,
                )
                if not _server or not _server.get("address"):
                    continue
                _by_server.setdefault(_server["address"], []).append({
                    "interface": _wire_iface,
                    "stream_id": _sid,
                    "stream_name": _sname,
                })
            for _server_url, _items in _by_server.items():
                try:
                    _resp = self._post_traffic_async(
                        _server_url, "stop",
                        {"streams": _items}, timeout=15,
                    )
                    if not _resp.ok:
                        _delete_errors.append(
                            f"{_server_url}: HTTP {_resp.status_code}"
                        )
                    else:
                        logger.info(
                            f"[DELETE] Stopped {len(_items)} running "
                            f"stream(s) on {_server_url} before delete"
                        )
                except Exception as _e:
                    _delete_errors.append(f"{_server_url}: {_e}")

        try:
            for _sid, stream_name, port_key, _iface_text in _targets:
                if not port_key:
                    QMessageBox.warning(
                        self, "Error",
                        f"Interface '{_iface_text}' not found in streams. "
                        f"Available: {list(self.streams.keys())[:3]}..."
                    )
                    continue

                logger.info(
                    f"Removing stream '{stream_name}' "
                    f"(id={_sid}) from port '{port_key}'"
                )

                # Cancel any pending auto-stop timer for the stream.
                # v0.5.391 (G4): cancel by stream_id (not name) so
                # we don't cancel a same-named sibling's timer.
                if hasattr(self, "_cancel_auto_stop_timer") and _sid:
                    self._cancel_auto_stop_timer(_sid)

                # v0.5.391 (G4): delete by stream_id when available,
                # falling back to name-match only for legacy rows
                # without a stream_id.
                if _sid:
                    self.streams[port_key] = [
                        s for s in self.streams.get(port_key, [])
                        if s.get("stream_id") != _sid
                    ]
                else:
                    self.streams[port_key] = [
                        s for s in self.streams.get(port_key, [])
                        if s.get("protocol_selection", {}).get("name") != stream_name
                    ]

                # If no streams left for this port, remove the port key
                if port_key in self.streams and not self.streams[port_key]:
                    del self.streams[port_key]

            # Session save removed - only save on explicit user action (Save Session menu or Apply button)
            self.update_stream_table()
            if _delete_errors:
                QMessageBox.warning(
                    self, "Stream Removed (server stop failed)",
                    "Selected streams removed from the desktop client. "
                    "The server-side stop request failed for:\n\n"
                    + "\n".join(f"  • {_e}" for _e in _delete_errors)
                    + "\n\nAny running tx_workers may now be orphaned. "
                    "Use the Start-preflight orphan reaper to clean up."
                )
            else:
                QMessageBox.information(self, "Stream Removed", "Selected streams have been removed.")
        except Exception as e:
            QMessageBox.critical(self, "Error", f"An error occurred while removing the stream: {e}")
