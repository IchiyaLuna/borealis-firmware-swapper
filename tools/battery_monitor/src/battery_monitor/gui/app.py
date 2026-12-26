"""Application bootstrap, system tray controller, and graceful lifecycle management."""

from __future__ import annotations

import argparse
import sys

from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from battery_monitor import __version__
from battery_monitor.config import (
    APP_DISPLAY_NAME,
    SINGLE_INSTANCE_ID,
    WINDOWS_APP_USER_MODEL_ID,
    AppPaths,
    MonitorSettings,
    load_settings,
    save_settings,
)
from battery_monitor.gui.main_window import MainWindow
from battery_monitor.gui.theme import DARK_STYLESHEET, create_battery_icon
from battery_monitor.gui.worker import MonitorWorker
from battery_monitor.monitor_engine import (
    MODE_PAUSED_SWAPPER,
    BatteryMonitorEngine,
    EngineSnapshot,
    NotificationEvent,
)
from battery_monitor.openvr_poller import OpenVrWirelessBackend
from battery_monitor.process_guard import SingleInstanceGuard, set_windows_app_id
from battery_monitor.storage import BatteryStorage
from battery_monitor.watchman_battery_hid import WatchmanHidWiredBackend


class _TrayController:
    def __init__(
        self,
        app: QApplication,
        window: MainWindow,
        worker: MonitorWorker,
        paths: AppPaths,
        settings: MonitorSettings,
    ) -> None:
        self.app = app
        self.window = window
        self.worker = worker
        self.paths = paths
        self.settings = settings

        self.tray = QSystemTrayIcon(create_battery_icon(), app)
        self.tray.setToolTip(f"{APP_DISPLAY_NAME} v{__version__}")

        self.menu = QMenu()
        self.act_open = QAction("대시보드 열기", self.menu)
        self.act_open.triggered.connect(self.show_window)
        self.menu.addAction(self.act_open)

        self.menu.addSeparator()
        self.act_status = QAction("상태: 초기화 중...", self.menu)
        self.act_status.setEnabled(False)
        self.menu.addAction(self.act_status)

        self._device_actions: list[QAction] = []
        self._after_devices_sep = self.menu.addSeparator()

        self.act_notif = QAction("알림 활성화", self.menu)
        self.act_notif.setCheckable(True)
        self.act_notif.setChecked(settings.enable_notifications)
        self.act_notif.triggered.connect(self._toggle_notifications)
        self.menu.addAction(self.act_notif)

        self.act_quit = QAction("완전 종료", self.menu)
        self.act_quit.triggered.connect(self._quit_app)
        self.menu.addAction(self.act_quit)

        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def show_window(self) -> None:
        self.window.showNormal()
        self.window.raise_()
        self.window.activateWindow()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            if self.window.isVisible() and not self.window.isMinimized():
                self.window.hide()
            else:
                self.show_window()

    def _toggle_notifications(self, checked: bool) -> None:
        self.settings.enable_notifications = checked
        self.window.settings = self.settings
        self.window.chk_notifications.setChecked(checked)
        save_settings(self.paths.settings_path, self.settings)
        self.worker.request_settings_update(self.settings)

    def _quit_app(self) -> None:
        self.tray.hide()
        self.window.request_force_quit()
        self.app.quit()

    def update_from_snapshot(self, snap: EngineSnapshot) -> None:
        self.act_status.setText(f"상태: {snap.status_title}")

        for act in self._device_actions:
            self.menu.removeAction(act)
        self._device_actions.clear()

        if snap.devices:
            lowest_pct = min(d.battery_pct for d in snap.devices)
            any_charging = any(d.is_charging for d in snap.devices)
            icon = create_battery_icon(
                lowest_pct,
                charging=any_charging,
                paused=(snap.mode == MODE_PAUSED_SWAPPER),
            )
            self.tray.setIcon(icon)
            self.window.setWindowIcon(icon)

            tooltip_lines = [f"{APP_DISPLAY_NAME} ({snap.status_title})"]
            for d in snap.devices[:8]:
                chg = " ⚡" if d.is_charging else ""
                line = f"{d.display_name}: {d.battery_pct:.0f}%{chg}"
                tooltip_lines.append(line)
                act = QAction(f"  {line}", self.menu)
                act.setEnabled(False)
                self.menu.insertAction(self._after_devices_sep, act)
                self._device_actions.append(act)
            self.tray.setToolTip("\n".join(tooltip_lines))
        else:
            icon = create_battery_icon(None, paused=(snap.mode == MODE_PAUSED_SWAPPER))
            self.tray.setIcon(icon)
            self.window.setWindowIcon(icon)
            self.tray.setToolTip(f"{APP_DISPLAY_NAME}\n{snap.status_title}")

    def show_notification(self, event: NotificationEvent) -> None:
        if not self.tray.supportsMessages():
            return
        icon = (
            QSystemTrayIcon.MessageIcon.Warning
            if event.kind in ("low_warn", "early_drop")
            else (
                QSystemTrayIcon.MessageIcon.Critical
                if event.kind == "low_crit"
                else QSystemTrayIcon.MessageIcon.Information
            )
        )
        self.tray.showMessage(event.title, event.message, icon, 6000)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=APP_DISPLAY_NAME)
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="Start minimized in the Windows system tray.",
    )
    args = parser.parse_args(argv)

    set_windows_app_id(WINDOWS_APP_USER_MODEL_ID)

    paths = AppPaths.default()
    paths.ensure_dirs()

    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_DISPLAY_NAME)
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(DARK_STYLESHEET)

    guard = SingleInstanceGuard(SINGLE_INSTANCE_ID, paths.root)
    if not guard.acquire():
        QMessageBox.information(
            None,
            APP_DISPLAY_NAME,
            f"{APP_DISPLAY_NAME}가 이미 실행 중입니다.\n작업 표시줄 시스템 트레이 아이콘을 확인해 주세요.",
        )
        return 0

    settings = load_settings(paths.settings_path)
    storage = BatteryStorage(paths.db_path)
    storage.close_stale_open_sessions()

    engine = BatteryMonitorEngine(
        storage=storage,
        settings=settings,
        wireless_backend=OpenVrWirelessBackend(),
        wired_backend=WatchmanHidWiredBackend(),
    )
    worker = MonitorWorker(engine)
    window = MainWindow(paths=paths, storage=storage, settings=settings)
    window.setWindowIcon(create_battery_icon())

    tray_ctrl = _TrayController(app, window, worker, paths, settings)

    def _on_snapshot(snap: EngineSnapshot) -> None:
        window.apply_snapshot(snap)
        tray_ctrl.update_from_snapshot(snap)

    def _on_settings_changed(new_settings: MonitorSettings) -> None:
        tray_ctrl.settings = new_settings
        tray_ctrl.act_notif.setChecked(new_settings.enable_notifications)
        worker.request_settings_update(new_settings)

    worker.snapshot_ready.connect(_on_snapshot)
    worker.notification_raised.connect(tray_ctrl.show_notification)
    window.settings_changed.connect(_on_settings_changed)
    window.refresh_requested.connect(worker.request_immediate_tick)

    def _cleanup() -> None:
        worker.stop()
        worker.wait(5000)
        storage.close()
        guard.release()

    app.aboutToQuit.connect(_cleanup)

    if not (args.minimized or settings.start_minimized):
        window.show()

    worker.start()
    return app.exec()
