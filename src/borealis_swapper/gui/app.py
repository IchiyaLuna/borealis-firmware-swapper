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
from borealis_swapper.core.app_updater import cleanup_stale_update_artifacts
from borealis_swapper.core.single_instance import SingleInstanceGuard
from borealis_swapper.gui.main_window import MainWindow

DARK_STYLESHEET = """
QMainWindow, QWidget {
    background-color: #0f131a;
    color: #e6edf7;
    font-family: "Malgun Gothic", "Segoe UI", "Noto Sans CJK KR", sans-serif;
    font-size: 9.5pt;
}
QDialog {
    background-color: #121721;
}
#AppTitle {
    font-size: 16pt;
    font-weight: 700;
    color: #ffffff;
}
#AppSubtitle {
    font-size: 9pt;
    color: #8f9fb8;
}
#VersionBadge {
    background-color: #1c2536;
    border: 1px solid #31425d;
    border-radius: 10px;
    padding: 2px 9px;
    font-size: 8.5pt;
    font-weight: 700;
    color: #7dd3fc;
}
#VersionBadgeUpdate {
    background-color: #193154;
    border: 1px solid #3b82f6;
    border-radius: 10px;
    padding: 2px 10px;
    font-size: 8.5pt;
    font-weight: 700;
    color: #dbeafe;
}
#VersionBadgeUpdate:hover {
    background-color: #1d4ed8;
}
#AppUpdateBanner {
    background-color: #13223b;
    border: 1px solid #3b82f6;
    border-left: 4px solid #60a5fa;
    border-radius: 9px;
}
#AppUpdateTitle {
    font-size: 10pt;
    font-weight: 700;
    color: #ffffff;
}
#AppUpdateDetail {
    font-size: 8.8pt;
    color: #bfdbfe;
}
QGroupBox {
    border: 1px solid #253043;
    border-radius: 10px;
    margin-top: 11px;
    padding: 13px 12px 11px 12px;
    font-weight: 700;
    color: #cddaf0;
    background-color: #161c27;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 7px;
    color: #dce7fa;
}
#MetaPanel {
    background-color: #10151f;
    border: 1px solid #222d40;
    border-radius: 8px;
}
#BadgeUpToDate {
    background-color: #123325;
    border: 1px solid #1f7a53;
    border-radius: 10px;
    padding: 2px 10px;
    font-size: 8.6pt;
    font-weight: 700;
    color: #6ee7b7;
}
#BadgeUpdate {
    background-color: #172d4f;
    border: 1px solid #3b82f6;
    border-radius: 10px;
    padding: 2px 10px;
    font-size: 8.6pt;
    font-weight: 700;
    color: #93c5fd;
}
#BadgeWarn {
    background-color: #382811;
    border: 1px solid #c48421;
    border-radius: 10px;
    padding: 2px 10px;
    font-size: 8.6pt;
    font-weight: 700;
    color: #fcd34d;
}
#BadgeMuted {
    background-color: #1c2433;
    border: 1px solid #313e54;
    border-radius: 10px;
    padding: 2px 10px;
    font-size: 8.6pt;
    font-weight: 600;
    color: #94a3b8;
}
#MutedText {
    color: #8f9fb8;
    font-size: 8.6pt;
}
#BannerSafe {
    background-color: #112b20;
    border: 1px solid #217a52;
    border-left: 4px solid #34d399;
    border-radius: 9px;
}
#BannerWarn {
    background-color: #302510;
    border: 1px solid #b58521;
    border-left: 4px solid #fbbf24;
    border-radius: 9px;
}
#BannerBlocked {
    background-color: #31151a;
    border: 1px solid #b23747;
    border-left: 4px solid #f87171;
    border-radius: 9px;
}
#BannerTitle {
    font-size: 10.5pt;
    font-weight: 700;
    color: #ffffff;
}
#VerdictLabel {
    font-weight: 700;
    color: #6ee7b7;
}
#RadioDoorman {
    color: #7dd3fc;
    font-weight: 600;
}
#RadioStock {
    color: #e6edf7;
}
#RadioUnknown {
    color: #8f9fb8;
}
#SwapHintLabel {
    color: #94a3b8;
    font-size: 8.8pt;
}
#SwapHintReady {
    color: #6ee7b7;
    font-size: 8.8pt;
    font-weight: 600;
}
QPushButton {
    background-color: #222c3e;
    border: 1px solid #36455e;
    border-radius: 7px;
    padding: 7px 13px;
    color: #edf2fc;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #2d3a52;
    border-color: #495d7e;
}
QPushButton:pressed {
    background-color: #1c2434;
}
QPushButton:disabled {
    background-color: #191f2a;
    color: #5a667c;
    border-color: #232b39;
}
#GhostButton {
    background-color: transparent;
    border: 1px solid #2e3b52;
    border-radius: 6px;
    padding: 4px 10px;
    color: #c5d4ec;
    font-size: 8.8pt;
    font-weight: 600;
}
#GhostButton:hover {
    background-color: #222d40;
    border-color: #455878;
    color: #ffffff;
}
#PrimaryButton {
    background-color: #2563eb;
    border-color: #3b82f6;
    color: #ffffff;
}
#PrimaryButton:hover {
    background-color: #1d4ed8;
    border-color: #60a5fa;
}
#PrimaryButton:disabled {
    background-color: #1a2844;
    border-color: #24385c;
    color: #6e85ad;
}
#SuccessButton {
    background-color: #15803d;
    border-color: #22c55e;
    color: #ffffff;
}
#SuccessButton:hover {
    background-color: #166534;
    border-color: #4ade80;
}
#SuccessButton:disabled {
    background-color: #152b20;
    border-color: #1f4231;
    color: #5b7f6b;
}
#WarnButton {
    background-color: #9a3412;
    border-color: #ea580c;
    color: #ffffff;
}
#WarnButton:hover {
    background-color: #7c2d12;
    border-color: #fb923c;
}
#WarnButton:disabled {
    background-color: #2d1d18;
    border-color: #462c24;
    color: #7d6259;
}
QListWidget, QPlainTextEdit, QTextBrowser, QLineEdit, QComboBox {
    background-color: #0c1017;
    border: 1px solid #273245;
    border-radius: 7px;
    padding: 5px 7px;
    color: #dce5f4;
}
QComboBox::drop-down {
    border: none;
    width: 22px;
}
QTabWidget::pane {
    border: 1px solid #273245;
    border-radius: 8px;
    background-color: #141a24;
    padding: 8px;
}
QTabBar::tab {
    background-color: #192130;
    border: 1px solid #273245;
    border-bottom: none;
    border-top-left-radius: 7px;
    border-top-right-radius: 7px;
    padding: 7px 14px;
    margin-right: 4px;
    color: #9fb0cb;
    font-weight: 600;
}
QTabBar::tab:selected {
    background-color: #243149;
    color: #ffffff;
    border-color: #3b82f6;
}
QProgressBar {
    background-color: #0c1017;
    border: 1px solid #273245;
    border-radius: 7px;
    text-align: center;
    height: 19px;
    font-size: 8.5pt;
    color: #e6edf7;
}
QProgressBar::chunk {
    background-color: #3b82f6;
    border-radius: 6px;
}
#BodyScroll, #BodyContainer {
    background-color: transparent;
    border: none;
}
QSplitter::handle:vertical {
    background-color: #222b3b;
    height: 5px;
    border-radius: 2px;
    margin: 2px 0;
}
QSplitter::handle:vertical:hover {
    background-color: #3b4f70;
}
QScrollBar:vertical {
    background: #0f131a;
    width: 8px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: #2c374c;
    min-height: 24px;
    border-radius: 4px;
}
QScrollBar::handle:vertical:hover {
    background: #425374;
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
