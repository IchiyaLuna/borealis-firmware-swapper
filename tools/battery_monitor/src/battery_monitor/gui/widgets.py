"""Reusable Qt widgets for live device battery cards and styled pills."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from battery_monitor.monitor_engine import LiveDeviceView


def format_minutes_korean(minutes: float | None) -> str:
    if minutes is None or minutes < 0:
        return "계산 중"
    total = int(round(minutes))
    if total < 60:
        return f"약 {total}분"
    hrs = total // 60
    rem = total % 60
    if rem == 0:
        return f"약 {hrs}시간"
    return f"약 {hrs}시간 {rem}분"


class SlimBatteryBar(QWidget):
    """Thin color-coded rounded battery progress bar."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pct: float = 0.0
        self._charging: bool = False
        self.setFixedHeight(8)

    def set_level(self, pct: float, *, charging: bool = False) -> None:
        self._pct = max(0.0, min(100.0, float(pct)))
        self._charging = charging
        self.update()

    def paintEvent(self, event: object) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#1e293b"))
        p.drawRoundedRect(0, 0, int(w), int(h), h / 2, h / 2)

        if self._charging:
            color = QColor("#38bdf8")
        elif self._pct <= 10.0:
            color = QColor("#ef4444")
        elif self._pct <= 20.0:
            color = QColor("#fbbf24")
        else:
            color = QColor("#34d399")

        fill_w = max(h, w * (self._pct / 100.0)) if self._pct > 0 else 0.0
        if fill_w > 0:
            p.setBrush(color)
            p.drawRoundedRect(0, 0, int(min(w, fill_w)), int(h), h / 2, h / 2)
        p.end()


class LiveDeviceCard(QFrame):
    """Clickable live battery card for a wireless or wired device."""

    clicked = Signal(str)

    def __init__(self, view: LiveDeviceView, *, selected: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.serial = view.serial
        self.setObjectName("DeviceCardSelected" if selected else "DeviceCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        # Header: Name + Percent
        top = QHBoxLayout()
        top.setSpacing(8)

        icon_txt = "🎮" if view.device_class == "controller" else ("🥽" if view.device_class == "hmd" else "📡")
        lbl_icon = QLabel(icon_txt)
        lbl_icon.setStyleSheet("font-size: 14pt; background: transparent;")
        top.addWidget(lbl_icon, 0, Qt.AlignmentFlag.AlignTop)

        name_col = QVBoxLayout()
        name_col.setSpacing(2)
        lbl_name = QLabel(view.display_name)
        lbl_name.setObjectName("CardTitle")
        name_col.addWidget(lbl_name)

        sub_parts = [view.serial]
        if view.source == "wired":
            sub_parts.append("USB 유선")
            if view.is_borealis:
                sub_parts.append("Borealis")
        else:
            sub_parts.append("무선 OpenVR")
        lbl_sub = QLabel(" · ".join(sub_parts))
        lbl_sub.setObjectName("CardSubtitle")
        name_col.addWidget(lbl_sub)
        top.addLayout(name_col, 1)

        lbl_pct = QLabel(f"{view.battery_pct:.0f}%")
        if view.is_charging:
            lbl_pct.setObjectName("BigPercentCharge")
        elif view.battery_pct <= 10.0:
            lbl_pct.setObjectName("BigPercentCrit")
        elif view.battery_pct <= 20.0:
            lbl_pct.setObjectName("BigPercentWarn")
        else:
            lbl_pct.setObjectName("BigPercentOk")
        top.addWidget(lbl_pct, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(top)

        # Slim battery bar
        bar = SlimBatteryBar()
        bar.set_level(view.battery_pct, charging=view.is_charging)
        root.addWidget(bar)

        # Badges row
        pills = QHBoxLayout()
        pills.setSpacing(6)
        if view.is_charging:
            pill = QLabel("⚡ 충전 중")
            pill.setObjectName("PillInfo")
        elif view.charger_state == "charge term":
            pill = QLabel("✓ 완충")
            pill.setObjectName("PillSuccess")
        elif view.source == "wireless":
            if view.tracking_valid is False:
                pill = QLabel("트래킹 대기")
                pill.setObjectName("PillMuted")
            else:
                pill = QLabel("방전 모니터링")
                pill.setObjectName("PillSuccess")
        else:
            pill = QLabel("대기")
            pill.setObjectName("PillMuted")
        pills.addWidget(pill)

        cyc_pill = QLabel(f"SW {view.software_cycles:.2f} 사이클")
        cyc_pill.setObjectName("PillMuted")
        pills.addWidget(cyc_pill)

        if view.estimated_soh_pct is not None:
            soh_pill = QLabel(f"추정 건강도 {view.estimated_soh_pct:.0f}%")
            soh_pill.setObjectName(
                "PillSuccess"
                if view.estimated_soh_pct >= 80
                else ("PillWarn" if view.estimated_soh_pct >= 65 else "PillDanger")
            )
            pills.addWidget(soh_pill)
        pills.addStretch(1)
        root.addLayout(pills)

        # Live detail line
        if view.source == "wireless":
            if view.is_charging:
                detail = "무선 연결 중 · 충전 중"
            elif view.rate_pct_per_hr is not None:
                rem = format_minutes_korean(view.estimated_remaining_min)
                detail = f"방전 속도 {view.rate_pct_per_hr:.1f}%/h · 예상 잔여 {rem}"
            else:
                detail = "방전 속도 측정 중 (2분 이상 방전 시 표시)"
        else:
            parts: list[str] = []
            if view.voltage_mv is not None:
                parts.append(f"{view.voltage_mv} mV")
            if view.current_ma is not None:
                sign = "+" if view.current_ma > 0 else ""
                parts.append(f"{sign}{view.current_ma} mA")
            if view.integrated_mah is not None and view.integrated_mah > 0:
                parts.append(f"적산 {view.integrated_mah:.1f} mAh")
            if view.estimated_fcc_mah is not None:
                parts.append(f"추정 만충 {view.estimated_fcc_mah:.0f} mAh")
            detail = " · ".join(parts) if parts else f"충전기 상태: {view.charger_state or '-'}"

        lbl_detail = QLabel(detail)
        lbl_detail.setObjectName("CardMetric")
        lbl_detail.setWordWrap(True)
        root.addWidget(lbl_detail)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.serial)
        super().mousePressEvent(event)
