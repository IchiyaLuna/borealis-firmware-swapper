"""Main 3-tab dashboard window for Borealis Battery Monitor."""

from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from battery_monitor import __version__
from battery_monitor.analytics import compute_peer_comparison
from battery_monitor.config import (
    APP_DISPLAY_NAME,
    AppPaths,
    MonitorSettings,
    save_settings,
)
from battery_monitor.gui.charts import (
    SERIES_PALETTE,
    BatteryLineChart,
    ChartSeries,
    PeerComparisonChart,
)
from battery_monitor.gui.widgets import LiveDeviceCard
from battery_monitor.monitor_engine import (
    MODE_IDLE,
    MODE_PAUSED_SWAPPER,
    MODE_WIRED_CHARGE,
    MODE_WIRELESS_OPENVR,
    EngineSnapshot,
)
from battery_monitor.process_guard import (
    is_windows_autostart_enabled,
    open_local_folder,
    set_windows_autostart,
)
from battery_monitor.storage import BatteryStorage, DeviceHealthSummary, SessionRecord

_CONFIDENCE_LABELS: dict[str, str] = {
    "high": "신뢰도 높음",
    "medium": "신뢰도 보통",
    "low": "신뢰도 낮음",
    "incomplete": "구간 부족",
}


class _DeviceEditDialog(QDialog):
    def __init__(
        self,
        serial: str,
        current_alias: str,
        current_design_mah: float | None,
        default_design_mah: float | None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"기기 정보 편집 — {serial}")
        self.setMinimumWidth(360)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setSpacing(10)

        self.edit_alias = QLineEdit(current_alias)
        self.edit_alias.setPlaceholderText("예: 허리 트래커, 왼발, 왼손 인덱컨")
        form.addRow("기기 별명:", self.edit_alias)

        self.spin_design = QDoubleSpinBox()
        self.spin_design.setRange(0.0, 20000.0)
        self.spin_design.setDecimals(0)
        self.spin_design.setSuffix(" mAh")
        self.spin_design.setSpecialValueText(
            f"기본값 사용 ({default_design_mah:.0f} mAh)" if default_design_mah else "미지정"
        )
        self.spin_design.setValue(current_design_mah or 0.0)
        form.addRow("설계 용량 (0=기본):", self.spin_design)

        hint = QLabel("설계 용량은 유선 Borealis 충전 적산 시 건강도(SoH %) · 웨어율 계산에 사용됩니다.")
        hint.setObjectName("MutedText")
        hint.setWordWrap(True)

        layout.addLayout(form)
        layout.addWidget(hint)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self) -> tuple[str, float | None]:
        alias = self.edit_alias.text().strip()
        val = self.spin_design.value()
        return alias, (val if val > 0 else None)


class MainWindow(QMainWindow):
    settings_changed = Signal(object)  # MonitorSettings
    refresh_requested = Signal()

    def __init__(
        self,
        paths: AppPaths,
        storage: BatteryStorage,
        settings: MonitorSettings,
    ) -> None:
        super().__init__()
        self.paths = paths
        self.storage = storage
        self.settings = settings
        self._force_quit = False
        self._last_snapshot: EngineSnapshot | None = None
        self._selected_live_serial: str | None = None
        self._health_summaries: list[DeviceHealthSummary] = []
        self._current_sessions: list[SessionRecord] = []
        self._last_health_refresh_ts: float = 0.0

        self.setWindowTitle(f"{APP_DISPLAY_NAME} v{__version__}")
        self.resize(1020, 720)
        self.setMinimumSize(820, 580)

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        root.addWidget(self._build_top_bar())

        body = QVBoxLayout()
        body.setContentsMargins(16, 12, 16, 14)
        body.setSpacing(12)
        root.addLayout(body, 1)

        body.addWidget(self._build_mode_banner())

        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_live_tab())
        self.stack.addWidget(self._build_health_tab())
        self.stack.addWidget(self._build_settings_tab())
        body.addWidget(self.stack, 1)

        self._switch_tab(0)
        self.refresh_health_tab()

    # ------------------------------------------------------------------
    # Top Bar & Mode Banner
    # ------------------------------------------------------------------
    def _build_top_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("TopBar")
        hl = QHBoxLayout(bar)
        hl.setContentsMargins(18, 12, 18, 12)
        hl.setSpacing(14)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        lbl_title = QLabel(APP_DISPLAY_NAME)
        lbl_title.setObjectName("AppTitle")
        lbl_ver = QLabel(f"v{__version__}")
        lbl_ver.setObjectName("VersionBadge")
        title_row.addWidget(lbl_title)
        title_row.addWidget(lbl_ver)
        title_row.addStretch(1)
        title_col.addLayout(title_row)

        lbl_sub = QLabel("SteamVR 무선 배터리 모니터링 · Borealis 유선 충전 웨어율 적산")
        lbl_sub.setObjectName("AppSubtitle")
        title_col.addWidget(lbl_sub)
        hl.addLayout(title_col, 1)

        nav_frame = QFrame()
        nav_frame.setObjectName("NavSegmentFrame")
        nav_l = QHBoxLayout(nav_frame)
        nav_l.setContentsMargins(4, 4, 4, 4)
        nav_l.setSpacing(4)

        self._nav_buttons: list[QPushButton] = []
        for idx, label in enumerate(("실시간 모니터링", "건강도 · 사이클", "설정")):
            btn = QPushButton(label)
            btn.setObjectName("NavTab")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, i=idx: self._switch_tab(i))
            nav_l.addWidget(btn)
            self._nav_buttons.append(btn)

        hl.addWidget(nav_frame, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return bar

    def _build_mode_banner(self) -> QFrame:
        self.mode_banner = QFrame()
        self.mode_banner.setObjectName("BannerIdle")
        hl = QHBoxLayout(self.mode_banner)
        hl.setContentsMargins(14, 10, 14, 10)
        hl.setSpacing(12)

        col = QVBoxLayout()
        col.setSpacing(2)
        self.lbl_mode_title = QLabel("초기화 중...")
        self.lbl_mode_title.setObjectName("BannerTitle")
        self.lbl_mode_detail = QLabel("SteamVR 및 USB 연결 상태를 확인하고 있습니다.")
        self.lbl_mode_detail.setObjectName("BannerDetail")
        self.lbl_mode_detail.setWordWrap(True)
        col.addWidget(self.lbl_mode_title)
        col.addWidget(self.lbl_mode_detail)
        hl.addLayout(col, 1)

        self.lbl_last_tick = QLabel("")
        self.lbl_last_tick.setObjectName("MutedText")
        hl.addWidget(self.lbl_last_tick, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return self.mode_banner

    def _switch_tab(self, index: int) -> None:
        self.stack.setCurrentIndex(index)
        for i, btn in enumerate(self._nav_buttons):
            btn.setObjectName("NavTabActive" if i == index else "NavTab")
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        if index == 1:
            self.refresh_health_tab()

    # ------------------------------------------------------------------
    # Tab 1: Live Monitoring
    # ------------------------------------------------------------------
    def _build_live_tab(self) -> QWidget:
        page = QWidget()
        vl = QVBoxLayout(page)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(12)

        header = QHBoxLayout()
        lbl = QLabel("현재 연결된 기기")
        lbl.setObjectName("SectionTitle")
        header.addWidget(lbl)
        header.addStretch(1)

        self.btn_show_all_series = QPushButton("전체 기기 그래프 보기")
        self.btn_show_all_series.setVisible(False)
        self.btn_show_all_series.clicked.connect(self._clear_live_selection)
        header.addWidget(self.btn_show_all_series)

        btn_now = QPushButton("지금 갱신")
        btn_now.clicked.connect(self.refresh_requested.emit)
        header.addWidget(btn_now)
        vl.addLayout(header)

        # Scrollable cards area
        self.live_scroll = QScrollArea()
        self.live_scroll.setWidgetResizable(True)
        self.live_cards_container = QWidget()
        self.live_cards_grid = QGridLayout(self.live_cards_container)
        self.live_cards_grid.setContentsMargins(0, 0, 0, 0)
        self.live_cards_grid.setSpacing(10)
        self.live_scroll.setWidget(self.live_cards_container)
        vl.addWidget(self.live_scroll, 3)

        # Live chart
        self.live_chart = BatteryLineChart()
        self.live_chart.setMinimumHeight(220)
        vl.addWidget(self.live_chart, 2)
        return page

    def _clear_live_selection(self) -> None:
        self._selected_live_serial = None
        if self._last_snapshot is not None:
            self._render_live_tab(self._last_snapshot)

    def _on_live_card_clicked(self, serial: str) -> None:
        if self._selected_live_serial == serial:
            self._selected_live_serial = None
        else:
            self._selected_live_serial = serial
        if self._last_snapshot is not None:
            self._render_live_tab(self._last_snapshot)

    def _render_live_tab(self, snap: EngineSnapshot) -> None:
        # Clear existing card widgets
        while self.live_cards_grid.count():
            item = self.live_cards_grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        serials = {d.serial for d in snap.devices}
        if self._selected_live_serial not in serials:
            self._selected_live_serial = None
        self.btn_show_all_series.setVisible(self._selected_live_serial is not None)

        if not snap.devices:
            empty = QFrame()
            empty.setObjectName("EmptyStateCard")
            el = QVBoxLayout(empty)
            el.setContentsMargins(24, 28, 24, 28)
            el.setSpacing(8)
            t = QLabel("현재 모니터링 중인 기기가 없습니다")
            t.setObjectName("SectionTitle")
            t.setAlignment(Qt.AlignmentFlag.AlignCenter)
            d = QLabel(
                "• SteamVR을 실행하면 무선 연결된 트래커 · 인덱컨 · HMD의 배터리를 자동으로 추적합니다.\n"
                "• SteamVR 종료 후 Borealis 기기를 PC USB에 연결해 충전하면 실전류(mA)를 적산해 웨어율을 추정합니다.\n"
                "• Borealis Firmware Swapper 실행 중에는 충돌 방지를 위해 USB HID 폴링을 자동 일시정지합니다."
            )
            d.setObjectName("MutedText")
            d.setAlignment(Qt.AlignmentFlag.AlignCenter)
            d.setWordWrap(True)
            el.addWidget(t)
            el.addWidget(d)
            self.live_cards_grid.addWidget(empty, 0, 0, 1, 2)
            self.live_chart.set_data(
                [],
                title="실시간 배터리 추이",
                empty_text="기기가 연결되면 실시간 방전/충전 곡선이 여기에 표시됩니다.",
            )
            return

        cols = 2
        for idx, dev in enumerate(snap.devices):
            card = LiveDeviceCard(dev, selected=(dev.serial == self._selected_live_serial))
            card.clicked.connect(self._on_live_card_clicked)
            self.live_cards_grid.addWidget(card, idx // cols, idx % cols)
        self.live_cards_grid.setRowStretch((len(snap.devices) + cols - 1) // cols, 1)

        chart_devices = (
            [d for d in snap.devices if d.serial == self._selected_live_serial]
            if self._selected_live_serial
            else list(snap.devices)
        )
        series = [
            ChartSeries(
                label=d.display_name,
                points=d.recent_points,
                color=SERIES_PALETTE[i % len(SERIES_PALETTE)],
            )
            for i, d in enumerate(chart_devices)
            if d.recent_points
        ]
        if snap.mode == MODE_WIRED_CHARGE:
            title = "실시간 유선 충전 곡선 (Borealis 전류 적산)"
            sub = "클릭한 기기만 필터링 가능"
        else:
            title = "실시간 무선 방전 곡선 (SteamVR OpenVR)"
            sub = "카드를 클릭해 개별 기기 집중 보기"
        self.live_chart.set_data(series, title=title, subtitle=sub)

    # ------------------------------------------------------------------
    # Tab 2: Health, Cycles & History
    # ------------------------------------------------------------------
    def _build_health_tab(self) -> QWidget:
        page = QWidget()
        vl = QVBoxLayout(page)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(10)

        top = QHBoxLayout()
        lbl = QLabel("기기별 누적 건강도 · 소프트웨어 사이클")
        lbl.setObjectName("SectionTitle")
        top.addWidget(lbl)
        top.addStretch(1)

        self.btn_edit_dev = QPushButton("별명 · 설계용량 편집")
        self.btn_edit_dev.clicked.connect(self._edit_selected_device)
        top.addWidget(self.btn_edit_dev)

        btn_export = QPushButton("세션 CSV 내보내기")
        btn_export.clicked.connect(self._export_sessions_csv)
        top.addWidget(btn_export)

        btn_refresh = QPushButton("새로고침")
        btn_refresh.clicked.connect(self.refresh_health_tab)
        top.addWidget(btn_refresh)
        vl.addLayout(top)

        self.health_table = QTableWidget(0, 8)
        self.health_table.setHorizontalHeaderLabels(
            [
                "기기명",
                "시리얼",
                "추정 건강도 (웨어율)",
                "추정 만충 / 설계",
                "SW 사이클",
                "평균 방전 속도",
                "조기 꺼짐",
                "마지막 확인",
            ]
        )
        self.health_table.setAlternatingRowColors(True)
        self.health_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.health_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.health_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.health_table.verticalHeader().setVisible(False)
        hdr = self.health_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, 8):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.health_table.itemSelectionChanged.connect(self._on_health_device_selected)
        vl.addWidget(self.health_table, 2)

        # Bottom splitter: Left = Peer Comparison, Right = Sessions + Historical Chart
        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.peer_chart = PeerComparisonChart()
        splitter.addWidget(self.peer_chart)

        hist_panel = QFrame()
        hist_panel.setObjectName("PanelCard")
        hl = QVBoxLayout(hist_panel)
        hl.setContentsMargins(10, 10, 10, 10)
        hl.setSpacing(8)

        hist_top = QHBoxLayout()
        self.lbl_hist_title = QLabel("선택 기기 최근 세션")
        self.lbl_hist_title.setObjectName("SectionTitle")
        hist_top.addWidget(self.lbl_hist_title)
        hist_top.addStretch(1)
        self.btn_export_samples = QPushButton("선택 세션 샘플 CSV")
        self.btn_export_samples.setEnabled(False)
        self.btn_export_samples.clicked.connect(self._export_selected_session_samples)
        hist_top.addWidget(self.btn_export_samples)
        hl.addLayout(hist_top)

        inner_split = QSplitter(Qt.Orientation.Horizontal)
        self.session_list = QListWidget()
        self.session_list.setMinimumWidth(210)
        self.session_list.currentRowChanged.connect(self._on_session_selected)
        inner_split.addWidget(self.session_list)

        self.history_chart = BatteryLineChart()
        self.history_chart.setMinimumHeight(170)
        inner_split.addWidget(self.history_chart)
        inner_split.setStretchFactor(0, 2)
        inner_split.setStretchFactor(1, 3)

        hl.addWidget(inner_split, 1)
        splitter.addWidget(hist_panel)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)

        vl.addWidget(splitter, 3)
        return page

    def refresh_health_tab(self) -> None:
        self._last_health_refresh_ts = time.time()
        selected_serial = self._selected_health_serial()
        self._health_summaries = self.storage.list_all_device_summaries()

        self.health_table.blockSignals(True)
        self.health_table.setRowCount(len(self._health_summaries))
        restore_row = 0
        for row_idx, s in enumerate(self._health_summaries):
            dev = s.device
            if dev.serial == selected_serial:
                restore_row = row_idx

            if s.best_wired_soh_pct is not None:
                wear = max(0.0, 100.0 - s.best_wired_soh_pct)
                conf = _CONFIDENCE_LABELS.get(s.best_wired_confidence, s.best_wired_confidence)
                soh_txt = f"{s.best_wired_soh_pct:.1f}% (웨어 {wear:.1f}% · {conf})"
            else:
                soh_txt = "유선 측정 전"

            design = dev.effective_design_capacity_mah
            if s.best_wired_fcc_mah is not None and design:
                cap_txt = f"{s.best_wired_fcc_mah:.0f} / {design:.0f} mAh"
            elif s.best_wired_fcc_mah is not None:
                cap_txt = f"{s.best_wired_fcc_mah:.0f} mAh"
            elif design:
                cap_txt = f"- / {design:.0f} mAh"
            else:
                cap_txt = "-"

            rate_txt = (
                f"{s.avg_discharge_rate_pct_per_hr:.1f}%/h ({s.wireless_session_count}회)"
                if s.avg_discharge_rate_pct_per_hr is not None
                else "-"
            )
            drop_txt = f"{dev.early_drop_count}회" if dev.early_drop_count > 0 else "0"
            seen_txt = (
                time.strftime("%m-%d %H:%M", time.localtime(dev.last_seen_ts))
                if dev.last_seen_ts > 0
                else "-"
            )

            cells = [
                dev.display_name,
                dev.serial,
                soh_txt,
                cap_txt,
                f"{dev.software_cycles:.2f}",
                rate_txt,
                drop_txt,
                seen_txt,
            ]
            for col_idx, val in enumerate(cells):
                item = QTableWidgetItem(val)
                if col_idx in (4, 5, 6, 7):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.health_table.setItem(row_idx, col_idx, item)
        self.health_table.blockSignals(False)

        # Peer comparison chart
        peer_inputs = [
            (
                s.device.serial,
                s.device.board_type if s.device.board_type != "other" else (s.device.model_name or "other"),
                s.avg_discharge_rate_pct_per_hr,
            )
            for s in self._health_summaries
            if s.avg_discharge_rate_pct_per_hr is not None
        ]
        peer_map = compute_peer_comparison(peer_inputs)
        peer_display = [
            (s.device.display_name, peer_map[s.device.serial])
            for s in self._health_summaries
            if s.device.serial in peer_map
        ]
        self.peer_chart.set_entries(peer_display)

        if self._health_summaries:
            self.health_table.selectRow(restore_row)
            self._on_health_device_selected()
        else:
            self.session_list.clear()
            self._current_sessions = []
            self.btn_export_samples.setEnabled(False)
            self.history_chart.set_data([], title="세션 상세 그래프", empty_text="저장된 기기 기록이 없습니다.")

    def _selected_health_serial(self) -> str | None:
        row = self.health_table.currentRow()
        if 0 <= row < len(self._health_summaries):
            return self._health_summaries[row].device.serial
        return None

    def _on_health_device_selected(self) -> None:
        row = self.health_table.currentRow()
        if not (0 <= row < len(self._health_summaries)):
            return
        summary = self._health_summaries[row]
        dev = summary.device
        self.lbl_hist_title.setText(f"{dev.display_name} 최근 세션")
        self._current_sessions = self.storage.list_sessions(serial=dev.serial, limit=50)

        self.session_list.blockSignals(True)
        self.session_list.clear()
        for sess in self._current_sessions:
            dt_str = time.strftime("%m-%d %H:%M", time.localtime(sess.start_ts))
            if sess.mode == "wired_charge":
                mah = f"{sess.integrated_mah:.0f}mAh" if sess.integrated_mah is not None else "-"
                soh = f" · SoH {sess.estimated_soh_pct:.0f}%" if sess.estimated_soh_pct is not None else ""
                lbl = f"⚡ {dt_str} 유선 ({sess.start_pct or 0:.0f}%→{sess.end_pct or 0:.0f}%, {mah}{soh})"
            else:
                rate = (
                    f", {sess.discharge_rate_pct_per_hr:.1f}%/h"
                    if sess.discharge_rate_pct_per_hr is not None
                    else ""
                )
                drop = " ⚠조기꺼짐" if sess.early_drop else ""
                lbl = f"📡 {dt_str} 무선 ({sess.start_pct or 0:.0f}%→{sess.end_pct or 0:.0f}%{rate}){drop}"
            self.session_list.addItem(QListWidgetItem(lbl))
        self.session_list.blockSignals(False)

        if self._current_sessions:
            self.session_list.setCurrentRow(0)
            self._on_session_selected(0)
        else:
            self.btn_export_samples.setEnabled(False)
            self.history_chart.set_data([], title="세션 상세 그래프", empty_text="저장된 세션이 없습니다.")

    def _on_session_selected(self, row: int) -> None:
        if not (0 <= row < len(self._current_sessions)):
            self.btn_export_samples.setEnabled(False)
            return
        sess = self._current_sessions[row]
        self.btn_export_samples.setEnabled(True)
        samples = self.storage.get_session_samples(sess.id)
        pts = tuple((sm.ts, sm.battery_pct) for sm in samples if sm.battery_pct is not None)
        color = "#38bdf8" if sess.mode == "wired_charge" else "#34d399"
        mode_lbl = "유선 충전" if sess.mode == "wired_charge" else "무선 방전"
        dur_min = sess.duration_s / 60.0
        sub_parts = [f"약 {dur_min:.0f}분", f"샘플 {len(pts)}개"]
        if sess.integrated_mah is not None:
            sub_parts.append(f"적산 {sess.integrated_mah:.1f} mAh")
        if sess.estimated_fcc_mah is not None:
            sub_parts.append(f"추정 만충 {sess.estimated_fcc_mah:.0f} mAh")
        if sess.discharge_rate_pct_per_hr is not None:
            sub_parts.append(f"{sess.discharge_rate_pct_per_hr:.1f}%/h")
        self.history_chart.set_data(
            [ChartSeries(label=f"#{sess.id} {mode_lbl}", points=pts, color=color)] if pts else [],
            title=f"세션 #{sess.id} ({mode_lbl})",
            subtitle=" · ".join(sub_parts),
        )

    def _edit_selected_device(self) -> None:
        row = self.health_table.currentRow()
        if not (0 <= row < len(self._health_summaries)):
            QMessageBox.information(self, APP_DISPLAY_NAME, "편집할 기기를 표에서 먼저 선택해 주세요.")
            return
        dev = self._health_summaries[row].device
        default_mah = dev.effective_design_capacity_mah if dev.design_capacity_mah is None else None
        dlg = _DeviceEditDialog(
            dev.serial,
            dev.alias,
            dev.design_capacity_mah,
            default_mah,
            self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            alias, cap = dlg.values()
            self.storage.set_device_alias(dev.serial, alias)
            self.storage.set_device_design_capacity(dev.serial, cap)
            self.refresh_health_tab()

    def _export_sessions_csv(self) -> None:
        default_name = self.paths.exports_dir / f"battery_sessions_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        out_str, _ = QFileDialog.getSaveFileName(
            self,
            "세션 이력 CSV 내보내기",
            str(default_name),
            "CSV Files (*.csv)",
        )
        if not out_str:
            return
        count = self.storage.export_sessions_csv(Path(out_str))
        QMessageBox.information(self, APP_DISPLAY_NAME, f"세션 {count}건을 저장했습니다:\n{out_str}")

    def _export_selected_session_samples(self) -> None:
        row = self.session_list.currentRow()
        if not (0 <= row < len(self._current_sessions)):
            return
        sess = self._current_sessions[row]
        default_name = self.paths.exports_dir / f"session_{sess.id}_{sess.serial}.csv"
        out_str, _ = QFileDialog.getSaveFileName(
            self,
            "세션 샘플 CSV 내보내기",
            str(default_name),
            "CSV Files (*.csv)",
        )
        if not out_str:
            return
        count = self.storage.export_samples_csv(sess.id, Path(out_str))
        QMessageBox.information(self, APP_DISPLAY_NAME, f"샘플 {count}건을 저장했습니다:\n{out_str}")

    # ------------------------------------------------------------------
    # Tab 3: Settings
    # ------------------------------------------------------------------
    def _build_settings_tab(self) -> QWidget:
        page = QWidget()
        vl = QVBoxLayout(page)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(12)

        card = QFrame()
        card.setObjectName("PanelCard")
        form = QFormLayout(card)
        form.setContentsMargins(18, 16, 18, 16)
        form.setSpacing(12)

        self.spin_wireless_poll = QDoubleSpinBox()
        self.spin_wireless_poll.setRange(2.0, 60.0)
        self.spin_wireless_poll.setDecimals(1)
        self.spin_wireless_poll.setSuffix(" 초")
        self.spin_wireless_poll.setValue(self.settings.wireless_poll_interval_s)
        form.addRow("무선 OpenVR 폴링 주기:", self.spin_wireless_poll)

        self.spin_wired_poll = QDoubleSpinBox()
        self.spin_wired_poll.setRange(1.5, 30.0)
        self.spin_wired_poll.setDecimals(1)
        self.spin_wired_poll.setSuffix(" 초")
        self.spin_wired_poll.setValue(self.settings.wired_poll_interval_s)
        form.addRow("유선 Borealis HID 폴링 주기:", self.spin_wired_poll)

        self.spin_warn_pct = QSpinBox()
        self.spin_warn_pct.setRange(5, 50)
        self.spin_warn_pct.setSuffix(" %")
        self.spin_warn_pct.setValue(self.settings.low_battery_warn_pct)
        form.addRow("저배터리 주의 알림 기준:", self.spin_warn_pct)

        self.spin_crit_pct = QSpinBox()
        self.spin_crit_pct.setRange(3, 30)
        self.spin_crit_pct.setSuffix(" %")
        self.spin_crit_pct.setValue(self.settings.low_battery_crit_pct)
        form.addRow("저배터리 위험 알림 기준:", self.spin_crit_pct)

        self.spin_early_pct = QSpinBox()
        self.spin_early_pct.setRange(5, 40)
        self.spin_early_pct.setSuffix(" % 이상에서 급단절 시")
        self.spin_early_pct.setValue(self.settings.early_drop_threshold_pct)
        form.addRow("조기 꺼짐 감지 기준:", self.spin_early_pct)

        self.spin_min_delta = QDoubleSpinBox()
        self.spin_min_delta.setRange(10.0, 80.0)
        self.spin_min_delta.setDecimals(0)
        self.spin_min_delta.setSuffix(" % 이상 충전 시")
        self.spin_min_delta.setValue(self.settings.min_charge_delta_pct_for_wear)
        form.addRow("유선 웨어율 추정 최소 구간:", self.spin_min_delta)

        self.chk_notifications = QCheckBox("Windows 트레이 알림 활성화 (저배터리 · 조기 꺼짐 · 충전 완료)")
        self.chk_notifications.setChecked(self.settings.enable_notifications)
        form.addRow("", self.chk_notifications)

        self.chk_wired = QCheckBox("SteamVR 종료 시 유선 Borealis USB 충전 전류 적산 자동 수행")
        self.chk_wired.setChecked(self.settings.enable_wired_hid_charging)
        form.addRow("", self.chk_wired)

        self.chk_tray_close = QCheckBox("창 닫기(×) 시 앱 종료 대신 시스템 트레이로 최소화")
        self.chk_tray_close.setChecked(self.settings.minimize_to_tray_on_close)
        form.addRow("", self.chk_tray_close)

        self.chk_autostart = QCheckBox("Windows 로그인 시 트레이로 자동 실행")
        self.chk_autostart.setChecked(
            is_windows_autostart_enabled() or self.settings.autostart_windows
        )
        form.addRow("", self.chk_autostart)

        vl.addWidget(card)

        # Data folder & save row
        footer = QHBoxLayout()
        lbl_dir = QLabel(f"데이터 폴더: {self.paths.root}")
        lbl_dir.setObjectName("MutedText")
        lbl_dir.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        footer.addWidget(lbl_dir, 1)

        btn_open_dir = QPushButton("데이터 폴더 열기")
        btn_open_dir.clicked.connect(lambda: open_local_folder(self.paths.root))
        footer.addWidget(btn_open_dir)

        btn_save = QPushButton("설정 저장")
        btn_save.setObjectName("PrimaryButton")
        btn_save.clicked.connect(self._save_settings_clicked)
        footer.addWidget(btn_save)
        vl.addLayout(footer)
        vl.addStretch(1)
        return page

    def _save_settings_clicked(self) -> None:
        new_settings = MonitorSettings(
            wireless_poll_interval_s=self.spin_wireless_poll.value(),
            wired_poll_interval_s=self.spin_wired_poll.value(),
            idle_poll_interval_s=self.settings.idle_poll_interval_s,
            low_battery_warn_pct=self.spin_warn_pct.value(),
            low_battery_crit_pct=self.spin_crit_pct.value(),
            enable_notifications=self.chk_notifications.isChecked(),
            enable_wired_hid_charging=self.chk_wired.isChecked(),
            minimize_to_tray_on_close=self.chk_tray_close.isChecked(),
            start_minimized=self.settings.start_minimized,
            autostart_windows=self.chk_autostart.isChecked(),
            early_drop_threshold_pct=self.spin_early_pct.value(),
            early_drop_confirm_s=self.settings.early_drop_confirm_s,
            min_charge_delta_pct_for_wear=self.spin_min_delta.value(),
        ).clamped()

        # Apply Windows autostart registry change if toggled
        if new_settings.autostart_windows != self.settings.autostart_windows:
            ok, err = set_windows_autostart(new_settings.autostart_windows)
            if not ok and err:
                QMessageBox.warning(self, APP_DISPLAY_NAME, f"자동 실행 설정 안내:\n{err}")

        self.settings = new_settings
        save_settings(self.paths.settings_path, new_settings)
        self.settings_changed.emit(new_settings)
        QMessageBox.information(self, APP_DISPLAY_NAME, "설정을 저장했습니다.")

    # ------------------------------------------------------------------
    # Engine Snapshot Updates & Window Lifecycle
    # ------------------------------------------------------------------
    def apply_snapshot(self, snap: EngineSnapshot) -> None:
        self._last_snapshot = snap

        banner_map = {
            MODE_WIRELESS_OPENVR: "BannerWireless",
            MODE_WIRED_CHARGE: "BannerWired",
            MODE_PAUSED_SWAPPER: "BannerPaused",
            MODE_IDLE: "BannerIdle",
        }
        target_name = banner_map.get(snap.mode, "BannerIdle")
        if self.mode_banner.objectName() != target_name:
            self.mode_banner.setObjectName(target_name)
            self.mode_banner.style().unpolish(self.mode_banner)
            self.mode_banner.style().polish(self.mode_banner)

        self.lbl_mode_title.setText(snap.status_title)
        self.lbl_mode_detail.setText(snap.status_detail)
        self.lbl_last_tick.setText(f"갱신 {time.strftime('%H:%M:%S', time.localtime(snap.ts))}")

        self._render_live_tab(snap)

        # Periodically refresh health tab if currently visible (every 15s)
        if self.stack.currentIndex() == 1 and (snap.ts - self._last_health_refresh_ts) >= 15.0:
            self.refresh_health_tab()

    def request_force_quit(self) -> None:
        self._force_quit = True
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if not self._force_quit and self.settings.minimize_to_tray_on_close:
            event.ignore()
            self.hide()
            return
        super().closeEvent(event)
