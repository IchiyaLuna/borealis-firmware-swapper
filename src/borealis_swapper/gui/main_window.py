"""Main Windows GUI for Borealis Firmware Swapper (Vive Tracker 3.0 & Valve Index Controller PoC)."""

from __future__ import annotations

import hashlib
import html
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QCloseEvent, QDesktopServices, QFont, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from borealis_swapper import __version__
from borealis_swapper.config import (
    APP_DISPLAY_NAME,
    APP_RELEASES_URL,
    BOREALIS_BRANCH,
    BOREALIS_REPO_URL,
    STOCK_DUMP_SPECS,
    AppPaths,
    default_app_paths,
    resource_path,
)
from borealis_swapper.core.app_updater import (
    AppUpdateError,
    AppUpdateStatus,
    StagedAppUpdate,
    launch_windows_self_update,
)
from borealis_swapper.core.device_db import ALL_PROFILES, POC_PROFILES
from borealis_swapper.core.fw_format import TARGET_APPLICATION, TARGET_ICE40, inspect_fw_file
from borealis_swapper.core.github_sync import (
    StockDumpSyncResult,
    UpstreamUpdateStatus,
    format_iso_date_short,
)
from borealis_swapper.core.state_store import StateStore
from borealis_swapper.core.steamvr_locator import (
    SteamVrInstallation,
    StockFirmwareSelection,
    detect_steamvr,
    discover_stock_firmware,
)
from borealis_swapper.core.swap_engine import (
    SwapPlan,
    SwapResult,
    _atomic_write_bytes,
    _atomic_write_text,
)
from borealis_swapper.core.usb_scanner import is_unique_serial
from borealis_swapper.core.watchman_hid import WatchmanClient, WatchmanHidError
from borealis_swapper.gui.workers import (
    AppUpdateDownloadWorker,
    DeviceScanWorker,
    ScanOutcome,
    StockDownloadWorker,
    SyncAndBuildOutcome,
    SyncAndBuildWorker,
    SwapWorker,
    UpdateCheckOutcome,
    UpdateCheckWorker,
)


def _open_https_url(url: str) -> None:
    """Safely open an external HTTPS link in the user's default browser."""
    if url and url.startswith("https://"):
        QDesktopServices.openUrl(QUrl(url))


def _format_bytes_human(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "-"
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def _render_upstream_changelog_html(
    upstream: UpstreamUpdateStatus | None,
    local_source: dict,
    local_aurora: dict,
) -> str:
    """Build sanitized HTML summary of Nyabsi/Borealis commits & Aurora FPGA release status."""
    parts: list[str] = [
        "<style>"
        "body { color: #dce5f4; font-family: 'Malgun Gothic', 'Segoe UI', sans-serif; font-size: 9.5pt; }"
        "h3 { color: #ffffff; margin: 4px 0 8px 0; }"
        "a { color: #7dd3fc; text-decoration: none; }"
        ".meta { background: #141c29; border: 1px solid #26334a; border-radius: 6px; padding: 8px 10px; margin-bottom: 10px; }"
        ".commit { border-bottom: 1px solid #222c3d; padding: 6px 0; }"
        ".sha { font-family: Consolas, Monospace; color: #93c5fd; font-weight: bold; }"
        ".date { color: #8f9fb8; font-size: 8.5pt; }"
        ".msg { color: #edf2fc; margin-top: 2px; }"
        "</style>"
    ]

    local_sha = str(local_source.get("short_sha") or "미동기화")
    local_aur_tag = str(local_aurora.get("tag_name") or "미다운로드")

    if upstream is None:
        parts.append("<h3>원본 Borealis / Aurora 업데이트 정보</h3>")
        parts.append(
            "<div class='meta'>"
            f"<b>로컬 Borealis 소스:</b> {html.escape(local_sha)}<br>"
            f"<b>로컬 Aurora FPGA:</b> {html.escape(local_aur_tag)}<br>"
            "<span class='date'>상단의 '업데이트 확인' 버튼을 누르면 GitHub master 최신 커밋과 비교합니다.</span>"
            "</div>"
        )
        return "".join(parts)

    rc = upstream.remote_commit
    if upstream.compare_status == "up_to_date":
        status_txt = "✅ 로컬 소스가 GitHub master 최신 커밋과 일치합니다."
    elif upstream.compare_status == "not_synced":
        status_txt = "ℹ️ 아직 로컬에 Borealis 소스가 동기화되지 않았습니다."
    elif upstream.compare_status == "diverged":
        status_txt = f"⚠️ 로컬 커밋({html.escape(local_sha)})이 원격 master와 분기되었습니다."
    elif upstream.ahead_by is not None and upstream.ahead_by > 0:
        status_txt = f"🔔 GitHub master에 새 커밋 <b>{upstream.ahead_by}개</b>가 올라왔습니다."
    else:
        status_txt = "🔔 GitHub master에 새 커밋이 있습니다."

    if upstream.remote_aurora:
        aur_line = (
            f"{html.escape(local_aur_tag)} → 최신 <b>{html.escape(upstream.remote_aurora.tag_name)}</b> "
            f"({'업데이트 있음' if upstream.aurora_update_available else '최신 일치'})"
        )
    elif upstream.aurora_error:
        aur_line = f"{html.escape(local_aur_tag)} (원격 조회 오류: {html.escape(upstream.aurora_error)})"
    else:
        aur_line = html.escape(local_aur_tag)

    parts.append("<h3>Nyabsi/Borealis 원본 추적 요약</h3>")
    parts.append(
        "<div class='meta'>"
        f"{status_txt}<br>"
        f"<b>로컬 커밋:</b> <code>{html.escape(local_sha)}</code> &nbsp;|&nbsp; "
        f"<b>GitHub {html.escape(BOREALIS_BRANCH)} 최신:</b> "
        f"<a href='{html.escape(upstream.compare_url)}'><code>{html.escape(rc.short_sha)}</code></a> "
        f"<span class='date'>({html.escape(format_iso_date_short(rc.date_iso))})</span><br>"
        f"<b>Aurora FPGA:</b> {aur_line}"
        "</div>"
    )

    heading = (
        "미적용 신규 커밋 목록"
        if upstream.source_update_available and upstream.local_commit_sha
        else f"GitHub {BOREALIS_BRANCH} 최근 커밋 목록"
    )
    parts.append(f"<h3>{html.escape(heading)}</h3>")
    if not upstream.recent_commits:
        parts.append("<p class='date'>표시할 커밋 내역이 없습니다.</p>")
    else:
        for c in upstream.recent_commits:
            href = c.html_url if c.html_url.startswith("https://") else BOREALIS_REPO_URL
            author_str = f" · {html.escape(c.author)}" if c.author else ""
            parts.append(
                "<div class='commit'>"
                f"<a class='sha' href='{html.escape(href)}'>{html.escape(c.short_sha)}</a> "
                f"<span class='date'>{html.escape(format_iso_date_short(c.date_iso))}{author_str}</span>"
                f"<div class='msg'>{html.escape(c.message or '(커밋 메시지 없음)')}</div>"
                "</div>"
            )
    return "".join(parts)


def _render_app_release_html(app_status: AppUpdateStatus | None) -> str:
    """Build sanitized HTML view of the BorealisSwapper release status and notes."""
    parts: list[str] = [
        "<style>"
        "body { color: #dce5f4; font-family: 'Malgun Gothic', 'Segoe UI', sans-serif; font-size: 9.5pt; }"
        "h3 { color: #ffffff; margin: 4px 0 8px 0; }"
        "a { color: #7dd3fc; text-decoration: none; }"
        ".meta { background: #141c29; border: 1px solid #26334a; border-radius: 6px; padding: 8px 10px; margin-bottom: 10px; }"
        ".notes { background: #0c1017; border: 1px solid #243044; border-radius: 6px; padding: 10px; white-space: pre-wrap; font-family: 'Malgun Gothic', Consolas, sans-serif; line-height: 1.45; }"
        ".warn { color: #fcd34d; }"
        ".ok { color: #6ee7b7; }"
        "</style>"
    ]

    if app_status is None:
        parts.append("<h3>Borealis Firmware Swapper 업데이트</h3>")
        parts.append(
            "<div class='meta'>"
            f"<b>현재 버전:</b> v{html.escape(__version__)}<br>"
            "상단의 '업데이트 확인' 버튼을 누르면 최신 릴리스를 조회합니다."
            "</div>"
        )
        return "".join(parts)

    rel = app_status.latest_release
    if rel is None:
        parts.append("<h3>Borealis Firmware Swapper 업데이트</h3>")
        parts.append(
            "<div class='meta'>"
            f"<b>현재 버전:</b> v{html.escape(app_status.current_version)}<br>"
            "GitHub에 게시된 릴리스를 찾지 못했습니다."
            "</div>"
        )
        return "".join(parts)

    status_line = (
        f"<span class='warn'>🔔 새 버전 <b>{html.escape(rel.tag_name)}</b>이 출시되었습니다!</span>"
        if app_status.update_available
        else "<span class='ok'>✅ 현재 최신 버전의 Borealis Firmware Swapper를 사용 중입니다.</span>"
    )
    exe_info = (
        f"{html.escape(rel.exe_asset_name or 'BorealisSwapper.exe')} ({_format_bytes_human(rel.exe_size)})"
        if rel.exe_download_url
        else "Windows EXE 자산 미첨부"
    )
    install_note = ""
    if app_status.update_available:
        if app_status.can_self_install:
            install_note = "<br><span class='ok'>• SHA-256 무결성 검증 후 원클릭 자동 교체 설치 가능</span>"
        elif app_status.self_install_block_reason:
            install_note = f"<br><span class='warn'>• {html.escape(app_status.self_install_block_reason)}</span>"

    parts.append(f"<h3>{html.escape(rel.title)}</h3>")
    parts.append(
        "<div class='meta'>"
        f"{status_line}<br>"
        f"<b>현재 버전:</b> v{html.escape(app_status.current_version)} &nbsp;|&nbsp; "
        f"<b>최신 릴리스:</b> <a href='{html.escape(rel.html_url)}'>{html.escape(rel.tag_name)}</a> "
        f"({html.escape(format_iso_date_short(rel.published_at))})<br>"
        f"<b>배포 파일:</b> {exe_info}"
        f"{install_note}"
        "</div>"
    )
    parts.append("<h3>릴리스 노트</h3>")
    body_text = html.escape(rel.body or "(릴리스 노트가 없습니다.)")
    parts.append(f"<div class='notes'>{body_text}</div>")
    return "".join(parts)


class UpdateDetailsDialog(QDialog):
    """Tabbed dialog showing upstream Nyabsi/Borealis commits and BorealisSwapper release notes."""

    def __init__(
        self,
        parent: QWidget,
        *,
        upstream: UpstreamUpdateStatus | None,
        local_source: dict,
        local_aurora: dict,
        app_status: AppUpdateStatus | None,
        initial_tab: int = 0,
        on_install_app: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("업데이트 상세 및 변경 내역")
        self.resize(700, 520)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        tabs = QTabWidget()

        # Tab 0: Upstream Borealis / Aurora
        tab_up = QWidget()
        up_lay = QVBoxLayout(tab_up)
        up_lay.setContentsMargins(6, 6, 6, 6)
        up_lay.setSpacing(8)
        up_browser = QTextBrowser()
        up_browser.setOpenExternalLinks(True)
        up_browser.setHtml(_render_upstream_changelog_html(upstream, local_source, local_aurora))
        up_lay.addWidget(up_browser, 1)

        up_btns = QHBoxLayout()
        btn_open_cmp = QPushButton("GitHub에서 Borealis 커밋 열기")
        cmp_url = upstream.compare_url if upstream else f"{BOREALIS_REPO_URL}/commits/{BOREALIS_BRANCH}"
        btn_open_cmp.clicked.connect(lambda: _open_https_url(cmp_url))
        up_btns.addWidget(btn_open_cmp)
        up_btns.addStretch(1)
        up_lay.addLayout(up_btns)
        tabs.addTab(tab_up, "원본 Borealis / Aurora 변경 내역")

        # Tab 1: Self App Release
        tab_app = QWidget()
        app_lay = QVBoxLayout(tab_app)
        app_lay.setContentsMargins(6, 6, 6, 6)
        app_lay.setSpacing(8)
        app_browser = QTextBrowser()
        app_browser.setOpenExternalLinks(True)
        app_browser.setHtml(_render_app_release_html(app_status))
        app_lay.addWidget(app_browser, 1)

        app_btns = QHBoxLayout()
        rel_url = (
            app_status.latest_release.html_url
            if (app_status and app_status.latest_release)
            else APP_RELEASES_URL
        )
        btn_open_rel = QPushButton("GitHub Releases 열기")
        btn_open_rel.clicked.connect(lambda: _open_https_url(rel_url))
        app_btns.addWidget(btn_open_rel)
        app_btns.addStretch(1)

        if app_status and app_status.update_available and app_status.can_self_install and on_install_app:
            btn_install = QPushButton("지금 업데이트 설치")
            btn_install.setObjectName("PrimaryButton")

            def _trigger() -> None:
                self.accept()
                on_install_app()

            btn_install.clicked.connect(_trigger)
            app_btns.addWidget(btn_install)

        app_lay.addLayout(app_btns)
        tabs.addTab(tab_app, f"프로그램 업데이트 (v{__version__})")
        tabs.setCurrentIndex(1 if initial_tab == 1 else 0)
        root.addWidget(tabs, 1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        btn_close = QPushButton("닫기")
        btn_close.clicked.connect(self.accept)
        footer.addWidget(btn_close)
        root.addLayout(footer)


class MainWindow(QMainWindow):
    def __init__(self, paths: AppPaths | None = None) -> None:
        super().__init__()
        self.paths = paths or default_app_paths()
        self.store = StateStore(self.paths.state_db_path)
        self.steamvr: SteamVrInstallation | None = None
        self.last_scan: ScanOutcome | None = None
        self.upstream_status: UpstreamUpdateStatus | None = None
        self.app_update_status: AppUpdateStatus | None = None
        self.stock_cache: dict[str, StockFirmwareSelection] = {}
        self.busy = False
        self._in_modal_action = False
        self._restarting_for_update = False

        self._scan_worker: DeviceScanWorker | None = None
        self._update_check_worker: UpdateCheckWorker | None = None
        self._app_update_worker: AppUpdateDownloadWorker | None = None
        self._build_worker: SyncAndBuildWorker | None = None
        self._stock_worker: StockDownloadWorker | None = None
        self._swap_worker: SwapWorker | None = None

        self.setWindowTitle(f"{APP_DISPLAY_NAME} v{__version__}")
        icon_file = resource_path("assets/borealis_swapper.ico")
        if not icon_file.is_file():
            icon_file = resource_path("assets/borealis_swapper.png")
        if icon_file.is_file():
            self.setWindowIcon(QIcon(str(icon_file)))
        self.setMinimumSize(960, 680)
        self.resize(1180, 860)
        self._build_ui()
        self._refresh_steamvr_and_stock()
        self._refresh_local_build_cards()

        # Auto-poll USB topology/processes every 3 seconds when idle (reusing cached HID
        # inspection when the same device stays attached to avoid saturating the HID pipe).
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(3000)
        self._poll_timer.timeout.connect(lambda: self.trigger_scan(force_inspect=False))
        self._poll_timer.start()
        self.trigger_scan(force_inspect=True)

        # Non-blocking background check for upstream Borealis/Aurora commits & App releases
        QTimer.singleShot(1200, lambda: self.trigger_update_check(silent=True))

    # ------------------------------------------------------------------ UI setup
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(12)

        # Header
        header = QHBoxLayout()
        header.setSpacing(8)
        title_box = QVBoxLayout()
        title_box.setSpacing(3)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        title = QLabel(APP_DISPLAY_NAME)
        title.setObjectName("AppTitle")
        self.lbl_version_badge = QLabel(f"v{__version__}")
        self.lbl_version_badge.setObjectName("VersionBadge")
        self.btn_header_app_update = QPushButton("")
        self.btn_header_app_update.setObjectName("VersionBadgeUpdate")
        self.btn_header_app_update.setVisible(False)
        self.btn_header_app_update.clicked.connect(lambda: self._open_update_details(initial_tab=1))
        title_row.addWidget(title)
        title_row.addWidget(self.lbl_version_badge)
        title_row.addWidget(self.btn_header_app_update)
        title_row.addStretch(1)

        subtitle = QLabel(
            "Vive Tracker 3.0 · Valve Index Controller  |  Zero-Docker 네이티브 빌드 & 안전 스왑"
        )
        subtitle.setObjectName("AppSubtitle")
        title_box.addLayout(title_row)
        title_box.addWidget(subtitle)
        header.addLayout(title_box, 1)

        self.btn_check_updates = QPushButton("업데이트 확인")
        self.btn_check_updates.setToolTip(
            "Nyabsi/Borealis 최신 커밋 · Aurora FPGA 릴리스 · BorealisSwapper 새 버전을 확인합니다."
        )
        self.btn_check_updates.clicked.connect(lambda: self.trigger_update_check(silent=False))
        self.btn_refresh = QPushButton("기기 새로고침")
        self.btn_refresh.clicked.connect(lambda: self.trigger_scan(force_inspect=True))
        self.btn_open_data = QPushButton("데이터 폴더 열기")
        self.btn_open_data.clicked.connect(self._open_data_folder)
        header.addWidget(self.btn_check_updates)
        header.addWidget(self.btn_refresh)
        header.addWidget(self.btn_open_data)
        root.addLayout(header)

        # App Self-Update Notification Bar (hidden until a newer BorealisSwapper release is found)
        self.app_update_banner = QFrame()
        self.app_update_banner.setObjectName("AppUpdateBanner")
        self.app_update_banner.setVisible(False)
        self.app_update_banner.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        app_upd_lay = QHBoxLayout(self.app_update_banner)
        app_upd_lay.setContentsMargins(14, 8, 12, 8)
        app_upd_lay.setSpacing(10)
        app_upd_text = QVBoxLayout()
        app_upd_text.setSpacing(2)
        self.lbl_app_update_title = QLabel("")
        self.lbl_app_update_title.setObjectName("AppUpdateTitle")
        self.lbl_app_update_detail = QLabel("")
        self.lbl_app_update_detail.setObjectName("AppUpdateDetail")
        self.lbl_app_update_detail.setWordWrap(True)
        app_upd_text.addWidget(self.lbl_app_update_title)
        app_upd_text.addWidget(self.lbl_app_update_detail)
        app_upd_lay.addLayout(app_upd_text, 1)

        self.btn_app_notes = QPushButton("릴리스 노트")
        self.btn_app_notes.setObjectName("GhostButton")
        self.btn_app_notes.clicked.connect(lambda: self._open_update_details(initial_tab=1))
        self.btn_app_install = QPushButton("지금 업데이트 설치")
        self.btn_app_install.setObjectName("PrimaryButton")
        self.btn_app_install.clicked.connect(self._start_app_update_or_open_releases)
        self.btn_app_dismiss = QPushButton("닫기")
        self.btn_app_dismiss.setObjectName("GhostButton")
        self.btn_app_dismiss.clicked.connect(self._dismiss_app_update_banner)
        app_upd_lay.addWidget(self.btn_app_notes)
        app_upd_lay.addWidget(self.btn_app_install)
        app_upd_lay.addWidget(self.btn_app_dismiss)
        root.addWidget(self.app_update_banner)

        # Safety Interlock Banner
        self.banner_frame = QFrame()
        self.banner_frame.setObjectName("BannerBlocked")
        self.banner_frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        banner_lay = QVBoxLayout(self.banner_frame)
        banner_lay.setContentsMargins(14, 8, 14, 8)
        banner_lay.setSpacing(4)
        self.banner_title = QLabel("USB 기기 스캔 대기 중...")
        self.banner_title.setObjectName("BannerTitle")
        self.banner_detail = QLabel(
            "SteamVR을 종료한 뒤 작업할 기기 1대만 USB 데이터 케이블로 연결하세요."
        )
        self.banner_detail.setWordWrap(True)
        self.banner_detail.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        banner_lay.addWidget(self.banner_title)
        banner_lay.addWidget(self.banner_detail)
        root.addWidget(self.banner_frame)

        # Two-column body inside a frameless scroll area so tall banners or DPI scaling
        # never squish section 4 (SteamVR & Stock Firmware) or any other card.
        body_container = QWidget()
        body_container.setObjectName("BodyContainer")
        body = QHBoxLayout(body_container)
        body.setContentsMargins(0, 0, 4, 0)
        body.setSpacing(14)

        # === LEFT COLUMN: Devices + Live Firmware/Hash Inspection ===
        left = QVBoxLayout()
        left.setSpacing(12)

        grp_usb = QGroupBox("1. 연결된 SteamVR USB 기기 (단일 기기 연결 확인)")
        grp_usb.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        usb_lay = QVBoxLayout(grp_usb)
        self.usb_list = QListWidget()
        self.usb_list.setMinimumHeight(96)
        self.usb_list.setMaximumHeight(130)
        usb_lay.addWidget(self.usb_list)
        left.addWidget(grp_usb)

        grp_status = QGroupBox("2. 설치된 펌웨어 상태 & 해시(CRC-32) 검증")
        grp_status.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.MinimumExpanding)
        status_lay = QVBoxLayout(grp_status)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.lbl_device = QLabel("-")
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
        status_lay.addLayout(form)

        backup_row = QHBoxLayout()
        self.btn_backup = QPushButton("캘리브레이션(stored_conf) 수동 백업")
        self.btn_backup.setEnabled(False)
        self.btn_backup.clicked.connect(self._manual_backup_calibration)
        backup_row.addWidget(self.btn_backup)
        backup_row.addStretch(1)
        status_lay.addLayout(backup_row)
        left.addWidget(grp_status, 1)

        body.addLayout(left, 1)

        # === RIGHT COLUMN: GitHub Pull/Build + Stock Locator + Swap ===
        right = QVBoxLayout()
        right.setSpacing(12)

        grp_build = QGroupBox("3. Borealis + Aurora 원본 업데이트 추적 & 네이티브 빌드")
        grp_build.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        build_lay = QVBoxLayout(grp_build)
        build_lay.setSpacing(8)

        up_status_row = QHBoxLayout()
        up_status_row.setSpacing(8)
        self.lbl_upstream_badge = QLabel("원격 확인 대기 중")
        self.lbl_upstream_badge.setObjectName("BadgeMuted")
        self.lbl_upstream_checked = QLabel("")
        self.lbl_upstream_checked.setObjectName("MutedText")
        self.btn_view_changelog = QPushButton("변경 내역")
        self.btn_view_changelog.setObjectName("GhostButton")
        self.btn_view_changelog.setToolTip("Nyabsi/Borealis 최신 커밋 목록과 Aurora 릴리스 비교 내역을 봅니다.")
        self.btn_view_changelog.clicked.connect(lambda: self._open_update_details(initial_tab=0))
        up_status_row.addWidget(self.lbl_upstream_badge)
        up_status_row.addWidget(self.lbl_upstream_checked, 1)
        up_status_row.addWidget(self.btn_view_changelog)
        build_lay.addLayout(up_status_row)

        meta_panel = QFrame()
        meta_panel.setObjectName("MetaPanel")
        meta_lay = QVBoxLayout(meta_panel)
        meta_lay.setContentsMargins(10, 8, 10, 8)
        meta_lay.setSpacing(5)
        self.lbl_source = QLabel("로컬 Borealis 소스: 미동기화")
        self.lbl_source.setWordWrap(True)
        self.lbl_remote_source = QLabel("GitHub master 최신: 확인 중...")
        self.lbl_remote_source.setWordWrap(True)
        self.lbl_aurora = QLabel("Aurora FPGA 릴리스: 미다운로드")
        self.lbl_aurora.setWordWrap(True)
        self.lbl_builds = QLabel("로컬 빌드 산출물: 없음")
        self.lbl_builds.setWordWrap(True)
        meta_lay.addWidget(self.lbl_source)
        meta_lay.addWidget(self.lbl_remote_source)
        meta_lay.addWidget(self.lbl_aurora)
        meta_lay.addWidget(self.lbl_builds)
        build_lay.addWidget(meta_panel)

        self.btn_sync_build = QPushButton("GitHub 최신 Pull + Aurora 다운로드 + 네이티브 빌드")
        self.btn_sync_build.setObjectName("PrimaryButton")
        self.btn_sync_build.setToolTip(
            "Nyabsi/Borealis master 최신 커밋과 Aurora FPGA를 동기화하고 빌드합니다. "
            "이미 최신 커밋의 검증된 로컬 빌드가 있으면 재컴파일을 자동으로 생략합니다."
        )
        self.btn_sync_build.clicked.connect(self._start_sync_and_build)
        build_lay.addWidget(self.btn_sync_build)
        right.addWidget(grp_build)

        grp_stock = QGroupBox("4. SteamVR 경로 & 순정 펌웨어 (롤백용)")
        grp_stock.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        stock_lay = QVBoxLayout(grp_stock)

        svr_row = QHBoxLayout()
        self.edit_steamvr = QLineEdit()
        self.edit_steamvr.setReadOnly(True)
        self.edit_steamvr.setPlaceholderText("SteamVR 설치 폴더를 자동 탐색합니다...")
        self.btn_pick_svr = QPushButton("SteamVR 지정")
        self.btn_pick_svr.clicked.connect(self._pick_steamvr_dir)
        svr_row.addWidget(self.edit_steamvr, 1)
        svr_row.addWidget(self.btn_pick_svr)
        stock_lay.addLayout(svr_row)

        board_row = QHBoxLayout()
        board_row.addWidget(QLabel("대상 보드:"))
        self.combo_board = QComboBox()
        for p in POC_PROFILES:
            self.combo_board.addItem(f"{p.display_name} ({p.board_type})", p.board_type)
        self.combo_board.currentIndexChanged.connect(self._update_stock_labels)
        board_row.addWidget(self.combo_board, 1)
        stock_lay.addLayout(board_row)

        self.lbl_stock_app = QLabel("순정 App (.fw): 미확인")
        self.lbl_stock_app.setWordWrap(True)
        self.lbl_stock_app.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.lbl_stock_ice = QLabel("순정 iCE40 (.fw): 미확인")
        self.lbl_stock_ice.setWordWrap(True)
        self.lbl_stock_ice.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        stock_lay.addWidget(self.lbl_stock_app)
        stock_lay.addWidget(self.lbl_stock_ice)

        self.btn_download_stock = QPushButton("순정 펌웨어 다운로드 (Nyabsi 덤프)")
        self.btn_download_stock.setToolTip(
            "Nyabsi/lighthouse_flash_dumps(고정 커밋 · SHA-256 검증)에서 선택 보드의 "
            "순정 App + iCE40 .fw 파일을 내려받아 stock-firmware/에 저장합니다."
        )
        self.btn_download_stock.clicked.connect(self._start_download_stock)
        stock_lay.addWidget(self.btn_download_stock)

        pick_stock_row = QHBoxLayout()
        self.btn_pick_app = QPushButton("순정 App .fw 선택")
        self.btn_pick_app.clicked.connect(lambda: self._pick_stock_fw(TARGET_APPLICATION))
        self.btn_pick_ice = QPushButton("순정 iCE40 .fw 선택")
        self.btn_pick_ice.clicked.connect(lambda: self._pick_stock_fw(TARGET_ICE40))
        pick_stock_row.addWidget(self.btn_pick_app)
        pick_stock_row.addWidget(self.btn_pick_ice)
        stock_lay.addLayout(pick_stock_row)
        right.addWidget(grp_stock)

        grp_swap = QGroupBox("5. 원클릭 펌웨어 스왑 (ice40 + application 동시 교체)")
        grp_swap.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        swap_lay = QVBoxLayout(grp_swap)
        swap_lay.setSpacing(8)
        self.lbl_swap_hint = QLabel("기기 연결 및 펌웨어 준비 상태를 확인하는 중...")
        self.lbl_swap_hint.setObjectName("SwapHintLabel")
        self.lbl_swap_hint.setWordWrap(True)
        swap_lay.addWidget(self.lbl_swap_hint)

        swap_btns = QHBoxLayout()
        self.btn_swap_borealis = QPushButton("Borealis + Aurora 적용 (절전 최적화)")
        self.btn_swap_borealis.setObjectName("SuccessButton")
        self.btn_swap_borealis.setMinimumHeight(42)
        self.btn_swap_borealis.setEnabled(False)
        self.btn_swap_borealis.clicked.connect(lambda: self._start_swap("borealis"))

        self.btn_swap_stock = QPushButton("순정 SteamVR 펌웨어로 롤백")
        self.btn_swap_stock.setObjectName("WarnButton")
        self.btn_swap_stock.setMinimumHeight(42)
        self.btn_swap_stock.setEnabled(False)
        self.btn_swap_stock.clicked.connect(lambda: self._start_swap("stock"))

        swap_btns.addWidget(self.btn_swap_borealis)
        swap_btns.addWidget(self.btn_swap_stock)
        swap_lay.addLayout(swap_btns)
        right.addWidget(grp_swap)
        right.addStretch(1)

        body.addLayout(right, 1)

        body_scroll = QScrollArea()
        body_scroll.setObjectName("BodyScroll")
        body_scroll.setWidgetResizable(True)
        body_scroll.setFrameShape(QFrame.Shape.NoFrame)
        body_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body_scroll.setWidget(body_container)

        # Progress + Log Console inside resizable bottom pane
        bottom_panel = QWidget()
        bottom_lay = QVBoxLayout(bottom_panel)
        bottom_lay.setContentsMargins(0, 4, 0, 0)
        bottom_lay.setSpacing(6)

        prog_row = QHBoxLayout()
        prog_row.setSpacing(8)
        self.lbl_progress = QLabel("대기 중")
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.btn_clear_log = QPushButton("로그 지우기")
        self.btn_clear_log.setObjectName("GhostButton")
        self.btn_clear_log.clicked.connect(self.log_view_clear)
        prog_row.addWidget(self.lbl_progress, 1)
        prog_row.addWidget(self.progress_bar, 1)
        prog_row.addWidget(self.btn_clear_log)
        bottom_lay.addLayout(prog_row)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMinimumHeight(88)
        mono = QFont("Consolas" if sys.platform.startswith("win") else "Monospace", 9)
        self.log_view.setFont(mono)
        bottom_lay.addWidget(self.log_view, 1)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(body_scroll)
        splitter.addWidget(bottom_panel)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([540, 140])
        root.addWidget(splitter, 1)

    # ------------------------------------------------------------------ Helpers
    def append_log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.log_view.appendPlainText(f"[{ts}] {msg}")

    def log_view_clear(self) -> None:
        self.log_view.clear()

    def _selected_board_type(self) -> str:
        return str(self.combo_board.currentData())

    def _set_style_id(self, widget: QWidget, obj_name: str) -> None:
        widget.setObjectName(obj_name)
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def _set_windows_close_enabled(self, enabled: bool) -> None:
        """Gray out & disable the native Windows title-bar X button and system Close menu."""
        if not sys.platform.startswith("win"):
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetSystemMenu.argtypes = [wintypes.HWND, wintypes.BOOL]
            user32.GetSystemMenu.restype = wintypes.HMENU
            user32.EnableMenuItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
            user32.EnableMenuItem.restype = wintypes.BOOL
            user32.DrawMenuBar.argtypes = [wintypes.HWND]
            user32.DrawMenuBar.restype = wintypes.BOOL

            hwnd = wintypes.HWND(int(self.winId()))
            hmenu = user32.GetSystemMenu(hwnd, False)
            if hmenu:
                sc_close = 0xF060
                mf_bycommand = 0x00000000
                mf_enabled = 0x00000000
                mf_grayed = 0x00000001
                flags = mf_bycommand | (mf_enabled if enabled else mf_grayed)
                user32.EnableMenuItem(hmenu, sc_close, flags)
                user32.DrawMenuBar(hwnd)
        except Exception:
            pass

    def _set_prevent_system_sleep(self, prevent: bool) -> None:
        """Prevent Windows automatic sleep/standby while flashing or building."""
        if not sys.platform.startswith("win"):
            return
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
            kernel32.SetThreadExecutionState.restype = wintypes.DWORD

            es_continuous = 0x80000000
            es_system_required = 0x00000001
            flags = (es_continuous | es_system_required) if prevent else es_continuous
            kernel32.SetThreadExecutionState(flags)
        except Exception:
            pass

    def _set_busy(self, busy: bool, *, lock_reason: str = "") -> None:
        self.busy = busy
        if busy:
            self._poll_timer.stop()
        else:
            self._poll_timer.start()
        self.btn_check_updates.setEnabled(not busy)
        self.btn_refresh.setEnabled(not busy)
        self.btn_open_data.setEnabled(not busy)
        self.btn_view_changelog.setEnabled(not busy)
        self.btn_header_app_update.setEnabled(not busy)
        self.btn_app_notes.setEnabled(not busy)
        self.btn_app_install.setEnabled(not busy)
        self.btn_app_dismiss.setEnabled(not busy)
        self.btn_sync_build.setEnabled(not busy)
        self.btn_pick_svr.setEnabled(not busy)
        self.btn_download_stock.setEnabled(
            (not busy) and (self._selected_board_type() in STOCK_DUMP_SPECS)
        )
        self.btn_pick_app.setEnabled(not busy)
        self.btn_pick_ice.setEnabled(not busy)
        self.usb_list.setEnabled(not busy)
        self.edit_steamvr.setEnabled(not busy)
        self._set_windows_close_enabled(not busy)
        self._set_prevent_system_sleep(busy)
        if busy:
            self.combo_board.setEnabled(False)
            if lock_reason:
                self.setWindowTitle(f"[{lock_reason} — 종료 불가] {APP_DISPLAY_NAME} v{__version__}")
        else:
            self.setWindowTitle(f"{APP_DISPLAY_NAME} v{__version__}")
            snap = self.last_scan.snapshot if self.last_scan else None
            rep = self.last_scan.interlock if self.last_scan else None
            lock_board = bool(
                rep
                and rep.safe_for_flash
                and rep.safe_mode == "ready_app"
                and snap is not None
                and snap.identity.is_poc_supported
            )
            self.combo_board.setEnabled(not lock_board)
        self._update_action_buttons()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._restarting_for_update:
            self._poll_timer.stop()
            if self._scan_worker is not None and self._scan_worker.isRunning():
                self._scan_worker.wait(3000)
            if self._update_check_worker is not None and self._update_check_worker.isRunning():
                self._update_check_worker.wait(2000)
            self._set_prevent_system_sleep(False)
            event.accept()
            return
        if self._swap_worker is not None and self._swap_worker.isRunning():
            QMessageBox.warning(
                self,
                "플래싱 진행 중 — 종료 불가",
                "펌웨어 스왑(플래싱)이 진행 중입니다.\n"
                "작업 도중 창을 닫거나 USB를 뽑으면 플래싱이 중단될 수 있습니다. 완료될 때까지 기다려 주세요.",
            )
            event.ignore()
            return
        if self._build_worker is not None and self._build_worker.isRunning():
            QMessageBox.warning(
                self,
                "동기화 / 빌드 진행 중 — 종료 대기 필요",
                "GitHub 동기화 또는 네이티브 컴파일/툴체인 설치가 진행 중입니다.\n"
                "중간 강제 종료 시 툴체인·빌드 파일이 손상될 수 있으므로 완료 후 종료해 주세요.",
            )
            event.ignore()
            return
        if self._stock_worker is not None and self._stock_worker.isRunning():
            QMessageBox.warning(
                self,
                "순정 펌웨어 다운로드 진행 중 — 종료 대기 필요",
                "순정 펌웨어 다운로드 및 무결성 검증이 진행 중입니다.\n"
                "잠시 후 완료되면 종료해 주세요.",
            )
            event.ignore()
            return
        if self._app_update_worker is not None and self._app_update_worker.isRunning():
            QMessageBox.warning(
                self,
                "앱 업데이트 다운로드 진행 중 — 종료 대기 필요",
                "새 버전 다운로드 및 SHA-256 무결성 검증이 진행 중입니다.\n"
                "잠시 후 완료되면 자동으로 재시작됩니다.",
            )
            event.ignore()
            return
        if self.busy:
            event.ignore()
            return
        self._poll_timer.stop()
        if self._scan_worker is not None and self._scan_worker.isRunning():
            self._scan_worker.wait(5000)
        if self._update_check_worker is not None and self._update_check_worker.isRunning():
            self._update_check_worker.wait(3000)
        self._set_prevent_system_sleep(False)
        event.accept()

    def _open_data_folder(self) -> None:
        if self.busy or self._in_modal_action:
            return
        p = str(self.paths.root)
        if sys.platform.startswith("win"):
            os.startfile(p)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", p])

    # ------------------------------------------------------------------ SteamVR & Stock
    def _refresh_steamvr_and_stock(self) -> None:
        saved = self.store.get_steamvr_dir()
        self.steamvr = detect_steamvr(saved or None)
        if self.steamvr:
            lwu_ok = "OK" if self.steamvr.lwu_exe else "lwu 미발견"
            self.edit_steamvr.setText(f"{self.steamvr.steamvr_dir}  [{lwu_ok}]")
        else:
            self.edit_steamvr.setText("SteamVR 미발견 — 'SteamVR 지정'으로 폴더를 선택하세요")

        for profile in POC_PROFILES:
            ov_app, ov_ice = self.store.get_stock_override(profile.board_type)
            sel = discover_stock_firmware(
                board_type=profile.board_type,
                steamvr_dir=self.steamvr.steamvr_dir if self.steamvr else None,
                extra_dirs=(self.paths.stock_cache_dir,),
                override_app_fw=ov_app or None,
                override_ice40_fw=ov_ice or None,
            )
            self.stock_cache[profile.board_type] = sel
            if sel.is_complete and sel.app_fw and sel.ice40_fw:
                self.store.record_stock_hashes(
                    profile.board_type,
                    sel.app_fw.raw_crc32,
                    sel.app_fw.file_sha256,
                    sel.ice40_fw.file_sha256,
                )
        self._update_stock_labels()

    def _stock_file_origin_tag(self, path: Path, override_path: str) -> str:
        try:
            rp = path.resolve()
        except OSError:
            rp = path
        if override_path:
            try:
                if rp == Path(override_path).resolve():
                    return "[수동 지정] "
            except OSError:
                pass
        try:
            cache_root = self.paths.stock_cache_dir.resolve()
            if cache_root in rp.parents:
                return "[덤프 캐시] "
        except OSError:
            pass
        if self.steamvr is not None:
            try:
                svr_root = self.steamvr.steamvr_dir.resolve()
                if svr_root in rp.parents:
                    return "[SteamVR] "
            except OSError:
                pass
        return ""

    def _update_stock_labels(self) -> None:
        bt = self._selected_board_type()
        sel = self.stock_cache.get(bt)
        ov_app, ov_ice = self.store.get_stock_override(bt)
        self.btn_download_stock.setEnabled((not self.busy) and (bt in STOCK_DUMP_SPECS))
        if not sel:
            self.lbl_stock_app.setText("순정 App (.fw): 미확인")
            self.lbl_stock_ice.setText("순정 iCE40 (.fw): 미확인")
        else:
            if sel.app_fw and sel.app_fw.path:
                crc = f"0x{sel.app_fw.raw_crc32:08X}" if sel.app_fw.raw_crc32 is not None else "-"
                tag = self._stock_file_origin_tag(sel.app_fw.path, ov_app)
                self.lbl_stock_app.setText(
                    f"순정 App: {tag}{sel.app_fw.path.name}  (raw CRC-32={crc}, SHA256={sel.app_fw.file_sha256[:10]}...)"
                )
            else:
                self.lbl_stock_app.setText(
                    "순정 App (.fw): 미발견 — '순정 펌웨어 다운로드' 또는 수동 선택 가능"
                )
            if sel.ice40_fw and sel.ice40_fw.path:
                part = sel.ice40_fw.ice40_header.part if sel.ice40_fw.ice40_header else ""
                tag = self._stock_file_origin_tag(sel.ice40_fw.path, ov_ice)
                self.lbl_stock_ice.setText(
                    f"순정 iCE40: {tag}{sel.ice40_fw.path.name}  ({part}, SHA256={sel.ice40_fw.file_sha256[:10]}...)"
                )
            else:
                self.lbl_stock_ice.setText(
                    "순정 iCE40 (.fw): 미발견 — '순정 펌웨어 다운로드' 또는 수동 선택 가능"
                )
        self._update_action_buttons()

    def _start_download_stock(self) -> None:
        if self.busy or self._in_modal_action:
            return
        bt = self._selected_board_type()
        if bt not in STOCK_DUMP_SPECS:
            QMessageBox.information(
                self,
                "지원되지 않는 보드",
                f"선택한 보드({bt})는 내장 순정 덤프 목록에 없습니다. 수동 .fw 선택을 사용해 주세요.",
            )
            return
        profile = ALL_PROFILES[bt]
        self._set_busy(True, lock_reason="순정 펌웨어 다운로드 중")
        self.progress_bar.setRange(0, 0)
        self.lbl_progress.setText(f"{profile.display_name} 순정 펌웨어 다운로드 시작...")
        self.append_log(f"=== {profile.display_name} 순정 펌웨어 다운로드 시작 ===")

        self._stock_worker = StockDownloadWorker(self.paths, bt)
        self._stock_worker.log_line.connect(self.append_log)
        self._stock_worker.progress.connect(self._on_progress)
        self._stock_worker.succeeded.connect(self._on_stock_download_succeeded)
        self._stock_worker.failed.connect(self._on_stock_download_failed)
        self._stock_worker.start()

    def _on_stock_download_succeeded(self, res: StockDumpSyncResult) -> None:
        # Clean up any stale/missing manual overrides so downloaded files activate cleanly
        ov_app, ov_ice = self.store.get_stock_override(res.board_type)
        new_ov_app = ov_app if (ov_app and Path(ov_app).is_file()) else ""
        new_ov_ice = ov_ice if (ov_ice and Path(ov_ice).is_file()) else ""
        if (new_ov_app, new_ov_ice) != (ov_app, ov_ice):
            self.store.set_stock_override(res.board_type, new_ov_app, new_ov_ice)

        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.lbl_progress.setText("순정 펌웨어 다운로드 및 무결성 검증 완료")
        self._refresh_steamvr_and_stock()
        QApplication.processEvents()

        profile = ALL_PROFILES[res.board_type]
        sel = self.stock_cache.get(res.board_type)
        note = ""
        if sel and sel.source == "override":
            note = "\n\n참고: 기존 수동 지정 파일이 우선 적용 중입니다."
        elif sel and sel.source == "auto_steamvr":
            note = "\n\n참고: 로컬 SteamVR 폴더의 순정 파일이 이미 감지되어 로컬 파일이 우선 사용되며, 다운로드한 덤프는 stock-firmware/에 백업되었습니다."

        QMessageBox.information(
            self,
            "순정 펌웨어 준비 완료",
            f"{profile.display_name} 순정 App + iCE40 펌웨어 검증이 완료되었습니다.\n\n"
            f"출처: {res.source_label}\n"
            f"• App: {res.app_fw.path.name if res.app_fw.path else ''}\n"
            f"• iCE40: {res.ice40_fw.path.name if res.ice40_fw.path else ''}\n"
            f"저장 위치: {res.dest_dir}" + note,
        )
        self._set_busy(False)
        self.trigger_scan(force_inspect=True)

    def _on_stock_download_failed(self, err: str) -> None:
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.lbl_progress.setText("순정 펌웨어 다운로드 실패")
        QApplication.processEvents()
        QMessageBox.critical(
            self,
            "순정 펌웨어 다운로드 오류",
            f"순정 펌웨어를 내려받거나 검증하지 못했습니다:\n\n{err}\n\n"
            "네트워크 상태를 확인하거나 '순정 App/iCE40 .fw 선택'으로 수동 지정할 수 있습니다.",
        )
        self._set_busy(False)

    def _pick_steamvr_dir(self) -> None:
        if self.busy or self._in_modal_action:
            return
        chosen = QFileDialog.getExistingDirectory(self, "SteamVR 설치 폴더 선택")
        if not chosen:
            return
        self.store.set_steamvr_dir(chosen)
        self._refresh_steamvr_and_stock()
        self.append_log(f"SteamVR 폴더 설정: {chosen}")

    def _pick_stock_fw(self, target: int) -> None:
        if self.busy or self._in_modal_action:
            return
        bt = self._selected_board_type()
        profile = ALL_PROFILES[bt]
        label = "Application" if target == TARGET_APPLICATION else "iCE40 FPGA"
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            f"{profile.display_name} 순정 {label} (.fw) 선택",
            str(self.steamvr.steamvr_dir) if self.steamvr else "",
            "Watchman Firmware (*.fw);;All Files (*)",
        )
        if not file_path:
            return
        info = inspect_fw_file(Path(file_path))
        if not info.is_valid or len(info.footers) != 1 or info.target != target:
            QMessageBox.critical(
                self,
                "펌웨어 검증 실패",
                f"선택한 파일이 올바른 단일 푸터 {label} `.fw` 파일이 아닙니다.\n"
                f"감지 타겟: {info.target_name} (푸터 {len(info.footers)}개)\n"
                f"오류: {', '.join(info.validation_errors) or '타겟/구조 불일치'}",
            )
            return
        if target == TARGET_APPLICATION:
            if not info.vector_table_valid:
                QMessageBox.critical(
                    self,
                    "아키텍처 불일치",
                    "선택한 파일이 유효한 ATSAMG55 Watchman v3 ARM Cortex-M4 펌웨어가 아닙니다.\n"
                    "nRF52 라디오, Watchman v2 또는 손상된 파일일 수 있어 차단되었습니다.",
                )
                return
            if info.is_borealis_app:
                QMessageBox.critical(
                    self,
                    "순정 펌웨어 아님",
                    "선택한 파일은 Borealis 펌웨어입니다. 롤백용 순정 SteamVR Application `.fw` 파일을 선택하세요.",
                )
                return
        if target == TARGET_ICE40:
            if info.is_aurora:
                QMessageBox.critical(
                    self,
                    "순정 FPGA 아님",
                    "선택한 파일은 Aurora 패치 FPGA입니다. 롤백용 순정 Valve iCE40 `.fw` 파일을 선택하세요.",
                )
                return
            if not info.ice40_header or info.ice40_header.part != profile.expected_fpga_part:
                got = info.ice40_header.part if info.ice40_header else "unknown"
                QMessageBox.critical(
                    self,
                    "FPGA 패키지 불일치",
                    f"{profile.display_name}는 {profile.expected_fpga_part}가 필요하지만 "
                    f"선택한 파일은 {got}용입니다.",
                )
                return

        ov_app, ov_ice = self.store.get_stock_override(bt)
        if target == TARGET_APPLICATION:
            ov_app = file_path
        else:
            ov_ice = file_path
        self.store.set_stock_override(bt, ov_app, ov_ice)
        self._refresh_steamvr_and_stock()
        self.append_log(f"[{bt}] 순정 {label} 파일 지정 완료: {Path(file_path).name}")

    # ------------------------------------------------------------------ Local Builds & Update Tracking
    def _effective_remote_commit(self) -> tuple[str, str, str, str]:
        """Return (sha, short_sha, date_iso, message) from live check or cached check."""
        if self.upstream_status is not None:
            rc = self.upstream_status.remote_commit
            return rc.sha, rc.short_sha, rc.date_iso, rc.message
        cached = self.store.get_upstream_check()
        return (
            str(cached.get("remote_sha") or ""),
            str(cached.get("remote_short_sha") or ""),
            str(cached.get("remote_date_iso") or ""),
            str(cached.get("remote_message") or ""),
        )

    def _refresh_local_build_cards(self) -> None:
        src = self.store.get_source_info()
        local_sha = str(src.get("commit_sha") or "")
        if src.get("short_sha"):
            self.lbl_source.setText(
                f"로컬 Borealis: {src['short_sha']} ({src.get('method', '')}) — {src.get('message', '')}"
            )
        else:
            self.lbl_source.setText("로컬 Borealis: 미동기화 (아래 버튼을 눌러 Pull & 빌드)")

        up = self.upstream_status
        remote_sha, remote_short, remote_date, remote_msg = self._effective_remote_commit()

        if up is not None:
            checked_str = time.strftime("%H:%M:%S", time.localtime(up.checked_at))
            self.lbl_upstream_checked.setText(f"확인: {checked_str}")
            ahead_txt = ""
            if up.source_update_available and up.ahead_by is not None and up.ahead_by > 0:
                ahead_txt = f"  (+{up.ahead_by}개 새 커밋)"
            elif up.compare_status == "diverged":
                ahead_txt = "  (히스토리 분기)"
            self.lbl_remote_source.setText(
                f"GitHub {BOREALIS_BRANCH}: {remote_short} ({format_iso_date_short(remote_date)}){ahead_txt} — {remote_msg}"
            )
        elif remote_short:
            cached = self.store.get_upstream_check()
            checked_at = int(cached.get("checked_at") or 0)
            self.lbl_upstream_checked.setText(
                f"이전 확인: {time.strftime('%m-%d %H:%M', time.localtime(checked_at))}" if checked_at else ""
            )
            self.lbl_remote_source.setText(
                f"GitHub {BOREALIS_BRANCH} (최근 캐시): {remote_short} ({format_iso_date_short(remote_date)}) — {remote_msg}"
            )
        else:
            self.lbl_upstream_checked.setText("")
            self.lbl_remote_source.setText(f"GitHub {BOREALIS_BRANCH}: 미확인 ('업데이트 확인' 클릭)")

        aur = self.store.get_aurora_info()
        local_aur_tag = str(aur.get("tag_name") or "")
        if up is not None and up.remote_aurora is not None:
            if not local_aur_tag:
                self.lbl_aurora.setText(
                    f"Aurora FPGA: 미다운로드  →  원격 최신 {up.remote_aurora.tag_name}"
                )
            elif up.aurora_update_available:
                self.lbl_aurora.setText(
                    f"Aurora FPGA: {local_aur_tag}  →  ⬆️ 새 릴리스 {up.remote_aurora.tag_name}"
                )
            else:
                self.lbl_aurora.setText(
                    f"Aurora FPGA: {local_aur_tag} (최신 일치 · SHA256={str(aur.get('asset_sha256', ''))[:10]}...)"
                )
        elif local_aur_tag:
            self.lbl_aurora.setText(
                f"Aurora FPGA: {local_aur_tag} (SHA256={str(aur.get('asset_sha256', ''))[:12]}...)"
            )
        else:
            self.lbl_aurora.setText("Aurora FPGA: 미다운로드")

        target_sha_for_build = remote_sha or local_sha
        all_builds_match_latest = True
        lines: list[str] = []
        for p in POC_PROFILES:
            b = self.store.latest_build(p.board_type)
            if b and Path(b["fw_path"]).is_file():
                b_sha = str(b.get("commit_sha") or "")
                if target_sha_for_build and b_sha.lower() != target_sha_for_build.lower():
                    all_builds_match_latest = False
                    state_tag = f"업데이트 빌드 필요 (→ {target_sha_for_build[:7]})"
                else:
                    state_tag = "준비 완료"
                lines.append(
                    f"• {p.display_name}: {b['short_sha']} | CRC {b['app_raw_crc32']} | {state_tag}"
                )
            else:
                all_builds_match_latest = False
                lines.append(f"• {p.display_name}: 미빌드")
        self.lbl_builds.setText("\n".join(lines))

        # Status badge & primary build button label
        if up is not None:
            if up.source_update_available and up.local_commit_sha:
                n_str = f" (+{up.ahead_by} 커밋)" if (up.ahead_by and up.ahead_by > 0) else ""
                self._set_style_id(self.lbl_upstream_badge, "BadgeUpdate")
                self.lbl_upstream_badge.setText(f"원본 업데이트 있음{n_str}")
                self.btn_sync_build.setText(
                    f"원본 최신 Pull{n_str} + Aurora 확인 + 네이티브 빌드"
                )
            elif up.aurora_update_available:
                self._set_style_id(self.lbl_upstream_badge, "BadgeUpdate")
                self.lbl_upstream_badge.setText("Aurora 업데이트 있음")
                self.btn_sync_build.setText("Aurora 최신 다운로드 + 네이티브 빌드 확인")
            elif not up.local_commit_sha:
                self._set_style_id(self.lbl_upstream_badge, "BadgeWarn")
                self.lbl_upstream_badge.setText("초기 동기화 필요")
                self.btn_sync_build.setText("GitHub 최신 Pull + Aurora 다운로드 + 네이티브 빌드")
            elif not all_builds_match_latest:
                self._set_style_id(self.lbl_upstream_badge, "BadgeWarn")
                self.lbl_upstream_badge.setText("로컬 빌드 필요")
                self.btn_sync_build.setText("최신 소스 네이티브 빌드 실행")
            else:
                self._set_style_id(self.lbl_upstream_badge, "BadgeUpToDate")
                self.lbl_upstream_badge.setText("원본 최신 상태")
                self.btn_sync_build.setText("GitHub 최신 재확인 & 빌드 검증")
        else:
            if local_sha and all_builds_match_latest and local_aur_tag:
                self._set_style_id(self.lbl_upstream_badge, "BadgeMuted")
                self.lbl_upstream_badge.setText(f"로컬 {local_sha[:7]} 준비됨")
            else:
                self._set_style_id(self.lbl_upstream_badge, "BadgeMuted")
                self.lbl_upstream_badge.setText("원격 확인 대기 중")
            self.btn_sync_build.setText("GitHub 최신 Pull + Aurora 다운로드 + 네이티브 빌드")

        self._update_action_buttons()

    def _refresh_app_update_banner(self, *, force_show: bool = False) -> None:
        st = self.app_update_status
        if st is None or not st.update_available or st.latest_release is None:
            self.app_update_banner.setVisible(False)
            self.btn_header_app_update.setVisible(False)
            return

        rel = st.latest_release
        self.btn_header_app_update.setText(f"새 버전 {rel.tag_name}")
        self.btn_header_app_update.setVisible(True)

        dismissed = self.store.get_dismissed_app_tag()
        if not force_show and dismissed == rel.tag_name:
            self.app_update_banner.setVisible(False)
            return

        self.lbl_app_update_title.setText(
            f"새 버전 출시: {APP_DISPLAY_NAME} {rel.tag_name}  (현재 v{st.current_version})"
        )
        if st.can_self_install:
            size_str = _format_bytes_human(rel.exe_size)
            self.lbl_app_update_detail.setText(
                f"게시일: {format_iso_date_short(rel.published_at)} · {rel.exe_asset_name or 'BorealisSwapper.exe'} ({size_str}) · SHA-256 검증 후 원클릭 자동 업데이트 가능"
            )
            self.btn_app_install.setText("지금 업데이트 설치")
        else:
            self.lbl_app_update_detail.setText(
                st.self_install_block_reason
                or f"게시일: {format_iso_date_short(rel.published_at)} · GitHub Releases에서 최신 버전을 받을 수 있습니다."
            )
            self.btn_app_install.setText("GitHub Releases 열기")

        self.app_update_banner.setVisible(True)

    def _dismiss_app_update_banner(self) -> None:
        if self.app_update_status and self.app_update_status.latest_release:
            self.store.set_dismissed_app_tag(self.app_update_status.latest_release.tag_name)
        self.app_update_banner.setVisible(False)

    def trigger_update_check(
        self,
        *,
        silent: bool = False,
        check_upstream: bool = True,
        check_app: bool = True,
    ) -> None:
        if self.busy and not silent:
            return
        if self._update_check_worker is not None and self._update_check_worker.isRunning():
            return
        if not silent:
            self.btn_check_updates.setEnabled(False)
            self.btn_check_updates.setText("확인 중...")
            self._set_style_id(self.lbl_upstream_badge, "BadgeMuted")
            self.lbl_upstream_badge.setText("GitHub 조회 중...")
            self.append_log("GitHub에서 Borealis 원본 커밋 · Aurora 릴리스 · 프로그램 최신 버전을 확인 중...")

        self._update_check_worker = UpdateCheckWorker(
            self.store,
            silent=silent,
            check_upstream=check_upstream,
            check_app=check_app,
        )
        self._update_check_worker.finished_check.connect(self._on_update_check_finished)
        self._update_check_worker.start()

    def _on_update_check_finished(self, outcome: UpdateCheckOutcome) -> None:
        self.btn_check_updates.setText("업데이트 확인")
        self.btn_check_updates.setEnabled(not self.busy)

        if outcome.upstream is not None:
            self.upstream_status = outcome.upstream
            rc = outcome.upstream.remote_commit
            if outcome.upstream.source_update_available and outcome.upstream.local_commit_sha:
                ahead = (
                    f"+{outcome.upstream.ahead_by}개 커밋"
                    if outcome.upstream.ahead_by
                    else "새 커밋 감지"
                )
                self.append_log(
                    f"[원본 업데이트] Nyabsi/Borealis {BOREALIS_BRANCH}: "
                    f"{outcome.upstream.local_commit_sha[:7]} → {rc.short_sha} ({ahead}) — {rc.message}"
                )
            elif not outcome.silent:
                self.append_log(
                    f"[원본 확인] Nyabsi/Borealis {BOREALIS_BRANCH} 최신 커밋: {rc.short_sha} — {rc.message}"
                )
            if outcome.upstream.aurora_update_available and outcome.upstream.remote_aurora:
                self.append_log(
                    f"[원본 업데이트] Aurora FPGA 최신 릴리스: {outcome.upstream.remote_aurora.tag_name}"
                )
        elif outcome.upstream_error and not outcome.silent:
            self.append_log(f"[원본 확인 실패] {outcome.upstream_error}")

        if outcome.app_update is not None:
            self.app_update_status = outcome.app_update
            if outcome.app_update.update_available and outcome.app_update.latest_release:
                rel = outcome.app_update.latest_release
                self.append_log(
                    f"[프로그램 업데이트] {APP_DISPLAY_NAME} 새 버전 {rel.tag_name} 출시! (현재 v{outcome.app_update.current_version})"
                )
            elif not outcome.silent:
                self.append_log(
                    f"[프로그램 확인] 현재 최신 버전입니다 (v{outcome.app_update.current_version})."
                )
        elif outcome.app_error and not outcome.silent:
            self.append_log(f"[프로그램 확인 실패] {outcome.app_error}")

        self._refresh_local_build_cards()
        self._refresh_app_update_banner(force_show=(not outcome.silent))

        # Re-render Section 2 so connected Borealis device shows live comparison against remote master
        if self.last_scan is not None and not self.busy:
            fallback_msg = self.last_scan.inspect_error or (
                "Bootloader 모드 (상세 콘솔 미지원)"
                if self.last_scan.interlock.safe_mode == "ready_bootloader"
                else "-"
            )
            self._render_inspection_panel(
                self.last_scan.snapshot,
                self.last_scan.verdict,
                fallback_msg=fallback_msg,
            )

        if not outcome.silent:
            if outcome.upstream_error and outcome.app_error:
                QMessageBox.warning(
                    self,
                    "업데이트 확인 실패",
                    f"GitHub 업데이트 정보를 조회하지 못했습니다:\n\n"
                    f"• Borealis 원본: {outcome.upstream_error}\n"
                    f"• 프로그램 릴리스: {outcome.app_error}",
                )
            elif (
                (outcome.upstream is None or not outcome.upstream.any_update_available)
                and (outcome.app_update is None or not outcome.app_update.update_available)
                and not outcome.upstream_error
                and not outcome.app_error
            ):
                self.lbl_progress.setText("원본 펌웨어와 프로그램 모두 최신 상태입니다.")

    def _open_update_details(self, *, initial_tab: int = 0) -> None:
        if self.busy or self._in_modal_action:
            return
        self._in_modal_action = True
        try:
            dlg = UpdateDetailsDialog(
                self,
                upstream=self.upstream_status,
                local_source=self.store.get_source_info(),
                local_aurora=self.store.get_aurora_info(),
                app_status=self.app_update_status,
                initial_tab=initial_tab,
                on_install_app=self._start_app_update_or_open_releases,
            )
            dlg.exec()
        finally:
            self._in_modal_action = False

    def _start_app_update_or_open_releases(self) -> None:
        if self.busy or self._in_modal_action:
            return
        st = self.app_update_status
        if st is None or st.latest_release is None:
            _open_https_url(APP_RELEASES_URL)
            return
        rel = st.latest_release
        if not st.can_self_install:
            _open_https_url(rel.html_url)
            return

        self._in_modal_action = True
        self._poll_timer.stop()
        try:
            reply = QMessageBox.question(
                self,
                "프로그램 업데이트 설치 확인",
                f"{APP_DISPLAY_NAME} {rel.tag_name}(으)로 업데이트할까요?\n"
                f"(현재 버전: v{st.current_version})\n\n"
                "• SHA-256 체크섬(SHA256SUMS.txt)을 검증한 뒤 실행 파일을 안전하게 교체합니다.\n"
                "• 다운로드가 끝나면 프로그램이 잠시 종료되었다가 새 버전으로 자동 재시작됩니다.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
        finally:
            self._in_modal_action = False

        if reply != QMessageBox.StandardButton.Yes:
            if not self.busy:
                self._poll_timer.start()
            return

        self._set_busy(True, lock_reason="앱 업데이트 다운로드 중")
        self._wait_for_active_scan()
        self.progress_bar.setRange(0, 0)
        self.lbl_progress.setText(f"BorealisSwapper {rel.tag_name} 다운로드 준비 중...")
        self.append_log(f"=== {APP_DISPLAY_NAME} {rel.tag_name} 자동 업데이트 시작 ===")

        self._app_update_worker = AppUpdateDownloadWorker(self.paths, rel)
        self._app_update_worker.log_line.connect(self.append_log)
        self._app_update_worker.progress.connect(self._on_progress)
        self._app_update_worker.succeeded.connect(self._on_app_update_downloaded)
        self._app_update_worker.failed.connect(self._on_app_update_failed)
        self._app_update_worker.start()

    def _on_app_update_downloaded(self, staged: StagedAppUpdate) -> None:
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.lbl_progress.setText(f"{staged.release.tag_name} 검증 완료 — 재시작 적용 중...")
        QApplication.processEvents()
        try:
            launch_windows_self_update(staged, updates_dir=self.paths.updates_dir)
        except AppUpdateError as exc:
            self.append_log(f"자동 교체 실행 실패: {exc}")
            QMessageBox.critical(
                self,
                "업데이트 적용 실패",
                f"검증된 새 버전을 실행 파일에 교체하지 못했습니다:\n\n{exc}\n\n"
                f"다운로드된 파일 위치: {staged.staged_exe_path}",
            )
            self._set_busy(False)
            return

        self.append_log("업데이터 프로세스 실행 완료. 새 버전 적용을 위해 프로그램을 종료합니다...")
        self._restarting_for_update = True
        self._set_windows_close_enabled(True)
        self._set_prevent_system_sleep(False)
        QApplication.quit()

    def _on_app_update_failed(self, err: str) -> None:
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.lbl_progress.setText("프로그램 업데이트 다운로드 실패")
        QApplication.processEvents()
        QMessageBox.critical(
            self,
            "프로그램 업데이트 오류",
            f"새 버전을 다운로드하거나 검증하지 못했습니다:\n\n{err}\n\n"
            "GitHub Releases 페이지에서 직접 내려받을 수도 있습니다.",
        )
        self._set_busy(False)

    # ------------------------------------------------------------------ Device Scan
    def _wait_for_active_scan(self) -> None:
        """Stop polling and wait for any in-flight DeviceScanWorker to release the HID handle."""
        self._poll_timer.stop()
        if self._scan_worker is not None and self._scan_worker.isRunning():
            self.lbl_progress.setText("진행 중인 장치 스캔 완료 대기 중...")
            QApplication.processEvents()
            self._scan_worker.wait(5000)

    def trigger_scan(self, force_inspect: bool = True) -> None:
        if self.busy:
            return
        if self._scan_worker is not None and self._scan_worker.isRunning():
            return
        cached_key: str | None = None
        cached_snap = None
        if not force_inspect and self.last_scan is not None:
            td = self.last_scan.interlock.target_device
            if td is not None and self.last_scan.snapshot is not None:
                cached_key = td.device_key
                cached_snap = self.last_scan.snapshot
        self._scan_worker = DeviceScanWorker(
            self.store,
            force_inspect=force_inspect,
            cached_device_key=cached_key,
            cached_snapshot=cached_snap,
        )
        self._scan_worker.finished_scan.connect(self._on_scan_finished)
        self._scan_worker.start()

    def _on_scan_finished(self, outcome: ScanOutcome) -> None:
        if self.busy:
            return
        self.last_scan = outcome
        rep = outcome.interlock

        # 1) USB device list
        self.usb_list.clear()
        if not rep.devices:
            self.usb_list.addItem(QListWidgetItem("(연결된 SteamVR / Lighthouse USB 기기 없음)"))
        else:
            for d in rep.devices:
                prefix = "✅ " if d.kind == "watchman_v3_app" else "🛠️ " if d.kind == "watchman_v3_bootloader" else "⚠️ "
                self.usb_list.addItem(QListWidgetItem(prefix + d.display_label))

        # 2) Banner & inspection panel
        snap = outcome.snapshot
        verdict = outcome.verdict

        if rep.safe_for_flash and rep.safe_mode == "ready_app" and snap is not None:
            if snap.identity.is_poc_supported and snap.identity.profile:
                self._set_banner(
                    "BannerSafe",
                    f"안전 인터락 통과 — 단일 지원 기기 연결됨: {snap.identity.label}",
                    "다른 SteamVR 장치가 없고 SteamVR도 종료되어 있어 안전하게 스왑할 수 있습니다.",
                )
                # Auto-select and lock matching board profile in combo box
                idx = self.combo_board.findData(snap.identity.profile.board_type)
                if idx >= 0:
                    self.combo_board.setCurrentIndex(idx)
                self.combo_board.setEnabled(False)
            else:
                self.combo_board.setEnabled(True)
                self._set_banner(
                    "BannerBlocked",
                    f"미지원 기기 감지: {snap.identity.label}",
                    "현재 버전은 VIVE Tracker 3.0과 Valve Index Controller만 스왑을 허용합니다.",
                )
        elif rep.safe_for_flash and rep.safe_mode == "ready_bootloader":
            self.combo_board.setEnabled(True)
            self._set_banner(
                "BannerWarn",
                "Bootloader 복구 모드(28DE:2301) 감지 — 단일 기기 안전 확인됨",
                "부트로더에서는 HWID 자동 식별이 불가합니다. 먼저 'Borealis + Aurora 적용'을 선택하면 "
                "오선택 시에도 핀·FPGA 구동 전 안전하게 부트로더로 복귀해 하드웨어를 보호합니다.",
            )
        else:
            self.combo_board.setEnabled(True)
            self._set_banner(
                "BannerBlocked",
                "플래싱 안전 인터락 차단 중",
                "\n".join(rep.block_reasons) or "단일 지원 기기 연결을 확인하세요.",
            )

        fallback_msg = outcome.inspect_error or (
            "Bootloader 모드 (상세 콘솔 미지원)" if rep.safe_mode == "ready_bootloader" else "-"
        )
        self._render_inspection_panel(snap, verdict, fallback_msg=fallback_msg)
        self._update_action_buttons()

    def _render_inspection_panel(
        self,
        snap: object | None,
        verdict: object | None,
        *,
        fallback_msg: str = "-",
    ) -> None:
        if snap is not None and verdict is not None:
            self.lbl_device.setText(f"{snap.identity.label}  ({snap.identity.sensor_name})")
            self.lbl_serial.setText(f"{snap.serial}  /  HWID 0x{snap.identity.hwid:08X}")
            self.lbl_verdict.setText(verdict.summary)

            app_lines = [
                verdict.app_label,
                f"{verdict.app_hash_match}  (빌드: {snap.version_report.fw_date_utc})",
            ]
            if snap.is_borealis:
                remote_sha, remote_short, _r_date, _r_msg = self._effective_remote_commit()
                bt = snap.identity.profile.board_type if snap.identity.profile else ""
                latest_local_b = self.store.latest_build(bt) if bt else None
                inst_sha = (verdict.installed_commit_sha or "").lower()
                if inst_sha and remote_sha:
                    if inst_sha == remote_sha.lower():
                        app_lines.append("✓ GitHub master 최신 커밋과 일치")
                    else:
                        app_lines.append(
                            f"⬆️ 업데이트 가능: 기기 {verdict.installed_short_sha} → GitHub 최신 {remote_short}"
                        )
                elif inst_sha and latest_local_b and str(latest_local_b.get("commit_sha") or "").lower() != inst_sha:
                    app_lines.append(
                        f"⬆️ 로컬 최신 빌드({latest_local_b['short_sha']})로 업데이트 가능"
                    )
                elif not inst_sha and remote_short:
                    app_lines.append(f"ℹ️ GitHub 최신 커밋: {remote_short} (로컬 빌드 후 비교 가능)")
            self.lbl_app_info.setText("\n".join(app_lines))
            self.lbl_ice_info.setText(f"{verdict.ice40_label}\n{verdict.ice40_hash_match}")
            radio_text = (
                f"{verdict.radio_label}\n{verdict.radio_detail}"
                if verdict.radio_detail
                else verdict.radio_label
            )
            self._set_radio_label(verdict.radio_kind, radio_text)

            tel_parts: list[str] = []
            if snap.beam_status:
                bs = snap.beam_status
                awake = (
                    f"{bs.awake_sensors:.1f}/{bs.total_sensors} 센서 기상"
                    if bs.awake_sensors is not None and bs.total_sensors
                    else ""
                )
                tel_parts.append(
                    f"Beam Scheduling: {bs.mode} ({bs.state}, {bs.motion}) {awake}".strip()
                )
            if snap.battery and snap.battery.percent is not None:
                ma = f", {snap.battery.average_ma} mA" if snap.battery.average_ma is not None else ""
                mv = f", {snap.battery.voltage_mv} mV" if snap.battery.voltage_mv is not None else ""
                tel_parts.append(f"배터리: {snap.battery.percent}%{mv}{ma}")
            self.lbl_telemetry.setText("  |  ".join(tel_parts) if tel_parts else "-")
        else:
            self.lbl_device.setText("-")
            self.lbl_serial.setText("-")
            self.lbl_verdict.setText(fallback_msg)
            self.lbl_app_info.setText("-")
            self.lbl_ice_info.setText("-")
            self._set_radio_label("unknown", "-")
            self.lbl_telemetry.setText("-")

    def _set_radio_label(self, radio_kind: str, text: str) -> None:
        obj_name = (
            "RadioDoorman"
            if radio_kind == "doorman"
            else "RadioStock"
            if radio_kind == "stock"
            else "RadioUnknown"
        )
        self.lbl_radio_info.setObjectName(obj_name)
        self.lbl_radio_info.style().unpolish(self.lbl_radio_info)
        self.lbl_radio_info.style().polish(self.lbl_radio_info)
        self.lbl_radio_info.setText(text)

    def _set_banner(self, obj_name: str, title: str, detail: str) -> None:
        self.banner_frame.setObjectName(obj_name)
        self.banner_frame.style().unpolish(self.banner_frame)
        self.banner_frame.style().polish(self.banner_frame)
        self.banner_title.setText(title)
        self.banner_detail.setText(detail)

    def _update_action_buttons(self) -> None:
        if self.busy or self.last_scan is None:
            self.btn_swap_borealis.setEnabled(False)
            self.btn_swap_stock.setEnabled(False)
            self.btn_backup.setEnabled(False)
            return

        rep = self.last_scan.interlock
        snap = self.last_scan.snapshot
        bt = self._selected_board_type()

        can_backup = rep.safe_for_flash and rep.safe_mode == "ready_app" and snap is not None
        self.btn_backup.setEnabled(can_backup)

        device_ok = False
        if rep.safe_for_flash:
            if rep.safe_mode == "ready_app" and snap is not None and snap.identity.is_poc_supported:
                device_ok = True
                assert snap.identity.profile is not None
                bt = snap.identity.profile.board_type
            elif rep.safe_mode == "ready_bootloader":
                device_ok = True

        has_lwu = self.steamvr is not None and self.steamvr.lwu_exe is not None

        # Borealis + Aurora readiness
        latest_b = self.store.latest_build(bt)
        aur_files = self.store.get_aurora_info().get("files", {})
        aur_entry = aur_files.get(bt, {})
        borealis_ready = bool(
            latest_b
            and Path(latest_b["fw_path"]).is_file()
            and aur_entry.get("path")
            and Path(aur_entry["path"]).is_file()
        )

        # Stock readiness (block blind Stock rollback in Bootloader mode unless serial was previously HWID-verified)
        stock_sel = self.stock_cache.get(bt)
        stock_ready = bool(stock_sel and stock_sel.is_complete)
        stock_allowed_in_mode = True
        if rep.safe_mode == "ready_bootloader":
            dev = rep.target_device
            known_bt = (
                self.store.get_known_device_board(dev.serial)
                if (dev is not None and is_unique_serial(dev.serial))
                else None
            )
            stock_allowed_in_mode = known_bt == bt
            if not stock_allowed_in_mode:
                self.btn_swap_stock.setToolTip(
                    "Bootloader 모드에서는 미확인 기기의 순정 크로스플래싱 방지를 위해 잠겨 있습니다. "
                    "먼저 Borealis로 안전 복구(HWID 검증) 후 순정 롤백을 진행하세요."
                )
            else:
                self.btn_swap_stock.setToolTip("")
        else:
            self.btn_swap_stock.setToolTip("")

        self.btn_swap_borealis.setEnabled(device_ok and has_lwu and borealis_ready)
        self.btn_swap_stock.setEnabled(device_ok and has_lwu and stock_ready and stock_allowed_in_mode)

        # Actionable 1-line hint so users always know why swap buttons are enabled or locked
        if not device_ok:
            self._set_style_id(self.lbl_swap_hint, "SwapHintLabel")
            self.lbl_swap_hint.setText(
                "상단 안전 인터락을 통과한 단일 지원 기기가 연결되면 스왑 버튼이 활성화됩니다."
            )
        elif not has_lwu:
            self._set_style_id(self.lbl_swap_hint, "SwapHintLabel")
            self.lbl_swap_hint.setText(
                "SteamVR의 lighthouse_watchman_update.exe를 찾지 못했습니다. 섹션 4에서 SteamVR 폴더를 지정하세요."
            )
        elif not borealis_ready and not stock_ready:
            self._set_style_id(self.lbl_swap_hint, "SwapHintLabel")
            self.lbl_swap_hint.setText(
                "섹션 3에서 Borealis+Aurora를 빌드하거나 섹션 4에서 순정 펌웨어를 준비하면 스왑할 수 있습니다."
            )
        elif not borealis_ready:
            self._set_style_id(self.lbl_swap_hint, "SwapHintLabel")
            self.lbl_swap_hint.setText(
                "순정 롤백 가능 · Borealis 적용을 위해 섹션 3에서 최신 Pull & 빌드를 완료하세요."
            )
        elif not stock_ready:
            self._set_style_id(self.lbl_swap_hint, "SwapHintReady")
            self.lbl_swap_hint.setText(
                "Borealis+Aurora 적용 준비 완료 · 순정 롤백이 필요하면 섹션 4에서 순정 펌웨어를 다운로드하세요."
            )
        elif not stock_allowed_in_mode:
            self._set_style_id(self.lbl_swap_hint, "SwapHintReady")
            self.lbl_swap_hint.setText(
                "Bootloader 안전 복구: 먼저 'Borealis + Aurora 적용'으로 HWID 검증 후 순정 롤백할 수 있습니다."
            )
        else:
            self._set_style_id(self.lbl_swap_hint, "SwapHintReady")
            self.lbl_swap_hint.setText(
                "준비 완료 — Borealis+Aurora 적용 및 순정 SteamVR 롤백을 모두 안전하게 실행할 수 있습니다."
            )

    # ------------------------------------------------------------------ Actions
    def _manual_backup_calibration(self) -> None:
        if self.busy or self._in_modal_action:
            return
        if not self.last_scan or not self.last_scan.interlock.target_device or not self.last_scan.snapshot:
            return
        dev = self.last_scan.interlock.target_device
        snap = self.last_scan.snapshot
        self._in_modal_action = True
        self._set_busy(True, lock_reason="캘리브레이션 백업 중")
        self._set_banner(
            "BannerWarn",
            "🔒 캘리브레이션(stored_conf) 백업 진행 중",
            "완료될 때까지 USB 케이블을 뽑지 마세요.",
        )
        self._wait_for_active_scan()
        try:
            with WatchmanClient.open(snap.usb_path or dev.primary_path, snap.serial) as cli:
                comp, text = cli.read_stored_config()
            sha = hashlib.sha256(comp).hexdigest()
            ts = time.strftime("%Y%m%d-%H%M%S")
            safe_sn = "".join(c if c.isalnum() or c in "-_" else "_" for c in snap.serial)
            z_path = self.paths.backups_dir / f"{safe_sn}_{ts}.stored_conf.zlib"
            j_path = self.paths.backups_dir / f"{safe_sn}_{ts}.stored_conf.json"
            _atomic_write_bytes(z_path, comp)
            _atomic_write_text(j_path, text)
            self.store.record_device_backup(snap.serial, j_path, backup_sha256=sha)
            self.append_log(f"캘리브레이션 원자적 백업 저장 완료 (SHA256={sha[:12]}...): {j_path}")
            QMessageBox.information(self, "백업 완료", f"캘리브레이션 JSON이 안전하게 저장되었습니다:\n{j_path}")
        except (WatchmanHidError, OSError) as exc:
            QMessageBox.critical(self, "백업 실패", str(exc))
        finally:
            self._in_modal_action = False
            self._set_busy(False)
            self.trigger_scan(force_inspect=True)

    def _start_sync_and_build(self) -> None:
        if self.busy or self._in_modal_action:
            return
        self._set_busy(True, lock_reason="동기화/빌드 중")
        self.progress_bar.setRange(0, 0)
        self.lbl_progress.setText("GitHub 동기화 및 빌드 시작...")
        self.append_log("=== Borealis 최신 Pull & 네이티브 빌드 시작 ===")

        targets = tuple(p.board_type for p in POC_PROFILES)
        self._build_worker = SyncAndBuildWorker(self.paths, self.store, targets)
        self._build_worker.log_line.connect(self.append_log)
        self._build_worker.progress.connect(self._on_progress)
        self._build_worker.succeeded.connect(self._on_build_succeeded)
        self._build_worker.failed.connect(self._on_build_failed)
        self._build_worker.start()

    def _on_progress(self, label: str, done: int, total: int) -> None:
        self.lbl_progress.setText(label)
        if total > 0:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(min(done, total))
        else:
            self.progress_bar.setRange(0, 0)

    def _on_build_succeeded(self, outcome: SyncAndBuildOutcome) -> None:
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.lbl_progress.setText("동기화 및 빌드 완료")
        # Immediately reflect synced state in upstream_status badge if it matches
        if self.upstream_status is not None:
            src_sha = outcome.source.commit.sha.lower()
            rem_sha = self.upstream_status.remote_commit.sha.lower()
            src_match = src_sha == rem_sha
            aur_match = (
                self.upstream_status.remote_aurora is not None
                and self.upstream_status.remote_aurora.tag_name == outcome.aurora.tag_name
            )
            self.upstream_status = replace(
                self.upstream_status,
                local_commit_sha=outcome.source.commit.sha,
                source_update_available=(not src_match),
                compare_status=("up_to_date" if src_match else self.upstream_status.compare_status),
                ahead_by=(0 if src_match else self.upstream_status.ahead_by),
                local_aurora_tag=outcome.aurora.tag_name,
                local_aurora_sha256=outcome.aurora.asset_sha256,
                aurora_update_available=(not aur_match) if self.upstream_status.remote_aurora else False,
            )
        self._refresh_local_build_cards()
        QApplication.processEvents()
        reuse_note = (
            "\n\n(이미 최신 커밋의 검증된 로컬 빌드가 존재해 재컴파일을 생략했습니다.)"
            if len(outcome.reused_boards) == len(outcome.artifacts) and outcome.artifacts
            else ""
        )
        QMessageBox.information(
            self,
            "빌드 완료",
            f"Borealis 최신 소스({outcome.source.commit.short_sha})와 "
            f"Aurora FPGA({outcome.aurora.tag_name}) 준비가 완료되었습니다!" + reuse_note,
        )
        self._set_busy(False)
        self.trigger_scan(force_inspect=True)
        if self.upstream_status is None or self.upstream_status.any_update_available:
            self.trigger_update_check(silent=True, check_upstream=True, check_app=False)

    def _on_build_failed(self, err: str) -> None:
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.lbl_progress.setText("빌드 실패")
        QApplication.processEvents()
        QMessageBox.critical(self, "동기화 / 빌드 오류", err)
        self._set_busy(False)

    def _start_swap(self, target_mode: str) -> None:
        if self.busy or self._in_modal_action:
            return
        if not self.last_scan or not self.steamvr:
            return
        rep = self.last_scan.interlock
        snap = self.last_scan.snapshot
        is_bl = rep.safe_mode == "ready_bootloader"
        bt = (
            snap.identity.profile.board_type
            if (snap and snap.identity.profile)
            else self._selected_board_type()
        )
        profile = ALL_PROFILES[bt]

        if target_mode == "borealis":
            b = self.store.latest_build(bt)
            aur = self.store.get_aurora_info()
            aur_file = aur.get("files", {}).get(bt, {})
            if not b or not aur_file:
                QMessageBox.warning(self, "준비 미완료", "먼저 GitHub Pull & 네이티브 빌드를 완료하세요.")
                return
            app_fw = Path(b["fw_path"])
            ice_fw = Path(aur_file["path"])
            commit_sha = b.get("commit_sha")
            aurora_tag = aur.get("tag_name")
            mode_kor = f"Borealis ({b['short_sha']}) + Aurora ({aurora_tag})"
        else:
            sel = self.stock_cache.get(bt)
            if not sel or not sel.is_complete or not sel.app_fw or not sel.ice40_fw:
                QMessageBox.warning(self, "순정 파일 미지정", "순정 App 및 iCE40 `.fw` 파일을 먼저 지정하세요.")
                return
            assert sel.app_fw.path and sel.ice40_fw.path
            app_fw = sel.app_fw.path
            ice_fw = sel.ice40_fw.path
            commit_sha = None
            aurora_tag = None
            mode_kor = "순정 SteamVR 펌웨어 (Stock)"

        radio_note = (
            f"\n  • Radio: {snap.radio_status.label} (교체 안 함 — 그대로 유지)"
            if (snap is not None and snap.radio_status.version is not None)
            else ""
        )
        extra_warn = (
            "\n\n⚠️ 현재 Bootloader 모드이므로 선택한 기종이 실제 연결된 기기와 정확히 일치하는지 반드시 확인하세요!"
            if is_bl
            else ""
        )
        # Pause background polling & block re-entrancy while the confirmation dialog is open
        self._in_modal_action = True
        self._poll_timer.stop()
        try:
            reply = QMessageBox.question(
                self,
                "펌웨어 스왑 확인",
                f"대상 기종: {profile.display_name}\n"
                f"적용 대상: {mode_kor}\n"
                f"  • iCE40: {ice_fw.name}\n"
                f"  • App:   {app_fw.name}"
                f"{radio_note}\n\n"
                "진행 중 USB 케이블을 절대 뽑지 마세요. 시작할까요?" + extra_warn,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
        finally:
            self._in_modal_action = False

        if reply != QMessageBox.StandardButton.Yes:
            if not self.busy:
                self._poll_timer.start()
            return

        plan = SwapPlan(
            target_mode=target_mode,
            board_type=bt,
            ice40_fw_path=ice_fw,
            app_fw_path=app_fw,
            commit_sha=commit_sha,
            aurora_tag=aurora_tag,
            allow_bootloader_entry=is_bl,
        )
        self._set_busy(True, lock_reason="플래싱 진행 중")
        self._set_banner(
            "BannerWarn",
            "🔒 펌웨어 플래싱 진행 중 — 종료 및 모든 조작 잠금됨",
            "완료될 때까지 USB 케이블을 뽑거나 PC 전원을 끄지 마세요. "
            "안전을 위해 모든 버튼 · 창 닫기(X/Alt+F4) · PC 자동 절전이 일시 잠금되었습니다.",
        )
        self.lbl_verdict.setText("플래싱 진행 중... (완료 시 자동 갱신)")
        self._wait_for_active_scan()
        self.progress_bar.setRange(0, 6)
        self.progress_bar.setValue(0)
        self.append_log(f"=== 스왑 시작: {profile.display_name} → {mode_kor} ===")

        self._swap_worker = SwapWorker(self.paths, self.store, self.steamvr, plan)
        self._swap_worker.log_line.connect(self.append_log)
        self._swap_worker.step_changed.connect(
            lambda cur, tot, ttl: self._on_progress(f"[{cur}/{tot}] {ttl}", cur, tot)
        )
        self._swap_worker.succeeded.connect(self._on_swap_succeeded)
        self._swap_worker.failed.connect(self._on_swap_failed)
        self._swap_worker.start()

    def _on_swap_succeeded(self, res: SwapResult) -> None:
        # Immediately render the verified post-flash snapshot in Section 2 BEFORE showing
        # the completion popup so the user never sees stale pre-flash firmware info.
        self._render_inspection_panel(res.post_snapshot, res.verdict)
        if res.post_snapshot.identity.is_poc_supported and res.post_snapshot.identity.profile:
            self._set_banner(
                "BannerSafe",
                f"안전 인터락 통과 — 단일 지원 기기 연결됨: {res.post_snapshot.identity.label}",
                "펌웨어 스왑 및 사후 CRC-32 검증이 완료되었습니다.",
            )
        self.progress_bar.setRange(0, 6)
        self.progress_bar.setValue(6)
        self.lbl_progress.setText("펌웨어 스왑 및 CRC-32 사후 검증 완료!")
        QApplication.processEvents()

        warn_txt = ("\n\n참고:\n• " + "\n• ".join(res.warnings)) if res.warnings else ""
        QMessageBox.information(
            self,
            "스왑 완료",
            f"펌웨어 스왑과 해시(CRC-32) 검증이 완료되었습니다!\n\n"
            f"기기 S/N: {res.serial}\n최종 상태: {res.verdict.summary}" + warn_txt,
        )
        self._set_busy(False)
        # Refresh USB topology + live telemetry cleanly in the background
        self.trigger_scan(force_inspect=True)

    def _on_swap_failed(self, err: str) -> None:
        self._render_inspection_panel(None, None, fallback_msg="스왑 중단 — 기기 상태 재확인 중...")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.lbl_progress.setText("스왑 중단 / 오류 발생")
        QApplication.processEvents()
        QMessageBox.critical(
            self,
            "펌웨어 스왑 오류",
            f"스왑 중 오류가 발생했습니다:\n\n{err}\n\n"
            "기기가 Bootloader 모드(빨간 LED 고속 점멸)에 남아 있다면 다시 스왑/롤백을 재시도할 수 있습니다.",
        )
        self._set_busy(False)
        self.trigger_scan(force_inspect=True)
