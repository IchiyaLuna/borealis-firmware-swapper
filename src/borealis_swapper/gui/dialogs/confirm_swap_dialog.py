"""Consumer-friendly pre-swap confirmation dialog highlighting target, firmware, and radio safety."""

from __future__ import annotations

import html

from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from borealis_swapper.gui.widgets.status_badges import StatusPill


class ConfirmSwapDialog(QDialog):
    """Concise confirmation modal before starting firmware preparation and/or flashing."""

    def __init__(
        self,
        parent: QWidget,
        *,
        device_title: str,
        serial: str,
        target_mode: str,  # "borealis" | "stock"
        firmware_summary: str,
        radio_label: str | None,
        is_bootloader: bool,
        will_auto_prepare: bool,
        prepare_description: str = "",
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("펌웨어 스왑 시작 확인")
        self.setMinimumWidth(480)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        heading = QLabel(
            "Borealis 절전 펌웨어 적용 확인"
            if target_mode == "borealis"
            else "순정 SteamVR 펌웨어 복구 확인"
        )
        heading.setObjectName("FocusHeadline")
        root.addWidget(heading)

        # Summary Card
        card = QFrame()
        card.setObjectName("MetaPanel")
        clay = QVBoxLayout(card)
        clay.setContentsMargins(14, 12, 14, 12)
        clay.setSpacing(7)

        lbl_dev = QLabel(
            f"<b>대상 기기:</b>  {html.escape(device_title)}  (S/N {html.escape(serial)})"
        )
        lbl_dev.setWordWrap(True)
        lbl_fw = QLabel(f"<b>적용 펌웨어:</b>  {html.escape(firmware_summary)}")
        lbl_fw.setWordWrap(True)
        clay.addWidget(lbl_dev)
        clay.addWidget(lbl_fw)

        if radio_label:
            radio_row = QHBoxLayout()
            radio_row.setSpacing(8)
            pill = StatusPill("라디오 유지됨", "info" if "Doorman" in radio_label else "muted", parent=card)
            lbl_rad = QLabel(f"{radio_label} (교체하지 않고 그대로 보존됩니다)")
            lbl_rad.setObjectName("MutedText")
            lbl_rad.setWordWrap(True)
            radio_row.addWidget(pill)
            radio_row.addWidget(lbl_rad, 1)
            clay.addLayout(radio_row)

        if not is_bootloader:
            lbl_bak = QLabel("• 플래싱 직전 기기 고유 캘리브레이션(stored_conf)을 자동으로 백업·검증합니다.")
            lbl_bak.setObjectName("MutedText")
            lbl_bak.setWordWrap(True)
            clay.addWidget(lbl_bak)

        if will_auto_prepare:
            prep_text = html.escape(
                prepare_description or "필요한 펌웨어를 먼저 준비(빌드/다운로드)한 뒤 바로 플래싱으로 넘어갑니다."
            )
            lbl_prep = QLabel(f"• <b>자동 연쇄 진행:</b> {prep_text}")
            lbl_prep.setWordWrap(True)
            clay.addWidget(lbl_prep)

        root.addWidget(card)

        if is_bootloader:
            bl_box = QFrame()
            bl_box.setObjectName("UsbWarningBox")
            bllay = QVBoxLayout(bl_box)
            bllay.setContentsMargins(12, 10, 12, 10)
            lbl_bl = QLabel(
                "⚠️ Bootloader 복구 모드: 선택한 기종이 실제 연결된 기기와 정확히 일치하는지 확인해 주세요.\n"
                "(Borealis 복구는 기종 불일치 시 하드웨어 구동 전 자동으로 Bootloader로 복귀해 기기를 보호합니다.)"
            )
            lbl_bl.setObjectName("UsbWarningText")
            lbl_bl.setWordWrap(True)
            bllay.addWidget(lbl_bl)
            root.addWidget(bl_box)

        warn_lbl = QLabel(
            "플래싱이 시작되면 완료될 때까지 USB 케이블을 뽑거나 PC 전원을 끄지 마세요."
        )
        warn_lbl.setObjectName("DockHintWarn")
        warn_lbl.setWordWrap(True)
        root.addWidget(warn_lbl)

        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_cancel = QPushButton("취소")
        btn_cancel.clicked.connect(self.reject)

        btn_go = QPushButton(
            "준비 후 시작"
            if will_auto_prepare
            else ("Borealis 적용 시작" if target_mode == "borealis" else "순정 복구 시작")
        )
        btn_go.setObjectName("SuccessButton" if target_mode == "borealis" else "WarnButton")
        btn_go.setMinimumHeight(38)
        btn_go.clicked.connect(self.accept)

        btns.addWidget(btn_cancel)
        btns.addWidget(btn_go)
        root.addLayout(btns)
