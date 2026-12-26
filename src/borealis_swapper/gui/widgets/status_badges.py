"""Reusable semantic status pills, process safety status bar, and self-update banner."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from borealis_swapper.config import APP_DISPLAY_NAME
from borealis_swapper.core.app_updater import AppUpdateStatus
from borealis_swapper.core.github_sync import format_iso_date_short
from borealis_swapper.gui.viewmodels import BadgeSpec, SafetyBannerModel, format_bytes_human

_TONE_TO_OBJECT_NAME: dict[str, str] = {
    "success": "PillSuccess",
    "info": "PillInfo",
    "warn": "PillWarn",
    "danger": "PillDanger",
    "muted": "PillMuted",
}


def set_widget_style_id(widget: QWidget, obj_name: str) -> None:
    if widget.objectName() == obj_name:
        return
    widget.setObjectName(obj_name)
    widget.style().unpolish(widget)
    widget.style().polish(widget)


class StatusPill(QLabel):
    """Compact semantic rounded badge label."""

    def __init__(self, text: str = "", tone: str = "muted", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.set_pill(text, tone)

    def set_pill(self, text: str, tone: str = "muted") -> None:
        self.setText(text)
        set_widget_style_id(self, _TONE_TO_OBJECT_NAME.get(tone, "PillMuted"))

    def set_badge(self, spec: BadgeSpec | None) -> None:
        if spec is None:
            self.setVisible(False)
            return
        self.set_pill(spec.text, spec.tone)
        # Never call setVisible(True) while parent() is None: on Windows Qt that spawns a
        # transient top-level popup window before layout reparenting attaches it.
        if self.parent() is not None:
            self.setVisible(True)


class SafetyStatusBar(QFrame):
    """Compact process & interlock safety status bar shown at the top of HomeView."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("BannerWarn")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 8, 14, 8)
        lay.setSpacing(3)

        self.lbl_title = QLabel("연결된 VR 기기를 확인하고 있습니다...")
        self.lbl_title.setObjectName("BannerTitle")
        self.lbl_title.setWordWrap(True)

        self.lbl_detail = QLabel("잠시만 기다려 주세요.")
        self.lbl_detail.setObjectName("BannerDetail")
        self.lbl_detail.setWordWrap(True)

        lay.addWidget(self.lbl_title)
        lay.addWidget(self.lbl_detail)

    def apply_model(self, model: SafetyBannerModel) -> None:
        obj = (
            "BannerSafe"
            if model.tone == "safe"
            else "BannerWarn"
            if model.tone == "warn"
            else "BannerBlocked"
        )
        set_widget_style_id(self, obj)
        self.lbl_title.setText(model.title)
        self.lbl_detail.setText(model.detail)
        self.lbl_detail.setVisible(bool(model.detail))


class AppUpdateBanner(QFrame):
    """Dismissible self-update notification bar when a newer BorealisSwapper release is available."""

    notes_requested = Signal()
    install_requested = Signal()
    dismiss_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("AppUpdateBanner")
        self.setVisible(False)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 8, 12, 8)
        lay.setSpacing(10)

        text_box = QVBoxLayout()
        text_box.setSpacing(2)
        self.lbl_title = QLabel("")
        self.lbl_title.setObjectName("AppUpdateTitle")
        self.lbl_detail = QLabel("")
        self.lbl_detail.setObjectName("AppUpdateDetail")
        self.lbl_detail.setWordWrap(True)
        text_box.addWidget(self.lbl_title)
        text_box.addWidget(self.lbl_detail)
        lay.addLayout(text_box, 1)

        self.btn_notes = QPushButton("릴리스 노트")
        self.btn_notes.setObjectName("GhostButton")
        self.btn_notes.clicked.connect(self.notes_requested.emit)

        self.btn_install = QPushButton("지금 업데이트 설치")
        self.btn_install.setObjectName("PrimaryButton")
        self.btn_install.clicked.connect(self.install_requested.emit)

        self.btn_dismiss = QPushButton("닫기")
        self.btn_dismiss.setObjectName("GhostButton")
        self.btn_dismiss.clicked.connect(self.dismiss_requested.emit)

        lay.addWidget(self.btn_notes)
        lay.addWidget(self.btn_install)
        lay.addWidget(self.btn_dismiss)

    def set_controls_enabled(self, enabled: bool) -> None:
        self.btn_notes.setEnabled(enabled)
        self.btn_install.setEnabled(enabled)
        self.btn_dismiss.setEnabled(enabled)

    def apply_status(
        self,
        status: AppUpdateStatus | None,
        *,
        dismissed_tag: str,
        force_show: bool = False,
    ) -> None:
        if status is None or not status.update_available or status.latest_release is None:
            self.setVisible(False)
            return
        rel = status.latest_release
        if not force_show and dismissed_tag == rel.tag_name:
            self.setVisible(False)
            return

        self.lbl_title.setText(
            f"새 버전 출시: {APP_DISPLAY_NAME} {rel.tag_name}  (현재 v{status.current_version})"
        )
        if status.can_self_install:
            size_str = format_bytes_human(rel.exe_size)
            self.lbl_detail.setText(
                f"게시일: {format_iso_date_short(rel.published_at)} · "
                f"{rel.exe_asset_name or 'BorealisSwapper.exe'} ({size_str}) · "
                "SHA-256 검증 후 원클릭 자동 업데이트 가능"
            )
            self.btn_install.setText("지금 업데이트 설치")
        else:
            self.lbl_detail.setText(
                status.self_install_block_reason
                or f"게시일: {format_iso_date_short(rel.published_at)} · GitHub Releases에서 최신 버전을 받을 수 있습니다."
            )
            self.btn_install.setText("GitHub Releases 열기")
        self.setVisible(True)
