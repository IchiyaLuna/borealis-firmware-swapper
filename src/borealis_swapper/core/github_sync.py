"""GitHub sync for Borealis source code (Git or zero-Git zipball fallback) and Aurora FPGA releases."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from borealis_swapper import __version__
from borealis_swapper.config import (
    BOREALIS_API_BASE,
    BOREALIS_BRANCH,
    BOREALIS_GIT_URL,
    BOREALIS_OWNER,
    BOREALIS_REPO,
    STOCK_DUMP_SPECS,
    StockDumpFileSpec,
)
from borealis_swapper.core.device_db import ALL_PROFILES, POC_PROFILES
from borealis_swapper.core.fw_format import (
    TARGET_APPLICATION,
    TARGET_ICE40,
    FirmwareInfo,
    inspect_fw_file,
)

ProgressCallback = Callable[[str, int, int], None]

USER_AGENT = f"BorealisSwapper/{__version__} (+https://github.com/Nyabsi/Borealis)"
COMMIT_META_FILE = ".borealis_commit.json"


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
    fpga_files: dict[str, FirmwareInfo]  # keyed by board_type ("vive_tracker_ver3", "index_controller")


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


def _http_json(url: str, timeout: int = 20) -> object:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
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
    """Download a file from the first working URL with streaming progress and optional SHA-256 verification."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    last_error: Exception | None = None

    for url in urls:
        tmp = dest.with_suffix(dest.suffix + ".part")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                hasher = hashlib.sha256()
                with tmp.open("wb") as out:
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        hasher.update(chunk)
                        done += len(chunk)
                        if progress:
                            progress(label, done, total)
            actual_sha = hasher.hexdigest().lower()
            if expected_sha256 and actual_sha != expected_sha256.lower():
                tmp.unlink(missing_ok=True)
                raise SyncError(
                    f"SHA-256 검증 실패 ({dest.name}): expected {expected_sha256}, got {actual_sha}"
                )
            tmp.replace(dest)
            return actual_sha
        except (urllib.error.URLError, OSError, SyncError) as exc:
            tmp.unlink(missing_ok=True)
            last_error = exc
            continue

    raise SyncError(f"{label} 실패: {last_error}")


def _parse_iso_epoch(iso_str: str) -> int:
    s = iso_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return int(_dt.datetime.fromisoformat(s).timestamp())


def fetch_latest_borealis_commit() -> RemoteCommitInfo:
    data = _http_json(f"{BOREALIS_API_BASE}/commits/{BOREALIS_BRANCH}")
    if not isinstance(data, dict) or "sha" not in data:
        raise SyncError("GitHub 커밋 응답 형식이 올바르지 않습니다.")
    sha = str(data["sha"])
    commit_obj = data.get("commit", {})
    committer = commit_obj.get("committer") or commit_obj.get("author") or {}
    date_iso = str(committer.get("date") or "")
    epoch = _parse_iso_epoch(date_iso) if date_iso else 0
    msg = str(commit_obj.get("message") or "").splitlines()[0] if commit_obj.get("message") else ""
    return RemoteCommitInfo(
        sha=sha,
        short_sha=sha[:7],
        timestamp_epoch=epoch,
        date_iso=date_iso,
        message=msg,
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
        cp = subprocess.run(
            ["git", "-C", str(repo_dir), "log", "-1", "--format=%H%n%ct%n%cI%n%s"],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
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
    return None


def _safe_extract_zip(zf: zipfile.ZipFile, dest_dir: Path) -> None:
    """Safely extract a zip archive while blocking Zip-Slip path traversal and symlink entries."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    root_resolved = dest_dir.resolve()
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
                shutil.copyfileobj(src, dst, length=256 * 1024)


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
) -> SourceSyncResult:
    """Sync `Nyabsi/Borealis` latest master commit.

    Uses `git` when installed, or falls back transparently to GitHub's zipball archive
    so regular Windows users never need to install Git.
    """
    if progress:
        progress("GitHub에서 Borealis 최신 커밋 조회 중...", 0, 0)
    remote = fetch_latest_borealis_commit()
    local = read_local_commit_meta(repo_dir)

    if local and local.sha == remote.sha and (repo_dir / "Makefile").is_file():
        return SourceSyncResult(repo_dir=repo_dir, commit=remote, method="cached", updated=False)

    git_exe = shutil.which("git")
    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    if git_exe and (not repo_dir.exists() or (repo_dir / ".git").exists()):
        try:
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
                    creationflags=cflags,
                )
                if cp.returncode != 0:
                    raise SyncError(cp.stderr.strip() or "git clone 실패")
            else:
                if progress:
                    progress(f"git pull ({remote.short_sha}) 진행 중...", 0, 0)
                cp1 = subprocess.run(
                    [git_exe, "-C", str(repo_dir), "fetch", "--depth", "1", "origin", BOREALIS_BRANCH],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    check=False,
                    creationflags=cflags,
                )
                cp2 = subprocess.run(
                    [git_exe, "-C", str(repo_dir), "reset", "--hard", "FETCH_HEAD"],
                    capture_output=True,
                    text=True,
                    errors="replace",
                    check=False,
                    creationflags=cflags,
                )
                if cp1.returncode != 0 or cp2.returncode != 0:
                    raise SyncError((cp1.stderr + "\n" + cp2.stderr).strip() or "git pull 실패")

            _write_local_commit_meta(repo_dir, remote)
            return SourceSyncResult(repo_dir=repo_dir, commit=remote, method="git", updated=True)
        except SyncError:
            # Fall through to zipball if git fails (e.g. broken credential helper on Windows)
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
        if staging.exists():
            shutil.rmtree(staging)
        shutil.move(str(extracted_repo), str(staging))
        if repo_dir.exists():
            shutil.rmtree(repo_dir)
        staging.rename(repo_dir)

    _write_local_commit_meta(repo_dir, remote)
    return SourceSyncResult(repo_dir=repo_dir, commit=remote, method="zipball", updated=True)


def sync_aurora_fpga(
    aurora_root: Path,
    progress: ProgressCallback | None = None,
) -> AuroraSyncResult:
    """Fetch and verify the latest Aurora FPGA release archive from GitHub."""
    if progress:
        progress("GitHub에서 Aurora FPGA 릴리스 확인 중...", 0, 0)
    releases = _http_json(f"{BOREALIS_API_BASE}/releases")
    if not isinstance(releases, list):
        raise SyncError("GitHub 릴리스 목록 형식이 올바르지 않습니다.")

    chosen_release: dict | None = None
    chosen_asset: dict | None = None
    for rel in releases:
        if not isinstance(rel, dict):
            continue
        for asset in rel.get("assets", []):
            name = str(asset.get("name", ""))
            if name.lower().endswith(".zip") and "aurora" in name.lower():
                chosen_release = rel
                chosen_asset = asset
                break
        if chosen_asset:
            break

    if not chosen_release or not chosen_asset:
        raise SyncError("Borealis GitHub Releases에서 Aurora FPGA zip 자산을 찾지 못했습니다.")

    tag_name = str(chosen_release.get("tag_name") or "unknown")
    safe_tag = "".join(c if c.isalnum() or c in "._-" else "_" for c in tag_name).strip(".")
    if not safe_tag or safe_tag in (".", ".."):
        raise SyncError(f"안전하지 않은 Aurora 릴리스 태그명입니다: {tag_name}")
    asset_name = Path(str(chosen_asset["name"])).name
    download_url = str(chosen_asset["browser_download_url"])
    digest_field = str(chosen_asset.get("digest") or "")
    expected_sha = digest_field.split(":", 1)[1].lower() if digest_field.startswith("sha256:") else None

    target_dir = (aurora_root / safe_tag).resolve()
    aurora_resolved = aurora_root.resolve()
    if aurora_resolved not in target_dir.parents:
        raise SyncError(f"Aurora 저장 경로 이탈 차단: {tag_name}")
    zip_dest = target_dir / asset_name
    target_dir.mkdir(parents=True, exist_ok=True)

    need_download = True
    actual_sha = ""
    if zip_dest.is_file():
        actual_sha = hashlib.sha256(zip_dest.read_bytes()).hexdigest().lower()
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

    # Extract non-macOS metadata files cleanly with Zip-Slip & collision guards
    seen_names: set[str] = set()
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
            if leaf in seen_names:
                raise SyncError(f"Aurora 아카이브에 중복 파일명이 존재합니다: {leaf}")
            seen_names.add(leaf)
            out_path = target_dir / leaf
            out_path.write_bytes(zf.read(member))

    # Validate PoC board Aurora bitstreams strictly
    fpga_files: dict[str, FirmwareInfo] = {}
    for profile in POC_PROFILES:
        fw_path = target_dir / profile.aurora_filename
        if not fw_path.is_file():
            raise SyncError(f"Aurora 아카이브에 필수 파일 누락: {profile.aurora_filename}")
        info = inspect_fw_file(fw_path)
        if not info.is_valid or len(info.footers) != 1:
            raise SyncError(
                f"{profile.aurora_filename} 무결성 검사 실패: {', '.join(info.validation_errors) or '비정상 푸터 구조'}"
            )
        if info.target != TARGET_ICE40:
            raise SyncError(f"{profile.aurora_filename}은 iCE40 타겟이 아닙니다 ({info.target_name}).")
        if info.aurora_design < profile.required_sleep_design:
            raise SyncError(
                f"{profile.aurora_filename} design 버전({info.aurora_design})이 "
                f"필요 버전({profile.required_sleep_design})보다 낮습니다."
            )
        if info.ice40_header and info.ice40_header.part != profile.expected_fpga_part:
            raise SyncError(
                f"{profile.aurora_filename} FPGA 패키지 불일치: "
                f"expected {profile.expected_fpga_part}, got {info.ice40_header.part}"
            )
        fpga_files[profile.board_type] = info

    return AuroraSyncResult(
        tag_name=tag_name,
        asset_name=asset_name,
        asset_sha256=actual_sha,
        extracted_dir=target_dir,
        fpga_files=fpga_files,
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
        actual_sha = hashlib.sha256(dest_path.read_bytes()).hexdigest().lower()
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
