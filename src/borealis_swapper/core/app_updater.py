"""Self-update checker, SHA-256 verifier, and safe Windows EXE swapper for Borealis Firmware Swapper."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from borealis_swapper import __version__
from borealis_swapper.config import (
    APP_API_BASE,
    APP_CHECKSUM_ASSET_NAME,
    APP_RELEASE_ASSET_NAME,
    APP_RELEASES_URL,
)
from borealis_swapper.core.github_sync import (
    USER_AGENT,
    ProgressCallback,
    SyncError,
    _http_json,
    download_file_verified,
    sha256_file,
)

_SEMVER_RE = re.compile(
    r"^[vV]?(\d+)\.(\d+)(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CHECKSUM_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_MAX_CHECKSUM_FILE_BYTES = 64 * 1024

_TRUSTED_GITHUB_HOSTS = frozenset(
    {
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "raw.githubusercontent.com",
    }
)

_PYINSTALLER_INTERNAL_ENV_VARS: frozenset[str] = frozenset(
    {
        "_PYI_APPLICATION_HOME_DIR",
        "_PYI_PARENT_PROCESS_LEVEL",
        "_PYI_ARCHIVE_FILE",
        "_PYI_SPLASH_IPC",
        "_MEIPASS2",
    }
)

_MEIPASS_PATH_LIST_VARS: frozenset[str] = frozenset(
    {
        "PATH",
        "QT_PLUGIN_PATH",
        "QML2_IMPORT_PATH",
        "QML_IMPORT_PATH",
        "QT_QPA_PLATFORM_PLUGIN_PATH",
        "TCL_LIBRARY",
        "TK_LIBRARY",
    }
)

_UPDATER_PS1_TEMPLATE = """\
param(
    [Parameter(Mandatory=$true)][int]$OldPid,
    [Parameter(Mandatory=$true)][string]$StagedExe,
    [Parameter(Mandatory=$true)][string]$TargetExe,
    [Parameter(Mandatory=$true)][string]$ExpectedSha256,
    [int]$ParentPid = 0,
    [string]$LogFile = ""
)

$ErrorActionPreference = "Stop"

function Write-UpdateLog([string]$Message) {
    if (-not $LogFile) { return }
    try {
        $ts = [DateTime]::Now.ToString("yyyy-MM-dd HH:mm:ss.fff")
        [System.IO.File]::AppendAllText($LogFile, "[$ts] $Message`r`n", (New-Object System.Text.UTF8Encoding($false)))
    } catch {}
}

function Get-Sha256Hex([string]$FilePath) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $fs = [System.IO.File]::OpenRead($FilePath)
    try {
        $hashBytes = $sha.ComputeHash($fs)
        return ([System.BitConverter]::ToString($hashBytes).Replace("-", "").ToLowerInvariant())
    } finally {
        $fs.Dispose()
        $sha.Dispose()
    }
}

if ($LogFile) {
    try {
        [System.IO.File]::WriteAllText($LogFile, "", (New-Object System.Text.UTF8Encoding($false)))
    } catch {}
}

Write-UpdateLog "Updater started (OldPid=$OldPid, ParentPid=$ParentPid, TargetExe=$TargetExe)"

try {
    # 1) Wait for BOTH the Python child ($OldPid) AND any PyInstaller --onefile parent bootloader
    #    holding $TargetExe to exit completely (releases EXE lock, _MEI cleanup & mutex)
    $waitPids = New-Object System.Collections.Generic.HashSet[int]
    if ($OldPid -gt 0) { [void]$waitPids.Add($OldPid) }
    if ($ParentPid -gt 0) { [void]$waitPids.Add($ParentPid) }

    $normTarget = [System.IO.Path]::GetFullPath($TargetExe).ToLowerInvariant()
    try {
        $sameExeProcs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
            $_.ExecutablePath -and ([System.IO.Path]::GetFullPath($_.ExecutablePath).ToLowerInvariant() -eq $normTarget)
        }
        foreach ($p in $sameExeProcs) {
            if ($p.ProcessId -and ([int]$p.ProcessId -ne $PID)) {
                [void]$waitPids.Add([int]$p.ProcessId)
            }
        }
    } catch {}

    $pidList = @($waitPids)
    Write-UpdateLog ("Waiting for process exit: PIDs=" + ($pidList -join ","))
    $deadline = [DateTime]::Now.AddSeconds(30)
    while ([DateTime]::Now -lt $deadline) {
        $anyAlive = $false
        foreach ($wpid in $pidList) {
            $proc = $null
            try {
                $proc = [System.Diagnostics.Process]::GetProcessById($wpid)
                if ($null -ne $proc -and -not $proc.HasExited) {
                    $anyAlive = $true
                    break
                }
            } catch {} finally {
                if ($null -ne $proc) { $proc.Dispose() }
            }
        }
        if (-not $anyAlive) { break }
        [System.Threading.Thread]::Sleep(250)
    }
    [System.Threading.Thread]::Sleep(450)

    # 2) Re-verify SHA-256 of staged EXE before touching TargetExe
    if (-not [System.IO.File]::Exists($StagedExe)) {
        Write-UpdateLog "ERROR exit=10: StagedExe missing: $StagedExe"
        exit 10
    }
    $actual = Get-Sha256Hex $StagedExe
    if ($actual -ne $ExpectedSha256.ToLowerInvariant()) {
        Write-UpdateLog "ERROR exit=11: StagedExe SHA-256 mismatch (actual=$actual)"
        exit 11
    }

    $targetDir = [System.IO.Path]::GetDirectoryName($TargetExe)
    $newTmp = "$TargetExe.new"
    $oldBak = "$TargetExe.old"

    # 3) Copy staged EXE into target directory (same volume for atomic rename)
    #    Use .NET [System.IO.File] to avoid PS 5.1 wildcard/parameter-set quirks on [] paths.
    [System.IO.File]::Copy($StagedExe, $newTmp, $true)
    $copied = Get-Sha256Hex $newTmp
    if ($copied -ne $ExpectedSha256.ToLowerInvariant()) {
        try { [System.IO.File]::Delete($newTmp) } catch {}
        Write-UpdateLog "ERROR exit=12: Copied EXE SHA-256 mismatch (copied=$copied)"
        exit 12
    }

    # 4) Atomic swap with retry loop (handles transient AV/Explorer locks) and automatic rollback
    $swapped = $false
    $lastSwapErr = ""
    for ($i = 0; $i -lt 40; $i++) {
        try {
            if ([System.IO.File]::Exists($oldBak)) {
                [System.IO.File]::Delete($oldBak)
            }
            if ([System.IO.File]::Exists($TargetExe)) {
                [System.IO.File]::Move($TargetExe, $oldBak)
            }
            try {
                [System.IO.File]::Move($newTmp, $TargetExe)
                $swapped = $true
                break
            } catch {
                if ([System.IO.File]::Exists($oldBak) -and -not [System.IO.File]::Exists($TargetExe)) {
                    try { [System.IO.File]::Move($oldBak, $TargetExe) } catch {}
                }
                throw
            }
        } catch {
            $lastSwapErr = $_.Exception.Message
            [System.Threading.Thread]::Sleep(350)
        }
    }

    if (-not $swapped) {
        try { [System.IO.File]::Delete($newTmp) } catch {}
        Write-UpdateLog "ERROR exit=13: Atomic EXE swap failed after retries: $lastSwapErr"
        exit 13
    }
    Write-UpdateLog "Atomic EXE swap succeeded."

    # 5) Defensive PyInstaller 6.x environment reset right before launching the new EXE
    [System.Environment]::SetEnvironmentVariable("PYINSTALLER_RESET_ENVIRONMENT", "1", "Process")
    foreach ($pyiKey in @("_PYI_APPLICATION_HOME_DIR", "_PYI_PARENT_PROCESS_LEVEL", "_PYI_ARCHIVE_FILE", "_PYI_SPLASH_IPC", "_MEIPASS2")) {
        [System.Environment]::SetEnvironmentVariable($pyiKey, $null, "Process")
    }
    foreach ($entry in [System.Environment]::GetEnvironmentVariables("Process").GetEnumerator()) {
        if ([string]$entry.Key -like "_PYI_*") {
            [System.Environment]::SetEnvironmentVariable([string]$entry.Key, $null, "Process")
        }
    }

    Write-UpdateLog "Launching updated EXE: $TargetExe"
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $TargetExe
    $psi.WorkingDirectory = $targetDir
    $psi.UseShellExecute = $false
    [void][System.Diagnostics.Process]::Start($psi)

    # 6) Best-effort cleanup of backup, staged EXE, and this script (retain recent apply_update.log)
    [System.Threading.Thread]::Sleep(1500)
    try { if ([System.IO.File]::Exists($oldBak)) { [System.IO.File]::Delete($oldBak) } } catch {}
    try { if ([System.IO.File]::Exists($StagedExe)) { [System.IO.File]::Delete($StagedExe) } } catch {}
    try { if ([System.IO.File]::Exists($PSCommandPath)) { [System.IO.File]::Delete($PSCommandPath) } } catch {}
    Write-UpdateLog "Updater finished cleanly (exit=0)."
} catch {
    Write-UpdateLog ("FATAL exit=99: " + $_.Exception.Message + " | " + $_.ScriptStackTrace)
    exit 99
}
"""


class AppUpdateError(RuntimeError):
    """Raised when checking, verifying, or staging a self-update fails."""


@dataclass(frozen=True)
class SemVer:
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()

    @property
    def is_prerelease(self) -> bool:
        return bool(self.prerelease)

    def _cmp_key(self) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
        # Stable release (1) sorts higher than prerelease (0) for identical major.minor.patch.
        stability = 0 if self.prerelease else 1
        pre_parts: list[tuple[int, int | str]] = []
        for token in self.prerelease:
            if token.isdigit():
                pre_parts.append((0, int(token)))
            else:
                pre_parts.append((1, token.lower()))
        return (self.major, self.minor, self.patch, stability, tuple(pre_parts))

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() < other._cmp_key()

    def __le__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() <= other._cmp_key()

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() > other._cmp_key()

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() >= other._cmp_key()

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            return f"{base}-{'.'.join(self.prerelease)}"
        return base


@dataclass(frozen=True)
class AppReleaseInfo:
    tag_name: str
    version: str
    title: str
    body: str
    html_url: str
    published_at: str
    prerelease: bool
    exe_asset_name: str | None
    exe_download_url: str | None
    exe_size: int
    exe_api_sha256: str | None
    checksum_download_url: str | None

    @property
    def has_verifiable_exe(self) -> bool:
        return bool(
            self.exe_download_url
            and _is_trusted_github_url(self.exe_download_url)
            and (
                (self.exe_api_sha256 and _SHA256_HEX_RE.match(self.exe_api_sha256))
                or (self.checksum_download_url and _is_trusted_github_url(self.checksum_download_url))
            )
        )


@dataclass(frozen=True)
class AppUpdateStatus:
    current_version: str
    latest_release: AppReleaseInfo | None
    update_available: bool
    can_self_install: bool
    self_install_block_reason: str
    checked_at: int


@dataclass(frozen=True)
class StagedAppUpdate:
    release: AppReleaseInfo
    staged_exe_path: Path
    sha256: str


def parse_semver(raw: str) -> SemVer | None:
    """Parse a semantic version string such as `v1.0.3`, `1.1.0-beta.1`, or `v0.1.3-poc`."""
    m = _SEMVER_RE.match((raw or "").strip())
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2))
    patch = int(m.group(3) or 0)
    pre_raw = m.group(4)
    prerelease = tuple(p for p in pre_raw.split(".") if p) if pre_raw else ()
    return SemVer(major=major, minor=minor, patch=patch, prerelease=prerelease)


def is_newer_version(candidate: str, current: str = __version__) -> bool:
    cand_v = parse_semver(candidate)
    curr_v = parse_semver(current)
    if cand_v is None or curr_v is None:
        return False
    return cand_v > curr_v


def _is_trusted_github_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    return host in _TRUSTED_GITHUB_HOSTS or host.endswith(".githubusercontent.com")


def parse_sha256sums(text: str, filename: str = APP_RELEASE_ASSET_NAME) -> str | None:
    """Extract and validate the SHA-256 digest for `filename` from a SHA256SUMS.txt payload."""
    target_name = Path(filename).name.lower()
    matched_hashes: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _CHECKSUM_LINE_RE.match(line)
        if not m:
            continue
        digest = m.group(1).lower()
        entry_name = Path(m.group(2).strip()).name.lower()
        if entry_name == target_name:
            matched_hashes.add(digest)
    if len(matched_hashes) > 1:
        raise AppUpdateError(f"SHA256SUMS.txt에 {filename}에 대한 상충하는 해시가 존재합니다.")
    return next(iter(matched_hashes), None)


def is_frozen_windows_exe() -> bool:
    return (
        sys.platform.startswith("win")
        and bool(getattr(sys, "frozen", False))
        and Path(sys.executable).suffix.lower() == ".exe"
    )


def _is_dir_writable(directory: Path) -> bool:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=directory,
            prefix=".borealis_upd_probe_",
            suffix=".tmp",
            delete=True,
        ) as tf:
            tf.write(b"ok")
            tf.flush()
        return True
    except OSError:
        return False


def evaluate_self_install_capability(
    release: AppReleaseInfo | None,
    *,
    target_exe: Path | None = None,
    frozen_windows: bool | None = None,
) -> tuple[bool, str]:
    if release is None:
        return False, "최신 릴리스 정보를 찾지 못했습니다."
    is_win_exe = is_frozen_windows_exe() if frozen_windows is None else frozen_windows
    if not is_win_exe:
        return (
            False,
            "개발/소스 실행 모드에서는 자동 EXE 교체를 건너뜁니다. "
            "GitHub Releases에서 최신 EXE를 내려받거나 git pull을 사용해 주세요.",
        )
    if not release.exe_download_url:
        return False, f"이 릴리스({release.tag_name})에 {APP_RELEASE_ASSET_NAME} 자산이 아직 첨부되지 않았습니다."
    if not release.has_verifiable_exe:
        return (
            False,
            "릴리스에 검증 가능한 SHA-256 체크섬이 없어 안전을 위해 자동 설치를 차단합니다.",
        )
    exe_path = target_exe or Path(sys.executable)
    if not _is_dir_writable(exe_path.parent):
        return (
            False,
            f"실행 파일 폴더({exe_path.parent})에 쓰기 권한이 없습니다. "
            "쓰기 가능한 폴더로 옮기거나 GitHub Releases에서 직접 내려받아 교체해 주세요.",
        )
    return True, ""


def _parse_release_item(rel: dict) -> tuple[SemVer, AppReleaseInfo] | None:
    if not isinstance(rel, dict) or rel.get("draft"):
        return None
    tag_name = str(rel.get("tag_name") or "").strip()
    ver = parse_semver(tag_name)
    if ver is None:
        return None

    exe_name: str | None = None
    exe_url: str | None = None
    exe_size = 0
    exe_sha: str | None = None
    exe_exact_match = False
    checksum_url: str | None = None

    for asset in rel.get("assets", []):
        if not isinstance(asset, dict):
            continue
        name = Path(str(asset.get("name") or "")).name
        url = str(asset.get("browser_download_url") or "")
        if not name or not _is_trusted_github_url(url):
            continue
        lower = name.lower()
        is_exact_exe = lower == APP_RELEASE_ASSET_NAME.lower()
        is_fallback_exe = lower.endswith(".exe") and "borealis" in lower
        if is_exact_exe or (is_fallback_exe and not exe_exact_match):
            exe_name = name
            exe_url = url
            exe_size = int(asset.get("size") or 0)
            exe_sha = None
            digest_field = str(asset.get("digest") or "")
            if digest_field.startswith("sha256:"):
                cand_sha = digest_field.split(":", 1)[1].strip().lower()
                if _SHA256_HEX_RE.match(cand_sha):
                    exe_sha = cand_sha
            if is_exact_exe:
                exe_exact_match = True
        elif lower == APP_CHECKSUM_ASSET_NAME.lower():
            checksum_url = url

    html_url = str(rel.get("html_url") or APP_RELEASES_URL)
    if not _is_trusted_github_url(html_url):
        html_url = APP_RELEASES_URL

    info = AppReleaseInfo(
        tag_name=tag_name,
        version=str(ver),
        title=str(rel.get("name") or tag_name).strip(),
        body=str(rel.get("body") or "").strip(),
        html_url=html_url,
        published_at=str(rel.get("published_at") or ""),
        prerelease=bool(rel.get("prerelease")) or ver.is_prerelease,
        exe_asset_name=exe_name,
        exe_download_url=exe_url,
        exe_size=exe_size,
        exe_api_sha256=exe_sha,
        checksum_download_url=checksum_url,
    )
    return ver, info


def check_app_update(
    *,
    current_version: str = __version__,
    include_prerelease: bool | None = None,
) -> AppUpdateStatus:
    """Query GitHub Releases for `BorealisSwapper` and check if a newer release is available.

    Channel policy:
      - Stable builds (`2.1.0`) track stable releases only when `include_prerelease is None`.
      - Prerelease builds (`2.2.0-beta.1`) automatically include prereleases so beta testers
        receive beta/RC fixes and cleanly graduate when the final stable release ships.
    """
    curr_ver = parse_semver(current_version)
    allow_prerelease = (
        bool(curr_ver is not None and curr_ver.is_prerelease)
        if include_prerelease is None
        else bool(include_prerelease)
    )
    try:
        raw_releases = _http_json(f"{APP_API_BASE}/releases?per_page=15")
    except SyncError as exc:
        raise AppUpdateError(str(exc)) from exc

    if not isinstance(raw_releases, list):
        raise AppUpdateError("앱 릴리스 목록 형식이 올바르지 않습니다.")

    candidates: list[tuple[SemVer, AppReleaseInfo]] = []
    for rel in raw_releases:
        parsed = _parse_release_item(rel)
        if parsed is None:
            continue
        ver, info = parsed
        if info.prerelease and not allow_prerelease:
            continue
        candidates.append((ver, info))

    if not candidates:
        return AppUpdateStatus(
            current_version=current_version,
            latest_release=None,
            update_available=False,
            can_self_install=False,
            self_install_block_reason="게시된 안정 버전 릴리스가 없습니다.",
            checked_at=int(time.time()),
        )

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    _best_ver, best_release = candidates[0]
    newer = is_newer_version(best_release.version, current_version)
    can_install, block_reason = evaluate_self_install_capability(best_release)

    return AppUpdateStatus(
        current_version=current_version,
        latest_release=best_release,
        update_available=newer,
        can_self_install=can_install if newer else False,
        self_install_block_reason=block_reason if newer else "",
        checked_at=int(time.time()),
    )


def _fetch_checksum_text(url: str, timeout: int = 20) -> str:
    if not _is_trusted_github_url(url):
        raise AppUpdateError(f"신뢰할 수 없는 체크섬 URL 차단: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_CHECKSUM_FILE_BYTES + 1)
            if len(raw) > _MAX_CHECKSUM_FILE_BYTES:
                raise AppUpdateError("SHA256SUMS.txt 파일 크기가 비정상적으로 큽니다.")
            return raw.decode("utf-8", errors="replace")
    except urllib.error.URLError as exc:
        raise AppUpdateError(f"SHA256SUMS.txt 다운로드 실패: {exc}") from exc


def resolve_release_expected_sha256(release: AppReleaseInfo) -> str:
    """Resolve and cross-check SHA-256 for the release EXE (fail-closed if unavailable or mismatched)."""
    api_sha = (
        release.exe_api_sha256.lower()
        if (release.exe_api_sha256 and _SHA256_HEX_RE.match(release.exe_api_sha256))
        else None
    )
    sums_sha: str | None = None
    if release.checksum_download_url:
        txt = _fetch_checksum_text(release.checksum_download_url)
        sums_sha = parse_sha256sums(txt, release.exe_asset_name or APP_RELEASE_ASSET_NAME)

    if api_sha and sums_sha and api_sha != sums_sha:
        raise AppUpdateError(
            "보안 차단: GitHub API 자산 다이제스트와 SHA256SUMS.txt 해시가 서로 다릅니다! "
            f"(api={api_sha[:12]}..., sums={sums_sha[:12]}...)"
        )

    expected = sums_sha or api_sha
    if not expected or not _SHA256_HEX_RE.match(expected):
        raise AppUpdateError(
            "보안 차단: 릴리스에서 유효한 SHA-256 체크섬을 확인하지 못했습니다. 자동 설치를 중단합니다."
        )
    return expected.lower()


def download_and_verify_app_update(
    release: AppReleaseInfo,
    updates_dir: Path,
    progress: ProgressCallback | None = None,
) -> StagedAppUpdate:
    """Download `BorealisSwapper.exe` into `updates_dir` and strictly verify SHA-256 + PE header."""
    if not release.exe_download_url or not _is_trusted_github_url(release.exe_download_url):
        raise AppUpdateError("신뢰할 수 있는 BorealisSwapper.exe 다운로드 URL이 없습니다.")

    if progress:
        progress(f"{release.tag_name} SHA-256 체크섬 확인 중...", 0, 0)
    expected_sha = resolve_release_expected_sha256(release)

    safe_tag = "".join(c if c.isalnum() or c in "._-" else "_" for c in release.tag_name).strip(".")
    if not safe_tag or safe_tag in (".", ".."):
        raise AppUpdateError(f"안전하지 않은 릴리스 태그명입니다: {release.tag_name}")

    updates_root = updates_dir.resolve()
    updates_root.mkdir(parents=True, exist_ok=True)
    staged_path = (updates_root / f"BorealisSwapper-{safe_tag}.exe").resolve()
    if updates_root not in staged_path.parents:
        raise AppUpdateError(f"업데이트 저장 경로 이탈 차단: {release.tag_name}")

    need_download = True
    if staged_path.is_file():
        with staged_path.open("rb") as fh:
            cached_magic = fh.read(2)
        cached_sha = sha256_file(staged_path) if cached_magic == b"MZ" else ""
        if cached_magic == b"MZ" and cached_sha == expected_sha:
            need_download = False
        else:
            staged_path.unlink(missing_ok=True)

    if need_download:
        try:
            download_file_verified(
                [release.exe_download_url],
                staged_path,
                expected_sha256=expected_sha,
                label=f"BorealisSwapper {release.tag_name} 다운로드",
                progress=progress,
                timeout=180,
            )
        except SyncError as exc:
            raise AppUpdateError(str(exc)) from exc

        with staged_path.open("rb") as fh:
            magic = fh.read(2)
        if magic != b"MZ":
            staged_path.unlink(missing_ok=True)
            raise AppUpdateError(
                "다운로드한 파일이 유효한 Windows 실행 파일(PE/MZ 헤더)이 아닙니다."
            )

    return StagedAppUpdate(
        release=release,
        staged_exe_path=staged_path,
        sha256=expected_sha,
    )


def write_windows_updater_script(updates_dir: Path) -> Path:
    """Write the parameterized PowerShell updater script (UTF-8 BOM for Windows PS 5.1 Unicode paths)."""
    updates_root = updates_dir.resolve()
    updates_root.mkdir(parents=True, exist_ok=True)
    script_path = (updates_root / "apply_update.ps1").resolve()
    if updates_root not in script_path.parents:
        raise AppUpdateError("업데이터 스크립트 경로 이탈 차단")
    script_path.write_text(_UPDATER_PS1_TEMPLATE, encoding="utf-8-sig")
    return script_path


def _resolve_powershell_exe() -> str:
    sys_ps = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if sys_ps.is_file():
        return str(sys_ps)
    for cand in ("powershell.exe", "powershell", "pwsh.exe", "pwsh"):
        found = shutil.which(cand)
        if found:
            return found
    raise AppUpdateError("Windows PowerShell 실행 파일을 찾을 수 없습니다.")


def _normalize_path_for_prefix_match(raw: str) -> str:
    cleaned = raw.strip().strip('"').replace("\\", "/")
    while cleaned.endswith("/") and len(cleaned) > 1 and not (len(cleaned) == 3 and cleaned[1] == ":"):
        cleaned = cleaned[:-1]
    return cleaned.lower()


def _is_under_meipass(entry: str, meipass_norm: str) -> bool:
    if not meipass_norm:
        return False
    norm = _normalize_path_for_prefix_match(entry)
    if not norm:
        return False
    return norm == meipass_norm or norm.startswith(meipass_norm + "/")


def build_clean_updater_env(
    base_env: dict[str, str] | None = None,
    *,
    meipass: str | Path | None = None,
) -> dict[str, str]:
    """Build a sanitized child environment so PyInstaller 6.x `--onefile` restarts cleanly."""
    src = os.environ if base_env is None else base_env
    clean: dict[str, str] = {}
    for k, v in src.items():
        ku = k.upper()
        if ku in _PYINSTALLER_INTERNAL_ENV_VARS or ku.startswith("_PYI_"):
            continue
        clean[k] = v

    clean["PYINSTALLER_RESET_ENVIRONMENT"] = "1"

    raw_mei = str(meipass) if meipass is not None else str(getattr(sys, "_MEIPASS", "") or "")
    mei_norm = _normalize_path_for_prefix_match(raw_mei) if raw_mei else ""
    if mei_norm:
        sep = ";" if (sys.platform.startswith("win") or (len(mei_norm) >= 2 and mei_norm[1] == ":")) else os.pathsep
        for k in list(clean.keys()):
            ku = k.upper()
            if ku not in _MEIPASS_PATH_LIST_VARS:
                continue
            val = clean[k]
            parts = [p for p in val.split(sep) if p and not _is_under_meipass(p, mei_norm)]
            if ku == "PATH":
                clean[k] = sep.join(parts)
            elif parts:
                clean[k] = sep.join(parts)
            else:
                del clean[k]

    return clean


def _find_same_exe_parent_pid(target_exe: Path, current_pid: int) -> int:
    """Return parent PID if it is the PyInstaller `--onefile` bootloader running the same EXE."""
    if not sys.platform.startswith("win"):
        return 0
    try:
        ppid = os.getppid()
    except OSError:
        return 0
    if not ppid or ppid <= 0 or ppid == current_pid:
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

        process_query_limited_info = 0x1000
        handle = kernel32.OpenProcess(process_query_limited_info, False, ppid)
        if not handle:
            return 0
        try:
            buf_size = wintypes.DWORD(32768)
            buf = ctypes.create_unicode_buffer(buf_size.value)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_size)):
                return 0
            parent_exe = Path(buf.value).resolve()
            if str(parent_exe).lower() == str(target_exe.resolve()).lower():
                return int(ppid)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return 0
    return 0


def launch_windows_self_update(
    staged: StagedAppUpdate,
    *,
    updates_dir: Path,
    target_exe: Path | None = None,
    current_pid: int | None = None,
    parent_pid: int | None = None,
) -> Path:
    """Spawn detached PowerShell self-updater so this process can exit and swap cleanly."""
    if not sys.platform.startswith("win"):
        raise AppUpdateError("자동 EXE 교체 설치는 Windows 환경에서만 지원됩니다.")

    exe_path = (target_exe or Path(sys.executable)).resolve()
    if exe_path.suffix.lower() != ".exe" or not exe_path.is_file():
        raise AppUpdateError(f"교체 대상 실행 파일이 유효하지 않습니다: {exe_path}")
    if not staged.staged_exe_path.is_file():
        raise AppUpdateError(f"검증된 업데이트 파일을 찾을 수 없습니다: {staged.staged_exe_path}")
    if not _is_dir_writable(exe_path.parent):
        raise AppUpdateError(f"실행 파일 폴더에 쓰기 권한이 없습니다: {exe_path.parent}")

    # Re-verify SHA-256 right before spawning updater (TOCTOU defense, streaming read)
    actual_sha = sha256_file(staged.staged_exe_path)
    if actual_sha != staged.sha256.lower():
        raise AppUpdateError("업데이트 직전 스테이징 파일의 SHA-256 검증에 실패했습니다.")

    updates_root = updates_dir.resolve()
    script_path = write_windows_updater_script(updates_root)
    log_path = (updates_root / "apply_update.log").resolve()
    ps_exe = _resolve_powershell_exe()
    pid = os.getpid() if current_pid is None else int(current_pid)
    ppid = (
        _find_same_exe_parent_pid(exe_path, pid)
        if parent_pid is None
        else max(0, int(parent_pid))
    )

    cmd = [
        ps_exe,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-WindowStyle",
        "Hidden",
        "-File",
        str(script_path),
        "-OldPid",
        str(pid),
        "-StagedExe",
        str(staged.staged_exe_path.resolve()),
        "-TargetExe",
        str(exe_path),
        "-ExpectedSha256",
        staged.sha256.lower(),
        "-ParentPid",
        str(ppid),
        "-LogFile",
        str(log_path),
    ]
    # Per Win32 CreateProcess spec, DETACHED_PROCESS and CREATE_NO_WINDOW must NOT be combined
    # (combining them causes CREATE_NO_WINDOW to be ignored).
    creationflags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    clean_env = build_clean_updater_env()
    try:
        subprocess.Popen(
            cmd,
            cwd=str(updates_root),
            env=clean_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=creationflags,
        )
    except OSError as exc:
        raise AppUpdateError(f"업데이터 프로세스 실행 실패: {exc}") from exc

    return script_path


def cleanup_stale_update_artifacts(updates_dir: Path, exe_path: Path | None = None) -> None:
    """Best-effort cleanup of leftover `.old`/`.new` EXE backups and updater script after restart."""
    candidates: list[Path] = []
    if updates_dir.is_dir():
        candidates.append(updates_dir / "apply_update.ps1")
    target = exe_path or (Path(sys.executable) if is_frozen_windows_exe() else None)
    if target is not None:
        candidates.append(Path(f"{target}.old"))
        candidates.append(Path(f"{target}.new"))
    for p in candidates:
        try:
            if p.is_file():
                p.unlink(missing_ok=True)
        except OSError:
            pass
