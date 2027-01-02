# traffic_client/main.py
import logging
import os

# Configure logging early - set to INFO to reduce verbosity
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
# Disable DEBUG messages from urllib3 and other verbose libraries
logging.getLogger('urllib3').setLevel(logging.WARNING)
logging.getLogger('requests').setLevel(logging.WARNING)
# urllib3.connectionpool emits a WARNING for every retry attempt
# ("Retrying (Retry(total=2, ...)) after connection broken by ..."). On a busy
# server those fire 5-10x/min as requests cross their timeouts before the
# retry layer recovers them. The retries are working as designed; the warnings
# are internal chatter. Push to ERROR — final, unrecoverable failures still
# surface through application code (which logs them at INFO/ERROR itself).
logging.getLogger('urllib3.connectionpool').setLevel(logging.ERROR)

logger = logging.getLogger(__name__)

from PyQt5.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QTabWidget, QSplitter,
    QMenu, QAction, QApplication, QDockWidget, QPushButton
)

from PyQt5 import QtCore
from PyQt5.QtCore import QTimer, Qt
from PyQt5.QtGui import QKeySequence

# Ensure Qt knows about QVector<int> when signals cross threads (older PyQt builds may lack the helper)
if hasattr(QtCore, "qRegisterMetaType"):
    QtCore.qRegisterMetaType('QVector<int>')
from widgets.devices_tab import DevicesTab
from widgets.topology_tab import TopologyTab
from capture_client import PacketCaptureClient
from traffic_client.menu_actions import TrafficGenClientMenuAction
from traffic_client.packet_capture import TrafficGenClientPacketCapture
from traffic_client.server_section import TrafficGenClientServerSection
from traffic_client.statistics_section import TrafficGenClientStatisticsSection
from traffic_client.stream_logic import TrafficGenClientStreamLogic
from traffic_client.stream_control import TrafficGenClientStreamControl
from traffic_client.dpdk_menu_actions import TrafficGenClientDPDKMenuActions
from traffic_client.rdma_menu_actions import TrafficGenClientRDMAMenuActions
from traffic_client.server_retry_workers import ServerRetryWorker, HealthCheckWorker, ConnectionManager
from utils import client_update, server_login
from utils.server_manager import ServerManager
from utils.device_server_migration import DeviceServerMigration


class TrafficGeneratorClient(
    QMainWindow,
    TrafficGenClientMenuAction,
    TrafficGenClientPacketCapture,
    TrafficGenClientServerSection,
    TrafficGenClientStatisticsSection,
    TrafficGenClientStreamLogic,
    TrafficGenClientStreamControl,
    TrafficGenClientDPDKMenuActions,
    TrafficGenClientRDMAMenuActions,
):
    # AI menu actions will be added via mixin
    pass
    def __init__(self, server_url=None, server_explicitly_provided=False):
        super().__init__()
        # Stash the canonical title so the resize-driven dimension
        # readout (_update_section_size_readout) can rebuild from a
        # clean base each time instead of appending to an
        # ever-growing string.
        #
        # v0.3.11: the base title now also reflects the active session
        # file basename (Save As / Load From can swap it) and a
        # dirty-marker asterisk when a save is in flight or pending.
        # _update_window_title() recomputes this and triggers the
        # size-readout to re-render; we set the path default here so
        # the title shows the correct file from boot, and the menu
        # actions / save / load paths call _update_window_title()
        # whenever the path or dirty state changes.
        #
        # v0.4.7: restore from QSettings before falling back to the
        # default. Operator-reported: opened the app, expected to see
        # the streams + TGs they'd been working on, got TG 0 with
        # nothing else. Root cause: they'd used Save As / Load From
        # to point the active session at a non-default file (e.g.
        # ~/Desktop/NetGen/session.json), but `_current_session_path`
        # was reset to the default `~/Documents/OSTG/session.json`
        # on every launch — so load_session() always opened the
        # (empty) default file. The user's recent work was on disk,
        # just at a different path the app had forgotten about.
        try:
            from utils.path_utils import get_session_file_path
            from PyQt5.QtCore import QSettings
            import os as _os
            default_path = get_session_file_path()
            persisted = QSettings().value(
                "current_session_path", "", type=str,
            )
            # Honor the persisted path only if it still exists on
            # disk. A moved / deleted file would otherwise wedge the
            # app at startup — better to silently fall back to the
            # default and let the operator pick a new file via Load
            # From… if they want.
            if persisted and _os.path.exists(persisted):
                self._current_session_path = persisted
            else:
                if persisted:
                    logger.info(
                        f"[STARTUP] persisted session path "
                        f"{persisted!r} no longer exists; falling "
                        f"back to default {default_path!r}"
                    )
                self._current_session_path = default_path
        except Exception:
            self._current_session_path = None
        # v0.3.11: auto-save opt-in. Default False so removing a row
        # while experimenting doesn't silently commit the deletion to
        # the active session file. QSettings-persisted so the
        # operator's choice survives a restart. File → Auto-save
        # Session toggles it. When OFF, only Ctrl+S / Save As writes.
        try:
            from PyQt5.QtCore import QSettings
            self._auto_save_enabled = QSettings().value(
                "auto_save_enabled", False, type=bool,
            )
        except Exception:
            self._auto_save_enabled = False
        # v0.3.11: unsaved-edits flag — set True whenever the
        # auto-save gate suppresses a save_session() call, cleared
        # on every successful write. closeEvent reads this to decide
        # whether to prompt "Save before quitting?". Title bar's
        # asterisk also reads it. NOT persisted — a fresh launch is
        # always clean.
        self._has_unsaved_edits = False
        self._base_window_title = "Netgen Traffic Generator"
        # _update_window_title() bakes the session basename into
        # _base_window_title; called here so the first paint shows
        # the right file. Defensive — the helper isn't wired in via
        # mixin yet if mixin order ever changes, so swallow failures.
        try:
            self._update_window_title()
        except Exception:
            self.setWindowTitle(self._base_window_title)
        self.setGeometry(100, 100, 1400, 800)
        # Track which widgets we've installed the section-size event
        # filter on, so we don't double-install if the layout is rebuilt.
        self._section_size_filter_installed = set()

        self.streams = {}
        self._last_statistics = {}
        self._last_stream_stats = {}
        self.server_interfaces = []
        self.failed_servers = []
        self.removed_interfaces = set()
        self.removed_servers = set()  # Track removed servers
        self.selected_servers = []
        self.capture_client = PacketCaptureClient()
        self.capturing_interface = None
        self.capture_filepath = None
        self.copied_stream = None
        self.copied_streams = []  # Initialize copied streams list
        self.all_devices = {}
        self._is_closing = False  # Flag to prevent new operations during shutdown
        self._force_quit_called = False  # Prevent multiple force_quit executions
        
        # Store the server URL for later use (will be added after session is loaded)
        self.server_url = server_url
        # Track if server was explicitly provided via command line (to skip loading from session.json)
        self.server_url_from_cli = server_explicitly_provided
        # Store original servers from session.json to preserve them when saving in CLI mode
        self.original_session_servers = []
        
        # Initialize enhanced connection management
        self.connection_manager = ConnectionManager()
        self.server_retry_worker = None
        self.health_check_worker = None
        self.retry_timer = None
        
        # Initialize ServerManager for multi-server support
        self.server_manager = ServerManager()

        # Root layout
        self.central_widget = QWidget()
        self.setCentralWidget(self.central_widget)
        self.main_layout = QVBoxLayout(self.central_widget)

        # v0.5.183: license expiry banner at the top of the window.
        # Hidden unless the license is in the ≤7-day / grace / invalid
        # zone. Dismissible per-day.
        try:
            from widgets.license_banner import LicenseBanner
            self.license_banner = LicenseBanner(parent=self)
            self.license_banner.renew_clicked.connect(
                self.show_license_dialog)
            self.main_layout.addWidget(self.license_banner)
            self.license_banner.refresh()
        except Exception as _e:
            logging.warning(
                f"[MAIN] License banner unavailable: {_e}")

        self.setup_menu_bar()

        # DPDK readiness chip in the status bar (right-aligned). Polls
        # /api/dpdk/status every 30 s so an operator never has to ask
        # "is DPDK going to work today?" before enabling Use-DPDK on a
        # stream. v0.2.76 — addresses BLOCKER #3 from the DPDK audit.
        # Guarded — a construction failure can't block the main window.
        try:
            from widgets.dpdk_readiness_chip import DpdkReadinessChip
            def _resolve_url():
                try:
                    return (self.get_server_url(silent=True)
                            if hasattr(self, "get_server_url") else None)
                except Exception:
                    return None
            self.dpdk_chip = DpdkReadinessChip(_resolve_url, parent=self)
            # v0.3.11: click the chip to open Setup DPDK. The
            # chip exposes a `clicked` signal so red/amber operators
            # can fix the issue without hunting through Tools→DPDK.
            try:
                self.dpdk_chip.clicked.connect(self.show_dpdk_make_ready_dialog)
            except Exception as _e:
                logging.debug(f"[MAIN] DPDK chip click wiring failed: {_e}")
            self.statusBar().addPermanentWidget(self.dpdk_chip)
        except Exception as _e:
            logging.warning(f"[MAIN] DPDK readiness chip unavailable: {_e}")

        # v0.5.169: orphan-worker status chip. Polls every registered
        # TG's /api/streams/orphans every 10 s, shows "🧟 N orphans"
        # when any are detected. Click → reap dialog. Hidden when
        # zero. Operator no longer needs to ssh + ps to discover
        # untracked tx/rx_worker procs eating their HCAs.
        try:
            from widgets.orphan_chip import OrphanChip

            def _resolve_all_server_urls():
                try:
                    urls = []
                    for s in (getattr(self, "server_interfaces",
                                      None) or []):
                        addr = s.get("address")
                        if addr:
                            urls.append(str(addr))
                    return urls
                except Exception:
                    return []

            self.orphan_chip = OrphanChip(
                _resolve_all_server_urls, parent=self)
            self.statusBar().addPermanentWidget(self.orphan_chip)
        except Exception as _e:
            logging.warning(
                f"[MAIN] Orphan chip unavailable: {_e}")

        # v0.5.183: license status chip. Green = licensed, amber =
        # trial or ≤30 days remaining, red = unlicensed/expired.
        # Click opens Help → License Status.
        try:
            from widgets.license_chip import LicenseChip
            self.license_chip = LicenseChip(parent=self)
            try:
                self.license_chip.clicked.connect(
                    self.show_license_dialog)
                self.license_chip.signed_out.connect(
                    lambda _why: self._refresh_licensed_actions())
            except Exception as _e:
                logging.debug(
                    f"[MAIN] License chip click wiring failed: {_e}")
            self.statusBar().addPermanentWidget(self.license_chip)
        except Exception as _e:
            logging.warning(
                f"[MAIN] License chip unavailable: {_e}")


        from traffic_client.ai_menu_actions import TrafficGenClientAIMenuActions
        TrafficGenClientAIMenuActions.setup_ai_menu(self)

        # Top section: server tree (left) + tabs (right). Lives in the central widget.
        self.top_section = QSplitter(Qt.Horizontal)

        # Server section on the left
        self.setup_server_section()

        # Tabs on the right. Flat tab style — text-only labels with a
        # colored underline on the active tab. Reverted to this from
        # the card-style attempt in e5ba822 per user preference.
        self.tab_widget = QTabWidget()
        self.streams_tab = QWidget()
        self.devices_tab = DevicesTab(self)
        # Topology tab — read-only fabric view derived from device DB.
        # Adds a Refresh button; nothing polls in the background.
        self.topology_tab = TopologyTab(self)
        # L2 Emulation tab — frame generators for LACP / LLDP / VRRP /
        # IGMP / PIM. Backed by /api/l2/* and utils/l2_protocols.py.
        # Import is lazy-guarded so an older server without scapy
        # contrib still launches a client without crashing.
        try:
            from widgets.l2_emulation_tab import L2EmulationTab
            self.l2_emulation_tab = L2EmulationTab(self)
        except Exception as _l2_imp_err:
            logger.warning(f"L2 Emulation tab unavailable: {_l2_imp_err}")
            self.l2_emulation_tab = None
        # Stateful TCP tab — real-socket TCP traffic generator. Same
        # lazy-guard pattern as L2 so an older server's missing
        # /api/stateful_tcp/* doesn't prevent the client from starting;
        # the tab's own refresh path handles 404 → unsupported-mode.
        try:
            from widgets.stateful_tcp_tab import StatefulTcpTab
            self.stateful_tcp_tab = StatefulTcpTab(self)
        except Exception as _tcp_imp_err:
            logger.warning(f"Stateful TCP tab unavailable: {_tcp_imp_err}")
            self.stateful_tcp_tab = None
        try:
            from widgets.telemetry_tab import TelemetryTab
            self.telemetry_tab = TelemetryTab(self)
        except Exception as _tele_err:
            logger.warning(f"Telemetry tab unavailable: {_tele_err}")
            self.telemetry_tab = None
        self.tab_widget.addTab(self.streams_tab, "Streams")
        self.tab_widget.addTab(self.devices_tab, "Devices")
        self.tab_widget.addTab(self.topology_tab, "Topology")
        if self.l2_emulation_tab is not None:
            self.tab_widget.addTab(self.l2_emulation_tab, "L2 Emulation")
        if self.stateful_tcp_tab is not None:
            self.tab_widget.addTab(self.stateful_tcp_tab, "Stateful TCP")
        if self.telemetry_tab is not None:
            self.tab_widget.addTab(self.telemetry_tab, "Telemetry")
        self.tab_widget.tabBar().setExpanding(False)
        self._add_ai_button()
        self.tab_widget.setStyleSheet("""
            QTabWidget::pane {
                border: 1px solid #cbd5e1;
                border-radius: 4px;
                background-color: #ffffff;
                top: -1px;
            }
            QTabBar::tab {
                background-color: transparent;
                color: #6b7280;
                border: none;
                padding: 6px 18px;
                margin-right: 2px;
                font-weight: 600;
                font-size: 12px;
            }
            QTabBar::tab:selected {
                color: #1d4ed8;
                border-bottom: 3px solid #2563eb;
                background-color: transparent;
            }
            QTabBar::tab:hover:!selected {
                color: #1f2937;
            }
        """)
        self.top_section.addWidget(self.tab_widget)
        # Wide enough for the ports and the server's address. The width that the user
        # gives it is kept for the next start (_restore_window_layout).
        self.top_section.setStretchFactor(0, 0)
        self.top_section.setStretchFactor(1, 1)
        self.top_section.setSizes([350, 1090])

        self.main_layout.addWidget(self.top_section)

        # Statistics section lives in a QDockWidget so the user can drag it out
        # into a floating window and drag it back to re-dock. Standard Qt dock
        # title bar has float (✥) and close (×) buttons.
        self.setup_traffic_statistics_section()
        self.statistics_dock = QDockWidget("Traffic Statistics", self)
        self.statistics_dock.setObjectName("trafficStatisticsDock")  # Required for saveState/restoreState
        # Title-bar tooltip — gives the user a hover affordance for the
        # detach/close behavior. Pairs with the persistent hint banner
        # inside the dock content (see statistics_section.py).
        self.statistics_dock.setToolTip(
            "Double-click to detach this pane into a floating window.\n"
            "Drag the title bar to move/dock it elsewhere.\n"
            "Close with the X — bring it back via View → Traffic Statistics Pane."
        )
        self.statistics_dock.setAllowedAreas(Qt.BottomDockWidgetArea | Qt.TopDockWidgetArea)
        self.statistics_dock.setFeatures(
            QDockWidget.DockWidgetMovable
            | QDockWidget.DockWidgetFloatable
            | QDockWidget.DockWidgetClosable
        )
        # Slimmer dock title bar — default Qt chrome is ~28px tall and
        # the float/close buttons read as oversized X/restore icons in
        # the top-left corner. Tighten the title bar typography +
        # padding so the chrome consumes less vertical space and reads
        # as a section heading rather than an OS window. Features
        # (movable / floatable / closable) are preserved — only the
        # visuals change.
        self.statistics_dock.setStyleSheet("""
            QDockWidget {
                titlebar-close-icon: url(none);
                titlebar-normal-icon: url(none);
                font-weight: 700;
                font-size: 11px;
                color: #6b7280;
            }
            QDockWidget::title {
                background: #f3f4f6;
                padding: 4px 10px;
                border-bottom: 1px solid #cbd5e1;
                text-align: left;
            }
            QDockWidget::close-button, QDockWidget::float-button {
                background: transparent;
                border: none;
                padding: 0px;
                icon-size: 12px;
            }
            QDockWidget::close-button:hover, QDockWidget::float-button:hover {
                background: #e5e7eb;
                border-radius: 3px;
            }
        """)
        # The QGroupBox is now the dock's content; its existing title becomes
        # redundant with the dock's title bar. Strip the QGroupBox title so we
        # don't show "Traffic Statistics" twice stacked on top of each other.
        if hasattr(self.statistics_group, "setTitle"):
            self.statistics_group.setTitle("")
        self.statistics_dock.setWidget(self.statistics_group)
        self.addDockWidget(Qt.BottomDockWidgetArea, self.statistics_dock)
        # Keep the affordance hint in sync with float state — when the
        # dock is detached the user needs the inverse instruction
        # ("drag back / View → Re-dock to attach"). Connecting here
        # rather than inside setup_traffic_statistics_section() because
        # the dock object is owned by main.py.
        self.statistics_dock.topLevelChanged.connect(
            self._on_stats_dock_float_changed
        )
        # Prime the hint to match the current (docked) state.
        self._on_stats_dock_float_changed(self.statistics_dock.isFloating())
        # Default Qt behaviour gives the central widget all the spare
        # vertical real estate; the dock collapses to its content's
        # sizeHint, which in our case is just one stats table row tall.
        # That's the "Traffic stats section is small" complaint.
        #
        # Two-part fix:
        #  1) Set a generous minimumHeight on the dock content so the
        #     stats area is at least readable from the start.
        #  2) Override resizeEvent (below) to call resizeDocks() with
        #     a 50/50 split so window-stretches grow BOTH halves
        #     proportionally instead of giving everything to the top.
        # Calibrated to leave the streams table breathing room above.
        # The dock can grow well past this when the user drags the
        # splitter; this is just the floor.
        self.statistics_group.setMinimumHeight(200)
        self._stats_dock_min_height = 200
        # Keep `self.splitter` as an alias to top_section for any older code that
        # referenced the vertical splitter directly (defensive).
        self.splitter = self.top_section

        # Wire the dock's toggle into View menu so users who close the pane
        # have a way to bring it back. toggleViewAction() is a checkable
        # QAction whose state mirrors the dock's visibility automatically.
        if hasattr(self, "view_menu"):
            stats_toggle = self.statistics_dock.toggleViewAction()
            stats_toggle.setText("Traffic Statistics Pane")
            stats_toggle.setToolTip(
                "Show or hide the Traffic Statistics dock. Drag its title bar "
                "to detach into a floating window; drag back to re-dock."
            )
            self.view_menu.addAction(stats_toggle)

            # Explicit "Re-dock" command. Drag-back-to-edge is the Qt convention
            # but the target zone is small and unreliable on macOS, so users
            # frequently get stuck with a floating window they can't put back.
            redock_stats_action = QAction("Re-dock Traffic Statistics", self)
            redock_stats_action.setToolTip(
                "Force the Traffic Statistics window back into the main window."
            )
            redock_stats_action.triggered.connect(self._redock_statistics)
            self.view_menu.addAction(redock_stats_action)

        # Initialize stream section inside the "Streams" tab
        self.setup_stream_section(self.streams_tab)
        
        # If server was provided via command line, add it BEFORE load_session so it can discover interfaces
        if self.server_url_from_cli and self.server_url:
            # Clear any default servers and add only the CLI-provided server
            self.server_interfaces = []
            tg_id = 0  # load_session() gives it another one when TG 0 is taken
            # Create server entry with initial online status (will be updated when tree fetches interfaces)
            server_entry = {"tg_id": tg_id, "address": self.server_url, "online": True}
            self.server_interfaces.append(server_entry)
            server_login.add(self.server_url)   # load_session() asks it already
            logger.info(f"Using server from command line: {self.server_url} (TG {tg_id})")
            logger.info(f"Skipped loading servers from session.json (only connecting to {self.server_url})")
        
        # Load devices from session.json on startup (after all UI components are set up)
        # If server was provided via CLI, skip loading servers from session.json
        # If no server was provided via CLI, load all TGs from session.json
        self.load_session_at_start()
        
        # Log summary of loaded servers
        if not self.server_url_from_cli:
            if self.server_interfaces:
                logger.info(f"Loaded {len(self.server_interfaces)} TG(s) from session.json:")
                for server in self.server_interfaces:
                    logger.info(f"   - TG {server.get('tg_id', '?')}: {server.get('address', 'N/A')}")
            else:
                logger.info(f"No TGs found in session.json or all were previously removed")
        
        # If server URL was set via environment variable or default (but not CLI), add it now
        if not self.server_url_from_cli and self.server_url and self.server_url not in [server["address"] for server in self.server_interfaces]:
            # Server URL was set via environment variable or default, but not CLI
            # Check if this server was previously removed
            if self.server_url not in self.removed_servers:
                # v0.3.16: use _next_tg_id helper instead of len() —
                # see traffic_client/menu_actions.py::_next_tg_id docstring.
                # Loading a session with non-contiguous tg_ids (e.g.
                # one server saved with tg_id=1) + this auto-add path
                # would otherwise collide.
                from traffic_client.menu_actions import _next_tg_id
                tg_id = _next_tg_id(self.server_interfaces)
                server_entry = {"tg_id": tg_id, "address": self.server_url, "online": True}
                self.server_interfaces.append(server_entry)
                logger.info(f"Automatically added server: {self.server_url} (TG {tg_id})")
            else:
                logger.warning(f"Server {self.server_url} was previously removed, not adding automatically")
        
        # Initialize ServerManager from server_interfaces
        if self.server_interfaces:
            self.server_manager.initialize_from_server_interfaces(self.server_interfaces)
            logger.info(f"ServerManager initialized with {len(self.server_manager.servers)} server(s)")
        
        # Migrate devices to server-aware structure
        if self.all_devices:
            DeviceServerMigration.migrate_all_devices(self.all_devices, self.server_manager)
            # Also update devices_tab if it exists
            if hasattr(self, 'devices_tab') and self.devices_tab:
                self.devices_tab.all_devices = self.all_devices.copy()
        
        # Update server tree after servers are populated (especially important for CLI-provided server)
        if hasattr(self, 'update_server_tree'):
            self.update_server_tree()
            logger.info(f"Server tree updated on startup with {len(self.server_interfaces)} server(s)")
            
            # If servers are selected by default, ensure stream table is populated
            # Use QTimer to ensure this happens after the tree is fully built
            if hasattr(self, 'selected_servers') and self.selected_servers:
                QTimer.singleShot(100, lambda: self._update_tables_after_startup())
            elif hasattr(self, 'server_tree'):
                # Even if no servers are selected, check if a TG is selected in the tree
                selected_items = self.server_tree.selectedItems()
                if selected_items:
                    QTimer.singleShot(100, lambda: self._update_tables_after_startup())
        
        # Initialize retry workers after session is loaded and servers are populated
        self._initialize_retry_workers()
        self._check_initial_server_status()
        
        # Start timers for polling stats (optimized interval)
        logger.info("[TIMER INIT] Starting timers...")
        self.timer = QTimer()
        # Timer wrapper for fetch_and_update_statistics
        def fetch_with_debug():
            try:
                self.fetch_and_update_statistics()
            except Exception as e:
                logger.error(f"[TIMER ERROR] Exception in fetch_and_update_statistics: {e}")
                import traceback
                traceback.print_exc()
        self.timer.timeout.connect(fetch_with_debug)
        self.timer.start(2000)  # every 2s to auto-update traffic statistics from database
        # print(f"[TIMER INIT] Traffic statistics timer started (active: {self.timer.isActive()}, interval: {self.timer.interval()}ms)")

        self.stream_stats_timer = QTimer()
        # print(f"[TIMER INIT] Checking for poll_stream_stats method...")
        # Verify the method exists before connecting
        if hasattr(self, 'poll_stream_stats'):
            # print(f"[TIMER INIT] poll_stream_stats method found, connecting timer...")
            # Timer wrapper for poll_stream_stats
            def poll_with_debug():
                try:
                    self.poll_stream_stats()
                except Exception as e:
                    logger.error(f"[TIMER ERROR] Exception in poll_stream_stats: {e}")
                    import traceback
                    traceback.print_exc()
            
            self.stream_stats_timer.timeout.connect(poll_with_debug)
            self.stream_stats_timer.setSingleShot(False)  # Make it repeating
            self.stream_stats_timer.start(2000)  # every 2s to auto-update stream statistics from database
            # print(f"[TIMER] Stream stats timer started (interval: 2000ms, active: {self.stream_stats_timer.isActive()}, singleShot: {self.stream_stats_timer.isSingleShot()})")
        else:
            logger.error(f"[TIMER ERROR] poll_stream_stats method not found! Available methods: {[m for m in dir(self) if 'poll' in m.lower() or 'stream' in m.lower()]}")

        # TGen service-health poll (30s). Refines the per-TG status LED
        # from a 2-state reachability light (green/red) to 3-state
        # (green=healthy, amber=reachable-but-degraded, red=offline) by
        # consulting each online server's /api/admin/health. Heavier than
        # the reachability probe (the endpoint shells out to pkg-config/
        # lsmod/proc), so it runs at a modest 30s cadence in a background
        # thread. Safe re: QThread lifecycle via the global keepalive.
        self.server_health_timer = QTimer()
        if hasattr(self, "poll_server_health"):
            def _poll_server_health_safe():
                try:
                    self.poll_server_health()
                except Exception as e:
                    logger.error(f"[TIMER ERROR] Exception in poll_server_health: {e}")
            self.server_health_timer.timeout.connect(_poll_server_health_safe)
            self.server_health_timer.setSingleShot(False)
            self.server_health_timer.start(30000)  # every 30s
            self.offline_check_timer = QTimer()
            self.offline_check_timer.timeout.connect(
                lambda: self.poll_server_health(only_offline=True))
            self.offline_check_timer.start(5000)
            # The first one soon: tokens are not saved, so a server can need
            # its login again.
            QTimer.singleShot(3000, _poll_server_health_safe)
    
    def _update_tables_after_startup(self):
        """Update device and stream tables after startup when servers are selected."""
        # Update device table if devices exist
        if hasattr(self, "devices_tab") and hasattr(self, "all_devices"):
            self.devices_tab.update_device_table(self.all_devices)
        
        # Update stream table to show streams for selected servers
        if hasattr(self, "update_stream_table"):
            self.update_stream_table()
        
        # Update statistics (deferred to avoid blocking startup)
        # Use QTimer to defer statistics fetching after UI is fully rendered
        if hasattr(self, "fetch_and_update_statistics"):
            QTimer.singleShot(500, lambda: self.fetch_and_update_statistics())

    def _redock_statistics(self):
        """Force the Traffic Statistics dock back into the main window.

        QDockWidget supports drag-back-to-redock natively, but the target
        zone is small and unreliable on macOS. Users get stranded floating
        windows they can't put back. This action fixes that:
          - If the dock is closed, show it.
          - If the dock is floating, re-attach it to the bottom area.
          - Always re-add via addDockWidget so the placement is explicit.
        """
        if not hasattr(self, "statistics_dock"):
            return
        # addDockWidget is idempotent and also handles the "currently floating"
        # case: it pulls the dock back into the main window's bottom area.
        self.addDockWidget(Qt.BottomDockWidgetArea, self.statistics_dock)
        self.statistics_dock.setFloating(False)
        self.statistics_dock.show()
        self.statistics_dock.raise_()

    def _on_stats_dock_float_changed(self, floating):
        """Swap the hint banner copy when the user detaches/re-attaches.

        Connected to QDockWidget.topLevelChanged. The banner is owned
        by statistics_section.py as self.stats_dock_hint; we just
        rewrite its text + tooltip + accent stripe color so the
        instruction matches the current state.
        """
        hint = getattr(self, "stats_dock_hint", None)
        if hint is None:
            return
        if floating:
            hint.setText(
                "↩  Double-click the title bar (or drag it back) to "
                "re-attach this pane. Or use "
                "View → Re-dock Traffic Statistics."
            )
            # Amber accent stripe so the floating-state hint reads
            # distinct from the docked-state one at a glance.
            accent = "#f59e0b"
            tip = (
                "The pane is currently floating.\n"
                "Drag the title bar back to the bottom edge of the\n"
                "main window to re-dock, or pick\n"
                "View → Re-dock Traffic Statistics."
            )
        else:
            hint.setText(
                "💡  Double-click the title bar (or drag it) to pop the "
                "Traffic Statistics out into a separate window."
            )
            accent = "#93c5fd"
            tip = (
                "Click the 'X' icon in the title bar to close the pane.\n"
                "Bring it back any time via View → Traffic Statistics Pane,\n"
                "or use 'Re-dock Traffic Statistics' if it gets stranded."
            )
        hint.setStyleSheet(
            "QLabel {"
            "  color: #6b7280;"
            "  font-size: 11px;"
            "  font-style: italic;"
            "  padding: 4px 10px;"
            "  background-color: #f9fafb;"
            f"  border-left: 3px solid {accent};"
            "  border-radius: 2px;"
            "}"
        )
        hint.setToolTip(tip)
        # Keep the dock's own title-bar tooltip in sync too — same
        # text as the banner's tooltip so the user gets a consistent
        # message whether they hover the banner or the title bar.
        if hasattr(self, "statistics_dock") and self.statistics_dock is not None:
            self.statistics_dock.setToolTip(tip)

    def _balance_stats_dock(self):
        """Size the Traffic Statistics dock to its calibrated default
        height (465px) — only on initial show.

        Earlier revisions targeted self.height() // 2 (a 50/50 split)
        and re-applied on every window resize. That gave the stats
        dock more room than its content actually needs and ate into
        the streams table. The fixed 465 is the right default for
        the live-stats tables; once set, Qt's natural layout takes
        over (window stretches grow the central widget; the dock
        stays at whatever the user has set). The user can drag the
        splitter for a different ratio at any time.
        """
        if not hasattr(self, "statistics_dock"):
            return
        # The height that the user gave it came back with the layout.
        if getattr(self, "_dock_layout_restored", False):
            return
        if self.statistics_dock.isFloating() or not self.statistics_dock.isVisible():
            return
        try:
            target = 465  # matches "Traffic stats = 1500×465" target
            # Never more than half of the window: on a laptop the tabs above
            # it were left with a strip of about 100 px.
            target = min(target, self.height() // 2)
            self.resizeDocks([self.statistics_dock], [target], Qt.Vertical)
        except Exception as e:
            logger.debug(f"[LAYOUT] resizeDocks failed: {e}")

    def _install_section_size_filter(self):
        """Wire QEvent.Resize on the inner section widgets to the
        title-bar dimension readout.

        QMainWindow.resizeEvent only fires for *window* resizes, so the
        readout was frozen while the user dragged the dock-splitter
        handle in the middle of the window. Installing an event filter
        on the inner widgets (top_section, statistics_group, and the
        dock itself) catches their own resize events too. Idempotent —
        each widget is filter-tracked in self._section_size_filter_installed
        so we don't stack filters if the layout is ever rebuilt.
        """
        from PyQt5.QtCore import QEvent  # local import — keeps top of file tidy
        targets = [
            getattr(self, "top_section", None),
            getattr(self, "statistics_group", None),
            getattr(self, "statistics_dock", None),
        ]
        for w in targets:
            if w is None:
                continue
            if id(w) in self._section_size_filter_installed:
                continue
            w.installEventFilter(self)
            self._section_size_filter_installed.add(id(w))

    def eventFilter(self, obj, event):
        from PyQt5.QtCore import QEvent
        # Refresh the title-bar readout on any inner section's resize.
        # Deferred via singleShot(0) so we read AFTER Qt has applied the
        # geometry change, not in the middle of it.
        if event.type() == QEvent.Resize and id(obj) in self._section_size_filter_installed:
            QTimer.singleShot(0, self._update_section_size_readout)
        return super().eventFilter(obj, event)

    def _update_section_size_readout(self):
        """Append live section dimensions to the window title bar.

        The title becomes:
            'Netgen Traffic Generator  —  Window 1920×1080 │ Top 1920×540 │ Stats 1920×540'

        Updates on every showEvent/resizeEvent so the user can see
        exactly how the layout splits as the window grows. Helpful
        when tuning the stats-dock balance ratio or debugging why
        one half won't shrink past a certain size. Lives in the
        title bar (the only always-visible OS-supplied chrome) so
        we don't have to give up any pixels inside the app for it.
        """
        try:
            win_w, win_h = self.width(), self.height()
            parts = [f"Window {win_w}×{win_h}"]

            top = getattr(self, "top_section", None)
            if top is not None and top.isVisible():
                parts.append(f"Top {top.width()}×{top.height()}")

            sg = getattr(self, "statistics_group", None)
            dock = getattr(self, "statistics_dock", None)
            if sg is not None and dock is not None and dock.isVisible():
                if dock.isFloating():
                    parts.append(f"Stats(floating) {sg.width()}×{sg.height()}")
                else:
                    parts.append(f"Stats {sg.width()}×{sg.height()}")

            base = getattr(self, "_base_window_title", "Netgen Traffic Generator")
            self.setWindowTitle(f"{base}  —  " + "  │  ".join(parts))
        except Exception as e:
            logger.debug(f"[LAYOUT] section-size readout failed: {e}")

    def showEvent(self, event):
        """Re-balance the stats dock once the window is visible.

        Has to happen after Qt has computed the actual window geometry
        — calling resizeDocks() in __init__ before show() has no
        effect because the layout system hasn't run yet.
        """
        super().showEvent(event)
        # v0.5.388 (audit devices-tab D4): restore persisted window
        # layout on first show. Pre-fix, `statistics_dock.setObjectName
        # ("trafficStatisticsDock")` at line ~:360 was explicitly
        # tagged "Required for saveState/restoreState" but the
        # methods were never called. Dock float/size, splitter
        # positions, main-window geometry, and the tab widget's
        # current index all reset every launch — operators
        # re-arranged the UI every session. Restore on the first
        # showEvent (deferred one tick so the initial layout runs
        # first, then our restore overrides it).
        if not getattr(self, "_layout_restored", False):
            self._layout_restored = True
            QTimer.singleShot(0, self._restore_window_layout)
        # Defer one event-loop tick so geometry is settled. QTimer.singleShot(0)
        # runs after the show is complete.
        QTimer.singleShot(0, self._balance_stats_dock)
        # Install the inner-section resize filter once the layout is up
        # (idempotent), then prime the title-bar readout.
        QTimer.singleShot(0, self._install_section_size_filter)
        QTimer.singleShot(0, self._update_section_size_readout)

    # v0.5.388 (audit devices-tab D4): QSettings-backed layout
    # persistence. Uses a stable organization + app name so the
    # values land in ~/.config/netgen/client.conf (Linux) or the
    # macOS preferences plist. Called from showEvent (restore) and
    # closeEvent (save) so the operator's dock/geometry/splitter
    # arrangement survives across launches.
    _LAYOUT_SETTINGS_ORG = "netgen"
    _LAYOUT_SETTINGS_APP = "netgen-client"
    _LAYOUT_GEOMETRY_KEY = "mainwindow/geometry"
    _LAYOUT_STATE_KEY = "mainwindow/state"
    # saveState() knows the docks, not the splitter beside the port tree.
    _LAYOUT_SPLIT_KEY = "mainwindow/top_splitter"

    def _layout_settings(self):
        """Lazy-init the shared QSettings handle."""
        from PyQt5.QtCore import QSettings
        return QSettings(self._LAYOUT_SETTINGS_ORG, self._LAYOUT_SETTINGS_APP)

    def _restore_window_layout(self):
        """Restore main-window geometry + dock/splitter state from
        QSettings. Best-effort: any failure just means the
        default layout applies."""
        try:
            _s = self._layout_settings()
            _geo = _s.value(self._LAYOUT_GEOMETRY_KEY)
            _state = _s.value(self._LAYOUT_STATE_KEY)
            if _geo is not None:
                try:
                    self.restoreGeometry(_geo)
                    logger.debug("[LAYOUT] restored geometry from QSettings")
                except Exception as _ge:
                    logger.debug(f"[LAYOUT] restoreGeometry failed: {_ge}")
            if _state is not None:
                try:
                    self._dock_layout_restored = bool(
                        self.restoreState(_state))
                    logger.debug("[LAYOUT] restored dock state from QSettings")
                except Exception as _se:
                    logger.debug(f"[LAYOUT] restoreState failed: {_se}")
            _split = _s.value(self._LAYOUT_SPLIT_KEY)
            if _split is not None:
                self.top_section.restoreState(_split)
        except Exception as _outer:
            logger.debug(f"[LAYOUT] restore skipped: {_outer}")

    def _save_window_layout(self):
        """Write current main-window geometry + dock/splitter state
        to QSettings. Called on closeEvent."""
        try:
            _s = self._layout_settings()
            try:
                _s.setValue(self._LAYOUT_GEOMETRY_KEY, self.saveGeometry())
            except Exception as _ge:
                logger.debug(f"[LAYOUT] saveGeometry failed: {_ge}")
            try:
                _s.setValue(self._LAYOUT_STATE_KEY, self.saveState())
            except Exception as _se:
                logger.debug(f"[LAYOUT] saveState failed: {_se}")
            try:
                _s.setValue(self._LAYOUT_SPLIT_KEY, self.top_section.saveState())
            except Exception as _spe:
                logger.debug(f"[LAYOUT] splitter not saved: {_spe}")
            try:
                _s.sync()
            except Exception:
                pass
        except Exception as _outer:
            logger.debug(f"[LAYOUT] save skipped: {_outer}")

    def resizeEvent(self, event):
        """Extra height goes to the tabs; the statistics keep theirs. What a
        smaller window takes away came from the tabs alone, which left a table
        with one row on a laptop: the statistics give some too, down to half
        of the window. Not when the user had given them more than half."""
        super().resizeEvent(event)
        before, now = event.oldSize().height(), event.size().height()
        dock = getattr(self, "statistics_dock", None)
        if (0 < now < before and dock is not None and dock.isVisible()
                and not dock.isFloating()
                and self.dockWidgetArea(dock) in (Qt.TopDockWidgetArea, Qt.BottomDockWidgetArea)
                and now // 2 < dock.height() <= before * 0.55):
            QTimer.singleShot(0, lambda: self.resizeDocks([dock], [self.height() // 2], Qt.Vertical))
        # Refresh the title-bar dimension readout deferred so we
        # read AFTER Qt has applied the new geometry.
        QTimer.singleShot(0, self._update_section_size_readout)

    def closeEvent(self, event):
        """Handle application close event - cleanup threads and resources."""
        if self._is_closing:
            # Already in the process of closing, ignore
            event.accept()
            return

        # Unsaved work: Save, Discard or Cancel. Cancel, and a save that
        # does not work, keep the client open.
        agreed = getattr(self, "_quit_was_agreed", False)
        self._quit_was_agreed = False
        if not agreed and not self._ask_about_unsaved():
            client_update.give_up()
            event.ignore()
            return

        # A flow of a Blast a Flow window would go on at line rate with
        # nobody to stop it. The window closes again when it has ended.
        if not self.end_blast_flows_to_quit():
            event.ignore()
            return

        # The install window may be in the middle of something that ends
        # with the client; it asks. It has no parent, so it has to be told.
        install_window = getattr(self, "_install_window", None)
        if install_window is not None and not install_window.prepare_quit():
            client_update.give_up()
            event.ignore()
            return
        if getattr(self, "_about_window", None):
            self._about_window.stop(3000)
        # An install on a server goes on there.
        for window in list(getattr(self, "_tool_installs", {}).values()):
            window.reject()
        if getattr(self, "_install_watch", None):
            self._install_watch.stop()
        if getattr(self, "_ai_window", None):       # it has no parent either
            self._ai_window.shutdown()

        # v0.5.388 (audit devices-tab D4): persist window layout
        # BEFORE the shutdown teardown starts destroying widgets.
        # Best-effort — teardown continues even if save fails.
        try:
            self._save_window_layout()
        except Exception as _lo:
            logger.debug(f"[LAYOUT] closeEvent save skipped: {_lo}")

        self._is_closing = True

        # Persist topology canvas layout so the next session opens with
        # the same node positions. Cheap (QSettings sync) and best-effort.
        try:
            if hasattr(self, "topology_tab") and self.topology_tab:
                self.topology_tab.save_layout()
        except Exception as _exc:
            logger.debug(f"[CLEANUP] topology save_layout: {_exc}")

        # L2 emulation tab — stop the poll timer so it doesn't fire
        # mid-shutdown and queue a fetch against a half-gone server.
        try:
            if getattr(self, "l2_emulation_tab", None):
                self.l2_emulation_tab.cleanup_threads()
        except Exception as _exc:
            logger.debug(f"[CLEANUP] l2_emulation_tab cleanup: {_exc}")

        # Stateful TCP tab — same pattern: drain the 3s poll worker
        # before the QApplication tears the event loop down.
        try:
            if getattr(self, "stateful_tcp_tab", None):
                self.stateful_tcp_tab.cleanup_threads()
        except Exception as _exc:
            logger.debug(f"[CLEANUP] stateful_tcp_tab cleanup: {_exc}")

        if getattr(self, "telemetry_tab", None):
            self.telemetry_tab.cleanup_threads()
        
        # CRITICAL: Clean up save worker before closing
        if hasattr(self, '_save_worker') and self._save_worker is not None:
            try:
                save_worker = self._save_worker
                self._save_worker = None  # Clear reference first
                
                if save_worker.isRunning():
                    logger.info("[CLEANUP] Waiting for save worker to finish...")
                    save_worker.quit()  # Request thread to stop
                    if not save_worker.wait(3000):
                        logger.warning("[CLEANUP] Force terminating save worker...")
                        save_worker.terminate()
                        save_worker.wait(1000)
                
                # Only deleteLater after thread has definitely stopped
                try:
                    if not save_worker.isRunning():
                        save_worker.deleteLater()
                    else:
                        logger.warning("[CLEANUP] Save worker still running after cleanup attempt")
                except RuntimeError:
                    # Object already deleted, ignore
                    pass
            except Exception as exc:
                logger.error(f"[CLEANUP] Error cleaning up save worker: {exc}")
        logger.info("[CLEANUP] Application closing, cleaning up threads...")
        save_worker_status = 'N/A'
        try:
            save_worker = getattr(self, '_save_worker', None)
            if save_worker is not None:
                save_worker_status = save_worker.isRunning()
        except (RuntimeError, AttributeError):
            save_worker_status = 'deleted'
        
        retry_worker_status = 'N/A'
        try:
            if self.server_retry_worker:
                retry_worker_status = self.server_retry_worker.isRunning()
        except (RuntimeError, AttributeError):
            retry_worker_status = 'deleted'
        
        health_worker_status = 'N/A'
        try:
            if self.health_check_worker:
                health_worker_status = self.health_check_worker.isRunning()
        except (RuntimeError, AttributeError):
            health_worker_status = 'deleted'
        
        logger.info(f"[CLEANUP] Active thread summary -> "
              f"operation_worker={getattr(self.devices_tab, 'operation_worker', None)}, "
              f"arp_worker={getattr(self.devices_tab, 'arp_check_worker', None)}, "
              f"bulk_arp_worker={getattr(self.devices_tab, 'bulk_arp_worker', None)}, "
              f"retry_worker_running={retry_worker_status}, "
              f"health_worker_running={health_worker_status}, "
              f"save_worker_running={save_worker_status}")
        
        # Stop all timers first
        if hasattr(self, 'devices_tab') and self.devices_tab:
            if hasattr(self.devices_tab, 'status_timer') and self.devices_tab.status_timer:
                logger.info("[CLEANUP] Stopping status timer...")
                self.devices_tab.status_timer.stop()
        # Stop main window timers
        if hasattr(self, 'timer') and self.timer:
            try:
                logger.info("[CLEANUP] Stopping main statistics timer...")
                self.timer.stop()
            except Exception:
                pass
        if hasattr(self, 'stream_stats_timer') and self.stream_stats_timer:
            try:
                logger.info("[CLEANUP] Stopping stream statistics timer...")
                self.stream_stats_timer.stop()
            except Exception:
                pass
        # Stop server section debounce timer if present
        if hasattr(self, '_stream_table_update_timer') and getattr(self, '_stream_table_update_timer', None):
            try:
                logger.info("[CLEANUP] Stopping stream table update timer...")
                self._stream_table_update_timer.stop()
            except Exception:
                pass
        
        # Clean up devices tab threads
        if hasattr(self, 'devices_tab') and self.devices_tab:
            logger.info("[CLEANUP] Invoking devices_tab.cleanup_threads()...")
            self.devices_tab.cleanup_threads()
            logger.info("[CLEANUP] Completed devices_tab.cleanup_threads()")
        
        # Clean up any stream timers
        if hasattr(self, '_stop_timers'):
            for timer in self._stop_timers.values():
                if timer and hasattr(timer, 'stop'):
                    timer.stop()
            self._stop_timers.clear()
        
        # Clean up retry workers
        logger.info("[CLEANUP] Stopping retry workers...")
        if self.server_retry_worker:
            self.server_retry_worker.stop()
            self.server_retry_worker.wait(3000)  # Wait up to 3 seconds
        if self.health_check_worker:
            self.health_check_worker.stop()
            self.health_check_worker.wait(3000)  # Wait up to 3 seconds
        # Ensure any lingering save worker is stopped (belt and suspenders)
        save_worker = getattr(self, "_save_worker", None)
        if save_worker:
            try:
                self._save_worker = None  # Clear reference first
                if save_worker.isRunning():
                    logger.info("[CLEANUP] Waiting for save worker to finish...")
                    save_worker.quit()  # Request thread to stop
                    if not save_worker.wait(3000):
                        logger.warning("[CLEANUP] Force terminating save worker...")
                        save_worker.terminate()
                        save_worker.wait(500)
                
                # Only deleteLater after thread has definitely stopped
                if not save_worker.isRunning():
                    save_worker.deleteLater()
            except RuntimeError:
                # Object already deleted, ignore
                    pass
            except Exception as exc:
                logger.error(f"[CLEANUP] Error in final save worker cleanup: {exc}")
        
        # Close connection manager
        if self.connection_manager:
            self.connection_manager.close()
        
        logger.info("[CLEANUP] Retry workers stopped")
        logger.info(f"[CLEANUP] Post-stop thread status -> "
              f"retry_worker_running={self.server_retry_worker.isRunning() if self.server_retry_worker else 'N/A'}, "
              f"health_worker_running={self.health_check_worker.isRunning() if self.health_check_worker else 'N/A'}")
        
        # Save session before closing (blocking to avoid lingering worker threads)
        try:
            result = self.save_session(blocking=True)
            if isinstance(result, tuple):
                success, message = result
                if not success:
                    logger.error(f"[CLEANUP] Session save reported error during shutdown: {message}")
        except Exception as e:
            logger.error(f"[CLEANUP] Failed to save session: {e}")
        finally:
            save_worker = getattr(self, "_save_worker", None)
            logger.info(f"[CLEANUP] Save worker cleanup state -> exists={bool(save_worker)}, "
                  f"isRunning={save_worker.isRunning() if save_worker else 'N/A'}")
        
        # Force quit the application after a short delay to allow cleanup
        from widgets.rdma_run import end_windows
        end_windows(self._schedule_force_quit)
        event.ignore()  # Don't accept the event yet, wait for force_quit
    
    def _schedule_force_quit(self, delay=100):
        """Schedule force quit after optional delay, avoiding duplicate scheduling."""
        if self._force_quit_called:
            return
        logger.info("[CLEANUP] Cleanup completed, forcing application exit...")
        QTimer.singleShot(delay, self.force_quit)
    
    def force_quit(self):
        """Force quit the application after cleanup."""
        if self._force_quit_called:
            return
        self._force_quit_called = True
        logger.info("[CLEANUP] Force quitting application...")
        QApplication.quit()

    def _initialize_retry_workers(self):
        """Initialize the retry and health check workers."""
        try:
            # print("[RETRY WORKERS] Initializing enhanced server retry system...")
            # print(f"[RETRY WORKERS] Server interfaces count: {len(self.server_interfaces)}")
            
            # Initialize health check worker (disabled temporarily to prevent freezing)
            # self.health_check_worker = HealthCheckWorker(self.server_interfaces)
            # self.health_check_worker.health_status_updated.connect(self._on_server_health_updated)
            # self.health_check_worker.server_interfaces_updated.connect(self._on_server_interfaces_updated)
            # self.health_check_worker.start()
            # print("[RETRY WORKERS] Health check worker disabled temporarily")
            
            # Initialize retry worker (disabled temporarily to prevent freezing)
            # self.server_retry_worker = ServerRetryWorker([])
            # self.server_retry_worker.server_reconnected.connect(self._on_server_reconnected)
            # self.server_retry_worker.server_still_failed.connect(self._on_server_still_failed)
            # self.server_retry_worker.retry_progress.connect(self._on_retry_progress)
            # self.server_retry_worker.start()
            # print("[RETRY WORKERS] Server retry worker disabled temporarily")
            
            # print("[RETRY WORKERS] Enhanced retry system initialized successfully")
            pass  # All retry workers are disabled, nothing to initialize
        except Exception as e:
            logger.error(f"[RETRY WORKERS ERROR] Failed to initialize retry workers: {e}")
            import traceback
            logger.error(f"[RETRY WORKERS ERROR] Traceback: {traceback.format_exc()}")

    def _check_initial_server_status(self):
        """Enable the menu entry for offline servers only when there are some.
        Called at the start and with each answer to its questions."""
        try:
            # print("[INITIAL STATUS CHECK] Checking initial server status...")
            offline_servers = [s for s in self.server_interfaces if s.get("online") is False]
            # print(f"[INITIAL STATUS CHECK] Found {len(offline_servers)} offline servers")
            
            if hasattr(self, 'make_server_online_action'):
                self.make_server_online_action.setEnabled(bool(offline_servers))
        except Exception as e:
            logger.error(f"[INITIAL STATUS CHECK ERROR] Error checking initial status: {e}")

    def _on_server_health_updated(self, server, is_online):
        """Handle server health status updates."""
        server_address = server.get("address")
        logger.info(f"[HEALTH UPDATE] Server {server_address}: {'online' if is_online else 'offline'}")
        
        # Update server status icon
        if hasattr(self, 'update_server_status_icon'):
            self.update_server_status_icon(server, is_online)
        
        # If server came back online, remove from failed list
        if is_online and server in self.failed_servers:
            self.failed_servers.remove(server)
            logger.info(f"[HEALTH UPDATE] Removed {server_address} from failed servers list")
            
            # Update "Make Server Online" menu state
            if not self.failed_servers and hasattr(self, 'make_server_online_action'):
                self.make_server_online_action.setEnabled(False)
        
        # If server went offline, add to failed list
        elif not is_online and server not in self.failed_servers:
            self.failed_servers.append(server)
            logger.warning(f"[HEALTH UPDATE] Added {server_address} to failed servers list")
            
            # Add to retry worker
            if self.server_retry_worker:
                self.server_retry_worker.add_failed_server(server)
            
            # Update "Make Server Online" menu state
            if hasattr(self, 'make_server_online_action'):
                self.make_server_online_action.setEnabled(True)

    def _on_server_interfaces_updated(self, server, interfaces):
        """Handle server interfaces updates."""
        server["interfaces"] = interfaces
        logger.info(f"[INTERFACES UPDATE] Updated interfaces for {server.get('address')}: {len(interfaces)} interfaces")

    def _on_server_reconnected(self, server):
        """Handle successful server reconnection."""
        server_address = server.get("address")
        logger.info(f"[RETRY SUCCESS] Server {server_address} reconnected successfully!")
        
        # Update server status icon
        if hasattr(self, 'update_server_status_icon'):
            self.update_server_status_icon(server, True)
        
        # Remove from failed list
        if server in self.failed_servers:
            self.failed_servers.remove(server)
        
        # Update "Make Server Online" menu state
        if not self.failed_servers and hasattr(self, 'make_server_online_action'):
            self.make_server_online_action.setEnabled(False)
        
        # Refresh server tree
        if hasattr(self, 'update_server_tree'):
            self.update_server_tree()

    def _on_server_still_failed(self, server, error_message):
        """Handle server still failing after retries."""
        server_address = server.get("address")
        logger.error(f"[RETRY FAILED] Server {server_address} still failed: {error_message}")

    def _on_retry_progress(self, server_address, status_message):
        """Handle retry progress updates."""
        logger.info(f"[RETRY PROGRESS] {server_address}: {status_message}")

    def check_all_device_arp_status(self):
        """Check ARP status for all devices and update UI accordingly."""
        try:
            if not hasattr(self, 'devices_tab') or not hasattr(self.devices_tab, 'devices_table'):
                return
            
            devices_table = self.devices_tab.devices_table
            if not devices_table:
                return
            
            # Check each device in the table
            for row in range(devices_table.rowCount()):
                device_name_item = devices_table.item(row, self.devices_tab.COL["Device Name"])
                if not device_name_item:
                    continue
                
                device_name = device_name_item.text()
                
                # Find device in all_devices data structure
                device_info = None
                for iface, devices in self.all_devices.items():
                    for device in devices:
                        if device.get("Device Name") == device_name:
                            device_info = device
                            break
                    if device_info:
                        break
                
                if device_info:
                    # Check ARP resolution
                    arp_resolved, arp_status = self.devices_tab._check_arp_resolution_sync(device_info)
                    
                    # Update status icon
                    self.devices_tab.update_device_status_icon(row, arp_resolved)
                    
                    # Update button tooltips (buttons are now separate)
                    if hasattr(self.devices_tab, 'ping_button'):
                        self.devices_tab.ping_button.setToolTip("Ping Test")
                    if hasattr(self.devices_tab, 'arp_button'):
                        self.devices_tab.arp_button.setToolTip("Send ARP")
                            
        except Exception as e:
            logger.error(f"[ARP Status Check] Error: {e}")

    def setup_menu_bar(self):
        """Set up the menu bar for server and stream management."""
        menu_bar = self.menuBar()

        # File menu — session + topology I/O. v0.4.9: Add/Remove
        # TGen Chassis used to live here too (top of File menu), but
        # they're chassis-management actions, not file actions —
        # operators kept hunting for them under Server. Moved to the
        # top of the Server menu (below). The Ctrl+N shortcut moves
        # with them.
        file_menu = QMenu("&File", self)
        menu_bar.addMenu(file_menu)

        save_session_action = QAction("Save Session", self)
        save_session_action.setShortcut(QKeySequence.Save)
        save_session_action.setStatusTip(
            "Save the current session to the active file "
            "(default: session.json in the data dir)"
        )
        # v0.3.11: pass manual=True so the auto-save-disabled gate
        # doesn't suppress an explicit Ctrl+S. Without this kwarg the
        # menu action would silently no-op whenever auto-save is off.
        save_session_action.triggered.connect(
            lambda: self.save_session(manual=True)
        )
        file_menu.addAction(save_session_action)

        # v0.3.11: Save As / Load From / Recent — operator wants
        # named snapshots (baseline / stress / evpn / etc) instead of
        # the single fixed slot. Save As changes the active path so
        # subsequent Ctrl+S writes to the new file. Load From repoints
        # at an existing snapshot.
        save_session_as_action = QAction("Save Session As…", self)
        save_session_as_action.setShortcut(QKeySequence("Ctrl+Shift+S"))
        save_session_as_action.setStatusTip(
            "Save the current session to a chosen file. The chosen "
            "file becomes the new active session for subsequent saves."
        )
        save_session_as_action.triggered.connect(self.save_session_as)
        file_menu.addAction(save_session_as_action)

        load_session_from_action = QAction("Load Session From…", self)
        load_session_from_action.setStatusTip(
            "Open a previously-saved session file. Becomes the new "
            "active session for subsequent Save operations."
        )
        load_session_from_action.triggered.connect(self.load_session_from)
        file_menu.addAction(load_session_from_action)

        # Recent Sessions — submenu rebuilt after every save/load via
        # `_rebuild_recent_sessions_menu`. Created here so the menu
        # entry exists from boot; populated lazily once the recent
        # list helper has been imported.
        self.recent_sessions_menu = QMenu("Recent Sessions", self)
        file_menu.addMenu(self.recent_sessions_menu)
        try:
            self._rebuild_recent_sessions_menu()
        except Exception as _e:
            import logging as _lg
            _lg.warning(f"[FILE MENU] recent-sessions build failed: {_e}")

        # v0.3.11: Auto-save Session — checkable. Default OFF
        # (initialized from QSettings above). When OFF, only Ctrl+S
        # and Save As… write to disk; edit handlers (BGP / OSPF /
        # ISIS / DHCP / VXLAN apply, stream remove, inline edits)
        # become no-ops at the save layer. When ON, the historical
        # every-edit-writes behaviour returns. Operator's choice
        # persists across restarts.
        self.auto_save_action = QAction("Auto-save Session", self)
        self.auto_save_action.setCheckable(True)
        self.auto_save_action.setChecked(
            getattr(self, "_auto_save_enabled", False),
        )
        self.auto_save_action.setStatusTip(
            "When ON, every edit (apply, stream remove, inline edit) "
            "writes to the active session file. When OFF (default), "
            "only Ctrl+S and Save As… write — safer when experimenting."
        )
        self.auto_save_action.toggled.connect(self.toggle_auto_save_enabled)
        file_menu.addAction(self.auto_save_action)

        file_menu.addSeparator()

        # Topology export / import — round-trip every configured device
        # as a portable JSON file. Pairs with the
        # /api/devices/{export,import} endpoints on the server.
        export_topology_action = QAction("Export Devices…", self)
        export_topology_action.setStatusTip(
            "Save every configured device on the selected server to a JSON file"
        )
        export_topology_action.triggered.connect(self.export_devices_to_file)
        file_menu.addAction(export_topology_action)

        import_topology_action = QAction("Import Devices…", self)
        import_topology_action.setStatusTip(
            "Recreate devices on the selected server from a previously-exported JSON file"
        )
        import_topology_action.triggered.connect(self.import_devices_from_file)
        file_menu.addAction(import_topology_action)

        file_menu.addSeparator()

        settings_action = QAction("Settings…", self)
        settings_action.setStatusTip("Application preferences (poll intervals, defaults)")
        settings_action.triggered.connect(self.open_settings_dialog)
        file_menu.addAction(settings_action)

        # Edit menu
        edit_menu = QMenu("&Edit", self)
        menu_bar.addMenu(edit_menu)

        # For what is in view: streams or devices.
        copy_action = QAction("Copy", self)
        copy_action.setShortcut(QKeySequence.Copy)
        copy_action.triggered.connect(lambda: self._on_open_tab(
            "Copy", self.copy_selected_stream, self.copy_selected_device))
        edit_menu.addAction(copy_action)

        paste_action = QAction("Paste", self)
        paste_action.setShortcut(QKeySequence.Paste)
        paste_action.triggered.connect(lambda: self._on_open_tab(
            "Paste", self.paste_stream_to_interface, self.paste_device_to_interface))
        edit_menu.addAction(paste_action)

        edit_menu.addSeparator()

        copy_device_action = QAction("Copy Device", self)
        copy_device_action.triggered.connect(self.copy_selected_device)
        edit_menu.addAction(copy_device_action)

        paste_device_action = QAction("Paste Device", self)
        paste_device_action.triggered.connect(self.paste_device_to_interface)
        edit_menu.addAction(paste_device_action)

        # Server menu — chassis-level actions (add/remove, online
        # state, restart, reboot). v0.4.9: Add/Remove TGen Chassis
        # moved here from the File menu — they're chassis-management
        # actions, not file I/O, and operators kept looking for them
        # under Server (where every other TGen action lives). The
        # Ctrl+N shortcut comes along for the ride.
        server_menu = QMenu("&Server", self)
        menu_bar.addMenu(server_menu)

        add_server_action = QAction("Add TGEN Chassis...", self)
        add_server_action.setShortcut(QKeySequence("Ctrl+N"))
        add_server_action.triggered.connect(self.add_server_interface)
        server_menu.addAction(add_server_action)

        remove_server_action = QAction("Remove TGEN Chassis", self)
        remove_server_action.triggered.connect(self.remove_selected_server)
        server_menu.addAction(remove_server_action)

        server_menu.addSeparator()

        self.make_server_online_action = QAction("Make Selected Servers Online", self)
        self.make_server_online_action.setEnabled(False)
        # Tooltip explains why the action is disabled until a failed server is selected
        self.make_server_online_action.setToolTip(
            "Connect again to the ticked servers that are offline. It can be "
            "used while a server is offline."
        )
        self.make_server_online_action.triggered.connect(self.make_failed_servers_online)
        server_menu.addAction(self.make_server_online_action)

        # v0.3.10: inverse of "Make Selected Servers Online". Operator
        # asked for a way to manually mark a server offline — useful
        # when they want to quickly silence the polling/stats for a
        # specific TG while keeping others active. It stays so until
        # "Make Selected Servers Online" or the next start of the client.
        self.mark_server_offline_action = QAction(
            "Mark Selected Servers Offline", self,
        )
        # Always enabled — the handler validates selection + filters to
        # currently-online TGs, surfacing a clear info dialog if there's
        # nothing to mark. Tying enablement to "at least one online
        # server is selected" would need a selection-change subscription
        # for marginal UX value (operator gets the same outcome either
        # way: click → "select a TG first" or click → confirm).
        self.mark_server_offline_action.setEnabled(True)
        self.mark_server_offline_action.setToolTip(
            "Stop asking the ticked servers and hide their streams, without "
            "removing them. They stay offline until 'Make Selected Servers "
            "Online' or the next start of the client."
        )
        self.mark_server_offline_action.triggered.connect(
            self.mark_selected_servers_offline
        )
        server_menu.addAction(self.mark_server_offline_action)

        # v0.5.3: Restart TGEN Service and Reboot Physical Server
        # moved from this Server menu to the AddTGenDialog ("Add
        # TGEN Chassis..."). Both are chassis-specific actions —
        # the AddTGenDialog already shows per-chassis health, LED,
        # and version columns, so it's the natural home. The
        # backing methods (self.restart_server / self.reboot_server)
        # stay in menu_actions.py for backwards compat with any
        # operator scripts that hooked them; only the menu entries
        # are removed.

        # Show tooltips for menu items (Qt hides them by default in menus)
        server_menu.setToolTipsVisible(True)

        # Capture menu
        capture_menu = QMenu("&Capture", self)
        menu_bar.addMenu(capture_menu)

        self.start_capture_action = QAction("Start Packet Capture", self)
        self.start_capture_action.triggered.connect(self.start_packet_capture)
        capture_menu.addAction(self.start_capture_action)

        self.stop_capture_action = QAction("Stop Packet Capture", self)
        self.stop_capture_action.triggered.connect(self.stop_packet_capture)
        self.stop_capture_action.setEnabled(False)
        capture_menu.addAction(self.stop_capture_action)

        self.save_capture_action = QAction("Save Last Capture…", self)
        self.save_capture_action.triggered.connect(self.save_last_capture)
        self.save_capture_action.setEnabled(False)
        capture_menu.addAction(self.save_capture_action)

        capture_menu.addSeparator()
        self.captures_action = QAction("All Captures…", self)
        self.captures_action.setToolTip("Capture on several ports, with a filter, and see what the servers have")
        self.captures_action.triggered.connect(self.open_captures)
        capture_menu.addAction(self.captures_action)

        # View menu — toggles for detachable/closable panes. Populated later
        # in __init__ once the dock widgets exist (via _wire_view_menu_dock_toggles).
        self.view_menu = QMenu("&View", self)
        menu_bar.addMenu(self.view_menu)

        # Tools menu — host the DPDK and AI Assistant submenus together
        tools_menu = QMenu("&Tools", self)
        menu_bar.addMenu(tools_menu)
        # Stash on self so the AI mixin (added later in __init__) can attach into Tools
        self.tools_menu = tools_menu
        tools_menu.setToolTipsVisible(True)

        # DPDK lives as a submenu under Tools
        dpdk_menu = QMenu("DPDK", self)
        # Show tooltips on hover (Qt menus hide them by default)
        dpdk_menu.setToolTipsVisible(True)
        tools_menu.addMenu(dpdk_menu)

        # v0.5.18: menu restructured from 10 flat items into 3 tiers
        # (primary / diagnostics / advanced). Pre-v0.5.18 the menu had
        # Quick Start Wizard + Setup DPDK as separate top-level
        # items + 5 atomic actions cluttering the bottom — operator
        # confusion about which to pick was operator-reported. After:
        #
        #   ★ Setup DPDK                  — primary entry point
        #     Blast a Flow                — separate use case
        #     ─────────
        #     Diagnostics                 — merged Status + Verify
        #     ─────────
        #     Advanced ▸                  — submenu with atomic actions
        #         Quick Start Wizard      —   guided per-step alternative
        #         Bind / Unbind Interface
        #         Configure Hugepages
        #         Configure IOMMU
        #         Load VFIO Modules

        # ─── primary: one-click setup ──────────────────────────────
        dpdk_setup_action = QAction("★ Setup DPDK...", self)
        dpdk_setup_action.setToolTip(
            "One-click DPDK setup. Surveys the server, runs install → "
            "IOMMU → VFIO → hugepages → NIC bind in sequence. Skips "
            "already-completed steps, and IOMMU / VFIO / bind for "
            "NVIDIA/Mellanox cards. Pauses on reboot.\n\n"
            "Total time: ~5-15 min on a fresh host (most of it is the "
            "DPDK source build).\n\n"
            "First-time / guided alternative: Advanced → Quick Start "
            "Wizard."
        )
        dpdk_setup_action.triggered.connect(self.show_dpdk_make_ready_dialog)
        dpdk_menu.addAction(dpdk_setup_action)

        dpdk_blast_flow_action = QAction("Blast a Flow...", self)
        dpdk_blast_flow_action.setToolTip(
            "Demo / smoke-test. Makes DPDK ready, then starts a "
            "flow of 1500-byte UDP packets at line rate on the card "
            "that you choose. The "
            "flow is ephemeral (server-side only, not in the "
            "Streams tab); the dialog has a Stop button."
        )
        dpdk_blast_flow_action.triggered.connect(self.show_dpdk_blast_flow_dialog)
        dpdk_menu.addAction(dpdk_blast_flow_action)
        # v0.5.183: license-gated. See _refresh_licensed_actions().
        self._dpdk_blast_action = dpdk_blast_flow_action

        dpdk_menu.addSeparator()

        # ─── diagnostics (read-only) ───────────────────────────────
        dpdk_diagnostics_action = QAction("Diagnostics...", self)
        dpdk_diagnostics_action.setToolTip(
            "Read-only DPDK status + verify. Two tabs:\n"
            "  • Status — what's installed (libdpdk / IOMMU / VFIO / "
            "hugepages) and what each card needs\n"
            "  • Verify — check that DPDK binaries, drivers, and "
            "tx_worker are present and functional\n\n"
            "Doesn't change anything. Use Setup DPDK to fix issues."
        )
        dpdk_diagnostics_action.triggered.connect(self.show_dpdk_diagnostics)
        dpdk_menu.addAction(dpdk_diagnostics_action)

        dpdk_menu.addSeparator()

        # ─── advanced (atomic actions for scripted/manual use) ─────
        dpdk_advanced_menu = QMenu("Advanced", self)
        dpdk_advanced_menu.setToolTipsVisible(True)
        dpdk_advanced_menu.setToolTip(
            "Individual DPDK actions. Use these for scripted setups, "
            "kernel-update recovery, or per-NIC tweaks. For first-time "
            "or routine setup, use ★ Setup DPDK instead."
        )
        dpdk_menu.addMenu(dpdk_advanced_menu)

        dpdk_wizard_action = QAction("Quick Start Wizard...", self)
        dpdk_wizard_action.setToolTip(
            "Guided per-step alternative to ★ Setup DPDK. Same engine, "
            "but laid out as a multi-page wizard with Skip checkboxes "
            "at each step. Use when you want to see/adjust each phase "
            "before committing."
        )
        dpdk_wizard_action.triggered.connect(self.show_dpdk_quick_start_wizard)
        dpdk_advanced_menu.addAction(dpdk_wizard_action)

        dpdk_advanced_menu.addSeparator()

        dpdk_bind_action = QAction("Bind Interface...", self)
        dpdk_bind_action.setToolTip(
            "Detach a NIC from the kernel driver and bind it to vfio-pci so DPDK can drive it. "
            "Requires IOMMU enabled."
        )
        dpdk_bind_action.triggered.connect(self.bind_interface_to_dpdk)
        dpdk_advanced_menu.addAction(dpdk_bind_action)

        dpdk_unbind_action = QAction("Unbind Interface...", self)
        dpdk_unbind_action.setToolTip(
            "Release a DPDK-bound NIC back to the kernel network driver."
        )
        dpdk_unbind_action.triggered.connect(self.unbind_interface_from_dpdk)
        dpdk_advanced_menu.addAction(dpdk_unbind_action)

        # v0.5.34: Configure Hugepages + Configure IOMMU removed from
        # Advanced submenu. Operator request: "make it part of same
        # install process make dpdk ready". Both are already handled
        # by install_dpdk.sh — hugepages at Step 7, IOMMU at Step 7
        # too (via /etc/default/grub edit + offered reboot via
        # MakeDpdkReadyDialog's inline prompt added in v0.5.15).
        # Two parallel entry points were a UX trap: operators ran
        # them standalone, IOMMU edited GRUB but didn't prompt for
        # reboot, then Setup DPDK couldn't tell if the manual
        # IOMMU run had been completed → orchestrator misreported
        # IOMMU state. Removing them eliminates the divergence.
        #
        # The standalone handler methods (configure_hugepages /
        # configure_iommu) remain in the codebase for any external
        # caller, but no GUI entry point invokes them anymore.
        # Status surfacing happens via Diagnostics (which reads the
        # SAME state the orchestrator does, so any drift is visible).

        dpdk_load_modules_action = QAction("Load VFIO Modules", self)
        dpdk_load_modules_action.setToolTip(
            "modprobe vfio, vfio-pci, and vfio_iommu_type1 on the selected server. "
            "Useful when IOMMU is configured but kernel modules aren't loaded after "
            "a fresh boot (e.g., custom kernel without auto-load rules). ★ Setup "
            "DPDK also runs this when a card needs it."
        )
        dpdk_load_modules_action.triggered.connect(self.load_vfio_modules)
        dpdk_advanced_menu.addAction(dpdk_load_modules_action)

        # v0.3.12: RDMA submenu — sibling of DPDK. Drives perftest
        # (ib_send_bw / ib_write_bw / ib_read_bw + _lat variants)
        # across one or two selected TGs.
        #
        # v0.5.27: Setup RDMA entry pinned to the top of the menu.
        # Operator request: "rdma install should be separate, it should
        # not be part of dpdk install". Mirrors the DPDK Setup pattern
        # (Setup DPDK is the entry-point of the DPDK submenu).
        rdma_menu = QMenu("RDMA", self)
        rdma_menu.setToolTipsVisible(True)
        tools_menu.addMenu(rdma_menu)

        rdma_setup_action = QAction("Setup RDMA...", self)
        rdma_setup_action.setToolTip(
            "Install the RDMA stack on the selected server: "
            "libibverbs-dev + rdma-core + perftest + ibverbs-utils + "
            "infiniband-diags, plus libmlx5-dev (Mellanox MOFED, "
            "optional). Loads ib_uverbs / rdma_cm / ib_umad kernel "
            "modules and persists them across reboots. Required "
            "before Blast a RDMA Flow / Topology Test on a fresh "
            "server. ~1-2 minute install."
        )
        rdma_setup_action.triggered.connect(self.show_setup_rdma_dialog)
        rdma_menu.addAction(rdma_setup_action)
        rdma_menu.addSeparator()

        rdma_blast_action = QAction("Blast a RDMA Flow...", self)
        rdma_blast_action.setToolTip(
            "Two-TG (or loopback) perftest orchestrator. Pick a server-"
            "side TG + RDMA device, a client-side TG + device, and a "
            "test (Send / Write / Read × BW / Latency). Both halves run "
            "via /api/rdma/perftest/start and report live stats. "
            "Non-modal — open multiple to fan out across NIC pairs."
        )
        rdma_blast_action.triggered.connect(self.show_rdma_blast_flow_dialog)
        rdma_menu.addAction(rdma_blast_action)
        # v0.5.183: license-gated.
        self._rdma_blast_action = rdma_blast_action

        # v0.4.0 RDMA Topology Test — N×M companion to Blast a RDMA Flow.
        # Single dialog drives endpoint groups + a topology shape
        # (fan-in / fan-out / mesh / pairwise) rather than the operator
        # opening one dialog per pair. See Help → Install Guide §10d
        # for the Ixia comparison that motivates this.
        rdma_topology_action = QAction("Topology Test...", self)
        rdma_topology_action.setToolTip(
            "N×M perftest orchestrator. Add server-side + client-side "
            "endpoints to groups, pick a topology shape "
            "(single / fan-in / fan-out / mesh / pairwise), and the "
            "dialog spawns the cross-product of perftest pairs with "
            "aggregated stats. Use for fan-in stress testing, mesh "
            "validation, or any scenario the 1:1 Blast dialog can't "
            "cover in one shot."
        )
        rdma_topology_action.triggered.connect(self.show_rdma_topology_dialog)
        rdma_menu.addAction(rdma_topology_action)
        # v0.5.183: license-gated.
        self._rdma_topology_action = rdma_topology_action

        rdma_menu.addSeparator()

        rdma_devices_action = QAction("RDMA Devices...", self)
        rdma_devices_action.setToolTip(
            "List RDMA HCAs/ports/GIDs from /sys/class/infiniband on the "
            "selected server(s). Useful pre-flight before Blast a RDMA "
            "Flow — checks state=ACTIVE, link_layer (Ethernet vs IB), "
            "rate, MTU, and that perftest is installed."
        )
        rdma_devices_action.triggered.connect(self.show_rdma_devices_dialog)
        rdma_menu.addAction(rdma_devices_action)

        rdma_jobs_action = QAction("RDMA Jobs...", self)
        rdma_jobs_action.setToolTip(
            "List active + recently-finished perftest jobs on the "
            "selected server(s). Annotated with handshake_id so two "
            "halves of the same Blast RDMA Flow show as a pair."
        )
        rdma_jobs_action.triggered.connect(self.show_rdma_jobs_dialog)
        rdma_menu.addAction(rdma_jobs_action)

        tools_menu.addSeparator()

        # v0.5.194: bulk-clear all devices on the selected server.
        # Operator report — after a client restart the server still
        # holds device rows with stale VRFs / dead FRR containers;
        # right-clicking 20 rows one-by-one is tedious. This runs
        # the same removal path as per-row Delete, just looped.
        clear_devices_action = QAction("Clear All Devices on Server...", self)
        clear_devices_action.setToolTip(
            "Remove every device on the selected server: stops each "
            "FRR container, tears down VXLAN + VRF, cancels DHCP, and "
            "purges DB rows. Destructive — the confirmation dialog "
            "requires typing CLEAR to proceed. Use after a client "
            "restart if the Devices table shows stale entries."
        )
        clear_devices_action.triggered.connect(self.clear_all_devices_on_server)
        tools_menu.addAction(clear_devices_action)

        tools_menu.addSeparator()

        # RFC 2544 throughput test — standard frame-size sweep that
        # binary-searches the max no-drop rate at each of the 7 standard
        # frame sizes (64/128/256/512/1024/1280/1518 bytes).
        rfc2544_action = QAction("RFC 2544 Throughput Test...", self)
        rfc2544_action.setToolTip(
            "Standard frame-size sweep — finds the max no-drop rate for "
            "each of the 7 RFC 2544 frame sizes via binary search. "
            "Requires a TX/RX port pair with loopback or external cabling."
        )
        rfc2544_action.triggered.connect(self.show_rfc2544_dialog)
        tools_menu.addAction(rfc2544_action)
        # v0.5.183: license-gated.
        self._rfc2544_action = rfc2544_action

        report_action = QAction("Test Report...", self)
        report_action.setToolTip(
            "Where the packets of a test were lost: sent, into and out of "
            "each switch on the way, received. Needs the Telemetry tab."
        )
        report_action.triggered.connect(lambda _checked=False: self.show_test_report())
        tools_menu.addAction(report_action)

        # v0.5.183: gate the licensed menu items based on the
        # currently-loaded license. Runs at menu-build time.
        try:
            self._refresh_licensed_actions()
        except Exception:
            pass

        # Install menu: the servers, and this client itself.
        install_menu = QMenu("&Install", self)
        menu_bar.addMenu(install_menu)
        install_menu.setToolTipsVisible(True)

        # Install / Upgrade Server — drives the server install + upgrade
        # paths without leaving the GUI. Tab 1: upload a wheel to a running
        # server (HTTP). Tab 2: SSH into a bare Linux host and run the
        # full install_ostg_complete.py provisioning flow.
        install_server_action = QAction("Install / Upgrade Server...", self)
        install_server_action.setToolTip(
            "Upgrade a running netgen server, or install netgen on a "
            "Linux server over SSH."
        )
        install_server_action.triggered.connect(self.show_install_server_dialog)
        install_menu.addAction(install_server_action)
        self.addAction(install_server_action)

        install_telemetry_action = QAction("Install Telemetry...", self)
        install_telemetry_action.setToolTip(
            "Telegraf and Prometheus on one of your netgen servers: they "
            "store the counters of your switches and of netgen."
        )
        install_telemetry_action.triggered.connect(
            lambda _checked=False: self.show_install_telemetry())
        install_menu.addAction(install_telemetry_action)

        install_ai_action = QAction("Install Netgen AI...", self)
        install_ai_action.setToolTip(
            "Ollama with a language model on one of your netgen servers: "
            "it answers in Netgen AI, without a cloud service."
        )
        install_ai_action.triggered.connect(
            lambda _checked=False: self.show_install_ai())
        install_menu.addAction(install_ai_action)

        install_menu.addSeparator()
        about_action = QAction("About Netgen Client...", self)
        about_action.setMenuRole(QAction.NoRole)    # macOS would move it away
        about_action.setToolTip(
            "The version of this client, and its update from GitHub."
        )
        about_action.triggered.connect(self.show_about_dialog)
        install_menu.addAction(about_action)
        self.addAction(about_action)

        # Help menu — guides
        # NOTE: on macOS, a menu literally named "Help" gets absorbed into the
        # OS-managed Help menu (alongside the search box). The action stays
        # accessible via F1 — see the explicit self.addAction below.
        help_menu = QMenu("&Help", self)
        menu_bar.addMenu(help_menu)
        help_menu.setToolTipsVisible(True)

        # Install Guide — covers install_ostg_complete.py end-to-end
        # (single-command provisioning, what gets installed, opt-out flags,
        # tolerant-of-failure DPDK build, sanity checks).
        install_guide_action = QAction("Install Guide...", self)
        install_guide_action.setToolTip(
            "Single-command server provisioning: what gets installed, "
            "DPDK runtime build, CLI flags, troubleshooting paths."
        )
        install_guide_action.triggered.connect(self.show_install_guide)
        help_menu.addAction(install_guide_action)
        self.addAction(install_guide_action)

        # API Guide — REST cheatsheet for /api/traffic/* endpoints with
        # worked examples for every packet type (L2-only, IPv4+UDP/TCP/ICMP,
        # IPv6+UDP, VLAN-tagged), Scapy and DPDK paths side by side.
        # Updated in 0.2.68 with sections §24 (EVPN bulk inject),
        # §25 (Preflight), §26 (RFC 2544 latency + HTML report), §27
        # (SR-MPLS stack), plus BFD + QinQ in §23.
        api_guide_action = QAction("API Guide...", self)
        api_guide_action.setToolTip(
            "REST API reference with curl examples for every packet type "
            "(IPv4/IPv6 + UDP/TCP/ICMP, VLAN, line-rate DPDK), stream "
            "control, stats polling, EVPN bulk inject, and preflight."
        )
        api_guide_action.triggered.connect(self.show_api_guide)
        help_menu.addAction(api_guide_action)
        self.addAction(api_guide_action)

        # RDMA Guide — dedicated walkthrough for the RDMA feature set:
        # install / auto-install, device model, both dialogs (Blast a
        # Flow + Topology Test), stats aggregation semantics, Ixia
        # comparison, troubleshooting, REST surface. Added in v0.4.0;
        # previously the Topology + Ixia content lived buried inside
        # the API Guide where operators couldn't find it.
        rdma_guide_action = QAction("RDMA Guide...", self)
        rdma_guide_action.setToolTip(
            "Comprehensive RDMA walkthrough: install/auto-install, "
            "device + port model, single-pair Blast vs "
            "N×M Topology Test, stats aggregation, "
            "comparison with Ixia/Spirent, troubleshooting, and the "
            "REST surface for scripted runs."
        )
        rdma_guide_action.triggered.connect(self.show_rdma_guide)
        help_menu.addAction(rdma_guide_action)
        self.addAction(rdma_guide_action)

        # Supported Features — the capability matrix. Answers "can
        # this app do X?" — every packet type, protocol, emulator,
        # backend. Distinct from What's-New (release notes) and API
        # Guide (curl reference). Added in 0.2.72.
        capabilities_action = QAction("Supported Features...", self)
        capabilities_action.setToolTip(
            "Comprehensive capability matrix: every packet type "
            "(L2/L3/L4 + encapsulations), every protocol emulator "
            "(LACP/LLDP/VRRP/IGMP/PIM/BFD), routing (BGP/EVPN/"
            "OSPF/IS-IS), VXLAN/EVPN inject, RFC 2544, preflight, "
            "DPDK vs Scapy backends, auth, install/upgrade."
        )
        capabilities_action.triggered.connect(self.show_capabilities_guide)
        help_menu.addAction(capabilities_action)
        self.addAction(capabilities_action)

        # What's New — feature guide describing the GUI changes operators
        # actually see (status chips, L2/EVPN/SR-MPLS dialogs, RFC 2544
        # HTML report, latency p95, …). Lives alongside the API Guide so
        # the operator can switch between "where do I click?" and "what's
        # the curl?" without leaving the Help menu. Added in 0.2.69.
        feature_guide_action = QAction("What's New...", self)
        feature_guide_action.setToolTip(
            "Tour of the user-visible features added since 0.2.41 — "
            "Streams chip, L2 tab redesign, QinQ, BFD, EVPN bulk-inject "
            "GUI, RFC 2544 latency + HTML report, SR-MPLS stack, …"
        )
        feature_guide_action.triggered.connect(self.show_feature_guide)
        help_menu.addAction(feature_guide_action)
        self.addAction(feature_guide_action)

        help_menu.addSeparator()

        # License Status — client-side simple license (v0.5.183+).
        # Shows tier + expiry + customer, load/deactivate a key.
        license_action = QAction("License Status…", self)
        license_action.setToolTip(
            "Show your netgen license — tier (Community/Pro), expiry, "
            "and which features are unlocked. Paste or load a key to "
            "activate."
        )
        license_action.triggered.connect(self.show_license_dialog)
        help_menu.addAction(license_action)
        self.addAction(license_action)

        help_menu.addSeparator()

        dpdk_guide_action = QAction("DPDK Traffic Blast Workflow...", self)
        dpdk_guide_action.setShortcut(QKeySequence("F1"))
        dpdk_guide_action.setToolTip(
            "Step-by-step guide to using DPDK tx_worker for line-rate traffic generation, "
            "including TX core sizing, calibrated performance numbers, and troubleshooting."
        )
        dpdk_guide_action.triggered.connect(self.show_dpdk_workflow_guide)
        help_menu.addAction(dpdk_guide_action)
        # Make F1 accept the shortcut even when the Help menu is hidden
        # (macOS often absorbs the menu, but the action stays connected).
        self.addAction(dpdk_guide_action)

    def show_dpdk_workflow_guide(self):
        """Open the DPDK Workflow Guide dialog from the Help menu."""
        try:
            from widgets.stream_dialog import show_dpdk_usage_guide
            show_dpdk_usage_guide(self)
        except Exception as e:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(self, "Help unavailable", f"Could not open guide: {e}")

    def show_install_server_dialog(self, upgrade=""):
        """Open the Install / Upgrade Server window (Install menu), or bring
        it forward. There is one, and it does not block this window: an
        install goes on while it is closed, and is there again here.

        upgrade: the servers to upgrade, separated by commas, for a window
        that knows which ones (a menu sends False).

        Pre-fills the Server URL field from the currently-connected server;
        the window finds the login for it. So the common 'upgrade the server
        I'm pointed at' case is one click.
        """
        try:
            from widgets.install_server_dialog import InstallServerDialog
        except Exception as e:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(
                self, "Install dialog unavailable",
                f"Could not load install dialog: {e}\n\n"
                "If you see 'paramiko import failed' the client venv is "
                "missing paramiko: pip install paramiko"
            )
            return

        # Best-effort pre-fill — both fields are optional and the user
        # can override in the dialog.
        default_url = ""
        try:
            # ServerSection stores the active URL on the main window as
            # self.server_url or similar — try a couple of attribute names.
            for attr in ("server_url", "_server_url", "current_server_url"):
                val = getattr(self, attr, "") or ""
                if val:
                    default_url = str(val)
                    break
        except Exception:
            pass

        window = getattr(self, "_install_window", None)
        if window is None:
            window = InstallServerDialog(
                owner=self,
                default_server_url=default_url,
            )
            window.install_state.connect(self._show_install_state)
            self._install_window = window
        else:
            window.update_defaults(default_url)
        if isinstance(upgrade, str) and upgrade:
            window.choose_upgrade(upgrade)
        window.bring_forward()

    def show_test_report(self, stream=""):
        if self.telemetry_tab is not None:
            self.telemetry_tab.show_report(stream)

    def show_install_telemetry(self):
        """Its window needs to know which servers can have it."""
        if self.telemetry_tab is None:
            return
        self.tab_widget.setCurrentWidget(self.telemetry_tab)
        self.telemetry_tab.install()

    def _add_ai_button(self):
        """Right of the tabs, so that it is there in each of them"""
        self.ai_button = QPushButton("🤖 Netgen AI")
        self.ai_button.setToolTip("Ask Netgen AI. In the Devices tab it knows the device that you have selected.")
        self.ai_button.setCursor(Qt.PointingHandCursor)
        self.ai_button.setFocusPolicy(Qt.NoFocus)
        self.ai_button.setStyleSheet("""
            QPushButton {
                background-color: #2563eb; color: white; font-weight: 600; font-size: 11px;
                border: 1px solid #1d4ed8; border-radius: 5px; padding: 3px 10px; margin: 2px 4px;
            }
            QPushButton:hover { background-color: #1d4ed8; }
        """)
        self.ai_button.clicked.connect(lambda _checked=False: self.show_ai_assistant())
        self.tab_widget.setCornerWidget(self.ai_button, Qt.TopRightCorner)

    def show_ai_assistant(self):
        if self.tab_widget.currentWidget() is self.devices_tab:
            self.devices_tab.open_ai_assistant_for_selected()
        else:       # a device that is selected there is out of sight
            from traffic_client.ai_menu_actions import TrafficGenClientAIMenuActions
            TrafficGenClientAIMenuActions.open_ai(self)

    def show_install_ai(self):
        from widgets import license_gate
        from widgets.ai_install_dialog import install_ai
        if not license_gate.may_use(self, license_gate.AI):
            return
        install_ai(self)

    def show_about_dialog(self):
        """The version of this client, and its update (Install menu)."""
        window = getattr(self, "_about_window", None)
        if window is None:
            from widgets.about_dialog import AboutDialog
            self._about_window = window = AboutDialog(self)
        elif not window.isVisible():
            window.look()
        window.show()
        window.raise_()
        window.activateWindow()

    def _show_install_state(self, text: str):
        """"Installing netgen on <host>..." in the status bar while an
        install runs; a click opens its window."""
        chip = getattr(self, "_install_chip", None)
        if chip is None:
            from PyQt5.QtWidgets import QPushButton
            chip = QPushButton(self)
            chip.setFlat(True)
            chip.setCursor(Qt.PointingHandCursor)
            chip.setToolTip("Show the install")
            chip.clicked.connect(self.show_install_server_dialog)
            self.statusBar().addPermanentWidget(chip)
            self._install_chip = chip
        chip.setText(text)
        chip.setVisible(bool(text))

    def clear_all_devices_on_server(self):
        """Tools → Clear All Devices — bulk cleanup on the selected server.

        Prompts for a typed CLEAR confirmation, then POSTs to
        /api/devices/clear_all. That endpoint loops every device
        through the same removal path used by per-row Delete
        (container stop → VXLAN teardown → DHCP cancel → OSPF
        cleanup → DB purge). Ends with a devices-table refresh.

        v0.5.423 (audit stream-KK1): the POST now runs on a background
        QThread with a marquee QProgressDialog so the whole app no
        longer freezes while the server loops through N devices (each
        delete can take 1–3 seconds — N=20 → 60s UI freeze). Mirror
        of the v0.5.401 R-slice pattern (menu_actions.py) and v0.5.374
        E1 (DHCP restart async).
        """
        server = self._one_selected_server("Clear All Devices")
        if server is None:
            return
        server_url = server["address"]

        # Peek at count so the confirmation names a number.
        def ask(data, err):
            count = None
            if not err and data["_status_code"] == 200 and "count" in data:
                count = int(data["count"] or 0)
            self._confirm_clear_all_devices(server_url, count)

        self._ask_server("Clear all devices", f"Counting the devices on {server_url}...",
                         "GET", f"{server_url}/api/device/database/devices", ask,
                         timeout=5)

    def _confirm_clear_all_devices(self, server_url, count):
        """The second half of Clear All Devices. ``count`` is None when the
        server did not tell it."""
        from PyQt5.QtWidgets import (
            QMessageBox, QInputDialog, QProgressDialog,
        )
        from PyQt5.QtCore import Qt, QThread, pyqtSignal
        import requests

        prompt = (
            f"This will remove <b>{count}</b> device(s) on "
            f"<code>{server_url}</code>.<br><br>"
            if count is not None else
            f"This will remove <b>every</b> device on "
            f"<code>{server_url}</code>.<br><br>"
        )
        prompt += (
            "For each device the server will stop its FRR container, "
            "tear down VXLAN + VRF, cancel DHCP, and delete the DB row. "
            "This cannot be undone.<br><br>"
            "Type <b>CLEAR</b> below to confirm."
        )

        typed, ok = QInputDialog.getText(
            self, "Clear all devices?", prompt
        )
        if not ok or typed.strip() != "CLEAR":
            return

        # v0.5.423 KK1: async worker. The pre-fix shape ran
        # `requests.post(..., timeout=120)` on the UI thread — operator
        # reported the entire app hung until the server finished every
        # device. The endpoint loops synchronously server-side (so we
        # can't cancel it mid-flight) but the UI can at least stay
        # responsive while it runs.
        class _ClearAllWorker(QThread):
            # (ok, http_status, data_dict_or_text, error_msg)
            done = pyqtSignal(bool, int, object, str)

            def __init__(self, url):
                super().__init__()
                self._url = url

            def run(self):
                try:
                    resp = requests.post(
                        f"{self._url}/api/devices/clear_all",
                        timeout=120,
                    )
                except Exception as _ex:
                    self.done.emit(False, 0, None, str(_ex))
                    return
                try:
                    data = resp.json() or {}
                except Exception:
                    data = resp.text[:400] if resp.text else ""
                self.done.emit(resp.status_code == 200, resp.status_code, data, "")

        # Marquee progress dialog so the operator sees something is
        # happening. Server-side loop is uncancellable so the Cancel
        # button only hides the dialog (lets the server finish; the
        # operator can refresh the devices tab manually afterwards).
        _n_hint = f" ({count})" if count is not None else ""
        progress = QProgressDialog(
            f"Clearing devices on {server_url}{_n_hint}…\n"
            f"Each device: stop FRR → tear down VXLAN+VRF → DHCP cancel → DB purge.",
            "Hide",
            0, 0, self,
        )
        progress.setWindowTitle("Clearing devices")
        progress.setWindowModality(Qt.NonModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.show()

        worker = _ClearAllWorker(server_url)
        # Permanent keepalive (dodges the PyQt5 5.15 GC race, see
        # _keepalive_worker docstring in menu_actions.py).
        if hasattr(self, "_keepalive_worker"):
            self._keepalive_worker(worker)

        def _on_done(ok_flag, status_code, data, err_msg, _p=progress, _url=server_url):
            try:
                _p.close()
            except Exception:
                pass
            if err_msg:
                QMessageBox.critical(
                    self, "Clear failed",
                    f"Request to {_url} failed:\n{err_msg}"
                )
                return
            if not ok_flag:
                body = ""
                if isinstance(data, dict):
                    body = data.get("error") or ""
                elif isinstance(data, str):
                    body = data
                QMessageBox.critical(
                    self, "Clear failed",
                    f"Server returned {status_code}:\n{body}"
                )
                return
            data = data if isinstance(data, dict) else {}
            total = int(data.get("total") or 0)
            removed = int(data.get("removed") or 0)
            failed = int(data.get("failed") or 0)

            # The reload keeps a device that has changes to apply. These are
            # gone from the server, and still stood there as "Running".
            gone = {one.get("device_id") for one in data.get("results") or []
                    if one.get("status_code") == 200} - {None}
            for rows in self.all_devices.values():
                rows[:] = [row for row in rows if row.get("device_id") not in gone]

            # Refresh the Devices tab so the operator sees the empty state.
            # v0.5.424 (audit stream-LL2): the pre-fix slot called ONLY
            # `reload_devices_from_server()`, which only refreshes the
            # device table. The OSPF table (and BGP, to a lesser extent)
            # has its own per-table painter that iterates `all_devices`
            # — and with the LL1 ghost-prune now actually firing on an
            # empty server response, `all_devices` goes to {} and those
            # painters need a kick to clear their rows. Pre-LL1 the user
            # saw OSPF rows stuck "Up"/green indefinitely after Clear
            # All while BGP + device chips went red; LL1 fixes the cache
            # emptying and LL2 kicks the painters so all three tables
            # clear together. Also covers ISIS where present.
            try:
                if hasattr(self, "devices_tab") and self.devices_tab:
                    self.devices_tab.reload_devices_from_server()
                    # The cached device-DB rows predate the wipe: drop them so
                    # the tables paint the cleared state now, not after a fetch.
                    self.devices_tab.device_db_snapshot.invalidate(forget_rows=True)
                    for _meth in (
                        "update_ospf_table",
                        "update_bgp_table",
                        "update_isis_table",
                    ):
                        _fn = getattr(self.devices_tab, _meth, None)
                        if callable(_fn):
                            try:
                                _fn()
                            except Exception as _tbl_exc:
                                logger.debug(
                                    f"[CLEAR-ALL] {_meth} refresh raised: {_tbl_exc}"
                                )
            except Exception:
                pass

            if failed == 0:
                QMessageBox.information(
                    self, "Devices cleared",
                    f"Removed {removed} of {total} device(s) on\n{_url}."
                )
            else:
                bad = [
                    r.get("device_name") or r.get("device_id")
                    for r in (data.get("results") or [])
                    if r.get("status_code") != 200
                ][:10]
                more = ""
                if failed > len(bad):
                    more = f"\n… and {failed - len(bad)} more"
                QMessageBox.warning(
                    self, "Partial cleanup",
                    f"Removed {removed} of {total} device(s).\n"
                    f"{failed} failed:\n" + "\n".join(f"  • {b}" for b in bad) + more
                )

        worker.done.connect(_on_done)
        worker.start()

    def show_rfc2544_dialog(self):
        """Open the RFC 2544 throughput test dialog from Tools menu."""
        try:
            from widgets.rfc2544_dialog import Rfc2544Dialog
            # The selected server, else the first one that is online.
            chosen = self._get_selected_servers()
            srv = next((s for s in chosen or getattr(self, "server_interfaces", [])
                        if s.get("online", True)), None)
            if not srv:
                from PyQt5.QtWidgets import QMessageBox
                QMessageBox.warning(
                    self, "No server online",
                    f"{chosen[0].get('address')} is offline. Select a server that is "
                    f"online for the RFC 2544 test." if chosen else
                    "Connect to a TGEN server before running the RFC 2544 test."
                )
                return
            address = str(srv.get("address") or "")
            port = next((item.text(0).strip() for item in self.server_tree.selectedItems()
                         if item.parent() and item.parent().text(1) == address), "")
            dlg = Rfc2544Dialog(self, server_url=address, tx_iface=port,
                                servers=self.server_interfaces,
                                receiver_there=self._receiver_there)
            dlg.look_for_a_test()
            dlg.exec_()
        except Exception as e:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(self, "RFC 2544 unavailable",
                                f"Could not open dialog: {e}")

    def show_install_guide(self):
        """Open the Installation Guide dialog from the Help menu."""
        try:
            from widgets.stream_dialog import show_install_guide
            show_install_guide(self)
        except Exception as e:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(self, "Help unavailable", f"Could not open guide: {e}")

    def show_api_guide(self):
        """Open the REST API Guide dialog from the Help menu."""
        try:
            from widgets.stream_dialog import show_api_guide
            show_api_guide(self)
        except Exception as e:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(self, "Help unavailable", f"Could not open guide: {e}")

    def show_rdma_guide(self):
        """Open the dedicated RDMA Guide dialog from the Help menu.
        Added in v0.4.0 — separate entry so the Topology + Ixia
        content isn't buried inside the API Guide where operators
        couldn't find it."""
        try:
            from widgets.stream_dialog import show_rdma_guide
            show_rdma_guide(self)
        except Exception as e:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(self, "Help unavailable", f"Could not open guide: {e}")

    def show_feature_guide(self):
        """Open the 'What's New' feature guide from the Help menu.
        Companion to the API Guide — describes the GUI changes operators
        actually see, with a where-to-click pointer for each one."""
        try:
            from widgets.stream_dialog import show_feature_guide
            show_feature_guide(self)
        except Exception as e:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(self, "Help unavailable", f"Could not open guide: {e}")

    def show_license_dialog(self):
        """Open the License Status dialog. Refreshes locked/unlocked
        state of the licensed menu items after the dialog closes so
        an activation takes effect immediately."""
        try:
            from widgets.license_dialog import show_license_dialog
            show_license_dialog(self)
        except Exception as e:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(
                self, "License dialog unavailable",
                f"Could not open the license dialog: {e}")
            return
        # v0.5.183: re-check every feature-gated QAction so a fresh
        # activation flips menus from grey to enabled without a
        # restart. Same call as menu-build time, driven by
        # `utils.license.is_feature_licensed`.
        try:
            self._refresh_licensed_actions()
        except Exception:
            pass
        # v0.5.183: repaint the status-bar chip so an in-session
        # Deactivate / re-activate reflects immediately.
        try:
            if hasattr(self, "license_chip"):
                self.license_chip.refresh()
        except Exception:
            pass
        try:
            if hasattr(self, "license_banner"):
                self.license_banner.refresh()
        except Exception:
            pass

    def _refresh_licensed_actions(self) -> None:
        """v0.5.183: gate the four licensed menu actions based on
        the currently-loaded license. Runs at menu-build time and
        after Help → License Status… closes so a mid-session
        Deactivate flips menus back to disabled without a restart.

        Uses `is_feature_licensed(...)`. What a valid license leaves
        out is not grey: choosing it says so, see license_gate.
        Kept as a defence-in-depth even though the startup blocking
        dialog already prevents a stray unlicensed session."""
        from utils.license import (
            is_feature_licensed, tooltip_for_locked_feature, load,
        )
        lic = load()
        pairs = (
            (getattr(self, "_dpdk_blast_action", None), "dpdk_blast"),
            (getattr(self, "_rdma_blast_action", None), "rdma_blast"),
            (getattr(self, "_rdma_topology_action", None),
             "rdma_topology"),
            (getattr(self, "_rfc2544_action", None), "rfc2544"),
        )
        for action, feature in pairs:
            if action is None:
                continue
            unlocked = lic.is_valid or is_feature_licensed(feature, lic)
            action.setEnabled(unlocked)
            if unlocked:
                original = action.property("_licensed_tooltip")
                if isinstance(original, str):
                    action.setToolTip(original)
            else:
                if action.property("_licensed_tooltip") is None:
                    action.setProperty(
                        "_licensed_tooltip", action.toolTip())
                action.setToolTip(
                    tooltip_for_locked_feature(feature, lic))
        window = getattr(self, "_ai_window", None)
        if window is not None and not is_feature_licensed("ai", lic):
            window.close()

    def show_capabilities_guide(self):
        """Open the Supported Features / Capabilities Guide from the
        Help menu. The comprehensive capability matrix — every packet
        type, protocol, emulator, backend the app supports. Distinct
        from What's-New (release notes) and API Guide (curl reference)."""
        try:
            from widgets.stream_dialog import show_capabilities_guide
            show_capabilities_guide(self)
        except Exception as e:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(self, "Help unavailable", f"Could not open guide: {e}")

    def _on_open_tab(self, name, for_streams, for_devices):
        """Edit > Copy and Paste act on the tab that is open."""
        tab = self.tab_widget.currentWidget()
        if tab is self.streams_tab:
            for_streams()
        elif tab is self.devices_tab:
            for_devices()
        else:
            self.statusBar().showMessage(
                f"{name} works on the Streams and Devices tabs.", 5000)

    def copy_selected_device(self):
        """Copy the selected device - delegate to devices tab."""
        self.devices_tab.copy_selected_device()

    def paste_device_to_interface(self):
        """Paste device to selected interface - delegate to devices tab."""
        self.devices_tab.paste_device_to_interface()
