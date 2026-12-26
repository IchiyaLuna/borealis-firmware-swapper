"""Device tile cards and collapsible non-target VR peripherals section."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCursor, QMouseEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from borealis_swapper.gui.viewmodels import DeviceCardModel, OtherVrDeviceItem
from borealis_swapper.gui.widgets.status_badges import StatusPill, set_widget_style_id


class DeviceCardWidget(QFrame):
    """Compact clickable tile card representing a connected Watchman v3 device."""

    clicked = Signal(str)  # device_key

    def __init__(self, model: DeviceCardModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.device_key = model.device_key
        self._selectable = model.selectable
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumHeight(106)

        root = QVBoxLayout(self)
        root.setContentsMargins(13, 10, 13, 10)
        root.setSpacing(6)

        # Row 1: Icon + Title + Selection / Lock Pill
        top = QHBoxLayout()
        top.setSpacing(8)
        icon_lbl = QLabel(model.category_icon)
        icon_lbl.setObjectName("CardIcon")
        icon_lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        title_box = QVBoxLayout()
        title_box.setSpacing(1)
        title_lbl = QLabel(model.title)
        title_lbl.setObjectName("CardTitleLocked" if model.locked else "CardTitle")
        sub_text = model.subtitle
        if model.telemetry_text:
            sub_text = f"{sub_text}  ·  {model.telemetry_text}"
        sub_lbl = QLabel(sub_text)
        sub_lbl.setObjectName("CardSubtitle")
        title_box.addWidget(title_lbl)
        title_box.addWidget(sub_lbl)

        top.addWidget(icon_lbl)
        top.addLayout(title_box, 1)

        if model.locked and model.lock_badge_text:
            lock_pill = StatusPill(f"🔒 {model.lock_badge_text}", "muted")
            top.addWidget(lock_pill, 0, Qt.AlignmentFlag.AlignTop)
        elif model.selected:
            sel_pill = StatusPill("✓ 선택됨", "info")
            top.addWidget(sel_pill, 0, Qt.AlignmentFlag.AlignTop)
        elif model.selectable:
            pick_pill = StatusPill("선택", "muted")
            top.addWidget(pick_pill, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(top)

        # Row 2: Firmware, Update & Radio Badges
        badges = QHBoxLayout()
        badges.setSpacing(6)
        fw_pill = StatusPill()
        fw_pill.set_badge(model.firmware_badge)
        badges.addWidget(fw_pill)

        if model.update_badge is not None:
            upd_pill = StatusPill()
            upd_pill.set_badge(model.update_badge)
            badges.addWidget(upd_pill)

        if model.radio_badge is not None:
            rad_pill = StatusPill()
            rad_pill.set_badge(model.radio_badge)
            badges.addWidget(rad_pill)

        badges.addStretch(1)
        root.addLayout(badges)

        # Optional Row 3 for locked devices explaining protection cleanly
        if model.locked and model.lock_reason:
            lock_note = QLabel(model.lock_reason)
            lock_note.setObjectName("CardLockNote")
            lock_note.setWordWrap(True)
            root.addWidget(lock_note)
            self.setToolTip(model.lock_reason)

        if model.locked:
            set_widget_style_id(self, "DeviceCardLocked")
            self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
        elif model.selected:
            set_widget_style_id(self, "DeviceCardSelected")
            self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        else:
            set_widget_style_id(self, "DeviceCard")
            self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._selectable and event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.device_key)
            event.accept()
            return
        super().mousePressEvent(event)


class OtherVrDevicesSection(QFrame):
    """Collapsible compact bar showing non-Watchman VR devices that stay safely plugged in."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("OtherVrBar")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._expanded = False
        self._items: tuple[OtherVrDeviceItem, ...] = ()

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 5, 10, 5)
        root.setSpacing(6)

        self.btn_toggle = QPushButton("")
        self.btn_toggle.setObjectName("OtherVrToggle")
        self.btn_toggle.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_toggle.clicked.connect(self._toggle)
        root.addWidget(self.btn_toggle)

        self.detail_container = QWidget()
        self.detail_container.setVisible(False)
        self.detail_layout = QVBoxLayout(self.detail_container)
        self.detail_layout.setContentsMargins(14, 0, 6, 4)
        self.detail_layout.setSpacing(4)
        root.addWidget(self.detail_container)
        self.setVisible(False)

    def _toggle(self) -> None:
        self._expanded = not self._expanded
        self.detail_container.setVisible(self._expanded)
        self._refresh_header()

    def _refresh_header(self) -> None:
        arrow = "▾" if self._expanded else "▸"
        n = len(self._items)
        self.btn_toggle.setText(
            f"{arrow}  연결된 기타 VR 장치 {n}대 (스왑 대상 아님 · 분리할 필요 없음)"
        )

    def set_items(self, items: tuple[OtherVrDeviceItem, ...]) -> None:
        self._items = items
        if not items:
            self.setVisible(False)
            return
        self.setVisible(True)
        self._refresh_header()

        while self.detail_layout.count():
            child = self.detail_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()

        for item in items:
            row = QWidget()
            rlay = QHBoxLayout(row)
            rlay.setContentsMargins(0, 0, 0, 0)
            rlay.setSpacing(8)
            pill = StatusPill(item.role_label, "muted")
            lbl = QLabel(item.title)
            lbl.setObjectName("MutedText")
            lbl.setWordWrap(True)
            rlay.addWidget(pill)
            rlay.addWidget(lbl, 1)
            self.detail_layout.addWidget(row)
