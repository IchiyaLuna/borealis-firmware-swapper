"""Application entry point and modern dark stylesheet for Borealis Swapper."""

from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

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


def main() -> int:
    app = QApplication(sys.argv)
    app.setStyleSheet(DARK_STYLESHEET)
    win = MainWindow()
    win.show()
    return app.exec()
