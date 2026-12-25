"""Application entry point, single-instance guard, icon wiring, and dark stylesheet."""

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
from borealis_swapper.core.single_instance import SingleInstanceGuard
from borealis_swapper.gui.main_window import MainWindow

DARK_STYLESHEET = """
QMainWindow, QWidget {
    background-color: #12151c;
    color: #e6ebf5;
    font-family: "Malgun Gothic", "Segoe UI", "Noto Sans CJK KR", sans-serif;
    font-size: 10pt;
}
#AppTitle {
    font-size: 16pt;
    font-weight: 700;
    color: #ffffff;
}
#AppSubtitle {
    font-size: 9pt;
    color: #93a1b8;
}
QGroupBox {
    border: 1px solid #283142;
    border-radius: 8px;
    margin-top: 10px;
    padding: 12px 10px 10px 10px;
    font-weight: 600;
    color: #c7d4eb;
    background-color: #181d27;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 6px;
}
#BannerSafe {
    background-color: #132d22;
    border: 1px solid #248a5b;
    border-radius: 8px;
}
#BannerWarn {
    background-color: #332912;
    border: 1px solid #c49326;
    border-radius: 8px;
}
#BannerBlocked {
    background-color: #33171b;
    border: 1px solid #bf3b4b;
    border-radius: 8px;
}
#BannerTitle {
    font-size: 11pt;
    font-weight: 700;
    color: #ffffff;
}
#VerdictLabel {
    font-weight: 700;
    color: #7ee3b4;
}
#RadioDoorman {
    color: #7dd3fc;
    font-weight: 600;
}
#RadioStock {
    color: #e6ebf5;
}
#RadioUnknown {
    color: #93a1b8;
}
QPushButton {
    background-color: #252e40;
    border: 1px solid #3a4760;
    border-radius: 6px;
    padding: 7px 14px;
    color: #edf2fc;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #303c54;
}
QPushButton:disabled {
    background-color: #1c212c;
    color: #5c687d;
    border-color: #252c3a;
}
#PrimaryButton {
    background-color: #2563eb;
    border-color: #3b82f6;
    color: #ffffff;
}
#PrimaryButton:hover {
    background-color: #1d4ed8;
}
#SuccessButton {
    background-color: #15803d;
    border-color: #22c55e;
    color: #ffffff;
}
#SuccessButton:hover {
    background-color: #166534;
}
#WarnButton {
    background-color: #9a3412;
    border-color: #ea580c;
    color: #ffffff;
}
#WarnButton:hover {
    background-color: #7c2d12;
}
QListWidget, QPlainTextEdit, QLineEdit, QComboBox {
    background-color: #0e1117;
    border: 1px solid #2b3446;
    border-radius: 6px;
    padding: 5px;
    color: #dce4f2;
}
QProgressBar {
    background-color: #0e1117;
    border: 1px solid #2b3446;
    border-radius: 6px;
    text-align: center;
    height: 20px;
}
QProgressBar::chunk {
    background-color: #3b82f6;
    border-radius: 5px;
}
#BodyScroll, #BodyContainer {
    background-color: transparent;
    border: none;
}
QSplitter::handle:vertical {
    background-color: #232b3a;
    height: 5px;
    border-radius: 2px;
    margin: 2px 0;
}
QSplitter::handle:vertical:hover {
    background-color: #3b4a66;
}
QScrollBar:vertical {
    background: #12151c;
    width: 8px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: #2e384d;
    min-height: 24px;
    border-radius: 4px;
}
QScrollBar::handle:vertical:hover {
    background: #425170;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}
"""


def _set_windows_app_id() -> None:
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("IchiyaLuna.BorealisSwapper.1")
    except Exception:
        pass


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
        win.setWindowState((win.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive)
        win.showNormal()
        win.raise_()
        win.activateWindow()

    server.newConnection.connect(_on_new_connection)
    if not server.listen(ipc_name):
        return None
    return server


def main() -> int:
    _set_windows_app_id()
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
