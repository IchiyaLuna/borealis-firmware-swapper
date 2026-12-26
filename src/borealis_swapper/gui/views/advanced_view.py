"""Advanced / Diagnostics / File Management view preserving 100% of v1.1.0 engineering tools."""

from __future__ import annotations

import sys
import time
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from borealis_swapper.config import BOREALIS_BRANCH, STOCK_DUMP_SPECS
from borealis_swapper.core.device_db import POC_PROFILES, format_fpga_version
from borealis_swapper.core.fw_format import TARGET_APPLICATION, TARGET_ICE40
from borealis_swapper.core.github_sync import UpstreamUpdateStatus, format_iso_date_short
from borealis_swapper.core.state_store import StateStore
from borealis_swapper.core.steamvr_locator import SteamVrInstallation, StockFirmwareSelection
from borealis_swapper.gui.viewmodels import ScannedDeviceEntry
from borealis_swapper.gui.widgets.status_badges import StatusPill, set_widget_style_id


class AdvancedView(QWidget):
    """Secondary engineering workspace for HWID/CRC-32, Git sync/rebuild, SteamVR/.fw paths & logs."""

    manual_backup_requested = Signal()
    view_changelog_requested = Signal()
    sync_build_requested = Signal(bool)  # force_rebuild
    pick_steamvr_requested = Signal()
    download_stock_requested = Signal(str)  # board_type
    pick_stock_fw_requested = Signal(str, int)  # board_type, target
    open_data_folder_requested = Signal()
    clear_logs_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._busy = False
        self._can_backup = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)

        scroll = QScrollArea()
        scroll.setObjectName("BodyScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        container = QWidget()
        container.setObjectName("BodyContainer")
        clay = QVBoxLayout(container)
        clay.setContentsMargins(0, 0, 4, 0)
        clay.setSpacing(12)

        top_cols = QHBoxLayout()
        top_cols.setSpacing(12)

        # === LEFT: Selected Device Deep Inspection + Manual Backup ===
        left = QVBoxLayout()
        left.setSpacing(12)

        grp_diag = QGroupBox("선택 기기 심층 진단 (HWID · CRC-32 · 텔레메트리)")
        diag_lay = QVBoxLayout(grp_diag)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self.lbl_device = QLabel("-")
        self.lbl_device.setWordWrap(True)
        self.lbl_serial = QLabel("-")
        self.lbl_verdict = QLabel("-")
        self.lbl_verdict.setObjectName("VerdictLabel")
        self.lbl_verdict.setWordWrap(True)
        self.lbl_app_info = QLabel("-")
        self.lbl_app_info.setWordWrap(True)
        self.lbl_ice_info = QLabel("-")
        self.lbl_ice_info.setWordWrap(True)
        self.lbl_radio_info = QLabel("-")
        self.lbl_radio_info.setWordWrap(True)
        self.lbl_telemetry = QLabel("-")
        self.lbl_telemetry.setWordWrap(True)

        form.addRow("인식된 기종:", self.lbl_device)
        form.addRow("시리얼 / HWID:", self.lbl_serial)
        form.addRow("현재 판정:", self.lbl_verdict)
        form.addRow("Application:", self.lbl_app_info)
        form.addRow("iCE40 FPGA:", self.lbl_ice_info)
        form.addRow("Radio (nRF52):", self.lbl_radio_info)
        form.addRow("절전 / 배터리:", self.lbl_telemetry)
        diag_lay.addLayout(form)

        bak_row = QHBoxLayout()
        self.btn_backup = QPushButton("캘리브레이션(stored_conf) 수동 백업")
        self.btn_backup.setEnabled(False)
        self.btn_backup.clicked.connect(self.manual_backup_requested.emit)
        self.btn_open_data = QPushButton("데이터 폴더 열기")
        self.btn_open_data.setObjectName("GhostButton")
        self.btn_open_data.clicked.connect(self.open_data_folder_requested.emit)
        bak_row.addWidget(self.btn_backup)
        bak_row.addStretch(1)
        bak_row.addWidget(self.btn_open_data)
        diag_lay.addLayout(bak_row)
        left.addWidget(grp_diag)

        # === LEFT BOTTOM: SteamVR Path & Stock Firmware Overrides ===
        grp_stock = QGroupBox("SteamVR 경로 & 순정 펌웨어 관리 (롤백용)")
        stock_lay = QVBoxLayout(grp_stock)
        stock_lay.setSpacing(8)

        svr_row = QHBoxLayout()
        self.edit_steamvr = QLineEdit()
        self.edit_steamvr.setReadOnly(True)
        self.edit_steamvr.setPlaceholderText("SteamVR 설치 폴더 자동 탐색...")
        self.btn_pick_svr = QPushButton("SteamVR 지정")
        self.btn_pick_svr.clicked.connect(self.pick_steamvr_requested.emit)
        svr_row.addWidget(self.edit_steamvr, 1)
        svr_row.addWidget(self.btn_pick_svr)
        stock_lay.addLayout(svr_row)

        board_row = QHBoxLayout()
        board_row.addWidget(QLabel("대상 보드:"))
        self.combo_board = QComboBox()
        for p in POC_PROFILES:
            self.combo_board.addItem(f"{p.display_name} ({p.board_type})", p.board_type)
        board_row.addWidget(self.combo_board, 1)
        stock_lay.addLayout(board_row)

        self.lbl_stock_app = QLabel("순정 App (.fw): 미확인")
        self.lbl_stock_app.setWordWrap(True)
        self.lbl_stock_ice = QLabel("순정 iCE40 (.fw): 미확인")
        self.lbl_stock_ice.setWordWrap(True)
        stock_lay.addWidget(self.lbl_stock_app)
        stock_lay.addWidget(self.lbl_stock_ice)

        self.btn_download_stock = QPushButton("순정 펌웨어 다운로드 (Nyabsi 덤프)")
        self.btn_download_stock.clicked.connect(
            lambda: self.download_stock_requested.emit(self.selected_board_type())
        )
        stock_lay.addWidget(self.btn_download_stock)

        pick_row = QHBoxLayout()
        self.btn_pick_app = QPushButton("순정 App .fw 선택")
        self.btn_pick_app.clicked.connect(
            lambda: self.pick_stock_fw_requested.emit(self.selected_board_type(), TARGET_APPLICATION)
        )
        self.btn_pick_ice = QPushButton("순정 iCE40 .fw 선택")
        self.btn_pick_ice.clicked.connect(
            lambda: self.pick_stock_fw_requested.emit(self.selected_board_type(), TARGET_ICE40)
        )
        pick_row.addWidget(self.btn_pick_app)
        pick_row.addWidget(self.btn_pick_ice)
        stock_lay.addLayout(pick_row)
        left.addWidget(grp_stock)
        left.addStretch(1)

        top_cols.addLayout(left, 1)

        # === RIGHT: Borealis Upstream Tracking & Native Build ===
        right = QVBoxLayout()
        right.setSpacing(12)

        grp_build = QGroupBox("Borealis + Aurora 원본 추적 & 네이티브 빌드")
        build_lay = QVBoxLayout(grp_build)
        build_lay.setSpacing(8)

        up_row = QHBoxLayout()
        up_row.setSpacing(8)
        self.pill_upstream = StatusPill("원격 확인 대기 중", "muted")
        self.lbl_upstream_checked = QLabel("")
        self.lbl_upstream_checked.setObjectName("MutedText")
        self.btn_changelog = QPushButton("변경 내역")
        self.btn_changelog.setObjectName("GhostButton")
        self.btn_changelog.clicked.connect(self.view_changelog_requested.emit)
        up_row.addWidget(self.pill_upstream)
        up_row.addWidget(self.lbl_upstream_checked, 1)
        up_row.addWidget(self.btn_changelog)
        build_lay.addLayout(up_row)

        meta_panel = QFrame()
        meta_panel.setObjectName("MetaPanel")
        mlay = QVBoxLayout(meta_panel)
        mlay.setContentsMargins(10, 8, 10, 8)
        mlay.setSpacing(5)
        self.lbl_source = QLabel("로컬 Borealis: 미동기화")
        self.lbl_source.setWordWrap(True)
        self.lbl_remote_source = QLabel("GitHub master 최신: 미확인")
        self.lbl_remote_source.setWordWrap(True)
        self.lbl_aurora = QLabel("Aurora FPGA: 미다운로드")
        self.lbl_aurora.setWordWrap(True)
        self.lbl_builds = QLabel("로컬 빌드 산출물: 없음")
        self.lbl_builds.setWordWrap(True)
        mlay.addWidget(self.lbl_source)
        mlay.addWidget(self.lbl_remote_source)
        mlay.addWidget(self.lbl_aurora)
        mlay.addWidget(self.lbl_builds)
        build_lay.addWidget(meta_panel)

        build_btns = QHBoxLayout()
        self.btn_sync_build = QPushButton("GitHub 최신 Pull + Aurora + 빌드")
        self.btn_sync_build.setObjectName("PrimaryButton")
        self.btn_sync_build.clicked.connect(lambda: self.sync_build_requested.emit(False))
        self.btn_force_rebuild = QPushButton("강제 재빌드")
        self.btn_force_rebuild.setObjectName("GhostButton")
        self.btn_force_rebuild.setToolTip("동일 커밋 캐시가 있어도 네이티브 컴파일을 처음부터 다시 실행합니다.")
        self.btn_force_rebuild.clicked.connect(lambda: self.sync_build_requested.emit(True))
        build_btns.addWidget(self.btn_sync_build, 1)
        build_btns.addWidget(self.btn_force_rebuild)
        build_lay.addLayout(build_btns)
        right.addWidget(grp_build)

        # === RIGHT BOTTOM: Full Engineering Log Console ===
        grp_log = QGroupBox("상세 실행 로그 콘솔")
        grp_log.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        log_lay = QVBoxLayout(grp_log)
        log_lay.setSpacing(6)

        log_bar = QHBoxLayout()
        lbl_log_hint = QLabel("HID 진단 · GitHub 동기화 · 빌드 · 플래싱 전체 로그")
        lbl_log_hint.setObjectName("MutedText")
        self.btn_copy_log = QPushButton("로그 복사")
        self.btn_copy_log.setObjectName("GhostButton")
        self.btn_copy_log.clicked.connect(self._copy_logs)
        self.btn_clear_log = QPushButton("로그 지우기")
        self.btn_clear_log.setObjectName("GhostButton")
        self.btn_clear_log.clicked.connect(self.clear_logs_requested.emit)
        log_bar.addWidget(lbl_log_hint, 1)
        log_bar.addWidget(self.btn_copy_log)
        log_bar.addWidget(self.btn_clear_log)
        log_lay.addLayout(log_bar)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(3000)
        self.log_view.setMinimumHeight(210)
        mono = QFont("Consolas" if sys.platform.startswith("win") else "Monospace", 8.8)
        self.log_view.setFont(mono)
        log_lay.addWidget(self.log_view, 1)
        right.addWidget(grp_log, 1)

        top_cols.addLayout(right, 1)
        clay.addLayout(top_cols, 1)

        scroll.setWidget(container)
        outer.addWidget(scroll, 1)

    def selected_board_type(self) -> str:
        return str(self.combo_board.currentData())

    def set_selected_board_type(self, board_type: str) -> None:
        idx = self.combo_board.findData(board_type)
        if idx >= 0:
            self.combo_board.setCurrentIndex(idx)

    def append_log(self, line: str) -> None:
        self.log_view.appendPlainText(line)

    def clear_logs(self) -> None:
        self.log_view.clear()

    def _copy_logs(self) -> None:
        QApplication.clipboard().setText(self.log_view.toPlainText())

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        for w in (
            self.btn_open_data,
            self.btn_changelog,
            self.btn_sync_build,
            self.btn_force_rebuild,
            self.btn_pick_svr,
            self.btn_pick_app,
            self.btn_pick_ice,
            self.combo_board,
            self.edit_steamvr,
        ):
            w.setEnabled(not busy)
        self.btn_download_stock.setEnabled(
            (not busy) and (self.selected_board_type() in STOCK_DUMP_SPECS)
        )
        self.btn_backup.setEnabled((not busy) and self._can_backup)

    def update_device_diagnostics(
        self,
        entry: ScannedDeviceEntry | None,
        *,
        store: StateStore,
        upstream: UpstreamUpdateStatus | None,
        can_manual_backup: bool,
    ) -> None:
        self._can_backup = can_manual_backup
        self.btn_backup.setEnabled((not self._busy) and can_manual_backup)

        if entry is None:
            self._clear_diagnostics("홈 화면에서 기기를 선택하면 심층 진단 정보가 표시됩니다.")
            return
        if entry.is_bootloader:
            self._clear_diagnostics("Bootloader 모드 (28DE:2301 — 상세 콘솔 미지원)")
            self.lbl_device.setText(entry.display_name)
            self.lbl_serial.setText(f"{entry.serial}  (28DE:2301)")
            return

        snap = entry.snapshot
        verdict = entry.verdict
        if snap is None:
            self._clear_diagnostics(entry.inspect_error or entry.lock_reason or "-")
            self.lbl_device.setText(entry.display_name)
            self.lbl_serial.setText(entry.serial)
            return

        self.lbl_device.setText(f"{snap.friendly_name}  ({snap.identity.sensor_name})")
        self.lbl_serial.setText(f"{snap.serial}  /  HWID 0x{snap.identity.hwid:08X}")
        if snap.is_hmd or not snap.identity.is_poc_supported:
            self.lbl_verdict.setText(entry.lock_reason or "보호 잠금 (콘솔 조회 생략됨)")
            self.lbl_app_info.setText(f"FW 타임스탬프: {snap.version_report.fw_date_utc}")
            self.lbl_ice_info.setText(
                f"FPGA ver: {format_fpga_version(snap.version_report.fpga_version)} "
                f"(0x{snap.version_report.fpga_version:04X})"
            )
            self._set_radio("unknown", "콘솔 조회 생략됨 (비간섭 보호 스캔)")
            self.lbl_telemetry.setText("-")
            return

        if verdict is None:
            verdict = store.resolve_installed_status(snap)
        self.lbl_verdict.setText(verdict.summary)

        remote_sha = ""
        remote_short = ""
        if upstream is not None:
            remote_sha = upstream.remote_commit.sha
            remote_short = upstream.remote_commit.short_sha
        else:
            cached = store.get_upstream_check()
            remote_sha = str(cached.get("remote_sha") or "")
            remote_short = str(cached.get("remote_short_sha") or "")

        app_lines = [
            verdict.app_label,
            f"{verdict.app_hash_match}  (빌드: {snap.version_report.fw_date_utc})",
        ]
        if snap.is_borealis:
            bt = snap.identity.profile.board_type if snap.identity.profile else ""
            latest_local_b = store.latest_build(bt) if bt else None
            inst_sha = (verdict.installed_commit_sha or "").lower()
            if inst_sha and remote_sha:
                if inst_sha == remote_sha.lower():
                    app_lines.append("✓ GitHub master 최신 커밋과 일치")
                else:
                    app_lines.append(
                        f"⬆️ 업데이트 가능: 기기 {verdict.installed_short_sha} → GitHub 최신 {remote_short}"
                    )
            elif inst_sha and latest_local_b and str(latest_local_b.get("commit_sha") or "").lower() != inst_sha:
                app_lines.append(f"⬆️ 로컬 최신 빌드({latest_local_b['short_sha']})로 업데이트 가능")
            elif not inst_sha and remote_short:
                app_lines.append(f"ℹ️ GitHub 최신 커밋: {remote_short} (로컬 빌드 후 비교 가능)")
        self.lbl_app_info.setText("\n".join(app_lines))
        live_fpga_ver = snap.console_info.fpga_version or snap.version_report.fpga_version
        fpga_ver_suffix = (
            f"  (FPGA {format_fpga_version(live_fpga_ver)} / 0x{live_fpga_ver:04X})"
            if live_fpga_ver
            else ""
        )
        self.lbl_ice_info.setText(f"{verdict.ice40_label}\n{verdict.ice40_hash_match}{fpga_ver_suffix}")

        radio_text = (
            f"{verdict.radio_label}\n{verdict.radio_detail}"
            if verdict.radio_detail
            else verdict.radio_label
        )
        self._set_radio(verdict.radio_kind, radio_text)

        tel_parts: list[str] = []
        if snap.beam_status:
            bs = snap.beam_status
            awake = (
                f"{bs.awake_sensors:.1f}/{bs.total_sensors} 센서 기상"
                if bs.awake_sensors is not None and bs.total_sensors
                else ""
            )
            tel_parts.append(f"Beam Scheduling: {bs.mode} ({bs.state}, {bs.motion}) {awake}".strip())
        if snap.battery and snap.battery.percent is not None:
            ma = f", {snap.battery.average_ma} mA" if snap.battery.average_ma is not None else ""
            mv = f", {snap.battery.voltage_mv} mV" if snap.battery.voltage_mv is not None else ""
            tel_parts.append(f"배터리: {snap.battery.percent}%{mv}{ma}")
        self.lbl_telemetry.setText("  |  ".join(tel_parts) if tel_parts else "-")

    def _clear_diagnostics(self, fallback_verdict: str) -> None:
        self.lbl_device.setText("-")
        self.lbl_serial.setText("-")
        self.lbl_verdict.setText(fallback_verdict)
        self.lbl_app_info.setText("-")
        self.lbl_ice_info.setText("-")
        self._set_radio("unknown", "-")
        self.lbl_telemetry.setText("-")

    def _set_radio(self, radio_kind: str, text: str) -> None:
        obj = (
            "RadioDoorman"
            if radio_kind == "doorman"
            else "RadioStock"
            if radio_kind == "stock"
            else "RadioUnknown"
        )
        set_widget_style_id(self.lbl_radio_info, obj)
        self.lbl_radio_info.setText(text)

    def update_steamvr_and_stock(
        self,
        *,
        steamvr: SteamVrInstallation | None,
        stock_cache: dict[str, StockFirmwareSelection],
        store: StateStore,
        stock_cache_dir: Path,
    ) -> None:
        if steamvr:
            lwu_ok = "OK" if steamvr.lwu_exe else "lwu 미발견"
            self.edit_steamvr.setText(f"{steamvr.steamvr_dir}  [{lwu_ok}]")
        else:
            self.edit_steamvr.setText("SteamVR 미발견 — 'SteamVR 지정'으로 폴더를 선택하세요")

        bt = self.selected_board_type()
        sel = stock_cache.get(bt)
        ov_app, ov_ice = store.get_stock_override(bt)
        has_remote_dump = bt in STOCK_DUMP_SPECS
        self.btn_download_stock.setEnabled((not self._busy) and has_remote_dump)
        if has_remote_dump:
            self.btn_download_stock.setText("순정 펌웨어 다운로드 (Nyabsi 덤프)")
            self.btn_download_stock.setToolTip(
                "Nyabsi/lighthouse_flash_dumps 고정 커밋에서 SHA-256 검증된 순정 App/iCE40 펌웨어를 받습니다."
            )
        else:
            self.btn_download_stock.setText("원격 덤프 미제공 (로컬 SteamVR 자동 탐색 / 수동 선택)")
            self.btn_download_stock.setToolTip(
                "VIVE Tracker 2.0 순정 App은 원격 덤프가 제공되지 않습니다. "
                "로컬 SteamVR 폴더를 지정하면 자동 탐색되며, 아래 버튼으로 .fw 파일을 직접 선택할 수도 있습니다."
            )

        def _origin_tag(path: Path, ov: str, *, is_v226_fallback: bool = False) -> str:
            try:
                rp = path.resolve()
            except OSError:
                rp = path
            if ov:
                try:
                    if rp == Path(ov).resolve():
                        return "[수동 지정] "
                except OSError:
                    pass
            if is_v226_fallback:
                return "[공용 CB132 v2.26 폴백] "
            try:
                if stock_cache_dir.resolve() in rp.parents:
                    return "[덤프 캐시] "
            except OSError:
                pass
            if steamvr is not None:
                try:
                    if steamvr.steamvr_dir.resolve() in rp.parents:
                        return "[SteamVR] "
                except OSError:
                    pass
            return ""

        if not sel:
            self.lbl_stock_app.setText("순정 App (.fw): 미확인")
            self.lbl_stock_ice.setText("순정 iCE40 (.fw): 미확인")
            return
        missing_hint = (
            "'순정 펌웨어 다운로드' 또는 수동 선택"
            if has_remote_dump
            else "SteamVR 폴더 지정 또는 아래 수동 선택"
        )
        if sel.app_fw and sel.app_fw.path:
            crc = f"0x{sel.app_fw.raw_crc32:08X}" if sel.app_fw.raw_crc32 is not None else "-"
            tag = _origin_tag(sel.app_fw.path, ov_app)
            self.lbl_stock_app.setText(
                f"순정 App: {tag}{sel.app_fw.path.name}  (CRC={crc}, SHA256={sel.app_fw.file_sha256[:10]}...)"
            )
        else:
            self.lbl_stock_app.setText(f"순정 App (.fw): 미발견 — {missing_hint}")
        if sel.ice40_fw and sel.ice40_fw.path:
            part = sel.ice40_fw.ice40_header.part if sel.ice40_fw.ice40_header else ""
            tag = _origin_tag(sel.ice40_fw.path, ov_ice, is_v226_fallback=sel.used_fallback_v226_ice40)
            self.lbl_stock_ice.setText(
                f"순정 iCE40: {tag}{sel.ice40_fw.path.name}  ({part}, SHA256={sel.ice40_fw.file_sha256[:10]}...)"
            )
        else:
            self.lbl_stock_ice.setText(f"순정 iCE40 (.fw): 미발견 — {missing_hint}")

    def update_build_cards(
        self,
        *,
        store: StateStore,
        upstream: UpstreamUpdateStatus | None,
    ) -> None:
        src = store.get_source_info()
        local_sha = str(src.get("commit_sha") or "")
        if src.get("short_sha"):
            self.lbl_source.setText(
                f"로컬 Borealis: {src['short_sha']} ({src.get('method', '')}) — {src.get('message', '')}"
            )
        else:
            self.lbl_source.setText("로컬 Borealis: 미동기화")

        if upstream is not None:
            rc = upstream.remote_commit
            remote_sha = rc.sha
            self.lbl_upstream_checked.setText(
                f"확인: {time.strftime('%H:%M:%S', time.localtime(upstream.checked_at))}"
            )
            ahead_txt = ""
            if upstream.source_update_available and upstream.ahead_by and upstream.ahead_by > 0:
                ahead_txt = f"  (+{upstream.ahead_by}개 새 커밋)"
            elif upstream.compare_status == "diverged":
                ahead_txt = "  (히스토리 분기)"
            self.lbl_remote_source.setText(
                f"GitHub {BOREALIS_BRANCH}: {rc.short_sha} ({format_iso_date_short(rc.date_iso)}){ahead_txt} — {rc.message}"
            )
        else:
            cached = store.get_upstream_check()
            remote_sha = str(cached.get("remote_sha") or "")
            r_short = str(cached.get("remote_short_sha") or "")
            if r_short:
                checked_at = int(cached.get("checked_at") or 0)
                self.lbl_upstream_checked.setText(
                    f"이전 확인: {time.strftime('%m-%d %H:%M', time.localtime(checked_at))}" if checked_at else ""
                )
                self.lbl_remote_source.setText(
                    f"GitHub {BOREALIS_BRANCH} (캐시): {r_short} ({format_iso_date_short(str(cached.get('remote_date_iso') or ''))}) — {cached.get('remote_message', '')}"
                )
            else:
                self.lbl_upstream_checked.setText("")
                self.lbl_remote_source.setText(f"GitHub {BOREALIS_BRANCH}: 미확인")

        aur = store.get_aurora_info()
        local_aur_tag = str(aur.get("tag_name") or "")
        if upstream is not None and upstream.remote_aurora is not None:
            if not local_aur_tag:
                self.lbl_aurora.setText(f"Aurora FPGA: 미다운로드 → 원격 최신 {upstream.remote_aurora.tag_name}")
            elif upstream.aurora_update_available:
                self.lbl_aurora.setText(f"Aurora FPGA: {local_aur_tag} → ⬆️ 새 릴리스 {upstream.remote_aurora.tag_name}")
            else:
                self.lbl_aurora.setText(f"Aurora FPGA: {local_aur_tag} (최신 일치)")
        elif local_aur_tag:
            self.lbl_aurora.setText(f"Aurora FPGA: {local_aur_tag}")
        else:
            self.lbl_aurora.setText("Aurora FPGA: 미다운로드")

        target_sha = remote_sha or local_sha
        all_match = True
        lines: list[str] = []
        for p in POC_PROFILES:
            b = store.latest_build(p.board_type)
            if b and Path(b["fw_path"]).is_file():
                b_sha = str(b.get("commit_sha") or "")
                if target_sha and b_sha.lower() != target_sha.lower():
                    all_match = False
                    st = f"업데이트 빌드 필요 (→ {target_sha[:7]})"
                else:
                    st = "준비 완료"
                lines.append(f"• {p.display_name}: {b['short_sha']} | CRC {b['app_raw_crc32']} | {st}")
            else:
                all_match = False
                lines.append(f"• {p.display_name}: 미빌드")
        self.lbl_builds.setText("\n".join(lines))

        if upstream is not None:
            if upstream.source_update_available and upstream.local_commit_sha:
                n_str = f" (+{upstream.ahead_by} 커밋)" if (upstream.ahead_by and upstream.ahead_by > 0) else ""
                self.pill_upstream.set_pill(f"원본 업데이트 있음{n_str}", "info")
                self.btn_sync_build.setText(f"원본 최신 Pull{n_str} + Aurora + 빌드")
            elif upstream.aurora_update_available:
                self.pill_upstream.set_pill("Aurora 업데이트 있음", "info")
                self.btn_sync_build.setText("Aurora 최신 다운로드 + 빌드 확인")
            elif not upstream.local_commit_sha:
                self.pill_upstream.set_pill("초기 동기화 필요", "warn")
                self.btn_sync_build.setText("GitHub 최신 Pull + Aurora + 빌드")
            elif not all_match:
                self.pill_upstream.set_pill("로컬 빌드 필요", "warn")
                self.btn_sync_build.setText("최신 소스 네이티브 빌드 실행")
            else:
                self.pill_upstream.set_pill("원본 최신 상태", "success")
                self.btn_sync_build.setText("GitHub 최신 재확인 & 빌드 검증")
        else:
            if local_sha and all_match and local_aur_tag:
                self.pill_upstream.set_pill(f"로컬 {local_sha[:7]} 준비됨", "muted")
            else:
                self.pill_upstream.set_pill("원격 확인 대기 중", "muted")
            self.btn_sync_build.setText("GitHub 최신 Pull + Aurora + 빌드")
