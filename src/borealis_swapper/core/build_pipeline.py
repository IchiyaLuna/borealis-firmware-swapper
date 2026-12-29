"""Qt-independent sync, Aurora validation, native build, and verified-commit fallback pipeline."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from borealis_swapper.config import VERIFIED_BOREALIS_COMMIT, AppPaths
from borealis_swapper.core.device_db import ALL_PROFILES, POC_PROFILES
from borealis_swapper.core.fw_format import inspect_fw_file
from borealis_swapper.core.github_sync import (
    AuroraSyncResult,
    ProgressCallback,
    SourceSyncResult,
    sync_aurora_fpga,
    sync_borealis_source,
)
from borealis_swapper.core.native_builder import (
    BuildArtifact,
    BuildError,
    ToolchainBinaries,
    build_borealis_firmware,
    ensure_toolchain,
)
from borealis_swapper.core.state_store import StateStore

LogCallback = Callable[[str], None]


@dataclass(frozen=True)
class SyncAndBuildOutcome:
    source: SourceSyncResult
    aurora: AuroraSyncResult
    artifacts: dict[str, BuildArtifact]
    reused_boards: tuple[str, ...] = ()
    used_verified_fallback: bool = False
    fallback_reason: str = ""
    failed_master_sha: str | None = None
    warnings: tuple[str, ...] = ()


def try_reuse_cached_build(
    store: StateStore,
    board_type: str,
    commit_sha: str,
    *,
    force_rebuild: bool = False,
) -> BuildArtifact | None:
    """Reuse an existing local `.fw`/`.bin` build only if SHA-256, CRC-32, and vectors still verify."""
    if force_rebuild:
        return None
    rec = store.find_build_by_commit(board_type, commit_sha)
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


def _build_boards_for_commit(
    paths: AppPaths,
    store: StateStore,
    src_res: SourceSyncResult,
    targets: tuple[str, ...],
    *,
    force_rebuild: bool,
    toolchain: ToolchainBinaries | None,
    progress: ProgressCallback | None,
    log: LogCallback,
) -> tuple[dict[str, BuildArtifact], list[str], list[BuildArtifact], ToolchainBinaries | None]:
    artifacts: dict[str, BuildArtifact] = {}
    reused_boards: list[str] = []
    need_build: list[str] = []

    for bt in targets:
        cached = try_reuse_cached_build(
            store, bt, src_res.commit.sha, force_rebuild=force_rebuild
        )
        if cached is not None:
            artifacts[bt] = cached
            reused_boards.append(bt)
            log(
                f"   [{bt}] 커밋 {src_res.commit.short_sha}의 검증된 로컬 빌드 재사용 "
                f"(raw CRC-32=0x{cached.fw_info.raw_crc32:08X}, 재컴파일 생략)"
            )
        else:
            need_build.append(bt)

    newly_built: list[BuildArtifact] = []
    if need_build:
        if toolchain is None:
            log("3) 네이티브 ARM LLVM 툴체인(ATfE 23.1.0) 확인 중...")
            toolchain = ensure_toolchain(paths.toolchains_dir, progress=progress, log=log)

        for bt in need_build:
            out_dir = paths.builds_dir / f"{bt}_{src_res.commit.short_sha}"
            art = build_borealis_firmware(
                repo_dir=src_res.repo_dir,
                board_type=bt,
                output_dir=out_dir,
                toolchain=toolchain,
                commit_sha=src_res.commit.sha,
                build_epoch=src_res.commit.timestamp_epoch or None,
                progress=progress,
                log=log,
            )
            artifacts[bt] = art
            newly_built.append(art)
    else:
        log("3) 모든 대상 보드가 해당 커밋 빌드를 이미 보유하고 있어 컴파일을 생략했습니다.")

    return artifacts, reused_boards, newly_built, toolchain


def run_sync_and_build(
    paths: AppPaths,
    store: StateStore,
    board_types: tuple[str, ...] | list[str] = (),
    *,
    force_rebuild: bool = False,
    commit_sha: str | None = None,
    allow_verified_fallback: bool = True,
    progress: ProgressCallback | None = None,
    log: LogCallback | None = None,
) -> SyncAndBuildOutcome:
    """Sync Borealis + Aurora and build target boards, falling back to `VERIFIED_BOREALIS_COMMIT` on master build breakage."""
    emit_log: LogCallback = log if log is not None else (lambda _msg: None)
    targets = tuple(dict.fromkeys(board_types)) if board_types else tuple(p.board_type for p in POC_PROFILES)
    warnings: list[str] = []

    if commit_sha:
        emit_log(f"1) GitHub에서 지정 Borealis 커밋({commit_sha[:7]}) 동기화 중...")
    else:
        emit_log("1) GitHub에서 Borealis 최신 소스 동기화 중...")
    src_res = sync_borealis_source(paths.repo_dir, progress=progress, commit_sha=commit_sha)
    emit_log(
        f"   소스 준비 완료: {src_res.commit.short_sha} "
        f"({src_res.commit.date_iso}, 방식={src_res.method}) — {src_res.commit.message}"
    )
    store.record_source(
        src_res.commit.sha,
        src_res.commit.timestamp_epoch,
        src_res.commit.message,
        src_res.method,
    )

    emit_log("2) GitHub Releases(Nyabsi/Aurora)에서 Aurora FPGA 비트스트림 확인 중...")
    aur_res = sync_aurora_fpga(
        paths.aurora_dir,
        progress=progress,
        required_boards=targets,
        allow_partial=(len(targets) > 1),
    )
    files_meta: dict[str, dict[str, object]] = {}
    for bt, info in aur_res.fpga_files.items():
        files_meta[bt] = {
            "path": str(info.path),
            "file_sha256": info.file_sha256,
            "file_crc32": f"0x{info.file_crc32:08X}",
            "raw_crc32": f"0x{info.raw_crc32:08X}" if info.raw_crc32 is not None else "",
            "aurora_design": info.aurora_design,
            "fpga_part": info.ice40_header.part if info.ice40_header else "",
        }
        prof = ALL_PROFILES.get(bt)
        fpga_part = info.ice40_header.part if info.ice40_header else ""
        if prof is not None and prof.requires_unpatched_fpga_for_sleep:
            emit_log(
                f"   Valve CB132 v2.26 검증 완료 [{bt}]: {info.path.name if info.path else ''} "
                f"(미패치 순정, TS4231 절전용, {fpga_part}, SHA256={info.file_sha256[:12]}...)"
            )
        else:
            emit_log(
                f"   Aurora 검증 완료 [{bt}]: {info.path.name if info.path else ''} "
                f"(design v{info.aurora_design}, {fpga_part}, SHA256={info.file_sha256[:12]}...)"
            )

    for bt, err_msg in aur_res.board_errors.items():
        prof = ALL_PROFILES.get(bt)
        label = prof.display_name if prof is not None else bt
        warn_txt = f"[{label}] Aurora FPGA 검증 실패로 격리됨 (다른 보드는 정상 진행): {err_msg}"
        warnings.append(warn_txt)
        emit_log(f"   ⚠ {warn_txt}")

    store.record_aurora(
        aur_res.tag_name,
        aur_res.asset_name,
        aur_res.asset_sha256,
        aur_res.extracted_dir,
        files_meta,
    )

    used_verified_fallback = False
    fallback_reason = ""
    failed_master_sha: str | None = None
    toolchain: ToolchainBinaries | None = None

    try:
        artifacts, reused_boards, newly_built, toolchain = _build_boards_for_commit(
            paths,
            store,
            src_res,
            targets,
            force_rebuild=force_rebuild,
            toolchain=toolchain,
            progress=progress,
            log=emit_log,
        )
    except BuildError as build_exc:
        can_fallback = (
            commit_sha is None
            and allow_verified_fallback
            and src_res.commit.sha.lower() != VERIFIED_BOREALIS_COMMIT.lower()
        )
        if not can_fallback:
            raise

        failed_master_sha = src_res.commit.sha
        fallback_reason = str(build_exc)
        emit_log(
            f"   ⚠ 최신 master 커밋({src_res.commit.short_sha}) 빌드 실패: {fallback_reason}"
        )
        emit_log(
            f"   → 검증된 기준 커밋({VERIFIED_BOREALIS_COMMIT[:7]})으로 자동 폴백하여 안전 빌드를 재시도합니다..."
        )
        src_res = sync_borealis_source(
            paths.repo_dir,
            progress=progress,
            commit_sha=VERIFIED_BOREALIS_COMMIT,
        )
        emit_log(
            f"   폴백 소스 준비 완료: {src_res.commit.short_sha} "
            f"({src_res.commit.date_iso}, 방식={src_res.method}) — {src_res.commit.message}"
        )
        store.record_source(
            src_res.commit.sha,
            src_res.commit.timestamp_epoch,
            src_res.commit.message,
            src_res.method,
        )
        artifacts, reused_boards, newly_built, toolchain = _build_boards_for_commit(
            paths,
            store,
            src_res,
            targets,
            force_rebuild=force_rebuild,
            toolchain=toolchain,
            progress=progress,
            log=emit_log,
        )
        used_verified_fallback = True
        warnings.append(
            f"최신 master 커밋({failed_master_sha[:7]}) 빌드가 실패하여 검증된 안전 커밋"
            f"({src_res.commit.short_sha})으로 자동 폴백 빌드했습니다."
        )

    for art in newly_built:
        store.record_build(
            board_type=art.board_type,
            commit_sha=art.commit_sha,
            build_epoch=art.build_epoch,
            fw_path=art.fw_path,
            bin_path=art.bin_path,
            app_raw_size=art.fw_info.raw_size or 0,
            app_raw_crc32=art.fw_info.raw_crc32 or 0,
            fw_sha256=art.fw_info.file_sha256,
        )

    return SyncAndBuildOutcome(
        source=src_res,
        aurora=aur_res,
        artifacts=artifacts,
        reused_boards=tuple(reused_boards),
        used_verified_fallback=used_verified_fallback,
        fallback_reason=fallback_reason,
        failed_master_sha=failed_master_sha,
        warnings=tuple(warnings),
    )
