"""Background QThread workers so USB HID I/O, GitHub downloads, clang builds, and flashing never freeze the GUI."""

from __future__ import annotations

import traceback
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from borealis_swapper.config import AppPaths
from borealis_swapper.core.app_updater import (
    AppReleaseInfo,
    AppUpdateStatus,
    StagedAppUpdate,
    check_app_update,
    download_and_verify_app_update,
)
from borealis_swapper.core.device_db import POC_PROFILES
from borealis_swapper.core.fw_format import inspect_fw_file
from borealis_swapper.core.github_sync import (
    AuroraSyncResult,
    SourceSyncResult,
    StockDumpSyncResult,
    UpstreamUpdateStatus,
    check_upstream_updates,
    sync_aurora_fpga,
    sync_borealis_source,
    sync_stock_firmware_dump,
)
from borealis_swapper.core.native_builder import (
    BuildArtifact,
    build_borealis_firmware,
    ensure_toolchain,
)
from borealis_swapper.core.state_store import InstalledVerdict, StateStore
from borealis_swapper.core.steamvr_locator import SteamVrInstallation
from borealis_swapper.core.swap_engine import SwapEngine, SwapPlan, SwapResult
from borealis_swapper.core.usb_scanner import InterlockReport, evaluate_interlock, is_unique_serial
from borealis_swapper.core.watchman_hid import DeviceSnapshot, WatchmanClient, WatchmanHidError


@dataclass(frozen=True)
class ScanOutcome:
    interlock: InterlockReport
    snapshot: DeviceSnapshot | None
    verdict: InstalledVerdict | None
    inspect_error: str | None


class DeviceScanWorker(QThread):
    finished_scan = Signal(object)  # ScanOutcome

    def __init__(
        self,
        store: StateStore,
        *,
        force_inspect: bool = True,
        cached_device_key: str | None = None,
        cached_snapshot: DeviceSnapshot | None = None,
    ) -> None:
        super().__init__()
        self.store = store
        self.force_inspect = force_inspect
        self.cached_device_key = cached_device_key
        self.cached_snapshot = cached_snapshot

    def run(self) -> None:
        try:
            interlock = evaluate_interlock()
        except Exception as exc:
            interlock = InterlockReport(
                devices=(),
                steamvr_running=False,
                steamvr_processes=(),
                safe_for_flash=False,
                safe_mode="blocked",
                target_device=None,
                block_reasons=(f"USB 장치 스캔 오류: {exc}",),
            )
            self.finished_scan.emit(ScanOutcome(interlock, None, None, str(exc)))
            return

        snapshot: DeviceSnapshot | None = None
        verdict: InstalledVerdict | None = None
        inspect_err: str | None = None

        if (
            interlock.target_device is not None
            and interlock.target_device.kind == "watchman_v3_app"
            and interlock.target_device.has_control_interface
            and not interlock.steamvr_running
        ):
            can_reuse_cache = (
                not self.force_inspect
                and self.cached_snapshot is not None
                and self.cached_device_key == interlock.target_device.device_key
                and any(p == self.cached_snapshot.usb_path for _, p in interlock.target_device.interface_paths)
            )
            if can_reuse_cache:
                assert self.cached_snapshot is not None
                snapshot = self.cached_snapshot
                verdict = self.store.resolve_installed_status(snapshot)
            else:
                dev = interlock.target_device
                cand_paths = [dev.primary_path] + [
                    p for iface, p in dev.interface_paths if iface in (0, -1) and p != dev.primary_path
                ]
                last_exc: Exception | None = None
                for cand_path in cand_paths:
                    try:
                        with WatchmanClient.open(cand_path, dev.serial) as cli:
                            snapshot = cli.inspect_device()
                        break
                    except (WatchmanHidError, OSError) as exc:
                        last_exc = exc
                if snapshot is not None:
                    if (
                        snapshot.identity.is_poc_supported
                        and snapshot.identity.profile is not None
                        and is_unique_serial(snapshot.serial)
                    ):
                        self.store.record_device_identity(
                            snapshot.serial,
                            snapshot.identity.profile.board_type,
                            snapshot.identity.hwid,
                        )
                    verdict = self.store.resolve_installed_status(snapshot)
                elif last_exc is not None:
                    inspect_err = str(last_exc)

        self.finished_scan.emit(ScanOutcome(interlock, snapshot, verdict, inspect_err))


@dataclass(frozen=True)
class UpdateCheckOutcome:
    upstream: UpstreamUpdateStatus | None
    upstream_error: str | None
    app_update: AppUpdateStatus | None
    app_error: str | None
    silent: bool


class UpdateCheckWorker(QThread):
    finished_check = Signal(object)  # UpdateCheckOutcome

    def __init__(
        self,
        store: StateStore,
        *,
        silent: bool = False,
        check_upstream: bool = True,
        check_app: bool = True,
    ) -> None:
        super().__init__()
        self.store = store
        self.silent = silent
        self.check_upstream = check_upstream
        self.check_app = check_app

    def run(self) -> None:
        upstream: UpstreamUpdateStatus | None = None
        upstream_err: str | None = None
        app_update: AppUpdateStatus | None = None
        app_err: str | None = None

        if self.check_upstream:
            try:
                src = self.store.get_source_info()
                aur = self.store.get_aurora_info()
                upstream = check_upstream_updates(
                    local_commit_sha=src.get("commit_sha") or None,
                    local_aurora_tag=aur.get("tag_name") or None,
                    local_aurora_sha256=aur.get("asset_sha256") or None,
                )
                self.store.record_upstream_check(
                    {
                        "remote_sha": upstream.remote_commit.sha,
                        "remote_short_sha": upstream.remote_commit.short_sha,
                        "remote_date_iso": upstream.remote_commit.date_iso,
                        "remote_message": upstream.remote_commit.message,
                        "ahead_by": upstream.ahead_by,
                        "compare_status": upstream.compare_status,
                        "remote_aurora_tag": upstream.remote_aurora.tag_name if upstream.remote_aurora else "",
                        "checked_at": upstream.checked_at,
                    }
                )
            except Exception as exc:
                upstream_err = str(exc)

        if self.check_app:
            try:
                app_update = check_app_update()
                self.store.record_app_update_check(
                    {
                        "current_version": app_update.current_version,
                        "latest_tag": app_update.latest_release.tag_name if app_update.latest_release else "",
                        "latest_version": app_update.latest_release.version if app_update.latest_release else "",
                        "update_available": app_update.update_available,
                        "checked_at": app_update.checked_at,
                    }
                )
            except Exception as exc:
                app_err = str(exc)

        self.finished_check.emit(
            UpdateCheckOutcome(
                upstream=upstream,
                upstream_error=upstream_err,
                app_update=app_update,
                app_error=app_err,
                silent=self.silent,
            )
        )


class AppUpdateDownloadWorker(QThread):
    log_line = Signal(str)
    progress = Signal(str, int, int)
    succeeded = Signal(object)  # StagedAppUpdate
    failed = Signal(str)

    def __init__(self, paths: AppPaths, release: AppReleaseInfo) -> None:
        super().__init__()
        self.paths = paths
        self.release = release

    def run(self) -> None:
        try:
            def prog(label: str, done: int, total: int) -> None:
                self.progress.emit(label, done, total)

            self.log_line.emit(
                f"Borealis Firmware Swapper {self.release.tag_name} 다운로드 및 SHA-256 검증 시작..."
            )
            staged = download_and_verify_app_update(
                self.release,
                self.paths.updates_dir,
                progress=prog,
            )
            self.log_line.emit(
                f"검증 완료: {staged.staged_exe_path.name} (SHA256={staged.sha256[:12]}...)"
            )
            self.succeeded.emit(staged)
        except Exception as exc:
            self.log_line.emit(traceback.format_exc())
            self.failed.emit(str(exc))


@dataclass(frozen=True)
class SyncAndBuildOutcome:
    source: SourceSyncResult
    aurora: AuroraSyncResult
    artifacts: dict[str, BuildArtifact]
    reused_boards: tuple[str, ...] = ()


class SyncAndBuildWorker(QThread):
    log_line = Signal(str)
    progress = Signal(str, int, int)
    succeeded = Signal(object)  # SyncAndBuildOutcome
    failed = Signal(str)

    def __init__(
        self,
        paths: AppPaths,
        store: StateStore,
        board_types: tuple[str, ...],
        *,
        force_rebuild: bool = False,
    ) -> None:
        super().__init__()
        self.paths = paths
        self.store = store
        self.board_types = board_types
        self.force_rebuild = force_rebuild

    def _try_reuse_cached_build(self, board_type: str, commit_sha: str) -> BuildArtifact | None:
        if self.force_rebuild:
            return None
        rec = self.store.find_build_by_commit(board_type, commit_sha)
        if not rec:
            return None
        fw_path = Path(str(rec.get("fw_path") or ""))
        bin_path = Path(str(rec.get("bin_path") or ""))
        if not fw_path.is_file() or not bin_path.is_file():
            return None
        info = inspect_fw_file(fw_path)
        if (
            not info.is_valid
            or len(info.footers) != 1
            or not info.vector_table_valid
            or not info.is_borealis_app
            or info.raw_crc32 is None
        ):
            return None
        expected_sha = str(rec.get("fw_sha256") or "").lower()
        expected_crc = str(rec.get("app_raw_crc32") or "").lower()
        if expected_sha and info.file_sha256.lower() != expected_sha:
            return None
        if expected_crc and f"0x{info.raw_crc32:08X}".lower() != expected_crc:
            return None
        return BuildArtifact(
            board_type=board_type,
            commit_sha=commit_sha,
            build_epoch=int(rec.get("build_epoch") or 0),
            elf_path=fw_path.with_suffix(".elf"),
            bin_path=bin_path,
            fw_path=fw_path,
            fw_info=info,
            size_summary="",
        )

    def run(self) -> None:
        try:
            def prog(label: str, done: int, total: int) -> None:
                self.progress.emit(label, done, total)

            def log(msg: str) -> None:
                self.log_line.emit(msg)

            log("1) GitHub에서 Borealis 최신 소스 동기화 중...")
            src_res = sync_borealis_source(self.paths.repo_dir, progress=prog)
            log(
                f"   소스 준비 완료: {src_res.commit.short_sha} "
                f"({src_res.commit.date_iso}, 방식={src_res.method}) — {src_res.commit.message}"
            )
            self.store.record_source(
                src_res.commit.sha,
                src_res.commit.timestamp_epoch,
                src_res.commit.message,
                src_res.method,
            )

            log("2) GitHub Releases에서 Aurora FPGA 비트스트림 확인 중...")
            aur_res = sync_aurora_fpga(self.paths.aurora_dir, progress=prog)
            files_meta = {}
            for bt, info in aur_res.fpga_files.items():
                files_meta[bt] = {
                    "path": str(info.path),
                    "file_sha256": info.file_sha256,
                    "file_crc32": f"0x{info.file_crc32:08X}",
                    "raw_crc32": f"0x{info.raw_crc32:08X}" if info.raw_crc32 is not None else "",
                    "aurora_design": info.aurora_design,
                    "fpga_part": info.ice40_header.part if info.ice40_header else "",
                }
                log(
                    f"   Aurora 검증 완료 [{bt}]: {info.path.name if info.path else ''} "
                    f"(design v{info.aurora_design}, {info.ice40_header.part if info.ice40_header else ''}, "
                    f"SHA256={info.file_sha256[:12]}...)"
                )
            self.store.record_aurora(
                aur_res.tag_name,
                aur_res.asset_name,
                aur_res.asset_sha256,
                aur_res.extracted_dir,
                files_meta,
            )

            artifacts: dict[str, BuildArtifact] = {}
            reused_boards: list[str] = []
            need_build: list[str] = []
            targets = self.board_types or tuple(p.board_type for p in POC_PROFILES)

            for bt in targets:
                cached = self._try_reuse_cached_build(bt, src_res.commit.sha)
                if cached is not None:
                    artifacts[bt] = cached
                    reused_boards.append(bt)
                    log(
                        f"   [{bt}] 커밋 {src_res.commit.short_sha}의 검증된 로컬 빌드 재사용 "
                        f"(raw CRC-32=0x{cached.fw_info.raw_crc32:08X}, 재컴파일 생략)"
                    )
                else:
                    need_build.append(bt)

            if need_build:
                log("3) 네이티브 ARM LLVM 툴체인(ATfE 23.1.0) 확인 중...")
                toolchain = ensure_toolchain(self.paths.toolchains_dir, progress=prog, log=log)

                for bt in need_build:
                    out_dir = self.paths.builds_dir / f"{bt}_{src_res.commit.short_sha}"
                    art = build_borealis_firmware(
                        repo_dir=src_res.repo_dir,
                        board_type=bt,
                        output_dir=out_dir,
                        toolchain=toolchain,
                        commit_sha=src_res.commit.sha,
                        build_epoch=src_res.commit.timestamp_epoch or None,
                        progress=prog,
                        log=log,
                    )
                    self.store.record_build(
                        board_type=bt,
                        commit_sha=art.commit_sha,
                        build_epoch=art.build_epoch,
                        fw_path=art.fw_path,
                        bin_path=art.bin_path,
                        app_raw_size=art.fw_info.raw_size or 0,
                        app_raw_crc32=art.fw_info.raw_crc32 or 0,
                        fw_sha256=art.fw_info.file_sha256,
                    )
                    artifacts[bt] = art
            else:
                log("3) 모든 대상 보드가 최신 커밋 빌드를 이미 보유하고 있어 컴파일을 생략했습니다.")

            self.succeeded.emit(
                SyncAndBuildOutcome(src_res, aur_res, artifacts, tuple(reused_boards))
            )
        except Exception as exc:
            self.log_line.emit(traceback.format_exc())
            self.failed.emit(str(exc))


class StockDownloadWorker(QThread):
    log_line = Signal(str)
    progress = Signal(str, int, int)
    succeeded = Signal(object)  # StockDumpSyncResult
    failed = Signal(str)

    def __init__(self, paths: AppPaths, board_type: str) -> None:
        super().__init__()
        self.paths = paths
        self.board_type = board_type

    def run(self) -> None:
        try:
            def prog(label: str, done: int, total: int) -> None:
                self.progress.emit(label, done, total)

            self.log_line.emit(
                f"[{self.board_type}] Nyabsi/lighthouse_flash_dumps에서 순정 App + iCE40 펌웨어 확인 중..."
            )
            res = sync_stock_firmware_dump(
                self.board_type,
                self.paths.stock_cache_dir,
                progress=prog,
            )
            app_state = "신규 다운로드" if res.downloaded_app else "로컬 캐시 검증 통과"
            ice_state = "신규 다운로드" if res.downloaded_ice40 else "로컬 캐시 검증 통과"
            app_crc = (
                f"0x{res.app_fw.raw_crc32:08X}" if res.app_fw.raw_crc32 is not None else "-"
            )
            ice_part = res.ice40_fw.ice40_header.part if res.ice40_fw.ice40_header else "-"
            self.log_line.emit(
                f"   출처: {res.source_label}"
            )
            self.log_line.emit(
                f"   App ({app_state}): {res.app_fw.path.name if res.app_fw.path else ''} "
                f"(raw CRC-32={app_crc}, SHA256={res.app_fw.file_sha256[:12]}...)"
            )
            self.log_line.emit(
                f"   iCE40 ({ice_state}): {res.ice40_fw.path.name if res.ice40_fw.path else ''} "
                f"({ice_part}, SHA256={res.ice40_fw.file_sha256[:12]}...)"
            )
            self.succeeded.emit(res)
        except Exception as exc:
            self.log_line.emit(traceback.format_exc())
            self.failed.emit(str(exc))


class SwapWorker(QThread):
    log_line = Signal(str)
    step_changed = Signal(int, int, str)
    succeeded = Signal(object)  # SwapResult
    failed = Signal(str)

    def __init__(
        self,
        paths: AppPaths,
        store: StateStore,
        steamvr: SteamVrInstallation,
        plan: SwapPlan,
    ) -> None:
        super().__init__()
        self.paths = paths
        self.store = store
        self.steamvr = steamvr
        self.plan = plan

    def run(self) -> None:
        try:
            engine = SwapEngine(self.paths, self.store, self.steamvr)
            res: SwapResult = engine.execute_swap(
                self.plan,
                log=self.log_line.emit,
                step_cb=self.step_changed.emit,
            )
            self.succeeded.emit(res)
        except Exception as exc:
            self.log_line.emit(traceback.format_exc())
            self.failed.emit(str(exc))
