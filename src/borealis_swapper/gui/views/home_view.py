"""Consumer-friendly Home view: compact safety bar, responsive 2-column device grid, and pinned action dock."""

from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from borealis_swapper.core.device_db import POC_PROFILES
from borealis_swapper.gui.viewmodels import (
    ActionReadinessModel,
    DeviceCardModel,
    OtherVrDeviceItem,
    SafetyBannerModel,
)
from borealis_swapper.gui.widgets.device_card import DeviceCardWidget, OtherVrDevicesSection
from borealis_swapper.gui.widgets.status_badges import (
    SafetyStatusBar,
    StatusPill,
    set_widget_style_id,
)


class HomeView(QWidget):
    """Primary consumer workflow page with card grid + pinned two-action dock."""

    device_selected = Signal(str)  # device_key
    bootloader_board_changed = Signal(str)  # board_type
    swap_borealis_requested = Signal()
    swap_stock_requested = Signal()
    prepare_borealis_requested = Signal()
    prepare_stock_requested = Signal()
    pick_steamvr_requested = Signal()
    open_stock_settings_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._card_models: tuple[DeviceCardModel, ...] = ()
        self._card_widgets: dict[str, DeviceCardWidget] = {}
        self._grid_cols = 2

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        # 1) Compact Process & Interlock Safety Bar
        self.safety_bar = SafetyStatusBar()
        root.addWidget(self.safety_bar)

        # 2) Connected Devices Section Header
        sec_row = QHBoxLayout()
        sec_row.setSpacing(8)
        lbl_sec = QLabel("연결된 기기")
        lbl_sec.setObjectName("SectionTitle")
        self.pill_dev_count = StatusPill("0대", "muted")
        lbl_tip = QLabel("스왑할 기기 카드를 클릭해 선택하세요 · 무선 동글과 HMD는 꽂아 두셔도 됩니다")
        lbl_tip.setObjectName("MutedText")
        sec_row.addWidget(lbl_sec)
        sec_row.addWidget(self.pill_dev_count)
        sec_row.addWidget(lbl_tip, 1)
        root.addLayout(sec_row)

        # 3) Scrollable Responsive 2-Column Device Card Grid (keeps height compact!)
        self.cards_scroll = QScrollArea()
        self.cards_scroll.setObjectName("BodyScroll")
        self.cards_scroll.setWidgetResizable(True)
        self.cards_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.cards_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.cards_container = QWidget()
        self.cards_container.setObjectName("BodyContainer")
        self.cards_outer_lay = QVBoxLayout(self.cards_container)
        self.cards_outer_lay.setContentsMargins(0, 0, 4, 0)
        self.cards_outer_lay.setSpacing(8)

        self.cards_grid_widget = QWidget()
        self.cards_grid_widget.setObjectName("BodyContainer")
        self.cards_grid = QGridLayout(self.cards_grid_widget)
        self.cards_grid.setContentsMargins(0, 0, 0, 0)
        self.cards_grid.setHorizontalSpacing(10)
        self.cards_grid.setVerticalSpacing(10)
        self.cards_outer_lay.addWidget(self.cards_grid_widget)

        self.empty_card = QFrame()
        self.empty_card.setObjectName("EmptyStateCard")
        self.empty_card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        empty_lay = QVBoxLayout(self.empty_card)
        empty_lay.setContentsMargins(20, 22, 20, 22)
        empty_lay.setSpacing(6)
        lbl_empty_t = QLabel("연결된 Vive Tracker 3.0 · 2.0(2018) 또는 Valve Index Controller가 없습니다")
        lbl_empty_t.setObjectName("CardTitle")
        lbl_empty_t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_empty_d = QLabel(
            "작업할 기기를 USB 데이터 케이블로 PC에 직결하면 자동으로 인식됩니다.\n"
            "(무선 동글·Doorman 동글·HMD는 분리하지 않고 그대로 두셔도 안전합니다.)"
        )
        lbl_empty_d.setObjectName("MutedText")
        lbl_empty_d.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_empty_d.setWordWrap(True)
        empty_lay.addWidget(lbl_empty_t)
        empty_lay.addWidget(lbl_empty_d)
        self.cards_outer_lay.addWidget(self.empty_card)

        self.cards_outer_lay.addStretch(1)
        self.cards_scroll.setWidget(self.cards_container)
        root.addWidget(self.cards_scroll, 1)

        # 4) Collapsible Other VR Devices Strip
        self.other_vr_section = OtherVrDevicesSection()
        root.addWidget(self.other_vr_section)

        # 5) Pinned Bottom Action Dock
        self.action_dock = QFrame()
        self.action_dock.setObjectName("ActionDock")
        self.action_dock.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        dock_lay = QVBoxLayout(self.action_dock)
        dock_lay.setContentsMargins(16, 12, 16, 14)
        dock_lay.setSpacing(9)

        # Dock header: selected target + compact prep helpers
        dock_top = QHBoxLayout()
        dock_top.setSpacing(8)
        self.lbl_dock_target = QLabel("선택된 기기 없음")
        self.lbl_dock_target.setObjectName("DockDeviceTitle")
        self.pill_dock_serial = StatusPill("-", "muted")
        self.pill_dock_serial.setVisible(False)
        dock_top.addWidget(self.lbl_dock_target)
        dock_top.addWidget(self.pill_dock_serial)
        dock_top.addStretch(1)

        self.btn_quick_steamvr = QPushButton("SteamVR 폴더 지정")
        self.btn_quick_steamvr.setObjectName("GhostButton")
        self.btn_quick_steamvr.setVisible(False)
        self.btn_quick_steamvr.clicked.connect(self.pick_steamvr_requested.emit)

        self.btn_quick_prep_borealis = QPushButton("Borealis만 미리 빌드")
        self.btn_quick_prep_borealis.setObjectName("GhostButton")
        self.btn_quick_prep_borealis.setVisible(False)
        self.btn_quick_prep_borealis.clicked.connect(self.prepare_borealis_requested.emit)

        self.btn_quick_prep_stock = QPushButton("순정 펌웨어만 미리 받기")
        self.btn_quick_prep_stock.setObjectName("GhostButton")
        self.btn_quick_prep_stock.setVisible(False)
        self.btn_quick_prep_stock.clicked.connect(self.prepare_stock_requested.emit)

        self.btn_quick_manual_stock = QPushButton("순정 .fw 직접 지정")
        self.btn_quick_manual_stock.setObjectName("GhostButton")
        self.btn_quick_manual_stock.setVisible(False)
        self.btn_quick_manual_stock.clicked.connect(self.open_stock_settings_requested.emit)

        dock_top.addWidget(self.btn_quick_steamvr)
        dock_top.addWidget(self.btn_quick_prep_borealis)
        dock_top.addWidget(self.btn_quick_prep_stock)
        dock_top.addWidget(self.btn_quick_manual_stock)
        dock_lay.addLayout(dock_top)

        # Bootloader board selector (only visible when a 28DE:2301 recovery card is selected)
        self.bl_picker_frame = QWidget()
        self.bl_picker_frame.setVisible(False)
        bl_lay = QVBoxLayout(self.bl_picker_frame)
        bl_lay.setContentsMargins(0, 0, 0, 0)
        bl_lay.setSpacing(6)

        bl_row = QHBoxLayout()
        bl_row.setSpacing(8)
        lbl_bl_q = QLabel("복구할 기종 선택:")
        lbl_bl_q.setObjectName("MutedText")
        bl_row.addWidget(lbl_bl_q)

        self._board_btn_group = QButtonGroup(self)
        self._board_btn_group.setExclusive(True)
        self._board_buttons: dict[str, QPushButton] = {}
        for idx, prof in enumerate(POC_PROFILES):
            btn = QPushButton(prof.display_name)
            btn.setObjectName("BoardChoiceBtn")
            btn.setCheckable(True)
            if idx == 0:
                btn.setChecked(True)
            btn.clicked.connect(lambda _checked=False, bt=prof.board_type: self.bootloader_board_changed.emit(bt))
            self._board_btn_group.addButton(btn)
            self._board_buttons[prof.board_type] = btn
            bl_row.addWidget(btn)
        bl_row.addStretch(1)
        bl_lay.addLayout(bl_row)

        self.lbl_bl_guard = QLabel("")
        self.lbl_bl_guard.setObjectName("DockHintWarn")
        self.lbl_bl_guard.setWordWrap(True)
        self.lbl_bl_guard.setVisible(False)
        bl_lay.addWidget(self.lbl_bl_guard)
        dock_lay.addWidget(self.bl_picker_frame)

        # 1-line readiness status
        self.lbl_readiness = QLabel("기기를 연결하면 아래 버튼이 활성화됩니다.")
        self.lbl_readiness.setObjectName("DockHintMuted")
        self.lbl_readiness.setWordWrap(True)
        dock_lay.addWidget(self.lbl_readiness)

        # Two Clear Consumer Actions
        act_row = QHBoxLayout()
        act_row.setSpacing(12)

        self.btn_swap_borealis = QPushButton("Borealis 절전 펌웨어 적용")
        self.btn_swap_borealis.setObjectName("SuccessButton")
        self.btn_swap_borealis.setMinimumHeight(44)
        self.btn_swap_borealis.setEnabled(False)
        self.btn_swap_borealis.clicked.connect(self.swap_borealis_requested.emit)

        self.btn_swap_stock = QPushButton("순정 SteamVR로 되돌리기")
        self.btn_swap_stock.setObjectName("WarnButton")
        self.btn_swap_stock.setMinimumHeight(44)
        self.btn_swap_stock.setEnabled(False)
        self.btn_swap_stock.clicked.connect(self.swap_stock_requested.emit)

        act_row.addWidget(self.btn_swap_borealis, 1)
        act_row.addWidget(self.btn_swap_stock, 1)
        dock_lay.addLayout(act_row)

        root.addWidget(self.action_dock)

    def _compute_grid_cols(self, cards: tuple[DeviceCardModel, ...] | None = None) -> int:
        items = self._card_models if cards is None else cards
        if len(items) <= 1:
            return 1
        return 2 if self.width() >= 780 else 1

    @staticmethod
    def _only_selection_changed(
        old_cards: tuple[DeviceCardModel, ...],
        new_cards: tuple[DeviceCardModel, ...],
    ) -> bool:
        if len(old_cards) != len(new_cards):
            return False
        for a, b in zip(old_cards, new_cards):
            if replace(a, selected=False) != replace(b, selected=False):
                return False
        return True

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        new_cols = self._compute_grid_cols()
        if new_cols != self._grid_cols and self._card_models:
            self._grid_cols = new_cols
            self._rebuild_cards_grid()

    def set_safety_banner(self, model: SafetyBannerModel) -> None:
        self.safety_bar.apply_model(model)

    def set_devices(
        self,
        cards: tuple[DeviceCardModel, ...],
        other_vr_items: tuple[OtherVrDeviceItem, ...],
    ) -> None:
        self.other_vr_section.set_items(other_vr_items)
        new_cols = self._compute_grid_cols(cards)

        # Fast path 1: nothing changed at all (common on 3s background poll) -> zero widget churn!
        if cards == self._card_models and new_cols == self._grid_cols and (
            len(cards) == len(self._card_widgets)
        ):
            return

        # Fast path 2: only selection state toggled -> update card highlights in-place!
        if (
            new_cols == self._grid_cols
            and len(cards) == len(self._card_widgets)
            and self._only_selection_changed(self._card_models, cards)
            and all(c.device_key in self._card_widgets for c in cards)
        ):
            self._card_models = cards
            for c in cards:
                self._card_widgets[c.device_key].set_selected(c.selected)
            return

        self._card_models = cards
        self._grid_cols = new_cols
        self.pill_dev_count.set_pill(
            f"{len(cards)}대",
            "info" if len(cards) > 0 else "muted",
        )
        self.empty_card.setVisible(len(cards) == 0)
        self.cards_grid_widget.setVisible(len(cards) > 0)
        self._rebuild_cards_grid()

    def _rebuild_cards_grid(self) -> None:
        self._card_widgets.clear()
        while self.cards_grid.count():
            child = self.cards_grid.takeAt(0)
            w = child.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        cols = max(1, self._grid_cols)
        for idx, card_model in enumerate(self._card_models):
            widget = DeviceCardWidget(card_model, parent=self.cards_grid_widget)
            widget.clicked.connect(self.device_selected.emit)
            self._card_widgets[card_model.device_key] = widget
            self.cards_grid.addWidget(widget, idx // cols, idx % cols)
        for c in range(max(2, self.cards_grid.columnCount())):
            self.cards_grid.setColumnStretch(c, 1 if c < cols else 0)

    def set_bootloader_board_choice(self, board_type: str) -> None:
        btn = self._board_buttons.get(board_type)
        if btn is not None:
            btn.setChecked(True)

    def set_readiness(self, model: ActionReadinessModel, *, busy: bool = False) -> None:
        self.lbl_dock_target.setText(model.selected_title)
        if model.selected_device_key and model.selected_serial and model.selected_serial != "-":
            self.pill_dock_serial.setVisible(True)
            self.pill_dock_serial.set_pill(f"S/N {model.selected_serial}", "muted")
        else:
            self.pill_dock_serial.setVisible(False)

        self.bl_picker_frame.setVisible(model.show_bootloader_board_picker)
        if model.show_bootloader_board_picker and model.effective_board_type:
            self.set_bootloader_board_choice(model.effective_board_type)
        self.lbl_bl_guard.setText(model.bootloader_guard_note)
        self.lbl_bl_guard.setVisible(bool(model.bootloader_guard_note))

        self.btn_quick_steamvr.setVisible(
            ((not model.has_lwu) or model.stock_needs_manual_setup) and (not busy)
        )
        self.btn_quick_prep_borealis.setVisible(
            bool(model.selected_device_key)
            and model.has_lwu
            and (not model.borealis_files_ready)
            and (not busy)
        )
        self.btn_quick_prep_stock.setVisible(
            bool(model.selected_device_key)
            and model.has_lwu
            and model.stock_allowed_by_bootloader_guard
            and (not model.stock_files_ready)
            and model.stock_can_auto_download
            and (not busy)
        )
        self.btn_quick_manual_stock.setVisible(
            bool(model.selected_device_key)
            and model.stock_needs_manual_setup
            and (not busy)
        )

        tone_map = {
            "safe": "DockHintSafe",
            "info": "DockHintInfo",
            "warn": "DockHintWarn",
            "muted": "DockHintMuted",
        }
        set_widget_style_id(self.lbl_readiness, tone_map.get(model.readiness_tone, "DockHintMuted"))
        self.lbl_readiness.setText(model.readiness_summary)

        self.btn_swap_borealis.setText(model.borealis_button_text)
        self.btn_swap_borealis.setEnabled((not busy) and model.borealis_enabled)

        self.btn_swap_stock.setText(model.stock_button_text)
        self.btn_swap_stock.setEnabled((not busy) and model.stock_enabled)
        if model.bootloader_guard_note and not model.stock_allowed_by_bootloader_guard:
            self.btn_swap_stock.setToolTip(model.bootloader_guard_note)
        elif model.stock_needs_manual_setup:
            self.btn_swap_stock.setToolTip(
                "로컬 SteamVR에서 이 기종의 순정 펌웨어(.fw)를 찾지 못했습니다. "
                "SteamVR 폴더를 지정하거나 '순정 .fw 직접 지정'을 통해 수동으로 선택해 주세요."
            )
        else:
            self.btn_swap_stock.setToolTip("")
