"""Dark dashboard theme and programmatic tray/window battery icon generator."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPen, QPixmap, QPolygonF

DARK_STYLESHEET = """
QMainWindow, QWidget {
    background-color: #0d1118;
    color: #e6edf7;
    font-family: "Malgun Gothic", "Segoe UI", "Noto Sans CJK KR", sans-serif;
    font-size: 9.5pt;
}
QDialog {
    background-color: #121824;
}

/* Header & Navigation */
#TopBar {
    background-color: #111722;
    border-bottom: 1px solid #1f2a3d;
}
#AppTitle {
    font-size: 13.5pt;
    font-weight: 700;
    color: #ffffff;
}
#AppSubtitle {
    font-size: 8.5pt;
    color: #8c9db8;
}
#VersionBadge {
    background-color: #1b2538;
    border: 1px solid #2e405e;
    border-radius: 10px;
    padding: 2px 9px;
    font-size: 8.2pt;
    font-weight: 700;
    color: #7dd3fc;
}
#NavSegmentFrame {
    background-color: #0b0f16;
    border: 1px solid #233046;
    border-radius: 9px;
}
#NavTab {
    background-color: transparent;
    border: none;
    border-radius: 7px;
    padding: 6px 14px;
    color: #93a4bf;
    font-weight: 600;
}
#NavTab:hover {
    color: #ffffff;
    background-color: #172031;
}
#NavTabActive {
    background-color: #21304a;
    border: 1px solid #3b82f6;
    border-radius: 7px;
    padding: 6px 14px;
    color: #ffffff;
    font-weight: 700;
}

/* Mode Status Banners */
#BannerWireless {
    background-color: #0f261d;
    border: 1px solid #1e6c49;
    border-left: 4px solid #34d399;
    border-radius: 10px;
}
#BannerWired {
    background-color: #10243d;
    border: 1px solid #2563eb;
    border-left: 4px solid #38bdf8;
    border-radius: 10px;
}
#BannerPaused {
    background-color: #2c210e;
    border: 1px solid #a1711b;
    border-left: 4px solid #fbbf24;
    border-radius: 10px;
}
#BannerIdle {
    background-color: #141b27;
    border: 1px solid #263348;
    border-left: 4px solid #64748b;
    border-radius: 10px;
}
#BannerTitle {
    font-size: 9.8pt;
    font-weight: 700;
    color: #ffffff;
    background-color: transparent;
}
#BannerDetail {
    font-size: 8.6pt;
    color: #cbd7ea;
    background-color: transparent;
}

/* Cards & Sections */
#DeviceCard {
    background-color: #151c28;
    border: 1px solid #263348;
    border-radius: 12px;
}
#DeviceCard:hover {
    background-color: #1a2333;
    border-color: #465d82;
}
#DeviceCardSelected {
    background-color: #17243b;
    border: 2px solid #3b82f6;
    border-radius: 12px;
}
#PanelCard {
    background-color: #131924;
    border: 1px solid #233046;
    border-radius: 12px;
}
#EmptyStateCard {
    background-color: #131924;
    border: 1px dashed #2e3d57;
    border-radius: 12px;
}
#CardTitle {
    font-size: 10.2pt;
    font-weight: 700;
    color: #ffffff;
    background-color: transparent;
}
#CardSubtitle {
    font-size: 8.4pt;
    color: #8f9fb8;
    background-color: transparent;
}
#CardMetric {
    font-size: 8.7pt;
    color: #cbd5e1;
    background-color: transparent;
}
#BigPercentOk {
    font-size: 16pt;
    font-weight: 700;
    color: #34d399;
    background-color: transparent;
}
#BigPercentWarn {
    font-size: 16pt;
    font-weight: 700;
    color: #fbbf24;
    background-color: transparent;
}
#BigPercentCrit {
    font-size: 16pt;
    font-weight: 700;
    color: #f87171;
    background-color: transparent;
}
#BigPercentCharge {
    font-size: 16pt;
    font-weight: 700;
    color: #38bdf8;
    background-color: transparent;
}
#SectionTitle {
    font-size: 10.2pt;
    font-weight: 700;
    color: #e6edf7;
    background-color: transparent;
}
#MutedText {
    color: #8f9fb8;
    font-size: 8.5pt;
    background-color: transparent;
}

/* Pills */
#PillSuccess {
    background-color: #103224;
    border: 1px solid #1f7a53;
    border-radius: 9px;
    padding: 2px 8px;
    font-size: 8pt;
    font-weight: 700;
    color: #6ee7b7;
}
#PillInfo {
    background-color: #152b4c;
    border: 1px solid #3b82f6;
    border-radius: 9px;
    padding: 2px 8px;
    font-size: 8pt;
    font-weight: 700;
    color: #93c5fd;
}
#PillWarn {
    background-color: #382610;
    border: 1px solid #c48421;
    border-radius: 9px;
    padding: 2px 8px;
    font-size: 8pt;
    font-weight: 700;
    color: #fcd34d;
}
#PillDanger {
    background-color: #3a171d;
    border: 1px solid #dc2626;
    border-radius: 9px;
    padding: 2px 8px;
    font-size: 8pt;
    font-weight: 700;
    color: #fca5a5;
}
#PillMuted {
    background-color: #1a2231;
    border: 1px solid #2e3b52;
    border-radius: 9px;
    padding: 2px 8px;
    font-size: 8pt;
    font-weight: 600;
    color: #9fb0cb;
}

/* Buttons */
QPushButton {
    background-color: #1b2436;
    border: 1px solid #2d3e59;
    border-radius: 8px;
    padding: 6px 12px;
    color: #e2e8f0;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #24314a;
    border-color: #4b6591;
}
QPushButton:pressed {
    background-color: #162033;
}
QPushButton:disabled {
    color: #5b6b84;
    background-color: #131924;
    border-color: #1f293a;
}
#PrimaryButton {
    background-color: #2563eb;
    border: 1px solid #3b82f6;
    color: #ffffff;
}
#PrimaryButton:hover {
    background-color: #1d4ed8;
}

/* Tables & Inputs */
QTableWidget, QListWidget {
    background-color: #111722;
    alternate-background-color: #151d2b;
    border: 1px solid #233046;
    border-radius: 8px;
    gridline-color: #1e293b;
    color: #e6edf7;
    selection-background-color: #1d3557;
    selection-color: #ffffff;
}
QHeaderView::section {
    background-color: #161f2e;
    color: #9fb0cb;
    border: none;
    border-bottom: 1px solid #263348;
    padding: 6px 8px;
    font-weight: 700;
    font-size: 8.5pt;
}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
    background-color: #0e1420;
    border: 1px solid #2c3b55;
    border-radius: 6px;
    padding: 5px 8px;
    color: #e6edf7;
}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {
    border-color: #3b82f6;
}
QCheckBox {
    spacing: 8px;
    color: #dbe4f3;
    background-color: transparent;
}
QScrollArea {
    border: none;
    background-color: transparent;
}
QScrollBar:vertical {
    background-color: #0d1118;
    width: 10px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background-color: #263348;
    border-radius: 5px;
    min-height: 24px;
}
QScrollBar::handle:vertical:hover {
    background-color: #3b4f70;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}
"""


def create_battery_icon(
    percent: float | None = None,
    *,
    charging: bool = False,
    paused: bool = False,
    size: int = 64,
) -> QIcon:
    """Render a crisp vector battery icon for the window and Windows system tray."""
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    if paused:
        fill_color = QColor("#fbbf24")
        border_color = QColor("#f59e0b")
    elif charging:
        fill_color = QColor("#38bdf8")
        border_color = QColor("#7dd3fc")
    elif percent is None:
        fill_color = QColor("#475569")
        border_color = QColor("#94a3b8")
    elif percent <= 10.0:
        fill_color = QColor("#ef4444")
        border_color = QColor("#fca5a5")
    elif percent <= 20.0:
        fill_color = QColor("#f59e0b")
        border_color = QColor("#fcd34d")
    else:
        fill_color = QColor("#10b981")
        border_color = QColor("#6ee7b7")

    # Rounded dark badge background
    bg_rect = QRectF(2, 2, size - 4, size - 4)
    p.setBrush(QColor("#111722"))
    p.setPen(QPen(border_color, max(2.0, size * 0.045)))
    p.drawRoundedRect(bg_rect, size * 0.22, size * 0.22)

    # Battery outline inside badge
    bx = size * 0.16
    by = size * 0.29
    bw = size * 0.60
    bh = size * 0.42
    p.setBrush(QColor("#1e293b"))
    p.setPen(QPen(QColor("#e2e8f0"), max(1.8, size * 0.04)))
    p.drawRoundedRect(QRectF(bx, by, bw, bh), size * 0.08, size * 0.08)

    # Battery terminal nub
    nub_w = size * 0.08
    nub_h = bh * 0.44
    p.setBrush(QColor("#e2e8f0"))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(
        QRectF(bx + bw + size * 0.02, by + (bh - nub_h) / 2.0, nub_w, nub_h),
        size * 0.03,
        size * 0.03,
    )

    # Inner charge level fill
    frac = 0.65 if percent is None else max(0.06, min(1.0, percent / 100.0))
    pad = size * 0.05
    inner_w = max(2.0, (bw - pad * 2) * frac)
    p.setBrush(fill_color)
    p.drawRoundedRect(
        QRectF(bx + pad, by + pad, inner_w, bh - pad * 2),
        size * 0.04,
        size * 0.04,
    )

    if charging:
        cx = bx + bw * 0.50
        cy = by + bh * 0.50
        s = bh * 0.42
        bolt = QPolygonF(
            [
                QPointF(cx + s * 0.15, cy - s),
                QPointF(cx - s * 0.45, cy + s * 0.08),
                QPointF(cx - s * 0.02, cy + s * 0.08),
                QPointF(cx - s * 0.18, cy + s),
                QPointF(cx + s * 0.48, cy - s * 0.08),
                QPointF(cx + s * 0.04, cy - s * 0.08),
            ]
        )
        p.setBrush(QColor("#ffffff"))
        p.setPen(QPen(QColor("#0f172a"), 1.0))
        p.drawPolygon(bolt)
    elif percent is not None and size >= 48:
        font = QFont("Segoe UI", max(7, int(size * 0.18)), QFont.Weight.Bold)
        p.setFont(font)
        p.setPen(QColor("#ffffff"))
        p.drawText(QRectF(bx, by, bw, bh), Qt.AlignmentFlag.AlignCenter, f"{int(round(percent))}")

    p.end()
    return QIcon(pm)
