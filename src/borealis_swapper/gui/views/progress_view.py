"""Focused execution view inspired by openhouse installer (Preparing vs Flashing vs Done/Error)."""

from __future__ import annotations

import sys

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCursor, QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from borealis_swapper.gui.viewmodels import FocusViewState
from borealis_swapper.gui.widgets.status_badges import StatusPill, set_widget_style_id


class FocusProgressView(QWidget):
    """Focused progress, safety warning, collapsible detail log, and DoneTiles completion screen."""

    done_requested = Signal()
    flash_another_requested = Signal()
    open_advanced_logs_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._logs_expanded = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 8, 0, 8)
        outer.setSpacing(0)

        # Center card horizontally with generous breathing room
        center_row = QHBoxLayout()
        center_row.addStretch(1)

        self.card = QFrame()
        self.card.setObjectName("FocusCardPreparing")
        self.card.setMinimumWidth(640)
        self.card.setMaximumWidth(860)
        self.card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        clay = QVBoxLayout(self.card)
        clay.setContentsMargins(24, 22, 24, 22)
        clay.setSpacing(12)

        # 1) Phase Badge
        badge_row = QHBoxLayout()
        self.phase_pill = StatusPill("펌웨어 준비 중", "info")
        badge_row.addWidget(self.phase_pill)
        badge_row.addStretch(1)
        clay.addLayout(badge_row)

        # 2) Headline & Subtext
        self.lbl_headline = QLabel("")
        self.lbl_headline.setObjectName("FocusHeadline")
        self.lbl_headline.setWordWrap(True)

        self.lbl_subtext = QLabel("")
        self.lbl_subtext.setObjectName("FocusSubtext")
        self.lbl_subtext.setWordWrap(True)

        clay.addWidget(self.lbl_headline)
        clay.addWidget(self.lbl_subtext)

        # 3) Target & Radio Preservation Summary Strip
        self.meta_strip = QFrame()
        self.meta_strip.setObjectName("FocusMetaStrip")
        mlay = QVBoxLayout(self.meta_strip)
        mlay.setContentsMargins(14, 10, 14, 10)
        mlay.setSpacing(4)
        self.lbl_target_summary = QLabel("")
        self.lbl_target_summary.setWordWrap(True)
        self.lbl_radio_note = QLabel("")
        self.lbl_radio_note.setObjectName("MutedText")
        self.lbl_radio_note.setWordWrap(True)
        mlay.addWidget(self.lbl_target_summary)
        mlay.addWidget(self.lbl_radio_note)
        clay.addWidget(self.meta_strip)

        # 4) USB Safety Warning Box (ONLY shown during active FLASHING, NOT during PREPARING!)
        self.usb_warning_box = QFrame()
        self.usb_warning_box.setObjectName("UsbWarningBox")
        self.usb_warning_box.setVisible(False)
        wlay = QVBoxLayout(self.usb_warning_box)
        wlay.setContentsMargins(14, 10, 14, 10)
        self.lbl_usb_warning = QLabel(
            "🔒 플래싱 진행 중 — 완료될 때까지 USB 케이블을 뽑거나 PC 전원을 끄지 마세요.\n"
            "안전을 위해 창 닫기(X / Alt+F4), 메뉴 이동 및 PC 자동 절전이 일시 잠금되었습니다."
        )
        self.lbl_usb_warning.setObjectName("UsbWarningText")
        self.lbl_usb_warning.setWordWrap(True)
        wlay.addWidget(self.lbl_usb_warning)
        clay.addWidget(self.usb_warning_box)

        # 5) Step Title + Determinate/Indeterminate Progress Bar
        prog_box = QVBoxLayout()
        prog_box.setSpacing(6)
        self.lbl_step = QLabel("")
        self.lbl_step.setWordWrap(True)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        prog_box.addWidget(self.lbl_step)
        prog_box.addWidget(self.progress_bar)
        clay.addLayout(prog_box)

        # 6) Warnings or Error Detail Box
        self.detail_box = QFrame()
        self.detail_box.setObjectName("MetaPanel")
        self.detail_box.setVisible(False)
        dlay = QVBoxLayout(self.detail_box)
        dlay.setContentsMargins(12, 10, 12, 10)
        self.lbl_detail_box = QLabel("")
        self.lbl_detail_box.setWordWrap(True)
        dlay.addWidget(self.lbl_detail_box)
        clay.addWidget(self.detail_box)

        # 7) Collapsible Detailed Log Section
        self.btn_toggle_log = QPushButton("▸  상세 로그 보기")
        self.btn_toggle_log.setObjectName("OtherVrToggle")
        self.btn_toggle_log.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_toggle_log.clicked.connect(self._toggle_logs)
        clay.addWidget(self.btn_toggle_log)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(3000)
        self.log_view.setMinimumHeight(140)
        self.log_view.setMaximumHeight(220)
        self.log_view.setVisible(False)
        mono = QFont("Consolas" if sys.platform.startswith("win") else "Monospace", 8.8)
        self.log_view.setFont(mono)
        clay.addWidget(self.log_view)

        # 8) Completion / Error Footer (openhouse DoneTiles pattern)
        self.footer_widget = QWidget()
        self.footer_widget.setVisible(False)
        flay = QHBoxLayout(self.footer_widget)
        flay.setContentsMargins(0, 6, 0, 0)
        flay.setSpacing(10)

        self.btn_done = QPushButton("완료 (홈으로)")
        self.btn_done.setMinimumHeight(42)
        self.btn_done.clicked.connect(self.done_requested.emit)

        self.btn_flash_another = QPushButton("다른 기기 이어서 스왑")
        self.btn_flash_another.setObjectName("PrimaryButton")
        self.btn_flash_another.setMinimumHeight(42)
        self.btn_flash_another.clicked.connect(self.flash_another_requested.emit)

        self.btn_open_adv_logs = QPushButton("고급 · 전체 로그 보기")
        self.btn_open_adv_logs.setObjectName("GhostButton")
        self.btn_open_adv_logs.setMinimumHeight(42)
        self.btn_open_adv_logs.clicked.connect(self.open_advanced_logs_requested.emit)

        flay.addWidget(self.btn_done, 1)
        flay.addWidget(self.btn_flash_another, 1)
        flay.addWidget(self.btn_open_adv_logs)
        clay.addWidget(self.footer_widget)

        center_row.addWidget(self.card, 10)
        center_row.addStretch(1)

        outer.addStretch(1)
        outer.addLayout(center_row)
        outer.addStretch(2)

    def _toggle_logs(self) -> None:
        self._logs_expanded = not self._logs_expanded
        self.log_view.setVisible(self._logs_expanded)
        self.btn_toggle_log.setText(
            "▾  상세 로그 숨기기" if self._logs_expanded else "▸  상세 로그 보기"
        )

    def reset_logs(self) -> None:
        self.log_view.clear()
        self._logs_expanded = False
        self.log_view.setVisible(False)
        self.btn_toggle_log.setText("▸  상세 로그 보기")

    def append_log(self, text: str) -> None:
        self.log_view.appendPlainText(text)

    def apply_state(self, state: FocusViewState) -> None:
        card_obj = {
            "preparing": "FocusCardPreparing",
            "flashing": "FocusCardFlashing",
            "done": "FocusCardDone",
            "error": "FocusCardError",
        }.get(state.mode, "FocusCardPreparing")
        set_widget_style_id(self.card, card_obj)

        self.phase_pill.set_pill(state.phase_badge, state.phase_tone)
        self.lbl_headline.setText(state.headline)
        self.lbl_subtext.setText(state.subtext)

        has_meta = bool(state.target_summary or state.radio_note)
        self.meta_strip.setVisible(has_meta)
        self.lbl_target_summary.setText(state.target_summary)
        self.lbl_target_summary.setVisible(bool(state.target_summary))
        self.lbl_radio_note.setText(state.radio_note)
        self.lbl_radio_note.setVisible(bool(state.radio_note))

        self.usb_warning_box.setVisible(state.show_usb_warning)
        self.set_progress(state.step_title, state.percent)

        if state.mode == "error" and state.error_detail:
            self.detail_box.setVisible(True)
            self.lbl_detail_box.setText(state.error_detail)
            # Auto-expand detail log on error so diagnostics are immediately accessible
            if not self._logs_expanded:
                self._toggle_logs()
        elif state.mode == "done" and state.warnings:
            self.detail_box.setVisible(True)
            self.lbl_detail_box.setText("참고 사항:\n• " + "\n• ".join(state.warnings))
        else:
            self.detail_box.setVisible(False)

        is_terminal = state.mode in ("done", "error")
        self.footer_widget.setVisible(is_terminal)
        if state.mode == "done":
            self.btn_done.setText("완료 (홈으로)")
            self.btn_flash_another.setVisible(state.can_flash_another)
            self.btn_open_adv_logs.setVisible(False)
        elif state.mode == "error":
            self.btn_done.setText("홈으로 돌아가기")
            self.btn_flash_another.setVisible(False)
            self.btn_open_adv_logs.setVisible(True)

    def set_progress(self, label: str, percent: int) -> None:
        self.lbl_step.setText(label)
        if percent < 0:
            self.progress_bar.setRange(0, 0)
        else:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(max(0, min(100, percent)))
