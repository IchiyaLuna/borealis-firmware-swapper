"""Application entry point, single-instance guard, icon wiring, and dark theme setup."""

from __future__ import annotations

import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from borealis_swapper.config import (
    APP_DISPLAY_NAME,
    SINGLE_INSTANCE_ID,
    SINGLE_INSTANCE_IPC_NAME,
    default_app_paths,
    resource_path,
)
from borealis_swapper.core.app_updater import cleanup_stale_update_artifacts
from borealis_swapper.core.single_instance import SingleInstanceGuard
from borealis_swapper.gui.main_window import MainWindow
from borealis_swapper.gui.theme import DARK_STYLESHEET
from borealis_swapper.gui.windows_platform import set_windows_app_id


def _load_app_icon() -> QIcon:
    for rel in ("assets/borealis_swapper.ico", "assets/borealis_swapper.png"):
        p = resource_path(rel)
        if p.is_file():
            icon = QIcon(str(p))
            if not icon.isNull():
                return icon
    return QIcon()


def _notify_running_instance(ipc_name: str) -> bool:
    """Signal the already-running instance to restore and focus its main window."""
    try:
        from PySide6.QtNetwork import QLocalSocket
    except ImportError:
        return False
    sock = QLocalSocket()
    sock.connectToServer(ipc_name)
    if not sock.waitForConnected(400):
        return False
    sock.write(b"ACTIVATE\n")
    sock.flush()
    sock.waitForBytesWritten(300)
    sock.disconnectFromServer()
    return True


def _start_activation_server(win: MainWindow, ipc_name: str) -> object | None:
    try:
        from PySide6.QtNetwork import QLocalServer
    except ImportError:
        return None
    QLocalServer.removeServer(ipc_name)
    server = QLocalServer(win)

    def _on_new_connection() -> None:
        while server.hasPendingConnections():
            client = server.nextPendingConnection()
            if client is not None:
                client.readAll()
                client.disconnectFromServer()
                client.deleteLater()
        win.setWindowState(
            (win.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive
        )
        win.showNormal()
        win.raise_()
        win.activateWindow()

    server.newConnection.connect(_on_new_connection)
    if not server.listen(ipc_name):
        return None
    return server


def main() -> int:
    set_windows_app_id()
    app = QApplication(sys.argv)
    app.setStyleSheet(DARK_STYLESHEET)
    icon = _load_app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)

    paths = default_app_paths()
    guard = SingleInstanceGuard(SINGLE_INSTANCE_ID, paths.root)
    if not guard.acquire():
        activated = _notify_running_instance(SINGLE_INSTANCE_IPC_NAME)
        if not activated:
            QMessageBox.information(
                None,
                f"{APP_DISPLAY_NAME} — 이미 실행 중",
                "Borealis Firmware Swapper가 이미 실행 중입니다.\n"
                "USB HID 충돌 및 동시 플래싱 사고 방지를 위해 여러 창 실행은 허용되지 않습니다.",
            )
        return 0

    try:
        cleanup_stale_update_artifacts(paths.updates_dir)
        win = MainWindow(paths=paths)
        if not icon.isNull():
            win.setWindowIcon(icon)
        server = _start_activation_server(win, SINGLE_INSTANCE_IPC_NAME)
        win.show()
        rc = app.exec()
        if server is not None:
            server.close()
        return rc
    finally:
        guard.release()
