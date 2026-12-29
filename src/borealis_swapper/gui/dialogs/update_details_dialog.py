"""Tabbed dialog showing upstream Nyabsi/Borealis commits and BorealisSwapper release notes."""

from __future__ import annotations

import html

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QPushButton,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from borealis_swapper import __version__
from borealis_swapper.config import (
    APP_RELEASES_URL,
    AURORA_RELEASES_URL,
    BOREALIS_BRANCH,
    BOREALIS_REPO_URL,
)
from borealis_swapper.core.app_updater import AppUpdateStatus
from borealis_swapper.core.github_sync import UpstreamUpdateStatus, format_iso_date_short
from borealis_swapper.gui.viewmodels import format_bytes_human


def open_https_url(url: str) -> None:
    """Safely open an external HTTPS link in the user's default browser."""
    if url and url.startswith("https://"):
        QDesktopServices.openUrl(QUrl(url))


def render_upstream_changelog_html(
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
        aur_href = (
            upstream.remote_aurora.html_url
            if upstream.remote_aurora.html_url.startswith("https://")
            else AURORA_RELEASES_URL
        )
        aur_line = (
            f"{html.escape(local_aur_tag)} → 최신 "
            f"<a href='{html.escape(aur_href)}'><b>{html.escape(upstream.remote_aurora.tag_name)}</b></a> "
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


def render_app_release_html(app_status: AppUpdateStatus | None) -> str:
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
        f"{html.escape(rel.exe_asset_name or 'BorealisSwapper.exe')} ({format_bytes_human(rel.exe_size)})"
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
    ) -> None:
        super().__init__(parent)
        self.install_requested = False
        self.btn_install: QPushButton | None = None
        self.setWindowTitle("업데이트 상세 및 변경 내역")
        self.resize(700, 520)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        tabs = QTabWidget()

        tab_up = QWidget()
        up_lay = QVBoxLayout(tab_up)
        up_lay.setContentsMargins(6, 6, 6, 6)
        up_lay.setSpacing(8)
        up_browser = QTextBrowser()
        up_browser.setOpenExternalLinks(True)
        up_browser.setHtml(render_upstream_changelog_html(upstream, local_source, local_aurora))
        up_lay.addWidget(up_browser, 1)

        up_btns = QHBoxLayout()
        btn_open_cmp = QPushButton("GitHub에서 Borealis 커밋 열기")
        cmp_url = upstream.compare_url if upstream else f"{BOREALIS_REPO_URL}/commits/{BOREALIS_BRANCH}"
        btn_open_cmp.clicked.connect(lambda: open_https_url(cmp_url))
        up_btns.addWidget(btn_open_cmp)

        btn_open_aur = QPushButton("GitHub에서 Aurora 릴리스 열기")
        aur_url = (
            upstream.remote_aurora.html_url
            if (upstream and upstream.remote_aurora and upstream.remote_aurora.html_url.startswith("https://"))
            else AURORA_RELEASES_URL
        )
        btn_open_aur.clicked.connect(lambda: open_https_url(aur_url))
        up_btns.addWidget(btn_open_aur)
        up_btns.addStretch(1)
        up_lay.addLayout(up_btns)
        tabs.addTab(tab_up, "원본 Borealis / Aurora 변경 내역")

        tab_app = QWidget()
        app_lay = QVBoxLayout(tab_app)
        app_lay.setContentsMargins(6, 6, 6, 6)
        app_lay.setSpacing(8)
        app_browser = QTextBrowser()
        app_browser.setOpenExternalLinks(True)
        app_browser.setHtml(render_app_release_html(app_status))
        app_lay.addWidget(app_browser, 1)

        app_btns = QHBoxLayout()
        rel_url = (
            app_status.latest_release.html_url
            if (app_status and app_status.latest_release)
            else APP_RELEASES_URL
        )
        btn_open_rel = QPushButton("GitHub Releases 열기")
        btn_open_rel.clicked.connect(lambda: open_https_url(rel_url))
        app_btns.addWidget(btn_open_rel)
        app_btns.addStretch(1)

        if app_status and app_status.update_available and app_status.can_self_install:
            btn_install = QPushButton("지금 업데이트 설치")
            btn_install.setObjectName("PrimaryButton")

            def _trigger() -> None:
                self.install_requested = True
                self.accept()

            btn_install.clicked.connect(_trigger)
            self.btn_install = btn_install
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
