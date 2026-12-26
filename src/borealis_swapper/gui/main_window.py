"""Slim MainWindow coordinator orchestrating Home, Focus Progress, and Advanced views."""

from __future__ import annotations

import hashlib
import sys
import time
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtGui import QCloseEvent, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from borealis_swapper import __version__
from borealis_swapper.config import (
    APP_DISPLAY_NAME,
    APP_RELEASES_URL,
    BOREALIS_BRANCH,
    STOCK_DUMP_SPECS,
    AppPaths,
    default_app_paths,
    resource_path,
)
from borealis_swapper.core.app_updater import (
    AppUpdateError,
    AppUpdateStatus,
    StagedAppUpdate,
    launch_windows_self_update,
)
from borealis_swapper.core.device_db import ALL_PROFILES, POC_PROFILES
from borealis_swapper.core.fw_format import TARGET_APPLICATION, TARGET_ICE40, inspect_fw_file
from borealis_swapper.core.github_sync import StockDumpSyncResult, UpstreamUpdateStatus
from borealis_swapper.core.state_store import StateStore
from borealis_swapper.core.steamvr_locator import (
    SteamVrInstallation,
    StockFirmwareSelection,
    detect_steamvr,
    discover_all_stock_firmware,
    discover_stock_firmware,
    resolve_steamvr_dir_selection,
)
from borealis_swapper.core.swap_engine import (
    SwapPlan,
    SwapResult,
    _atomic_write_bytes,
    _atomic_write_text,
)
from borealis_swapper.core.watchman_hid import DeviceSnapshot, WatchmanClient, WatchmanHidError
from borealis_swapper.gui.dialogs.confirm_swap_dialog import ConfirmSwapDialog
from borealis_swapper.gui.dialogs.update_details_dialog import UpdateDetailsDialog, open_https_url
from borealis_swapper.gui.viewmodels import (
    ScannedDeviceEntry,
    ScanOutcome,
    apply_swap_result_to_scan_outcome,
    build_device_card_models,
    build_other_vr_items,
    build_safety_banner_model,
    compute_overall_swap_percent,
    evaluate_action_readiness,
    make_done_focus_state,
    make_error_focus_state,
    make_flashing_focus_state,
    make_preparing_focus_state,
    pick_default_selected_device_key,
)
from borealis_swapper.gui.views.advanced_view import AdvancedView
from borealis_swapper.gui.views.home_view import HomeView
from borealis_swapper.gui.views.progress_view import FocusProgressView
from borealis_swapper.gui.widgets.status_badges import AppUpdateBanner, set_widget_style_id
from borealis_swapper.gui.windows_platform import (
    open_local_folder,
    set_prevent_system_sleep,
    set_windows_close_enabled,
)
from borealis_swapper.gui.workers import (
    AppUpdateDownloadWorker,
    DeviceScanWorker,
    StockDownloadWorker,
    SyncAndBuildOutcome,
    SyncAndBuildWorker,
    SwapWorker,
    UpdateCheckOutcome,
    UpdateCheckWorker,
)

_PAGE_HOME = 0
_PAGE_PROGRESS = 1
_PAGE_ADVANCED = 2


class MainWindow(QMainWindow):
    def __init__(self, paths: AppPaths | None = None) -> None:
        super().__init__()
        self.paths = paths or default_app_paths()
        self.store = StateStore(self.paths.state_db_path)
        self.steamvr: SteamVrInstallation | None = None
        self.last_scan: ScanOutcome | None = None
        self.upstream_status: UpstreamUpdateStatus | None = None
        self.app_update_status: AppUpdateStatus | None = None
        self.stock_cache: dict[str, StockFirmwareSelection] = {}
        self._stock_hwids_used: dict[str, int | None] = {}
        self._cached_snapshots: dict[str, DeviceSnapshot] = {}

        self._selected_device_key: str | None = None
        self._bootloader_board_choice: str = POC_PROFILES[0].board_type
        self._last_completed_device_key: str | None = None
        self._pending_chained_swap: dict[str, object] | None = None
        self._focus_target_summary: str = ""
        self._focus_radio_note: str = ""
        self._current_swap_step: int = 0
        self._current_swap_total: int = 6
        self._current_swap_title: str = ""

        self.busy = False
        self._in_modal_action = False
        self._restarting_for_update = False
        self._scan_in_flight_force = False
        self._pending_force_scan = False
        self._pending_poll_scan = False
        self._fast_pnp_retry_budget = 0

        self._scan_worker: DeviceScanWorker | None = None
        self._update_check_worker: UpdateCheckWorker | None = None
        self._app_update_worker: AppUpdateDownloadWorker | None = None
        self._build_worker: SyncAndBuildWorker | None = None
        self._stock_worker: StockDownloadWorker | None = None
        self._swap_worker: SwapWorker | None = None

        self.setWindowTitle(f"{APP_DISPLAY_NAME} v{__version__}")
        icon_file = resource_path("assets/borealis_swapper.ico")
        if not icon_file.is_file():
            icon_file = resource_path("assets/borealis_swapper.png")
        if icon_file.is_file():
            self.setWindowIcon(QIcon(str(icon_file)))
        self.setMinimumSize(940, 660)
        self.resize(1080, 760)

        self._build_ui()
        self._refresh_steamvr_and_stock(render_home=False)
        self._refresh_advanced_build_cards(render_home=False)
        self._render_home()

        # Fast debounced scan triggered by Windows WM_DEVICECHANGE USB hotplug events
        self._hotplug_debounce = QTimer(self)
        self._hotplug_debounce.setSingleShot(True)
        self._hotplug_debounce.setInterval(300)
        self._hotplug_debounce.timeout.connect(self._on_hotplug_debounce)

        # Backup USB/process poll every 3s while idle (reusing cached device snapshots)
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(3000)
        self._poll_timer.timeout.connect(lambda: self.trigger_scan(force_inspect=False))
        self._poll_timer.start()
        self.trigger_scan(force_inspect=True)

        # Non-blocking background check for upstream Borealis commits & App releases
        QTimer.singleShot(1200, lambda: self.trigger_update_check(silent=True))

    # ------------------------------------------------------------------ UI Setup
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Top Bar
        top_bar = QFrame()
        top_bar.setObjectName("TopBar")
        top_lay = QHBoxLayout(top_bar)
        top_lay.setContentsMargins(16, 10, 16, 10)
        top_lay.setSpacing(10)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        title = QLabel(APP_DISPLAY_NAME)
        title.setObjectName("AppTitle")
        self.lbl_version_badge = QLabel(f"v{__version__}")
        self.lbl_version_badge.setObjectName("VersionBadge")
        self.btn_header_app_update = QPushButton("")
        self.btn_header_app_update.setObjectName("VersionBadgeUpdate")
        self.btn_header_app_update.setVisible(False)
        self.btn_header_app_update.clicked.connect(lambda: self._open_update_details(initial_tab=1))
        title_row.addWidget(title)
        title_row.addWidget(self.lbl_version_badge)
        title_row.addWidget(self.btn_header_app_update)
        top_lay.addLayout(title_row)
        top_lay.addStretch(1)

        # Segmented View Switcher: Home | Advanced
        nav_frame = QFrame()
        nav_frame.setObjectName("NavSegmentFrame")
        nav_lay = QHBoxLayout(nav_frame)
        nav_lay.setContentsMargins(3, 3, 3, 3)
        nav_lay.setSpacing(2)
        self.btn_nav_home = QPushButton("홈")
        self.btn_nav_home.setObjectName("NavTabActive")
        self.btn_nav_home.clicked.connect(lambda: self._switch_tab(_PAGE_HOME))
        self.btn_nav_advanced = QPushButton("고급 · 진단")
        self.btn_nav_advanced.setObjectName("NavTab")
        self.btn_nav_advanced.clicked.connect(lambda: self._switch_tab(_PAGE_ADVANCED))
        nav_lay.addWidget(self.btn_nav_home)
        nav_lay.addWidget(self.btn_nav_advanced)
        top_lay.addWidget(nav_frame)

        self.btn_check_updates = QPushButton("업데이트 확인")
        self.btn_check_updates.setObjectName("GhostButton")
        self.btn_check_updates.clicked.connect(lambda: self.trigger_update_check(silent=False))
        self.btn_refresh = QPushButton("새로고침")
        self.btn_refresh.setObjectName("GhostButton")
        self.btn_refresh.clicked.connect(lambda: self.trigger_scan(force_inspect=True))
        top_lay.addWidget(self.btn_check_updates)
        top_lay.addWidget(self.btn_refresh)
        root.addWidget(top_bar)

        # Main Workspace Container
        content = QWidget()
        clay = QVBoxLayout(content)
        clay.setContentsMargins(16, 12, 16, 14)
        clay.setSpacing(10)

        # App Self-Update Notification Banner
        self.app_update_banner = AppUpdateBanner()
        self.app_update_banner.notes_requested.connect(lambda: self._open_update_details(initial_tab=1))
        self.app_update_banner.install_requested.connect(self._start_app_update_or_open_releases)
        self.app_update_banner.dismiss_requested.connect(self._dismiss_app_update_banner)
        clay.addWidget(self.app_update_banner)

        # Stacked Views (Home | Focus Progress | Advanced)
        self.stack = QStackedWidget()
        self.home_view = HomeView()
        self.progress_view = FocusProgressView()
        self.advanced_view = AdvancedView()

        self.stack.addWidget(self.home_view)
        self.stack.addWidget(self.progress_view)
        self.stack.addWidget(self.advanced_view)
        clay.addWidget(self.stack, 1)

        root.addWidget(content, 1)

        # Wire HomeView signals
        self.home_view.device_selected.connect(self._on_device_selected)
        self.home_view.bootloader_board_changed.connect(self._on_bootloader_board_changed)
        self.home_view.swap_borealis_requested.connect(lambda: self._request_swap("borealis"))
        self.home_view.swap_stock_requested.connect(lambda: self._request_swap("stock"))
        self.home_view.prepare_borealis_requested.connect(lambda: self._start_sync_and_build(force_rebuild=False))
        self.home_view.prepare_stock_requested.connect(self._prepare_selected_stock_only)
        self.home_view.pick_steamvr_requested.connect(self._pick_steamvr_dir)
        self.home_view.open_stock_settings_requested.connect(self._open_advanced_for_selected_stock)

        # Wire FocusProgressView signals
        self.progress_view.done_requested.connect(self._return_to_home_from_focus)
        self.progress_view.flash_another_requested.connect(self._flash_another_device)
        self.progress_view.open_advanced_logs_requested.connect(self._open_advanced_from_focus)

        # Wire AdvancedView signals
        self.advanced_view.manual_backup_requested.connect(self._manual_backup_calibration)
        self.advanced_view.view_changelog_requested.connect(lambda: self._open_update_details(initial_tab=0))
        self.advanced_view.sync_build_requested.connect(
            lambda force: self._start_sync_and_build(force_rebuild=force)
        )
        self.advanced_view.pick_steamvr_requested.connect(self._pick_steamvr_dir)
        self.advanced_view.download_stock_requested.connect(
            lambda bt: self._start_download_stock(bt)
        )
        self.advanced_view.pick_stock_fw_requested.connect(self._pick_stock_fw)
        self.advanced_view.combo_board.currentIndexChanged.connect(self._refresh_advanced_stock_labels)
        self.advanced_view.open_data_folder_requested.connect(self._open_data_folder)
        self.advanced_view.clear_logs_requested.connect(self.advanced_view.clear_logs)

    # ------------------------------------------------------------------ Logging & Navigation
    def append_log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        self.advanced_view.append_log(line)
        if self.stack.currentIndex() == _PAGE_PROGRESS:
            self.progress_view.append_log(line)

    def _switch_tab(self, page_index: int) -> None:
        if self.busy:
            return
        self.stack.setCurrentIndex(page_index)
        set_widget_style_id(
            self.btn_nav_home,
            "NavTabActive" if page_index == _PAGE_HOME else "NavTab",
        )
        set_widget_style_id(
            self.btn_nav_advanced,
            "NavTabActive" if page_index == _PAGE_ADVANCED else "NavTab",
        )

    def _return_to_home_from_focus(self) -> None:
        if self.busy:
            return
        self._switch_tab(_PAGE_HOME)
        self._render_home()
        self.trigger_scan(force_inspect=True)

    def _flash_another_device(self) -> None:
        if self.busy:
            return
        # Move selection to the next different swappable device if available
        if self.last_scan is not None and self._last_completed_device_key:
            for e in self.last_scan.device_entries:
                if e.is_swappable and e.device_key != self._last_completed_device_key:
                    self._selected_device_key = e.device_key
                    break
        self._switch_tab(_PAGE_HOME)
        self._render_home()
        self.trigger_scan(force_inspect=True)

    def _open_advanced_from_focus(self) -> None:
        if self.busy:
            return
        self._switch_tab(_PAGE_ADVANCED)
        self._render_home()
        self.trigger_scan(force_inspect=True)

    def _open_advanced_for_selected_stock(self) -> None:
        if self.busy:
            return
        entry = self._selected_entry()
        bt = (
            entry.detected_board_type
            if (entry is not None and entry.detected_board_type)
            else self._bootloader_board_choice
        )
        if bt in ALL_PROFILES:
            self._sync_advanced_board_combo(bt)
        self._switch_tab(_PAGE_ADVANCED)
        self._refresh_advanced_stock_labels(render_home=False)

    # ------------------------------------------------------------------ Busy & Window Safety Lock
    def _set_busy(self, busy: bool, *, lock_reason: str = "") -> None:
        self.busy = busy
        if busy:
            self._poll_timer.stop()
            self._hotplug_debounce.stop()
        else:
            self._poll_timer.start()

        self.btn_nav_home.setEnabled(not busy)
        self.btn_nav_advanced.setEnabled(not busy)
        self.btn_check_updates.setEnabled(not busy)
        self.btn_refresh.setEnabled(not busy)
        self.btn_header_app_update.setEnabled(not busy)
        self.app_update_banner.set_controls_enabled(not busy)
        self.advanced_view.set_busy(busy)

        set_windows_close_enabled(int(self.winId()), not busy)
        set_prevent_system_sleep(busy)

        if busy and lock_reason:
            self.setWindowTitle(f"[{lock_reason} — 종료 불가] {APP_DISPLAY_NAME} v{__version__}")
        else:
            self.setWindowTitle(f"{APP_DISPLAY_NAME} v{__version__}")
        self._render_home()

    def _stop_and_wait_scan(self) -> bool:
        """Cooperatively cancel any in-flight DeviceScanWorker and verify all HID handles are closed."""
        self._poll_timer.stop()
        self._hotplug_debounce.stop()
        worker = self._scan_worker
        if worker is not None and worker.isRunning():
            worker.cancel()
            if not worker.wait(5000):
                self.append_log("경고: 백그라운드 USB 스캔 스레드가 제한 시간(5초) 내에 종료되지 않았습니다.")
                return False
        return True

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._restarting_for_update:
            self._stop_and_wait_scan()
            if self._app_update_worker is not None and self._app_update_worker.isRunning():
                self._app_update_worker.wait(2000)
            if self._update_check_worker is not None and self._update_check_worker.isRunning():
                self._update_check_worker.wait(2000)
            set_prevent_system_sleep(False)
            event.accept()
            return
        if self._swap_worker is not None and self._swap_worker.isRunning():
            QMessageBox.warning(
                self,
                "플래싱 진행 중 — 종료 불가",
                "펌웨어 스왑(플래싱)이 진행 중입니다.\n"
                "작업 도중 창을 닫거나 USB를 뽑으면 플래싱이 중단될 수 있습니다. 완료될 때까지 기다려 주세요.",
            )
            event.ignore()
            return
        if self._build_worker is not None and self._build_worker.isRunning():
            QMessageBox.warning(
                self,
                "동기화 / 빌드 진행 중 — 종료 대기 필요",
                "GitHub 동기화 또는 네이티브 컴파일/툴체인 설치가 진행 중입니다.\n"
                "중간 강제 종료 시 툴체인·빌드 파일이 손상될 수 있으므로 완료 후 종료해 주세요.",
            )
            event.ignore()
            return
        if self._stock_worker is not None and self._stock_worker.isRunning():
            QMessageBox.warning(
                self,
                "순정 펌웨어 다운로드 진행 중 — 종료 대기 필요",
                "순정 펌웨어 다운로드 및 무결성 검증이 진행 중입니다. 잠시 후 완료되면 종료해 주세요.",
            )
            event.ignore()
            return
        if self._app_update_worker is not None and self._app_update_worker.isRunning():
            QMessageBox.warning(
                self,
                "앱 업데이트 다운로드 진행 중 — 종료 대기 필요",
                "새 버전 다운로드 및 SHA-256 검증이 진행 중입니다. 완료되면 자동으로 재시작됩니다.",
            )
            event.ignore()
            return
        if self.busy:
            event.ignore()
            return
        self._stop_and_wait_scan()
        if self._update_check_worker is not None and self._update_check_worker.isRunning():
            self._update_check_worker.wait(3000)
        set_prevent_system_sleep(False)
        event.accept()

    def _open_data_folder(self) -> None:
        if self.busy or self._in_modal_action:
            return
        try:
            self.paths.root.mkdir(parents=True, exist_ok=True)
            open_local_folder(self.paths.root)
        except OSError as exc:
            QMessageBox.warning(self, "폴더 열기 실패", f"데이터 폴더를 열지 못했습니다:\n{exc}")

    # ------------------------------------------------------------------ Device Scanning & Rendering
    def _selected_entry(self) -> ScannedDeviceEntry | None:
        if self.last_scan is None or not self._selected_device_key:
            return None
        return next(
            (e for e in self.last_scan.device_entries if e.device_key == self._selected_device_key),
            None,
        )

    def nativeEvent(self, eventType: object, message: object) -> tuple[bool, int]:
        """Listen for Windows WM_DEVICECHANGE so USB plug-in triggers a scan within ~300ms."""
        if (
            sys.platform.startswith("win")
            and not getattr(self, "busy", True)
            and not getattr(self, "_in_modal_action", False)
        ):
            try:
                is_win_msg = (
                    eventType == b"windows_generic_MSG"
                    or eventType == "windows_generic_MSG"
                    or (hasattr(eventType, "data") and eventType.data() == b"windows_generic_MSG")
                )
                timer = getattr(self, "_hotplug_debounce", None)
                if is_win_msg and message is not None and timer is not None:
                    import ctypes
                    from ctypes import wintypes

                    msg = wintypes.MSG.from_address(int(message))
                    # WM_DEVICECHANGE (0x0219): DBT_DEVNODES_CHANGED / ARRIVAL / REMOVECOMPLETE
                    if msg.message == 0x0219 and msg.wParam in (0x0007, 0x8000, 0x8004):
                        self._fast_pnp_retry_budget = 4
                        timer.start(300)
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def _on_hotplug_debounce(self) -> None:
        if self.busy or self._in_modal_action:
            return
        self.trigger_scan(force_inspect=False)

    def _on_device_selected(self, device_key: str) -> None:
        if self.busy:
            return
        self._selected_device_key = device_key
        entry = self._selected_entry()
        if entry is not None:
            if entry.is_bootloader and entry.known_bootloader_board:
                self._bootloader_board_choice = entry.known_bootloader_board
            if entry.detected_board_type:
                self._maybe_refresh_hwid_stock(entry)
                self._sync_advanced_board_combo(entry.detected_board_type)
        self._render_home()

    def _on_bootloader_board_changed(self, board_type: str) -> None:
        if self.busy:
            return
        self._bootloader_board_choice = board_type
        self._sync_advanced_board_combo(board_type)
        self._render_home()

    def _sync_advanced_board_combo(self, board_type: str) -> None:
        """Sync AdvancedView board combo without triggering a duplicate `_render_home()` pass."""
        combo = self.advanced_view.combo_board
        was_blocked = combo.blockSignals(True)
        try:
            self.advanced_view.set_selected_board_type(board_type)
        finally:
            combo.blockSignals(was_blocked)
        self._refresh_advanced_stock_labels(render_home=False)

    def _render_home(self) -> None:
        banner = build_safety_banner_model(self.last_scan)
        self.home_view.set_safety_banner(banner)

        cards = build_device_card_models(
            self.last_scan,
            selected_device_key=self._selected_device_key,
            store=self.store,
            upstream=self.upstream_status,
        )
        other_vr = build_other_vr_items(self.last_scan)
        self.home_view.set_devices(cards, other_vr)

        readiness = evaluate_action_readiness(
            outcome=self.last_scan,
            selected_device_key=self._selected_device_key,
            bootloader_board_choice=self._bootloader_board_choice,
            store=self.store,
            steamvr=self.steamvr,
            stock_cache=self.stock_cache,
            upstream=self.upstream_status,
        )
        self.home_view.set_readiness(readiness, busy=self.busy)
        self.advanced_view.update_device_diagnostics(
            self._selected_entry(),
            store=self.store,
            upstream=self.upstream_status,
            can_manual_backup=readiness.can_manual_backup,
        )

    def trigger_scan(self, force_inspect: bool = True) -> None:
        if self.busy:
            return
        if self._scan_worker is not None and self._scan_worker.isRunning():
            # Never drop a forced refresh or hotplug re-scan if another scan is already in flight
            if force_inspect and not self._scan_in_flight_force:
                self._pending_force_scan = True
            elif not force_inspect:
                self._pending_poll_scan = True
            return
        self._scan_in_flight_force = force_inspect
        self._pending_force_scan = False
        self._pending_poll_scan = False
        if force_inspect:
            self.btn_refresh.setText("스캔 중...")
        cache = {} if force_inspect else dict(self._cached_snapshots)
        worker = DeviceScanWorker(
            self.store,
            force_inspect=force_inspect,
            cached_snapshots=cache,
        )
        self._scan_worker = worker
        worker.topology_ready.connect(self._on_scan_topology_ready)
        worker.finished_scan.connect(self._on_scan_finished)
        worker.finished.connect(lambda w=worker: self._on_scan_thread_exited(w))
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_scan_topology_ready(self, prelim: ScanOutcome) -> None:
        if self.busy:
            return
        self.last_scan = prelim
        self._render_home()

    def _on_scan_finished(self, outcome: ScanOutcome) -> None:
        if self.busy:
            return
        self.last_scan = outcome
        self._cached_snapshots = {
            e.device_key: e.snapshot
            for e in outcome.device_entries
            if e.snapshot is not None
        }
        self._selected_device_key = pick_default_selected_device_key(
            outcome.device_entries,
            self._selected_device_key,
        )
        entry = self._selected_entry()
        if entry is not None:
            if entry.is_bootloader and entry.known_bootloader_board:
                self._bootloader_board_choice = entry.known_bootloader_board
            if entry.detected_board_type:
                self._maybe_refresh_hwid_stock(entry)
                self._sync_advanced_board_combo(entry.detected_board_type)
        self._render_home()

        # If a newly plugged device is still binding mi_00 or failed its very first HID probe,
        # retry quickly (700ms) instead of waiting a full 3s polling interval.
        needs_pnp_retry = any(
            e.usb_device.kind == "watchman_v3_app"
            and (not e.usb_device.has_control_interface or e.inspect_error is not None)
            for e in outcome.device_entries
        )
        if needs_pnp_retry and not outcome.interlock.steamvr_running and self._fast_pnp_retry_budget > 0:
            self._fast_pnp_retry_budget -= 1
            self._hotplug_debounce.start(700)
        elif not needs_pnp_retry:
            self._fast_pnp_retry_budget = 0

    def _on_scan_thread_exited(self, worker: DeviceScanWorker) -> None:
        """Runs on QThread.finished (guaranteed OS thread exit) so queued scans never race isRunning()."""
        if self._scan_worker is worker:
            self._scan_worker = None
        self._scan_in_flight_force = False
        self.btn_refresh.setText("새로고침")
        if self.busy:
            self._pending_force_scan = False
            self._pending_poll_scan = False
            return
        if self._pending_force_scan:
            self._pending_force_scan = False
            self._pending_poll_scan = False
            self.trigger_scan(force_inspect=True)
        elif self._pending_poll_scan:
            self._pending_poll_scan = False
            self.trigger_scan(force_inspect=False)

    # ------------------------------------------------------------------ SteamVR & Stock
    def _extra_dirs_for_board(self, board_type: str) -> tuple[Path, ...]:
        if board_type == "vive_tracker":
            return (self.paths.stock_cache_dir, self.paths.aurora_dir)
        return (self.paths.stock_cache_dir,)

    def _current_hwids_by_board(self) -> dict[str, int | None]:
        hwids: dict[str, int | None] = {}
        if self.last_scan is not None:
            for e in self.last_scan.device_entries:
                if e.snapshot is not None and e.detected_board_type:
                    hwids.setdefault(e.detected_board_type, e.snapshot.identity.hwid)
        sel = self._selected_entry()
        if sel is not None and sel.snapshot is not None and sel.detected_board_type:
            hwids[sel.detected_board_type] = sel.snapshot.identity.hwid
        return hwids

    def _maybe_refresh_hwid_stock(self, entry: ScannedDeviceEntry) -> None:
        """Refresh exact-HWID stock selection (e.g., Index Controller EV vs MP) when HWID changes."""
        if entry.snapshot is None or not entry.detected_board_type:
            return
        bt = entry.detected_board_type
        hwid = entry.snapshot.identity.hwid
        if self._stock_hwids_used.get(bt) == hwid:
            return
        ov_app, ov_ice = self.store.get_stock_override(bt)
        sel = discover_stock_firmware(
            board_type=bt,
            steamvr_dir=self.steamvr.steamvr_dir if self.steamvr else None,
            extra_dirs=self._extra_dirs_for_board(bt),
            override_app_fw=ov_app or None,
            override_ice40_fw=ov_ice or None,
            hwid=hwid,
        )
        self.stock_cache[bt] = sel
        self._stock_hwids_used[bt] = hwid
        if sel.is_complete and sel.app_fw and sel.ice40_fw:
            self.store.record_stock_hashes(
                bt,
                sel.app_fw.raw_crc32,
                sel.app_fw.file_sha256,
                sel.ice40_fw.file_sha256,
            )

    def _refresh_steamvr_and_stock(self, *, render_home: bool = True) -> None:
        saved = self.store.get_steamvr_dir()
        self.steamvr = detect_steamvr(saved or None)
        board_types = tuple(p.board_type for p in POC_PROFILES)
        extra_by_board = {bt: self._extra_dirs_for_board(bt) for bt in board_types}
        overrides_by_board = {
            bt: tuple((v or None) for v in self.store.get_stock_override(bt))
            for bt in board_types
        }
        hwids_by_board = self._current_hwids_by_board()
        batch = discover_all_stock_firmware(
            board_types,
            steamvr_dir=self.steamvr.steamvr_dir if self.steamvr else None,
            extra_dirs_by_board=extra_by_board,
            overrides_by_board=overrides_by_board,
            hwids_by_board=hwids_by_board,
        )
        for bt, sel in batch.items():
            self.stock_cache[bt] = sel
            self._stock_hwids_used[bt] = hwids_by_board.get(bt)
            if sel.is_complete and sel.app_fw and sel.ice40_fw:
                self.store.record_stock_hashes(
                    bt,
                    sel.app_fw.raw_crc32,
                    sel.app_fw.file_sha256,
                    sel.ice40_fw.file_sha256,
                )
        self._refresh_advanced_stock_labels(render_home=render_home)

    def _refresh_advanced_stock_labels(self, *, render_home: bool = True) -> None:
        self.advanced_view.update_steamvr_and_stock(
            steamvr=self.steamvr,
            stock_cache=self.stock_cache,
            store=self.store,
            stock_cache_dir=self.paths.stock_cache_dir,
        )
        if render_home:
            self._render_home()

    def _refresh_advanced_build_cards(self, *, render_home: bool = True) -> None:
        self.advanced_view.update_build_cards(store=self.store, upstream=self.upstream_status)
        if render_home:
            self._render_home()

    def _pick_steamvr_dir(self) -> None:
        if self.busy or self._in_modal_action:
            return
        chosen = QFileDialog.getExistingDirectory(self, "SteamVR 설치 폴더 선택")
        if not chosen:
            return
        resolved = resolve_steamvr_dir_selection(chosen)
        if resolved is None or resolved.lwu_exe is None:
            QMessageBox.warning(
                self,
                "SteamVR 폴더 확인 실패",
                "선택한 폴더에서 `lighthouse_watchman_update.exe`를 찾지 못했습니다.\n\n"
                "SteamVR 설치 폴더(예: `D:\\SteamLibrary\\steamapps\\common\\SteamVR`) "
                "또는 해당 Steam 라이브러리 폴더를 선택해 주세요.",
            )
            return
        final_dir = str(resolved.steamvr_dir)
        self.store.set_steamvr_dir(final_dir)
        self._refresh_steamvr_and_stock()
        if Path(chosen).resolve() != resolved.steamvr_dir:
            self.append_log(f"SteamVR 폴더 자동 보정 및 설정: {chosen} → {final_dir}")
        else:
            self.append_log(f"SteamVR 폴더 설정: {final_dir}")

    def _pick_stock_fw(self, board_type: str, target: int) -> None:
        if self.busy or self._in_modal_action:
            return
        profile = ALL_PROFILES[board_type]
        label = "Application" if target == TARGET_APPLICATION else "iCE40 FPGA"
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            f"{profile.display_name} 순정 {label} (.fw) 선택",
            str(self.steamvr.steamvr_dir) if self.steamvr else "",
            "Watchman Firmware (*.fw);;All Files (*)",
        )
        if not file_path:
            return
        try:
            info = inspect_fw_file(Path(file_path))
        except OSError as exc:
            QMessageBox.critical(
                self,
                "파일 읽기 오류",
                f"선택한 펌웨어 파일을 읽지 못했습니다:\n{exc}",
            )
            return
        if not info.is_valid or len(info.footers) != 1 or info.target != target:
            QMessageBox.critical(
                self,
                "펌웨어 검증 실패",
                f"선택한 파일이 올바른 단일 푸터 {label} `.fw` 파일이 아닙니다.\n"
                f"감지 타겟: {info.target_name} (푸터 {len(info.footers)}개)\n"
                f"오류: {', '.join(info.validation_errors) or '타겟/구조 불일치'}",
            )
            return
        if target == TARGET_APPLICATION:
            if not info.vector_table_valid:
                QMessageBox.critical(
                    self,
                    "아키텍처 불일치",
                    "선택한 파일이 유효한 ATSAMG55 Watchman v3 ARM Cortex-M4 펌웨어가 아닙니다.",
                )
                return
            if info.is_borealis_app:
                QMessageBox.critical(
                    self,
                    "순정 펌웨어 아님",
                    "선택한 파일은 Borealis 펌웨어입니다. 순정 SteamVR Application `.fw` 파일을 선택하세요.",
                )
                return
        if target == TARGET_ICE40:
            leaf_lower = Path(file_path).name.lower()
            if any(tok in leaf_lower for tok in ("corelv", "indexhmd")):
                QMessageBox.critical(
                    self,
                    "HMD 전용 FPGA 차단",
                    f"선택한 파일({Path(file_path).name})은 유선 HMD 전용(corelv/indexhmd) 비트스트림입니다.\n"
                    "핀맵 불일치 방지를 위해 트래커/컨트롤러 순정 FPGA로 지정할 수 없습니다.",
                )
                return
            if info.is_aurora:
                QMessageBox.critical(
                    self,
                    "순정 FPGA 아님",
                    "선택한 파일은 Aurora 패치 FPGA입니다. 순정 Valve iCE40 `.fw` 파일을 선택하세요.",
                )
                return
            if not info.ice40_header or info.ice40_header.part != profile.expected_fpga_part:
                got = info.ice40_header.part if info.ice40_header else "unknown"
                QMessageBox.critical(
                    self,
                    "FPGA 패키지 불일치",
                    f"{profile.display_name}는 {profile.expected_fpga_part}가 필요하지만 "
                    f"선택한 파일은 {got}용입니다.",
                )
                return

        ov_app, ov_ice = self.store.get_stock_override(board_type)
        if target == TARGET_APPLICATION:
            ov_app = file_path
        else:
            ov_ice = file_path
        self.store.set_stock_override(board_type, ov_app, ov_ice)
        self._refresh_steamvr_and_stock()
        self.append_log(f"[{board_type}] 순정 {label} 파일 지정 완료: {Path(file_path).name}")

    # ------------------------------------------------------------------ Update Checks & App Self-Update
    def trigger_update_check(
        self,
        *,
        silent: bool = False,
        check_upstream: bool = True,
        check_app: bool = True,
    ) -> None:
        if self.busy and not silent:
            return
        if self._update_check_worker is not None and self._update_check_worker.isRunning():
            return
        if not silent:
            self.btn_check_updates.setEnabled(False)
            self.btn_check_updates.setText("확인 중...")
            self.append_log("GitHub에서 Borealis 원본 커밋 · Aurora 릴리스 · 프로그램 최신 버전을 확인 중...")

        worker = UpdateCheckWorker(
            self.store,
            silent=silent,
            check_upstream=check_upstream,
            check_app=check_app,
        )
        self._update_check_worker = worker
        worker.finished_check.connect(self._on_update_check_finished)
        worker.finished.connect(
            lambda w=worker: setattr(self, "_update_check_worker", None)
            if self._update_check_worker is w
            else None
        )
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_update_check_finished(self, outcome: UpdateCheckOutcome) -> None:
        self.btn_check_updates.setText("업데이트 확인")
        self.btn_check_updates.setEnabled(not self.busy)

        if outcome.upstream is not None:
            self.upstream_status = outcome.upstream
            rc = outcome.upstream.remote_commit
            if outcome.upstream.source_update_available and outcome.upstream.local_commit_sha:
                self.append_log(
                    f"[원본 업데이트] Nyabsi/Borealis {BOREALIS_BRANCH}: "
                    f"{outcome.upstream.local_commit_sha[:7]} → {rc.short_sha} — {rc.message}"
                )
            elif not outcome.silent:
                self.append_log(f"[원본 확인] Nyabsi/Borealis 최신 커밋: {rc.short_sha} — {rc.message}")
        elif outcome.upstream_error and not outcome.silent:
            self.append_log(f"[원본 확인 실패] {outcome.upstream_error}")

        if outcome.app_update is not None:
            self.app_update_status = outcome.app_update
            if outcome.app_update.update_available and outcome.app_update.latest_release:
                self.append_log(
                    f"[프로그램 업데이트] 새 버전 {outcome.app_update.latest_release.tag_name} 출시!"
                )
            elif not outcome.silent:
                self.append_log(f"[프로그램 확인] 현재 최신 버전입니다 (v{outcome.app_update.current_version}).")
        elif outcome.app_error and not outcome.silent:
            self.append_log(f"[프로그램 확인 실패] {outcome.app_error}")

        self._refresh_app_update_banner(force_show=(not outcome.silent))
        self._refresh_advanced_build_cards()

        if not outcome.silent and outcome.upstream_error and outcome.app_error:
            QMessageBox.warning(
                self,
                "업데이트 확인 실패",
                f"GitHub 업데이트 정보를 조회하지 못했습니다:\n\n"
                f"• Borealis 원본: {outcome.upstream_error}\n"
                f"• 프로그램 릴리스: {outcome.app_error}",
            )

    def _refresh_app_update_banner(self, *, force_show: bool = False) -> None:
        st = self.app_update_status
        if st is None or not st.update_available or st.latest_release is None:
            self.btn_header_app_update.setVisible(False)
            self.app_update_banner.setVisible(False)
            return
        self.btn_header_app_update.setText(f"새 버전 {st.latest_release.tag_name}")
        self.btn_header_app_update.setVisible(True)
        self.app_update_banner.apply_status(
            st,
            dismissed_tag=self.store.get_dismissed_app_tag(),
            force_show=force_show,
        )

    def _dismiss_app_update_banner(self) -> None:
        if self.app_update_status and self.app_update_status.latest_release:
            self.store.set_dismissed_app_tag(self.app_update_status.latest_release.tag_name)
        self.app_update_banner.setVisible(False)

    def _open_update_details(self, *, initial_tab: int = 0) -> None:
        if self.busy or self._in_modal_action:
            return
        install_requested = False
        self._in_modal_action = True
        try:
            dlg = UpdateDetailsDialog(
                self,
                upstream=self.upstream_status,
                local_source=self.store.get_source_info(),
                local_aurora=self.store.get_aurora_info(),
                app_status=self.app_update_status,
                initial_tab=initial_tab,
            )
            dlg.exec()
            install_requested = dlg.install_requested
        finally:
            self._in_modal_action = False

        if install_requested:
            self._start_app_update_or_open_releases()

    def _start_app_update_or_open_releases(self) -> None:
        if self.busy or self._in_modal_action:
            return
        st = self.app_update_status
        if st is None or st.latest_release is None:
            open_https_url(APP_RELEASES_URL)
            return
        rel = st.latest_release
        if not st.can_self_install:
            open_https_url(rel.html_url)
            return

        self._in_modal_action = True
        self._poll_timer.stop()
        try:
            reply = QMessageBox.question(
                self,
                "프로그램 업데이트 설치 확인",
                f"{APP_DISPLAY_NAME} {rel.tag_name}(으)로 업데이트할까요?\n"
                f"(현재 버전: v{st.current_version})\n\n"
                "• SHA-256 체크섬 검증 후 실행 파일을 안전하게 교체하고 자동 재시작합니다.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
        finally:
            self._in_modal_action = False

        if reply != QMessageBox.StandardButton.Yes:
            if not self.busy:
                self._poll_timer.start()
            return

        if not self._stop_and_wait_scan():
            QMessageBox.warning(
                self,
                "USB 스캔 대기 중",
                "진행 중인 USB 장치 조회가 종료되지 않았습니다. 잠시 후 다시 시도해 주세요.",
            )
            self._poll_timer.start()
            return
        self._set_busy(True, lock_reason="앱 업데이트 중")
        self._focus_target_summary = f"{APP_DISPLAY_NAME} {rel.tag_name}"
        self._focus_radio_note = ""
        self.progress_view.reset_logs()
        self.stack.setCurrentIndex(_PAGE_PROGRESS)
        self.progress_view.apply_state(
            make_preparing_focus_state(
                headline=f"{APP_DISPLAY_NAME} {rel.tag_name} 다운로드 중",
                target_summary="SHA-256 무결성 검증 후 새 버전으로 자동 재시작합니다.",
                will_chain_swap=False,
            )
        )
        self.append_log(f"=== {APP_DISPLAY_NAME} {rel.tag_name} 자동 업데이트 시작 ===")

        worker = AppUpdateDownloadWorker(self.paths, rel)
        self._app_update_worker = worker
        worker.log_line.connect(self.append_log)
        worker.progress.connect(self._on_prepare_progress)
        worker.succeeded.connect(self._on_app_update_downloaded)
        worker.failed.connect(self._on_app_update_failed)
        worker.finished.connect(
            lambda w=worker: setattr(self, "_app_update_worker", None)
            if self._app_update_worker is w
            else None
        )
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_app_update_downloaded(self, staged: StagedAppUpdate) -> None:
        self.progress_view.set_progress(f"{staged.release.tag_name} 검증 완료 — 재시작 적용 중...", 100)
        QApplication.processEvents()
        try:
            launch_windows_self_update(staged, updates_dir=self.paths.updates_dir)
        except AppUpdateError as exc:
            self.append_log(f"자동 교체 실행 실패: {exc}")
            self.progress_view.apply_state(
                make_error_focus_state(
                    headline="업데이트 적용 실패",
                    error_detail=str(exc),
                    target_summary=f"다운로드 파일: {staged.staged_exe_path}",
                    was_flashing=False,
                )
            )
            self._set_busy(False)
            return

        self._restarting_for_update = True
        if self._app_update_worker is not None and self._app_update_worker.isRunning():
            self._app_update_worker.wait(2000)
        set_windows_close_enabled(int(self.winId()), True)
        set_prevent_system_sleep(False)
        QApplication.quit()

    def _on_app_update_failed(self, err: str) -> None:
        self.progress_view.apply_state(
            make_error_focus_state(
                headline="프로그램 업데이트 다운로드 실패",
                error_detail=err,
                target_summary="GitHub Releases에서 직접 내려받을 수도 있습니다.",
                was_flashing=False,
            )
        )
        self._set_busy(False)

    # ------------------------------------------------------------------ Manual Backup
    def _manual_backup_calibration(self) -> None:
        if self.busy or self._in_modal_action:
            return
        entry = self._selected_entry()
        if entry is None or entry.snapshot is None or entry.is_bootloader or not entry.is_swappable:
            return
        snap = entry.snapshot
        self._in_modal_action = True
        if not self._stop_and_wait_scan():
            self._in_modal_action = False
            self._poll_timer.start()
            QMessageBox.warning(
                self,
                "USB 스캔 대기 중",
                "진행 중인 USB 장치 조회가 종료되지 않았습니다. 잠시 후 다시 시도해 주세요.",
            )
            return
        self._set_busy(True, lock_reason="캘리브레이션 백업 중")
        try:
            with WatchmanClient.open(snap.usb_path or entry.usb_device.primary_path, snap.serial) as cli:
                comp, text = cli.read_stored_config()
            sha = hashlib.sha256(comp).hexdigest()
            ts = time.strftime("%Y%m%d-%H%M%S")
            self.paths.backups_dir.mkdir(parents=True, exist_ok=True)
            safe_sn = "".join(c if c.isalnum() or c in "-_" else "_" for c in snap.serial)
            z_path = self.paths.backups_dir / f"{safe_sn}_{ts}.stored_conf.zlib"
            j_path = self.paths.backups_dir / f"{safe_sn}_{ts}.stored_conf.json"
            _atomic_write_bytes(z_path, comp)
            _atomic_write_text(j_path, text)
            self.store.record_device_backup(snap.serial, j_path, backup_sha256=sha)
            self.append_log(f"캘리브레이션 원자적 백업 저장 완료 (SHA256={sha[:12]}...): {j_path}")
            QMessageBox.information(self, "백업 완료", f"캘리브레이션 JSON이 안전하게 저장되었습니다:\n{j_path}")
        except (WatchmanHidError, OSError) as exc:
            QMessageBox.critical(self, "백업 실패", str(exc))
        finally:
            self._in_modal_action = False
            self._set_busy(False)
            self.trigger_scan(force_inspect=True)

    # ------------------------------------------------------------------ Firmware Prep (Borealis & Stock)
    def _on_prepare_progress(self, label: str, done: int, total: int) -> None:
        pct = int(done * 100 / total) if total > 0 else -1
        self.progress_view.set_progress(label, pct)

    def _prepare_selected_stock_only(self) -> None:
        readiness = evaluate_action_readiness(
            outcome=self.last_scan,
            selected_device_key=self._selected_device_key,
            bootloader_board_choice=self._bootloader_board_choice,
            store=self.store,
            steamvr=self.steamvr,
            stock_cache=self.stock_cache,
            upstream=self.upstream_status,
        )
        bt = readiness.effective_board_type or self._bootloader_board_choice
        self._start_download_stock(bt)

    def _start_sync_and_build(
        self,
        *,
        force_rebuild: bool = False,
        chained_from_swap: bool = False,
        board_types: tuple[str, ...] | None = None,
    ) -> None:
        if not chained_from_swap and (self.busy or self._in_modal_action):
            return
        targets = board_types or tuple(p.board_type for p in POC_PROFILES)
        boards_label = " · ".join(ALL_PROFILES[bt].display_name for bt in targets if bt in ALL_PROFILES)
        if not chained_from_swap:
            if not self._stop_and_wait_scan():
                self._poll_timer.start()
                QMessageBox.warning(
                    self,
                    "USB 스캔 대기 중",
                    "진행 중인 USB 장치 조회가 종료되지 않았습니다. 잠시 후 다시 시도해 주세요.",
                )
                return
            self._focus_target_summary = f"{boards_label}용 네이티브 빌드 및 FPGA 검증"
            self._focus_radio_note = ""
            self._set_busy(True, lock_reason="펌웨어 준비 중")
            self.progress_view.reset_logs()
            self.stack.setCurrentIndex(_PAGE_PROGRESS)
            self.progress_view.apply_state(
                make_preparing_focus_state(
                    headline="Borealis + Aurora 최신 펌웨어 준비 중",
                    target_summary=self._focus_target_summary,
                    will_chain_swap=False,
                )
            )
        self.append_log(f"=== Borealis 최신 Pull & 네이티브 빌드 시작 ({', '.join(targets)}) ===")

        worker = SyncAndBuildWorker(
            self.paths,
            self.store,
            targets,
            force_rebuild=force_rebuild,
        )
        self._build_worker = worker
        worker.log_line.connect(self.append_log)
        worker.progress.connect(self._on_prepare_progress)
        worker.succeeded.connect(self._on_build_succeeded)
        worker.failed.connect(self._on_prepare_failed)
        worker.finished.connect(
            lambda w=worker: setattr(self, "_build_worker", None)
            if self._build_worker is w
            else None
        )
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_build_succeeded(self, outcome: SyncAndBuildOutcome) -> None:
        if self.upstream_status is not None:
            src_match = outcome.source.commit.sha.lower() == self.upstream_status.remote_commit.sha.lower()
            aur_match = (
                self.upstream_status.remote_aurora is not None
                and self.upstream_status.remote_aurora.tag_name == outcome.aurora.tag_name
            )
            self.upstream_status = replace(
                self.upstream_status,
                local_commit_sha=outcome.source.commit.sha,
                source_update_available=(not src_match),
                compare_status=("up_to_date" if src_match else self.upstream_status.compare_status),
                ahead_by=(0 if src_match else self.upstream_status.ahead_by),
                local_aurora_tag=outcome.aurora.tag_name,
                local_aurora_sha256=outcome.aurora.asset_sha256,
                aurora_update_available=(not aur_match) if self.upstream_status.remote_aurora else False,
            )
        # Re-scan stock cache so VIVE Tracker 2.0 picks up newly synced `aurora-vive2.fw` v2.26 fallback
        self._refresh_steamvr_and_stock(render_home=False)
        self._refresh_advanced_build_cards()

        if self._pending_chained_swap is not None:
            req = self._pending_chained_swap
            self._pending_chained_swap = None
            if outcome.used_verified_fallback:
                self.append_log(
                    f"최신 master 빌드 실패로 검증된 안전 커밋({outcome.source.commit.short_sha})으로 "
                    "폴백 준비 완료 — 자동으로 플래싱 단계를 시작합니다."
                )
            else:
                self.append_log("펌웨어 준비 완료 — 자동으로 플래싱 단계를 시작합니다.")
            self._launch_swap_worker(req)
            return

        built_boards_label = " · ".join(
            ALL_PROFILES[bt].display_name for bt in outcome.artifacts if bt in ALL_PROFILES
        ) or " · ".join(p.display_name for p in POC_PROFILES)
        if outcome.used_verified_fallback:
            failed_short = (outcome.failed_master_sha or "")[:7] or "master"
            done_headline = "검증된 안전 커밋으로 펌웨어 준비 완료"
            done_subtext = (
                f"최신 master({failed_short}) 빌드에 실패하여 검증된 기준 커밋 "
                f"{outcome.source.commit.short_sha} 및 Aurora {outcome.aurora.tag_name}로 안전 폴백했습니다."
            )
        else:
            done_headline = "Borealis + Aurora 펌웨어 준비 완료"
            done_subtext = (
                f"커밋 {outcome.source.commit.short_sha} 및 Aurora {outcome.aurora.tag_name} 검증을 마쳤습니다. "
                "이제 홈 화면에서 원하는 기기에 바로 적용할 수 있습니다."
            )
        if outcome.aurora.board_errors:
            isolated = ", ".join(
                ALL_PROFILES[bt].display_name if bt in ALL_PROFILES else bt
                for bt in outcome.aurora.board_errors
            )
            done_subtext += f" (주의: {isolated}의 Aurora FPGA는 검증 실패로 격리되었습니다 — 상세 로그 확인)"
        self.progress_view.apply_state(
            make_done_focus_state(
                headline=done_headline,
                subtext=done_subtext,
                target_summary=f"{built_boards_label} 준비 완료",
                can_flash_another=False,
            )
        )
        self._set_busy(False)
        self.trigger_scan(force_inspect=True)

    def _start_download_stock(
        self,
        board_type: str,
        *,
        chained_from_swap: bool = False,
    ) -> None:
        if not chained_from_swap and (self.busy or self._in_modal_action):
            return
        if board_type not in STOCK_DUMP_SPECS:
            QMessageBox.information(
                self,
                "지원되지 않는 보드",
                f"선택한 보드({board_type})는 내장 순정 덤프 목록에 없습니다. 고급 탭에서 수동 지정해 주세요.",
            )
            return
        profile = ALL_PROFILES[board_type]
        if not chained_from_swap:
            if not self._stop_and_wait_scan():
                self._poll_timer.start()
                QMessageBox.warning(
                    self,
                    "USB 스캔 대기 중",
                    "진행 중인 USB 장치 조회가 종료되지 않았습니다. 잠시 후 다시 시도해 주세요.",
                )
                return
            self._focus_target_summary = f"{profile.display_name} 순정 펌웨어 (Nyabsi 고정 커밋)"
            self._focus_radio_note = ""
            self._set_busy(True, lock_reason="순정 펌웨어 준비 중")
            self.progress_view.reset_logs()
            self.stack.setCurrentIndex(_PAGE_PROGRESS)
            self.progress_view.apply_state(
                make_preparing_focus_state(
                    headline=f"{profile.display_name} 순정 펌웨어 다운로드 중",
                    target_summary="Nyabsi/lighthouse_flash_dumps 고정 커밋 · SHA-256 무결성 검증",
                    will_chain_swap=False,
                )
            )
        self.append_log(f"=== {profile.display_name} 순정 펌웨어 다운로드 시작 ===")

        worker = StockDownloadWorker(self.paths, board_type)
        self._stock_worker = worker
        worker.log_line.connect(self.append_log)
        worker.progress.connect(self._on_prepare_progress)
        worker.succeeded.connect(self._on_stock_download_succeeded)
        worker.failed.connect(self._on_prepare_failed)
        worker.finished.connect(
            lambda w=worker: setattr(self, "_stock_worker", None)
            if self._stock_worker is w
            else None
        )
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_stock_download_succeeded(self, res: StockDumpSyncResult) -> None:
        ov_app, ov_ice = self.store.get_stock_override(res.board_type)
        new_ov_app = ov_app if (ov_app and Path(ov_app).is_file()) else ""
        new_ov_ice = ov_ice if (ov_ice and Path(ov_ice).is_file()) else ""
        if (new_ov_app, new_ov_ice) != (ov_app, ov_ice):
            self.store.set_stock_override(res.board_type, new_ov_app, new_ov_ice)
        self._refresh_steamvr_and_stock()

        if self._pending_chained_swap is not None:
            req = self._pending_chained_swap
            self._pending_chained_swap = None
            self.append_log("순정 펌웨어 준비 완료 — 자동으로 플래싱 단계를 시작합니다.")
            self._launch_swap_worker(req)
            return

        profile = ALL_PROFILES[res.board_type]
        self.progress_view.apply_state(
            make_done_focus_state(
                headline=f"{profile.display_name} 순정 펌웨어 준비 완료",
                subtext=f"출처: {res.source_label} — SHA-256 및 구조 무결성 검증을 통과했습니다.",
                target_summary=f"App: {res.app_fw.path.name if res.app_fw.path else ''}  |  iCE40: {res.ice40_fw.path.name if res.ice40_fw.path else ''}",
                can_flash_another=False,
            )
        )
        self._set_busy(False)
        self.trigger_scan(force_inspect=True)

    def _on_prepare_failed(self, err: str) -> None:
        self._pending_chained_swap = None
        self.progress_view.apply_state(
            make_error_focus_state(
                headline="펌웨어 준비 중 오류 발생",
                error_detail=err,
                target_summary=self._focus_target_summary,
                was_flashing=False,
            )
        )
        self._set_busy(False)

    # ------------------------------------------------------------------ Selective Swap Flow
    def _request_swap(self, target_mode: str) -> None:
        if self.busy or self._in_modal_action:
            return
        entry = self._selected_entry()
        if entry is None or not entry.is_swappable or self.steamvr is None:
            return

        readiness = evaluate_action_readiness(
            outcome=self.last_scan,
            selected_device_key=self._selected_device_key,
            bootloader_board_choice=self._bootloader_board_choice,
            store=self.store,
            steamvr=self.steamvr,
            stock_cache=self.stock_cache,
            upstream=self.upstream_status,
        )
        bt = readiness.effective_board_type or self._bootloader_board_choice
        profile = ALL_PROFILES[bt]
        will_auto_prepare = (
            readiness.borealis_needs_auto_prepare
            if target_mode == "borealis"
            else readiness.stock_needs_auto_prepare
        )

        if target_mode == "borealis":
            b = self.store.latest_build(bt)
            aur = self.store.get_aurora_info()
            if profile.requires_unpatched_fpga_for_sleep:
                fw_summary = (
                    f"Borealis ({b['short_sha']}) + Valve CB132 v2.26 FPGA (TS4231 절전)"
                    if (b and not will_auto_prepare)
                    else "최신 Nyabsi/Borealis + Valve CB132 v2.26 FPGA (자동 빌드 후 적용)"
                )
                prep_desc = "GitHub에서 최신 Borealis 소스와 Valve CB132 v2.26 FPGA를 검증·빌드한 뒤 바로 플래싱합니다."
            else:
                fw_summary = (
                    f"Borealis ({b['short_sha']}) + Aurora ({aur.get('tag_name', '')})"
                    if (b and not will_auto_prepare)
                    else "최신 Nyabsi/Borealis + Aurora FPGA (자동 빌드 후 적용)"
                )
                prep_desc = "GitHub에서 최신 Borealis 소스와 Aurora FPGA를 내려받아 네이티브 빌드한 뒤 바로 플래싱합니다."
        else:
            sel = self.stock_cache.get(bt)
            fw_summary = (
                f"순정 SteamVR 펌웨어 ({sel.app_fw.path.name if sel and sel.app_fw and sel.app_fw.path else ''})"
                if (sel and sel.is_complete)
                else "순정 SteamVR 펌웨어 (Nyabsi 공식 덤프 검증 다운로드 후 적용)"
            )
            prep_desc = "Nyabsi/lighthouse_flash_dumps에서 SHA-256 검증된 순정 펌웨어를 받은 뒤 바로 플래싱합니다."

        radio_label: str | None = None
        if entry.snapshot is not None and entry.snapshot.radio_status.version is not None:
            radio_label = entry.snapshot.radio_status.label

        self._in_modal_action = True
        self._poll_timer.stop()
        try:
            dlg = ConfirmSwapDialog(
                self,
                device_title=readiness.selected_title,
                serial=entry.serial,
                target_mode=target_mode,
                firmware_summary=fw_summary,
                radio_label=radio_label,
                is_bootloader=entry.is_bootloader,
                will_auto_prepare=will_auto_prepare,
                prepare_description=prep_desc,
            )
            accepted = dlg.exec() == ConfirmSwapDialog.DialogCode.Accepted
        finally:
            self._in_modal_action = False

        if not accepted:
            if not self.busy:
                self._poll_timer.start()
            return

        swap_req: dict[str, object] = {
            "target_mode": target_mode,
            "board_type": bt,
            "device_key": entry.device_key,
            "serial": entry.serial,
            "hid_path": (entry.snapshot.usb_path if entry.snapshot else entry.usb_device.primary_path),
            "is_bootloader": entry.is_bootloader,
            "device_title": readiness.selected_title,
            "radio_label": radio_label or "",
            "profile_name": profile.display_name,
        }

        if not self._stop_and_wait_scan():
            self._poll_timer.start()
            QMessageBox.warning(
                self,
                "USB 스캔 대기 중",
                "진행 중인 USB 장치 조회가 종료되지 않아 플래싱을 시작하지 않았습니다. 잠시 후 다시 시도해 주세요.",
            )
            return
        self.progress_view.reset_logs()
        self.stack.setCurrentIndex(_PAGE_PROGRESS)
        self._focus_target_summary = f"{readiness.selected_title}  (S/N {entry.serial})"
        self._focus_radio_note = (
            f"무선 라디오: {radio_label} (스왑 중 유지됨)" if radio_label else ""
        )

        if will_auto_prepare:
            self._pending_chained_swap = swap_req
            self._set_busy(True, lock_reason="펌웨어 준비 중")
            if target_mode == "borealis":
                prep_headline = (
                    "1단계: 최신 Borealis + Valve CB132 v2.26 펌웨어 준비 중"
                    if profile.requires_unpatched_fpga_for_sleep
                    else "1단계: 최신 Borealis + Aurora 펌웨어 준비 중"
                )
            else:
                prep_headline = f"1단계: {profile.display_name} 순정 펌웨어 준비 중"
            self.progress_view.apply_state(
                make_preparing_focus_state(
                    headline=prep_headline,
                    target_summary=self._focus_target_summary,
                    radio_note=self._focus_radio_note,
                    will_chain_swap=True,
                )
            )
            if target_mode == "borealis":
                # Build ONLY the selected target board during one-click chained swap (~65% faster + fault-isolated)
                self._start_sync_and_build(
                    force_rebuild=False,
                    chained_from_swap=True,
                    board_types=(bt,),
                )
            else:
                self._start_download_stock(bt, chained_from_swap=True)
            return

        self._launch_swap_worker(swap_req)

    def _launch_swap_worker(self, req: dict[str, object]) -> None:
        if self.steamvr is None:
            self._on_swap_failed("SteamVR 경로(lighthouse_watchman_update.exe)가 설정되지 않았습니다.")
            return

        target_mode = str(req["target_mode"])
        bt = str(req["board_type"])
        device_key = str(req["device_key"])
        serial = str(req["serial"])
        hid_path = str(req["hid_path"])
        is_bl = bool(req["is_bootloader"])
        profile_name = str(req["profile_name"])

        if target_mode == "borealis":
            b = self.store.latest_build(bt)
            aur = self.store.get_aurora_info()
            aur_file = aur.get("files", {}).get(bt, {})
            if not b or not aur_file:
                self._on_swap_failed("Borealis 빌드 또는 Aurora FPGA 파일이 준비되지 않았습니다.")
                return
            app_fw = Path(str(b["fw_path"]))
            ice_fw = Path(str(aur_file["path"]))
            commit_sha = str(b.get("commit_sha") or "") or None
            aurora_tag = str(aur.get("tag_name") or "") or None
            prof = ALL_PROFILES.get(bt)
            headline = (
                f"{profile_name}에 Borealis + Valve CB132 v2.26 적용 중"
                if (prof is not None and prof.requires_unpatched_fpga_for_sleep)
                else f"{profile_name}에 Borealis + Aurora 적용 중"
            )
        else:
            sel = self.stock_cache.get(bt)
            if not sel or not sel.is_complete or not sel.app_fw or not sel.ice40_fw:
                self._on_swap_failed("순정 App 및 iCE40 `.fw` 파일이 준비되지 않았습니다.")
                return
            assert sel.app_fw.path and sel.ice40_fw.path
            app_fw = sel.app_fw.path
            ice_fw = sel.ice40_fw.path
            commit_sha = None
            aurora_tag = None
            headline = f"{profile_name}를 순정 SteamVR 펌웨어로 되돌리는 중"

        plan = SwapPlan(
            target_mode=target_mode,
            board_type=bt,
            ice40_fw_path=ice_fw,
            app_fw_path=app_fw,
            commit_sha=commit_sha,
            aurora_tag=aurora_tag,
            allow_bootloader_entry=is_bl,
            target_device_key=device_key,
            target_serial=serial,
            target_hid_path=hid_path,
        )

        self._last_completed_device_key = device_key
        self._current_swap_step = 0
        self._current_swap_total = 6
        self._current_swap_title = "플래싱 시작 준비 중..."

        if not self._stop_and_wait_scan():
            self._on_swap_failed(
                "백그라운드 USB 장치 조회 스레드가 종료되지 않아 안전을 위해 플래싱을 중단했습니다."
            )
            return
        self._set_busy(True, lock_reason="플래싱 진행 중")
        self.stack.setCurrentIndex(_PAGE_PROGRESS)
        self.progress_view.apply_state(
            make_flashing_focus_state(
                headline=headline,
                target_summary=self._focus_target_summary,
                radio_note=self._focus_radio_note,
            )
        )
        self.append_log(f"=== 선별 스왑 시작: {self._focus_target_summary} → {target_mode} ===")

        worker = SwapWorker(self.paths, self.store, self.steamvr, plan)
        self._swap_worker = worker
        worker.log_line.connect(self.append_log)
        worker.step_changed.connect(self._on_swap_step_changed)
        worker.lwu_progress.connect(self._on_swap_lwu_progress)
        worker.succeeded.connect(self._on_swap_succeeded)
        worker.failed.connect(self._on_swap_failed)
        worker.finished.connect(
            lambda w=worker: setattr(self, "_swap_worker", None)
            if self._swap_worker is w
            else None
        )
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_swap_step_changed(self, cur: int, tot: int, title: str) -> None:
        self._current_swap_step = cur
        self._current_swap_total = tot
        self._current_swap_title = title
        pct = compute_overall_swap_percent(cur, tot, None)
        self.progress_view.set_progress(f"[{cur}/{tot}] {title}", pct)

    def _on_swap_lwu_progress(self, lwu_pct: int, _line: str) -> None:
        pct = compute_overall_swap_percent(
            self._current_swap_step,
            self._current_swap_total,
            lwu_pct,
        )
        self.progress_view.set_progress(
            f"[{self._current_swap_step}/{self._current_swap_total}] {self._current_swap_title}  ({lwu_pct}%)",
            pct,
        )

    def _on_swap_succeeded(self, res: SwapResult) -> None:
        # Immediately reflect the verified post-swap snapshot/verdict in `last_scan` BEFORE
        # re-rendering Home/Advanced so returning to Home never shows stale pre-flash badges.
        updated_outcome, updated_key = apply_swap_result_to_scan_outcome(
            self.last_scan,
            res,
            completed_device_key=self._last_completed_device_key,
        )
        self.last_scan = updated_outcome
        self._last_completed_device_key = updated_key
        self._selected_device_key = updated_key
        # Clear cached snapshots so the background forced scan fetches fresh live telemetry too
        self._cached_snapshots.clear()

        radio_str = (
            f"라디오 유지 확인: {res.verdict.radio_label}"
            if res.verdict.radio_kind != "unknown"
            else ""
        )
        self.progress_view.apply_state(
            make_done_focus_state(
                headline="펌웨어 스왑 및 사후 검증 완료!",
                subtext=f"최종 확인 상태: {res.verdict.summary}",
                target_summary=f"{res.post_snapshot.friendly_name}  (S/N {res.serial})",
                radio_note=radio_str,
                warnings=res.warnings,
                can_flash_another=True,
            )
        )
        self._set_busy(False)
        self.trigger_scan(force_inspect=True)

    def _on_swap_failed(self, err: str) -> None:
        self._cached_snapshots.clear()
        self.progress_view.apply_state(
            make_error_focus_state(
                headline="펌웨어 스왑이 안전하게 중단되었습니다",
                error_detail=err,
                target_summary=self._focus_target_summary,
                was_flashing=True,
            )
        )
        self._set_busy(False)
        self.trigger_scan(force_inspect=True)
