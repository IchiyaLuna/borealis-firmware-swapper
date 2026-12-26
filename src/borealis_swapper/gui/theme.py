"""Consumer-friendly dark card theme inspired by openhouse `ui_theme.hpp`."""

from __future__ import annotations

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
    font-size: 14.5pt;
    font-weight: 700;
    color: #ffffff;
}
#AppSubtitle {
    font-size: 8.6pt;
    color: #8c9db8;
}
#VersionBadge {
    background-color: #1b2538;
    border: 1px solid #2e405e;
    border-radius: 10px;
    padding: 2px 9px;
    font-size: 8.3pt;
    font-weight: 700;
    color: #7dd3fc;
}
#VersionBadgeUpdate {
    background-color: #19345c;
    border: 1px solid #3b82f6;
    border-radius: 10px;
    padding: 2px 10px;
    font-size: 8.3pt;
    font-weight: 700;
    color: #dbeafe;
}
#VersionBadgeUpdate:hover {
    background-color: #2563eb;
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

/* App Self-Update Banner */
#AppUpdateBanner {
    background-color: #12233e;
    border: 1px solid #3b82f6;
    border-left: 4px solid #60a5fa;
    border-radius: 10px;
}
#AppUpdateTitle {
    font-size: 9.8pt;
    font-weight: 700;
    color: #ffffff;
}
#AppUpdateDetail {
    font-size: 8.6pt;
    color: #bfdbfe;
}

/* Safety Status Banners */
#BannerSafe {
    background-color: #0f261d;
    border: 1px solid #1e6c49;
    border-left: 4px solid #34d399;
    border-radius: 10px;
}
#BannerWarn {
    background-color: #2c210e;
    border: 1px solid #a1711b;
    border-left: 4px solid #fbbf24;
    border-radius: 10px;
}
#BannerBlocked {
    background-color: #301419;
    border: 1px solid #b23747;
    border-left: 4px solid #f87171;
    border-radius: 10px;
}
#BannerTitle {
    font-size: 10pt;
    font-weight: 700;
    color: #ffffff;
}
#BannerDetail {
    font-size: 8.7pt;
    color: #cbd7ea;
}

/* Semantic Pills */
#PillSuccess {
    background-color: #103224;
    border: 1px solid #1f7a53;
    border-radius: 10px;
    padding: 2px 9px;
    font-size: 8.3pt;
    font-weight: 700;
    color: #6ee7b7;
}
#PillInfo {
    background-color: #152b4c;
    border: 1px solid #3b82f6;
    border-radius: 10px;
    padding: 2px 9px;
    font-size: 8.3pt;
    font-weight: 700;
    color: #93c5fd;
}
#PillWarn {
    background-color: #382610;
    border: 1px solid #c48421;
    border-radius: 10px;
    padding: 2px 9px;
    font-size: 8.3pt;
    font-weight: 700;
    color: #fcd34d;
}
#PillDanger {
    background-color: #3a171d;
    border: 1px solid #dc2626;
    border-radius: 10px;
    padding: 2px 9px;
    font-size: 8.3pt;
    font-weight: 700;
    color: #fca5a5;
}
#PillMuted {
    background-color: #1a2231;
    border: 1px solid #2e3b52;
    border-radius: 10px;
    padding: 2px 9px;
    font-size: 8.3pt;
    font-weight: 600;
    color: #9fb0cb;
}

/* Device Cards (Openhouse Tile Style) */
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
#DeviceCardLocked {
    background-color: #121620;
    border: 1px solid #242d3e;
    border-radius: 12px;
}
#CardIcon {
    font-size: 16pt;
    background-color: transparent;
}
#CardTitle {
    font-size: 10.5pt;
    font-weight: 700;
    color: #ffffff;
    background-color: transparent;
}
#CardTitleLocked {
    font-size: 10.2pt;
    font-weight: 600;
    color: #94a3b8;
    background-color: transparent;
}
#CardSubtitle {
    font-size: 8.5pt;
    color: #8f9fb8;
    background-color: transparent;
}
#CardLockNote {
    font-size: 8.3pt;
    color: #94a3b8;
    background-color: transparent;
}
#EmptyStateCard {
    background-color: #131924;
    border: 1px dashed #2e3d57;
    border-radius: 12px;
}
#SectionTitle {
    font-size: 10.5pt;
    font-weight: 700;
    color: #e6edf7;
}
#MutedText {
    color: #8f9fb8;
    font-size: 8.6pt;
}

/* Other VR Peripherals Collapsible Strip */
#OtherVrBar {
    background-color: #121822;
    border: 1px solid #222d40;
    border-radius: 10px;
}
#OtherVrToggle {
    background-color: transparent;
    border: none;
    color: #9fb0cb;
    font-weight: 600;
    text-align: left;
    padding: 4px 6px;
}
#OtherVrToggle:hover {
    color: #ffffff;
}

/* Pinned Bottom Action Dock */
#ActionDock {
    background-color: #141b27;
    border: 1px solid #28354c;
    border-radius: 13px;
}
#DockDeviceTitle {
    font-size: 11pt;
    font-weight: 700;
    color: #ffffff;
    background-color: transparent;
}
#DockHintSafe {
    font-size: 8.8pt;
    font-weight: 600;
    color: #6ee7b7;
    background-color: transparent;
}
#DockHintInfo {
    font-size: 8.8pt;
    font-weight: 600;
    color: #93c5fd;
    background-color: transparent;
}
#DockHintWarn {
    font-size: 8.8pt;
    font-weight: 600;
    color: #fcd34d;
    background-color: transparent;
}
#DockHintMuted {
    font-size: 8.8pt;
    color: #94a3b8;
    background-color: transparent;
}
#BoardChoiceBtn {
    background-color: #1c2536;
    border: 1px solid #334461;
    border-radius: 8px;
    padding: 6px 12px;
    color: #cbd5e1;
    font-weight: 600;
}
#BoardChoiceBtn:checked {
    background-color: #1e3a66;
    border: 1.5px solid #60a5fa;
    color: #ffffff;
}

/* Focus Progress View */
#FocusCardPreparing {
    background-color: #141c2b;
    border: 1px solid #3b82f6;
    border-top: 4px solid #60a5fa;
    border-radius: 14px;
}
#FocusCardFlashing {
    background-color: #181a22;
    border: 1px solid #c48421;
    border-top: 4px solid #fbbf24;
    border-radius: 14px;
}
#FocusCardDone {
    background-color: #11201a;
    border: 1px solid #1f7a53;
    border-top: 4px solid #34d399;
    border-radius: 14px;
}
#FocusCardError {
    background-color: #211419;
    border: 1px solid #b23747;
    border-top: 4px solid #f87171;
    border-radius: 14px;
}
#FocusHeadline {
    font-size: 14pt;
    font-weight: 700;
    color: #ffffff;
    background-color: transparent;
}
#FocusSubtext {
    font-size: 9.4pt;
    color: #cbd7ea;
    background-color: transparent;
}
#UsbWarningBox {
    background-color: #34240d;
    border: 1px solid #d97706;
    border-radius: 9px;
}
#UsbWarningText {
    color: #fde68a;
    font-weight: 700;
    font-size: 9.2pt;
    background-color: transparent;
}
#FocusMetaStrip {
    background-color: #0f141e;
    border: 1px solid #233046;
    border-radius: 9px;
}

/* Advanced / Engineering Cards */
QGroupBox {
    border: 1px solid #253145;
    border-radius: 11px;
    margin-top: 11px;
    padding: 13px 12px 11px 12px;
    font-weight: 700;
    color: #cddaf0;
    background-color: #151c27;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 7px;
    color: #dce7fa;
}
#MetaPanel {
    background-color: #0f141e;
    border: 1px solid #222d40;
    border-radius: 8px;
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

/* Buttons */
QPushButton {
    background-color: #202a3c;
    border: 1px solid #35455f;
    border-radius: 8px;
    padding: 7px 14px;
    color: #edf2fc;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #2b3850;
    border-color: #4b6186;
}
QPushButton:pressed {
    background-color: #1a2232;
}
QPushButton:disabled {
    background-color: #171d28;
    color: #5a677e;
    border-color: #222b3a;
}
#GhostButton {
    background-color: transparent;
    border: 1px solid #2c3950;
    border-radius: 7px;
    padding: 5px 11px;
    color: #c5d4ec;
    font-size: 8.8pt;
    font-weight: 600;
}
#GhostButton:hover {
    background-color: #1f2a3d;
    border-color: #465a7b;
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
    background-color: #192642;
    border-color: #23375a;
    color: #6c84ad;
}
#SuccessButton {
    background-color: #15803d;
    border-color: #22c55e;
    color: #ffffff;
    font-size: 10pt;
    font-weight: 700;
}
#SuccessButton:hover {
    background-color: #166534;
    border-color: #4ade80;
}
#SuccessButton:disabled {
    background-color: #142a1f;
    border-color: #1f4230;
    color: #5a7f6b;
}
#WarnButton {
    background-color: #9a3412;
    border-color: #ea580c;
    color: #ffffff;
    font-size: 10pt;
    font-weight: 700;
}
#WarnButton:hover {
    background-color: #7c2d12;
    border-color: #fb923c;
}
#WarnButton:disabled {
    background-color: #2b1c17;
    border-color: #452b23;
    color: #7c6158;
}

/* Inputs, Tabs, Progress & Scrollbars */
QPlainTextEdit, QTextBrowser, QLineEdit, QComboBox {
    background-color: #0b0f16;
    border: 1px solid #263246;
    border-radius: 8px;
    padding: 6px 8px;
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
    background-color: #0b0f16;
    border: 1px solid #273347;
    border-radius: 8px;
    text-align: center;
    height: 22px;
    font-size: 8.8pt;
    font-weight: 700;
    color: #eef4ff;
}
QProgressBar::chunk {
    background-color: #3b82f6;
    border-radius: 7px;
}
#BodyScroll, #BodyContainer {
    background-color: transparent;
    border: none;
}
QScrollBar:vertical {
    background: #0d1118;
    width: 8px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: #2b374d;
    min-height: 24px;
    border-radius: 4px;
}
QScrollBar::handle:vertical:hover {
    background: #425475;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}
"""
