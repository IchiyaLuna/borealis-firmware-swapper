"""Background QThread polling loop for BatteryMonitorEngine."""

from __future__ import annotations

import threading

from PySide6.QtCore import QThread, Signal

from battery_monitor.config import MonitorSettings
from battery_monitor.monitor_engine import BatteryMonitorEngine


class MonitorWorker(QThread):
    snapshot_ready = Signal(object)  # EngineSnapshot
    notification_raised = Signal(object)  # NotificationEvent

    def __init__(self, engine: BatteryMonitorEngine) -> None:
        super().__init__()
        self._engine = engine
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._settings_lock = threading.Lock()
        self._pending_settings: MonitorSettings | None = None

    def request_settings_update(self, settings: MonitorSettings) -> None:
        with self._settings_lock:
            self._pending_settings = settings
        self._wake_event.set()

    def request_immediate_tick(self) -> None:
        self._wake_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def run(self) -> None:
        try:
            while not self._stop_event.is_set():
                with self._settings_lock:
                    if self._pending_settings is not None:
                        self._engine.update_settings(self._pending_settings)
                        self._pending_settings = None

                snap = self._engine.tick()
                self.snapshot_ready.emit(snap)
                for notif in snap.notifications:
                    self.notification_raised.emit(notif)

                interval = self._engine.next_poll_interval_s()
                self._wake_event.clear()
                self._wake_event.wait(timeout=interval)
        finally:
            self._engine.shutdown()
