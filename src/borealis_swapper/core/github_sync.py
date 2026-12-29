"""GitHub sync for Borealis source code (Git or zero-Git zipball fallback) and Aurora FPGA releases."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from borealis_swapper import __version__
from borealis_swapper.config import (
    AURORA_API_BASE,
    AURORA_RELEASES_URL,
    BOREALIS_API_BASE,
    BOREALIS_BRANCH,
    BOREALIS_GIT_URL,
    BOREALIS_OWNER,
    BOREALIS_REPO,
    BOREALIS_REPO_URL,
    STOCK_DUMP_SPECS,
    VERIFIED_BOREALIS_COMMIT,
    VERIFIED_BOREALIS_COMMIT_DATE,
    VIVE_TRACKER_2_SLEEP_FPGA_SHA256,
    VIVE_TRACKER_2_STOCK_V219_FPGA_SHA256,
    StockDumpFileSpec,
)
from borealis_swapper.core.device_db import ALL_PROFILES, POC_PROFILES, BoardProfile
from borealis_swapper.core.fw_format import (
    TARGET_APPLICATION,
    TARGET_ICE40,
    FirmwareInfo,
    inspect_fw_file,
)

ProgressCallback = Callable[[str, int, int], None]

USER_AGENT = f"BorealisSwapper/{__version__} (+https://github.com/Nyabsi/Borealis)"
COMMIT_META_FILE = ".borealis_commit.json"
_MAX_ZIPBALL_EXTRACTED_BYTES = 256 * 1024 * 1024
_MAX_AURORA_MEMBER_BYTES = 4 * 1024 * 1024
_GIT_SUBPROCESS_TIMEOUT_S = 120
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")


def sha256_file(path: Path, chunk_size: int = 256 * 1024) -> str:
    """Compute lowercase SHA-256 hex digest using streaming reads (avoids large RAM spikes)."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _replace_with_retry(src: Path, dst: Path) -> None:
    """Atomic file replace with brief retries for transient Windows Defender locks."""
    for attempt in range(4):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 3:
                raise
            time.sleep(0.05)


def _rmtree_readonly_safe(path: Path) -> None:
    """Remove a directory tree even when Windows `.git/objects/pack/*` files are read-only."""
    if not path.exists():
        return

    def _handle_readonly(func, p, _exc_info) -> None:
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        func(p)

    shutil.rmtree(path, onerror=_handle_readonly)


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


class SyncError(RuntimeError):
    """Raised when GitHub API, download, or checksum verification fails."""


@dataclass(frozen=True)
class RemoteCommitInfo:
    sha: str
    short_sha: str
    timestamp_epoch: int
    date_iso: str
    message: str


@dataclass(frozen=True)
class CommitSummary:
    sha: str
    short_sha: str
    timestamp_epoch: int
    date_iso: str
    message: str
    author: str
    html_url: str


@dataclass(frozen=True)
class AuroraReleaseInfo:
    tag_name: str
    asset_name: str
    download_url: str
    expected_sha256: str | None
    published_at: str
    html_url: str


@dataclass(frozen=True)
class UpstreamUpdateStatus:
    remote_commit: RemoteCommitInfo
    local_commit_sha: str | None
    source_update_available: bool
    compare_status: str  # "up_to_date" | "update_available" | "not_synced" | "diverged"
    ahead_by: int | None
    compare_url: str
    recent_commits: tuple[CommitSummary, ...]
    remote_aurora: AuroraReleaseInfo | None
    local_aurora_tag: str | None
    local_aurora_sha256: str | None
    aurora_update_available: bool
    checked_at: int
    aurora_error: str | None = None

    @property
    def any_update_available(self) -> bool:
        return self.source_update_available or self.aurora_update_available


@dataclass(frozen=True)
class SourceSyncResult:
    repo_dir: Path
    commit: RemoteCommitInfo
    method: str  # "git" | "zipball" | "cached"
    updated: bool


@dataclass(frozen=True)
class AuroraSyncResult:
    tag_name: str
    asset_name: str
    asset_sha256: str
    extracted_dir: Path
    fpga_files: dict[str, FirmwareInfo]  # keyed by board_type ("vive_tracker_ver3", "vive_tracker", "index_controller")
    board_errors: dict[str, str] = field(default_factory=dict)  # isolated per-board validation failures


@dataclass(frozen=True)
class StockDumpSyncResult:
    board_type: str
    source_label: str
    commit_sha: str
    dest_dir: Path
    app_fw: FirmwareInfo
    ice40_fw: FirmwareInfo
    downloaded_app: bool
    downloaded_ice40: bool


def _github_api_headers(url: str) -> dict[str, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    }
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https" and parsed.hostname == "api.github.com":
        token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return headers


def _http_json(url: str, timeout: int = 20) -> object:
    req = urllib.request.Request(url, headers=_github_api_headers(url))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 403 and exc.headers and exc.headers.get("X-RateLimit-Remaining") == "0":
            reset_raw = exc.headers.get("X-RateLimit-Reset")
            reset_hint = ""
            if reset_raw and reset_raw.isdigit():
                try:
                    reset_hint = f" (초기화 시각: {time.strftime('%H:%M:%S', time.localtime(int(reset_raw)))})"
                except (OSError, OverflowError, ValueError):
                    pass
            raise SyncError(
                f"GitHub API 시간당 요청 한도(60회)를 초과했습니다{reset_hint}. 잠시 후 다시 시도해 주세요."
            ) from exc
        raise SyncError(f"GitHub API 오류 ({exc.code}): {url}") from exc
    except urllib.error.URLError as exc:
        raise SyncError(f"네트워크 연결 실패 ({url}): {exc.reason}") from exc


def download_file_verified(
    urls: tuple[str, ...] | list[str],
    dest: Path,
    expected_sha256: str | None = None,
    label: str = "다운로드",
    progress: ProgressCallback | None = None,
    timeout: int = 60,
) -> str:
    """Download a file from the first working HTTPS URL with streaming progress and SHA-256 verification."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    last_error: Exception | None = None

    for url in urls:
        if not url.startswith("https://"):
            last_error = SyncError(f"안전하지 않은 다운로드 URL 차단 (HTTPS 필수): {url}")
            continue
        tmp: Path | None = None
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                final_url = resp.geturl() if hasattr(resp, "geturl") else ""
                if isinstance(final_url, str) and final_url and not final_url.startswith("https://"):
                    raise SyncError(f"HTTPS 외 리다이렉트 차단: {final_url}")
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                hasher = hashlib.sha256()
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=dest.parent,
                    prefix=f".{dest.name}_",
                    suffix=".part",
                    delete=False,
                ) as out:
                    tmp = Path(out.name)
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        hasher.update(chunk)
                        done += len(chunk)
                        if progress:
                            progress(label, done, total)
                    out.flush()
            actual_sha = hasher.hexdigest().lower()
            if expected_sha256 and actual_sha != expected_sha256.lower():
                if tmp is not None:
                    tmp.unlink(missing_ok=True)
                raise SyncError(
                    f"SHA-256 검증 실패 ({dest.name}): expected {expected_sha256}, got {actual_sha}"
                )
            assert tmp is not None
            _replace_with_retry(tmp, dest)
            tmp = None
            return actual_sha
        except (urllib.error.URLError, OSError, SyncError) as exc:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
            last_error = exc
            continue

    raise SyncError(f"{label} 실패: {last_error}")


def _parse_iso_epoch(iso_str: str) -> int:
    s = iso_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return int(_dt.datetime.fromisoformat(s).timestamp())


def format_iso_date_short(iso_str: str) -> str:
    """Format an ISO-8601 timestamp into concise local-friendly YYYY-MM-DD HH:MM UTC."""
    if not iso_str:
        return "-"
    try:
        epoch = _parse_iso_epoch(iso_str)
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(epoch))
    except (ValueError, OSError, OverflowError):
        return iso_str


def _parse_commit_item(item: dict) -> CommitSummary:
    sha = str(item["sha"])
    commit_obj = item.get("commit") if isinstance(item.get("commit"), dict) else {}
    committer = commit_obj.get("committer") or commit_obj.get("author") or {}
    author_obj = commit_obj.get("author") or committer or {}
    date_iso = str(committer.get("date") or author_obj.get("date") or "")
    epoch = _parse_iso_epoch(date_iso) if date_iso else 0
    raw_msg = str(commit_obj.get("message") or "")
    msg = raw_msg.splitlines()[0].strip() if raw_msg else ""
    author = str(author_obj.get("name") or "")
    if not author and isinstance(item.get("author"), dict):
        author = str(item["author"].get("login") or "")
    html_url = str(item.get("html_url") or f"{BOREALIS_REPO_URL}/commit/{sha}")
    return CommitSummary(
        sha=sha,
        short_sha=sha[:7],
        timestamp_epoch=epoch,
        date_iso=date_iso,
        message=msg,
        author=author,
        html_url=html_url,
    )


def fetch_borealis_commit(ref: str = BOREALIS_BRANCH) -> RemoteCommitInfo:
    """Fetch metadata for a specific `Nyabsi/Borealis` branch or 40-char commit SHA."""
    encoded_ref = urllib.parse.quote(ref.strip(), safe="")
    data = _http_json(f"{BOREALIS_API_BASE}/commits/{encoded_ref}")
    if not isinstance(data, dict) or "sha" not in data:
        raise SyncError("GitHub 커밋 응답 형식이 올바르지 않습니다.")
    summary = _parse_commit_item(data)
    return RemoteCommitInfo(
        sha=summary.sha,
        short_sha=summary.short_sha,
        timestamp_epoch=summary.timestamp_epoch,
        date_iso=summary.date_iso,
        message=summary.message,
    )


def fetch_latest_borealis_commit() -> RemoteCommitInfo:
    return fetch_borealis_commit(BOREALIS_BRANCH)


def _select_aurora_release_from_list(
    releases: list[object],
    *,
    require_aurora_in_name: bool,
    default_html_url: str,
) -> AuroraReleaseInfo | None:
    """Pick the latest non-draft Aurora release zip (preferring stable releases and `*aurora*.zip`)."""
    non_draft = [rel for rel in releases if isinstance(rel, dict) and not rel.get("draft")]
    ordered = [r for r in non_draft if not r.get("prerelease")] + [
        r for r in non_draft if r.get("prerelease")
    ]
    for rel in ordered:
        raw_assets = [a for a in (rel.get("assets") or []) if isinstance(a, dict)]
        zip_assets = [a for a in raw_assets if str(a.get("name", "")).lower().endswith(".zip")]
        preferred = [a for a in zip_assets if "aurora" in str(a.get("name", "")).lower()]
        candidates = preferred if (preferred or require_aurora_in_name) else zip_assets
        for asset in candidates:
            name = str(asset.get("name", ""))
            tag_name = str(rel.get("tag_name") or "unknown")
            download_url = str(asset.get("browser_download_url") or "")
            if not download_url.startswith("https://"):
                raise SyncError(f"안전하지 않은 Aurora 다운로드 URL입니다: {download_url}")
            digest_field = str(asset.get("digest") or "")
            expected_sha = (
                digest_field.split(":", 1)[1].lower()
                if digest_field.startswith("sha256:")
                else None
            )
            return AuroraReleaseInfo(
                tag_name=tag_name,
                asset_name=Path(name).name,
                download_url=download_url,
                expected_sha256=expected_sha,
                published_at=str(rel.get("published_at") or ""),
                html_url=str(rel.get("html_url") or default_html_url),
            )
    return None


def fetch_latest_aurora_release() -> AuroraReleaseInfo:
    """Query `Nyabsi/Aurora` GitHub Releases for the latest Aurora FPGA zip asset without downloading it."""
    releases = _http_json(f"{AURORA_API_BASE}/releases")
    if not isinstance(releases, list):
        raise SyncError("Nyabsi/Aurora GitHub 릴리스 목록 형식이 올바르지 않습니다.")

    found = _select_aurora_release_from_list(
        releases,
        require_aurora_in_name=False,
        default_html_url=AURORA_RELEASES_URL,
    )
    if found is not None:
        return found

    raise SyncError("Nyabsi/Aurora GitHub Releases에서 Aurora FPGA zip 자산을 찾지 못했습니다.")


def check_upstream_updates(
    *,
    local_commit_sha: str | None = None,
    local_aurora_tag: str | None = None,
    local_aurora_sha256: str | None = None,
    max_commits: int = 12,
) -> UpstreamUpdateStatus:
    """Check `Nyabsi/Borealis` master commits and Aurora FPGA releases against local state."""
    per_page = max(1, min(int(max_commits), 30))
    raw_commits = _http_json(
        f"{BOREALIS_API_BASE}/commits?sha={BOREALIS_BRANCH}&per_page={per_page}"
    )
    if not isinstance(raw_commits, list) or not raw_commits:
        raise SyncError("GitHub 커밋 목록 응답이 비어 있거나 올바르지 않습니다.")

    parsed_commits = tuple(
        _parse_commit_item(item)
        for item in raw_commits
        if isinstance(item, dict) and item.get("sha")
    )
    if not parsed_commits:
        raise SyncError("GitHub 커밋 목록에서 유효한 커밋을 찾지 못했습니다.")

    head = parsed_commits[0]
    remote_commit = RemoteCommitInfo(
        sha=head.sha,
        short_sha=head.short_sha,
        timestamp_epoch=head.timestamp_epoch,
        date_iso=head.date_iso,
        message=head.message,
    )

    norm_local = (local_commit_sha or "").strip().lower() or None
    compare_url = f"{BOREALIS_REPO_URL}/commits/{BOREALIS_BRANCH}"
    display_commits: tuple[CommitSummary, ...] = parsed_commits
    source_update_available = False
    compare_status = "up_to_date"
    ahead_by: int | None = 0

    if norm_local is None:
        source_update_available = True
        compare_status = "not_synced"
        ahead_by = None
        display_commits = parsed_commits
    elif norm_local == head.sha.lower():
        source_update_available = False
        compare_status = "up_to_date"
        ahead_by = 0
        display_commits = parsed_commits[:8]
    else:
        source_update_available = True
        compare_status = "update_available"
        # Fast path: if local_sha is already in the recent commits window, avoid an extra API call.
        match_idx = next(
            (i for i, c in enumerate(parsed_commits) if c.sha.lower() == norm_local),
            None,
        )
        if match_idx is not None:
            ahead_by = match_idx
            display_commits = parsed_commits[:match_idx]
            compare_url = f"{BOREALIS_REPO_URL}/compare/{norm_local[:12]}...{head.short_sha}"
        else:
            ahead_by = None
            try:
                cmp_data = _http_json(f"{BOREALIS_API_BASE}/compare/{norm_local}...{head.sha}")
                if isinstance(cmp_data, dict):
                    st = str(cmp_data.get("status") or "")
                    cmp_html = str(cmp_data.get("html_url") or "")
                    if cmp_html.startswith("https://"):
                        compare_url = cmp_html
                    cmp_commits_raw = cmp_data.get("commits")
                    if isinstance(cmp_commits_raw, list) and cmp_commits_raw:
                        parsed_cmp = [
                            _parse_commit_item(c)
                            for c in reversed(cmp_commits_raw)
                            if isinstance(c, dict) and c.get("sha")
                        ]
                        if parsed_cmp:
                            display_commits = tuple(parsed_cmp[:20])
                    if st == "identical":
                        source_update_available = False
                        compare_status = "up_to_date"
                        ahead_by = 0
                    elif st == "ahead":
                        source_update_available = True
                        compare_status = "update_available"
                        ahead_by = int(cmp_data.get("ahead_by") or 0)
                    elif st in ("diverged", "behind"):
                        source_update_available = True
                        compare_status = "diverged"
                        ahead_by = int(cmp_data.get("ahead_by") or 0)
            except SyncError:
                # Rewritten history / 404 / transient compare error: still report update cleanly.
                ahead_by = None
                display_commits = parsed_commits

    remote_aurora: AuroraReleaseInfo | None = None
    aurora_error: str | None = None
    aurora_update_available = False
    try:
        remote_aurora = fetch_latest_aurora_release()
        norm_tag = (local_aurora_tag or "").strip()
        norm_sha = (local_aurora_sha256 or "").strip().lower()
        if not norm_tag or norm_tag != remote_aurora.tag_name:
            aurora_update_available = True
        elif remote_aurora.expected_sha256 and norm_sha and norm_sha != remote_aurora.expected_sha256:
            aurora_update_available = True
    except SyncError as exc:
        aurora_error = str(exc)

    return UpstreamUpdateStatus(
        remote_commit=remote_commit,
        local_commit_sha=norm_local,
        source_update_available=source_update_available,
        compare_status=compare_status,
        ahead_by=ahead_by,
        compare_url=compare_url,
        recent_commits=display_commits,
        remote_aurora=remote_aurora,
        local_aurora_tag=(local_aurora_tag or "").strip() or None,
        local_aurora_sha256=(local_aurora_sha256 or "").strip().lower() or None,
        aurora_update_available=aurora_update_available,
        checked_at=int(time.time()),
        aurora_error=aurora_error,
    )


def read_local_commit_meta(repo_dir: Path) -> RemoteCommitInfo | None:
    meta_path = repo_dir / COMMIT_META_FILE
    if meta_path.is_file():
        try:
            d = json.loads(meta_path.read_text(encoding="utf-8"))
            return RemoteCommitInfo(
                sha=d["sha"],
                short_sha=d["sha"][:7],
                timestamp_epoch=int(d["timestamp_epoch"]),
                date_iso=d.get("date_iso", ""),
                message=d.get("message", ""),
            )
        except (OSError, KeyError, ValueError):
            pass

    if (repo_dir / ".git").exists() and shutil.which("git"):
        try:
            cp = subprocess.run(
                ["git", "-C", str(repo_dir), "log", "-1", "--format=%H%n%ct%n%cI%n%s"],
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
                timeout=15,
                env=_git_env(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if cp.returncode == 0:
                lines = cp.stdout.splitlines()
                if len(lines) >= 4:
                    return RemoteCommitInfo(
                        sha=lines[0].strip(),
                        short_sha=lines[0].strip()[:7],
                        timestamp_epoch=int(lines[1].strip()),
                        date_iso=lines[2].strip(),
                        message=lines[3].strip(),
                    )
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return None


def _safe_extract_zip(zf: zipfile.ZipFile, dest_dir: Path) -> None:
    """Safely extract a zip archive while blocking Zip-Slip path traversal, symlinks, and zip bombs."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    root_resolved = dest_dir.resolve()
    total_written = 0
    for member in zf.infolist():
        # Block POSIX symlinks inside archives (mode 0120000)
        unix_mode = (member.external_attr >> 16) & 0o170000
        if unix_mode == 0o120000:
            raise SyncError(f"압축 파일 내 심볼릭 링크가 차단되었습니다: {member.filename}")
        rel = Path(member.filename)
        if rel.is_absolute() or ".." in rel.parts:
            raise SyncError(f"압축 파일 경로 이탈(Zip-Slip)이 차단되었습니다: {member.filename}")
        target = (dest_dir / rel).resolve()
        if target != root_resolved and root_resolved not in target.parents:
            raise SyncError(f"압축 파일 경로 이탈(Zip-Slip)이 차단되었습니다: {member.filename}")
        if member.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member) as src, target.open("wb") as dst:
                while True:
                    chunk = src.read(256 * 1024)
                    if not chunk:
                        break
                    total_written += len(chunk)
                    if total_written > _MAX_ZIPBALL_EXTRACTED_BYTES:
                        raise SyncError("압축 해제 크기가 안전 한도(256MB)를 초과하여 차단했습니다.")
                    dst.write(chunk)


def _write_local_commit_meta(repo_dir: Path, commit: RemoteCommitInfo) -> None:
    (repo_dir / COMMIT_META_FILE).write_text(
        json.dumps(
            {
                "sha": commit.sha,
                "timestamp_epoch": commit.timestamp_epoch,
                "date_iso": commit.date_iso,
                "message": commit.message,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def sync_borealis_source(
    repo_dir: Path,
    progress: ProgressCallback | None = None,
    *,
    commit_sha: str | None = None,
) -> SourceSyncResult:
    """Sync `Nyabsi/Borealis` latest master commit or an exact pinned 40-hex commit SHA.

    Uses `git` when installed, or falls back transparently to GitHub's zipball archive
    so regular Windows users never need to install Git.
    """
    pinned_sha: str | None = None
    if commit_sha is not None:
        pinned_sha = commit_sha.strip().lower()
        if not _HEX40_RE.match(pinned_sha):
            raise SyncError(f"유효하지 않은 Borealis 커밋 SHA 형식입니다: {commit_sha}")

    local = read_local_commit_meta(repo_dir)
    if pinned_sha is not None:
        if local and local.sha.lower() == pinned_sha and (repo_dir / "Makefile").is_file():
            return SourceSyncResult(repo_dir=repo_dir, commit=local, method="cached", updated=False)
        if progress:
            progress(f"GitHub에서 Borealis 검증 커밋({pinned_sha[:7]}) 조회 중...", 0, 0)
        try:
            remote = fetch_borealis_commit(pinned_sha)
        except SyncError:
            # Allow deterministic zipball fallback for the built-in verified commit even under API rate limit.
            if pinned_sha == VERIFIED_BOREALIS_COMMIT.lower():
                remote = RemoteCommitInfo(
                    sha=pinned_sha,
                    short_sha=pinned_sha[:7],
                    timestamp_epoch=_parse_iso_epoch(VERIFIED_BOREALIS_COMMIT_DATE),
                    date_iso=VERIFIED_BOREALIS_COMMIT_DATE,
                    message="verified baseline commit",
                )
            else:
                raise
    else:
        if progress:
            progress("GitHub에서 Borealis 최신 커밋 조회 중...", 0, 0)
        remote = fetch_latest_borealis_commit()

    if local and local.sha.lower() == remote.sha.lower() and (repo_dir / "Makefile").is_file():
        return SourceSyncResult(repo_dir=repo_dir, commit=remote, method="cached", updated=False)

    git_exe = shutil.which("git")
    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    can_use_git = bool(
        git_exe
        and (
            (pinned_sha is None and (not repo_dir.exists() or (repo_dir / ".git").exists()))
            or (pinned_sha is not None and (repo_dir / ".git").exists())
        )
    )

    if can_use_git:
        assert git_exe is not None
        try:
            git_env = _git_env()
            if not (repo_dir / ".git").exists():
                if progress:
                    progress(f"git clone ({remote.short_sha}) 진행 중...", 0, 0)
                repo_dir.parent.mkdir(parents=True, exist_ok=True)
                cp = subprocess.run(
                    [git_exe, "clone", "--depth", "1", "--branch", BOREALIS_BRANCH, BOREALIS_GIT_URL, str(repo_dir)],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    check=False,
                    timeout=_GIT_SUBPROCESS_TIMEOUT_S,
                    env=git_env,
                    creationflags=cflags,
                )
                if cp.returncode != 0:
                    raise SyncError(cp.stderr.strip() or "git clone 실패")
            else:
                fetch_ref = pinned_sha if pinned_sha is not None else BOREALIS_BRANCH
                if progress:
                    progress(f"git pull ({remote.short_sha}) 진행 중...", 0, 0)
                cp1 = subprocess.run(
                    [git_exe, "-C", str(repo_dir), "fetch", "--depth", "1", "origin", fetch_ref],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    check=False,
                    timeout=_GIT_SUBPROCESS_TIMEOUT_S,
                    env=git_env,
                    creationflags=cflags,
                )
                cp2 = subprocess.run(
                    [git_exe, "-C", str(repo_dir), "reset", "--hard", "FETCH_HEAD"],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    check=False,
                    timeout=30,
                    env=git_env,
                    creationflags=cflags,
                )
                if cp1.returncode != 0 or cp2.returncode != 0:
                    raise SyncError((cp1.stderr + "\n" + cp2.stderr).strip() or "git pull 실패")

            # Verify actual checked-out HEAD so COMMIT_META_FILE never drifts from the working tree
            cp_head = subprocess.run(
                [git_exe, "-C", str(repo_dir), "log", "-1", "--format=%H%n%ct%n%cI%n%s"],
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
                timeout=15,
                env=git_env,
                creationflags=cflags,
            )
            actual_commit = remote
            if cp_head.returncode == 0:
                head_lines = cp_head.stdout.splitlines()
                if len(head_lines) >= 4 and len(head_lines[0].strip()) == 40:
                    actual_commit = RemoteCommitInfo(
                        sha=head_lines[0].strip(),
                        short_sha=head_lines[0].strip()[:7],
                        timestamp_epoch=int(head_lines[1].strip()),
                        date_iso=head_lines[2].strip(),
                        message=head_lines[3].strip(),
                    )
            if pinned_sha is not None and actual_commit.sha.lower() != pinned_sha:
                raise SyncError(
                    f"git 체크아웃 커밋 불일치 (expected={pinned_sha[:7]}, actual={actual_commit.short_sha})"
                )
            _write_local_commit_meta(repo_dir, actual_commit)
            return SourceSyncResult(repo_dir=repo_dir, commit=actual_commit, method="git", updated=True)
        except (SyncError, OSError, subprocess.SubprocessError, ValueError):
            # Fall through to zipball if git fails/times out (e.g. broken credential helper on Windows)
            pass

    # Zero-Git fallback: download exact commit zipball from GitHub
    zip_url = f"https://github.com/{BOREALIS_OWNER}/{BOREALIS_REPO}/archive/{remote.sha}.zip"
    with tempfile.TemporaryDirectory(prefix="borealis_src_") as tmpdir:
        zip_path = Path(tmpdir) / f"Borealis-{remote.short_sha}.zip"
        download_file_verified(
            [zip_url],
            zip_path,
            expected_sha256=None,
            label=f"Borealis 소스 ({remote.short_sha}) 다운로드",
            progress=progress,
        )
        extract_root = Path(tmpdir) / "extracted"
        with zipfile.ZipFile(zip_path) as zf:
            _safe_extract_zip(zf, extract_root)

        top_dirs = [p for p in extract_root.iterdir() if p.is_dir()]
        if len(top_dirs) != 1:
            raise SyncError("압축 해제된 Borealis 소스 폴더 구조를 확인할 수 없습니다.")
        extracted_repo = top_dirs[0]

        staging = repo_dir.parent / f".{repo_dir.name}.staging"
        old_bak = repo_dir.parent / f".{repo_dir.name}.old"
        _rmtree_readonly_safe(staging)
        _rmtree_readonly_safe(old_bak)
        shutil.move(str(extracted_repo), str(staging))
        moved_old = False
        try:
            if repo_dir.exists():
                repo_dir.rename(old_bak)
                moved_old = True
            staging.rename(repo_dir)
        except OSError:
            if moved_old and old_bak.exists() and not repo_dir.exists():
                try:
                    old_bak.rename(repo_dir)
                except OSError:
                    pass
            _rmtree_readonly_safe(staging)
            raise
        finally:
            if old_bak.exists() and repo_dir.exists():
                _rmtree_readonly_safe(old_bak)

    _write_local_commit_meta(repo_dir, remote)
    return SourceSyncResult(repo_dir=repo_dir, commit=remote, method="zipball", updated=True)


def _validate_aurora_board_file(
    profile: BoardProfile,
    extracted_files: dict[str, Path],
    target_dir: Path,
) -> FirmwareInfo:
    """Strictly validate a single board's Aurora/CB132 bitstream and clean up on rejection."""
    raw_path: Path | None = None
    for cand_name in profile.aurora_archive_candidates:
        if cand_name in extracted_files and extracted_files[cand_name].is_file():
            raw_path = extracted_files[cand_name]
            break
    if raw_path is None and profile.board_type == "vive_tracker":
        # Cryptographically pinned fallback: match any extracted file whose SHA-256 equals
        # the verified unpatched Valve CB132 v2.26 bitstream, so upstream filename changes
        # (e.g. legacy `aurora-vive2` -> `ice40cm_hdk_20181219v2_26.fw`) stay resilient.
        for cand_path in extracted_files.values():
            if cand_path.is_file() and sha256_file(cand_path) == VIVE_TRACKER_2_SLEEP_FPGA_SHA256:
                raw_path = cand_path
                break
    norm_name = profile.aurora_cache_filename
    norm_path = (target_dir / norm_name) if norm_name else None

    def _cleanup_rejected() -> None:
        if raw_path is not None:
            raw_path.unlink(missing_ok=True)
        for cand_name in profile.aurora_archive_candidates:
            (target_dir / cand_name).unlink(missing_ok=True)
        if norm_path is not None:
            norm_path.unlink(missing_ok=True)

    if raw_path is None:
        _cleanup_rejected()
        raise SyncError(f"Aurora 아카이브에 필수 파일 누락: {profile.aurora_filename}")

    display_name = norm_name or raw_path.name
    info = inspect_fw_file(raw_path)
    if not info.is_valid or len(info.footers) != 1:
        _cleanup_rejected()
        raise SyncError(
            f"{display_name} 무결성 검사 실패: {', '.join(info.validation_errors) or '비정상 푸터 구조'}"
        )
    if info.target != TARGET_ICE40:
        _cleanup_rejected()
        raise SyncError(f"{display_name}은 iCE40 타겟이 아닙니다 ({info.target_name}).")
    if info.ice40_header is None or info.ice40_header.part != profile.expected_fpga_part:
        got = info.ice40_header.part if info.ice40_header else "unknown"
        _cleanup_rejected()
        raise SyncError(
            f"{display_name} FPGA 패키지 불일치: "
            f"expected {profile.expected_fpga_part}, got {got}"
        )
    if profile.required_sleep_design > 0:
        if info.aurora_design < profile.required_sleep_design:
            _cleanup_rejected()
            raise SyncError(
                f"{display_name} design 버전({info.aurora_design})이 "
                f"필요 버전({profile.required_sleep_design})보다 낮습니다."
            )
    else:
        if info.aurora_design != 0 or info.is_aurora:
            _cleanup_rejected()
            raise SyncError(
                f"{display_name}은 BRLS 패치 FPGA(design v{info.aurora_design})입니다. "
                f"{profile.display_name}(TS4231)에는 미패치 순정 Valve CB132 v2.26 FPGA가 필요합니다."
            )
        if info.file_sha256.lower() == VIVE_TRACKER_2_STOCK_V219_FPGA_SHA256:
            _cleanup_rejected()
            raise SyncError(
                f"{display_name}은 TS4231 절전을 지원하지 않는 구버전 FPGA(v2.19)입니다."
            )
        if (
            profile.board_type == "vive_tracker"
            and info.file_sha256.lower() != VIVE_TRACKER_2_SLEEP_FPGA_SHA256
        ):
            _cleanup_rejected()
            raise SyncError(
                f"{display_name} SHA-256({info.file_sha256[:12]}...)이 검증된 "
                f"Valve CB132 v2.26 화이트리스트({VIVE_TRACKER_2_SLEEP_FPGA_SHA256[:12]}...)와 일치하지 않습니다."
            )

    # Normalize alias/extensionless members (e.g. legacy `aurora-vive2` -> `ice40cm_hdk_20181219v2_26.fw`)
    # ONLY after validation passes.
    if norm_path is not None and raw_path.name != norm_path.name:
        tmp_norm = norm_path.with_suffix(norm_path.suffix + ".tmp")
        tmp_norm.write_bytes(raw_path.read_bytes())
        _replace_with_retry(tmp_norm, norm_path)
        return replace(info, path=norm_path)
    return info


def sync_aurora_fpga(
    aurora_root: Path,
    progress: ProgressCallback | None = None,
    *,
    required_boards: tuple[str, ...] | list[str] | None = None,
    allow_partial: bool = False,
) -> AuroraSyncResult:
    """Fetch and verify the latest Aurora FPGA release archive from `Nyabsi/Aurora` GitHub Releases.

    Each supported board is validated independently (Fail-Closed per board, removing
    any rejected/stale files from disk). By default (`required_boards=None`,
    `allow_partial=False`) all supported boards must pass; callers preparing a single
    board or multi-board batch can pass `required_boards` / `allow_partial=True` so a
    validation change for one board never blocks unaffected boards.
    """
    if progress:
        progress("GitHub(Nyabsi/Aurora)에서 Aurora FPGA 릴리스 확인 중...", 0, 0)
    supported_types = tuple(p.board_type for p in POC_PROFILES)
    if required_boards is None:
        req_boards = supported_types
    else:
        req_boards = tuple(dict.fromkeys(required_boards))
        unknown = [bt for bt in req_boards if bt not in supported_types]
        if unknown:
            raise SyncError(f"지원되지 않는 Aurora 보드 타겟입니다: {', '.join(unknown)}")
        if not req_boards:
            req_boards = supported_types

    rel_info = fetch_latest_aurora_release()
    tag_name = rel_info.tag_name
    safe_tag = "".join(c if c.isalnum() or c in "._-" else "_" for c in tag_name).strip(".")
    if not safe_tag or safe_tag in (".", ".."):
        raise SyncError(f"안전하지 않은 Aurora 릴리스 태그명입니다: {tag_name}")
    asset_name = rel_info.asset_name
    download_url = rel_info.download_url
    expected_sha = rel_info.expected_sha256

    target_dir = (aurora_root / safe_tag).resolve()
    aurora_resolved = aurora_root.resolve()
    if aurora_resolved not in target_dir.parents:
        raise SyncError(f"Aurora 저장 경로 이탈 차단: {tag_name}")
    zip_dest = target_dir / asset_name
    target_dir.mkdir(parents=True, exist_ok=True)

    need_download = True
    actual_sha = ""
    if zip_dest.is_file():
        actual_sha = sha256_file(zip_dest)
        if not expected_sha or actual_sha == expected_sha:
            need_download = False

    if need_download:
        actual_sha = download_file_verified(
            [download_url],
            zip_dest,
            expected_sha256=expected_sha,
            label=f"Aurora FPGA ({tag_name}) 다운로드",
            progress=progress,
        )

    # Extract non-macOS metadata files cleanly with Zip-Slip, size cap & collision guards.
    # Track exact extracted member names so stale normalized `.fw` files from an earlier run
    # can NEVER shadow newly extracted extensionless members (e.g. `aurora-vive2`).
    extracted_files: dict[str, Path] = {}
    with zipfile.ZipFile(zip_dest) as zf:
        for member in zf.infolist():
            if member.is_dir():
                continue
            unix_mode = (member.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                raise SyncError(f"Aurora 아카이브 내 심볼릭 링크 차단: {member.filename}")
            rel = Path(member.filename)
            if rel.is_absolute() or ".." in rel.parts:
                raise SyncError(f"Aurora 아카이브 경로 이탈 차단: {member.filename}")
            parts = rel.parts
            if any(p == "__MACOSX" or p.startswith("._") for p in parts):
                continue
            leaf = rel.name
            if not leaf or leaf in (".", ".."):
                continue
            if leaf in extracted_files:
                raise SyncError(f"Aurora 아카이브에 중복 파일명이 존재합니다: {leaf}")
            with zf.open(member) as src:
                payload = src.read(_MAX_AURORA_MEMBER_BYTES + 1)
                if len(payload) > _MAX_AURORA_MEMBER_BYTES:
                    raise SyncError(
                        f"Aurora 아카이브 파일({leaf}) 크기가 안전 한도({_MAX_AURORA_MEMBER_BYTES:,}B)를 초과합니다."
                    )
            out_path = target_dir / leaf
            tmp_out = out_path.with_suffix(out_path.suffix + ".tmp")
            tmp_out.write_bytes(payload)
            _replace_with_retry(tmp_out, out_path)
            extracted_files[leaf] = out_path

    # Validate each supported board independently so one board's validation failure
    # never poisons or blocks unrelated boards (Fail-Closed per board).
    fpga_files: dict[str, FirmwareInfo] = {}
    board_errors: dict[str, str] = {}
    for profile in POC_PROFILES:
        try:
            fpga_files[profile.board_type] = _validate_aurora_board_file(
                profile, extracted_files, target_dir
            )
        except SyncError as exc:
            board_errors[profile.board_type] = str(exc)

    failed_required = [bt for bt in req_boards if bt in board_errors]
    if failed_required:
        if not allow_partial or len(failed_required) == len(req_boards):
            raise SyncError("\n".join(board_errors[bt] for bt in failed_required))

    return AuroraSyncResult(
        tag_name=tag_name,
        asset_name=asset_name,
        asset_sha256=actual_sha,
        extracted_dir=target_dir,
        fpga_files=fpga_files,
        board_errors=board_errors,
    )


def _validate_stock_dump_fw(path: Path, board_type: str, expected_target: int) -> FirmwareInfo:
    """Strictly validate a downloaded stock `.fw` file before accepting it into cache."""
    profile = ALL_PROFILES[board_type]
    info = inspect_fw_file(path)
    if not info.is_valid or len(info.footers) != 1:
        raise SyncError(
            f"{path.name} 무결성 검사 실패: {', '.join(info.validation_errors) or '비정상 푸터 구조'}"
        )
    if info.target != expected_target:
        raise SyncError(f"{path.name} 타겟 불일치: expected {expected_target}, got {info.target_name}")
    if expected_target == TARGET_APPLICATION:
        if not info.vector_table_valid:
            raise SyncError(f"{path.name}이 유효한 ATSAMG55 Watchman v3 Application 이미지가 아닙니다.")
        if info.is_borealis_app:
            raise SyncError(f"{path.name}은 순정이 아닌 Borealis Application 이미지입니다.")
    elif expected_target == TARGET_ICE40:
        if info.is_aurora:
            raise SyncError(f"{path.name}은 순정이 아닌 Aurora 패치 FPGA 이미지입니다.")
        if not info.ice40_header or info.ice40_header.part != profile.expected_fpga_part:
            got = info.ice40_header.part if info.ice40_header else "unknown"
            raise SyncError(
                f"{path.name} FPGA 패키지 불일치: expected {profile.expected_fpga_part}, got {got}"
            )
    return info


def _ensure_single_stock_dump(
    spec: StockDumpFileSpec,
    dest_dir: Path,
    board_type: str,
    expected_target: int,
    label: str,
    progress: ProgressCallback | None = None,
) -> tuple[FirmwareInfo, bool]:
    dest_path = (dest_dir / Path(spec.filename).name).resolve()
    dest_root = dest_dir.resolve()
    if dest_root not in dest_path.parents:
        raise SyncError(f"순정 펌웨어 저장 경로 이탈 차단: {spec.filename}")

    if dest_path.is_file():
        actual_sha = sha256_file(dest_path)
        if actual_sha == spec.sha256.lower():
            try:
                return _validate_stock_dump_fw(dest_path, board_type, expected_target), False
            except SyncError:
                dest_path.unlink(missing_ok=True)

    download_file_verified(
        spec.urls,
        dest_path,
        expected_sha256=spec.sha256,
        label=label,
        progress=progress,
    )
    try:
        info = _validate_stock_dump_fw(dest_path, board_type, expected_target)
    except SyncError:
        dest_path.unlink(missing_ok=True)
        raise
    return info, True


def sync_stock_firmware_dump(
    board_type: str,
    stock_cache_dir: Path,
    progress: ProgressCallback | None = None,
) -> StockDumpSyncResult:
    """Download and double-verify pinned stock App + iCE40 `.fw` dumps from Nyabsi/lighthouse_flash_dumps."""
    spec = STOCK_DUMP_SPECS.get(board_type)
    if spec is None:
        prof = ALL_PROFILES.get(board_type)
        if prof is not None and prof.poc_supported and not prof.has_remote_stock_dump:
            raise SyncError(
                f"{prof.display_name} 순정 펌웨어는 원격 덤프가 제공되지 않습니다. "
                "로컬 SteamVR 설치 폴더에서 자동 탐색되거나 고급 탭에서 수동으로 .fw 파일을 지정해 주세요."
            )
        raise SyncError(f"지원되는 순정 펌웨어 덤프 목록에 없는 보드입니다: {board_type}")

    cache_root = stock_cache_dir.resolve()
    dest_dir = (cache_root / board_type).resolve()
    if cache_root not in dest_dir.parents:
        raise SyncError(f"순정 펌웨어 캐시 경로 이탈 차단: {board_type}")
    dest_dir.mkdir(parents=True, exist_ok=True)

    profile = ALL_PROFILES[board_type]
    app_fw, dl_app = _ensure_single_stock_dump(
        spec.app,
        dest_dir,
        board_type,
        TARGET_APPLICATION,
        label=f"{profile.display_name} 순정 Application 다운로드",
        progress=progress,
    )
    ice_fw, dl_ice = _ensure_single_stock_dump(
        spec.ice40,
        dest_dir,
        board_type,
        TARGET_ICE40,
        label=f"{profile.display_name} 순정 iCE40 FPGA 다운로드",
        progress=progress,
    )

    return StockDumpSyncResult(
        board_type=board_type,
        source_label=spec.source_label,
        commit_sha=spec.commit_sha,
        dest_dir=dest_dir,
        app_fw=app_fw,
        ice40_fw=ice_fw,
        downloaded_app=dl_app,
        downloaded_ice40=dl_ice,
    )
