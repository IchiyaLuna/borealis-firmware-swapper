#!/usr/bin/env python3
"""Daily upstream canary verifier for `Nyabsi/Borealis` + Aurora FPGA compatibility.

Checks:
  1. Upstream `Nyabsi/Borealis` source sync (`master` HEAD or explicit `--commit`).
  2. Linker script memory map, Makefile parser, board input resolution, BOARD_SLEEP_DESIGN,
     binary/console parser markers, Dockerfile ATfE version, and Makefile conditional drift.
  3. Strict per-board Aurora FPGA release validation across all supported boards.
  4. Full native cross-compilation + Watchman `.fw` packing via ATfE 23.1.0 for every board.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

# Allow running directly as `python scripts/upstream_canary.py` without editable install
_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from borealis_swapper.config import (
    ATFE_LINUX_X64,
    ATFE_VERSION,
    AURORA_RELEASES_URL,
    BOREALIS_REPO_URL,
    VERIFIED_BOREALIS_COMMIT,
)
from borealis_swapper.core.device_db import ALL_PROFILES, POC_PROFILES
from borealis_swapper.core.fw_format import MAX_APP_RAW_SIZE
from borealis_swapper.core.github_sync import (
    AuroraSyncResult,
    RemoteCommitInfo,
    SourceSyncResult,
    SyncError,
    read_local_commit_meta,
    sync_aurora_fpga,
    sync_borealis_source,
)
from borealis_swapper.core.native_builder import (
    BuildArtifact,
    BuildError,
    _prepare_patched_cmsis,
    build_borealis_firmware,
    ensure_toolchain,
    parse_borealis_makefile,
    resolve_board_build_inputs,
    validate_linker_script,
)


@dataclass
class RepoAuditReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    board_source_counts: dict[str, int] = field(default_factory=dict)


def _read_text_if_exists(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace")


def audit_upstream_repo(
    repo_dir: Path,
    boards: tuple[str, ...],
) -> RepoAuditReport:
    """Audit an upstream Borealis checkout for breaking changes and structural drift."""
    report = RepoAuditReport()

    # 1) Linker script memory map guard (HARD)
    try:
        validate_linker_script(repo_dir)
    except BuildError as exc:
        report.errors.append(f"linker.ld validation failed: {exc}")

    # 2) Makefile parser & board input resolution (HARD)
    try:
        plan = parse_borealis_makefile(repo_dir)
        with tempfile.TemporaryDirectory(prefix="canary_cmsis_") as td:
            cmsis_dir = Path(td) / "cmsis"
            _prepare_patched_cmsis(repo_dir, plan, cmsis_dir)
            for bt in boards:
                all_srcs, _ours, _incs = resolve_board_build_inputs(repo_dir, bt, cmsis_dir)
                report.board_source_counts[bt] = len(all_srcs)
    except BuildError as exc:
        report.errors.append(f"Makefile / board input resolution failed: {exc}")

    # 3) Makefile conditional / per-file rule drift (WARNING)
    mk_text = _read_text_if_exists(repo_dir / "Makefile")
    if mk_text is not None:
        cond_lines = [
            line.strip()
            for line in mk_text.splitlines()
            if re.match(r"^\s*(ifeq|ifneq|ifdef|ifndef)\b", line)
        ]
        if cond_lines:
            report.warnings.append(
                f"Upstream Makefile now uses conditional directives ({', '.join(cond_lines[:3])}); "
                "verify `native_builder._parse_makefile_vars` handles them."
            )
        if re.search(r"\$\(if\s+[^)]*-D", mk_text):
            report.warnings.append(
                "Upstream Makefile contains conditional `-D` macro flags (`$(if ...)` in CFLAGS); "
                "review whether `native_builder.py` needs matching flag support."
            )
        known_per_file = {"sob.o", "system_samg55.o", "identity.o"}
        for m in re.finditer(r"^\$\(OUT\)/([A-Za-z0-9_.-]+\.o)\s*:\s*CFLAGS\s*\+=", mk_text, re.M):
            obj_name = m.group(1)
            if obj_name not in known_per_file:
                report.warnings.append(
                    f"Upstream Makefile added new per-file CFLAGS override for `{obj_name}`."
                )

    # 4) Dockerfile ATfE toolchain drift (WARNING)
    dockerfile_text = _read_text_if_exists(repo_dir / "Dockerfile")
    if dockerfile_text is not None:
        ver_m = re.search(r"ATfE-([0-9]+\.[0-9]+\.[0-9]+)-Linux", dockerfile_text)
        if ver_m and ver_m.group(1) != ATFE_VERSION:
            report.warnings.append(
                f"Upstream Dockerfile bumped ATfE version to `{ver_m.group(1)}` "
                f"(swapper currently pins `{ATFE_VERSION}`)."
            )
        sha_m = re.search(r"ATFE_SHA256=([0-9a-fA-F]{64})", dockerfile_text)
        if sha_m and sha_m.group(1).lower() != ATFE_LINUX_X64.sha256.lower():
            report.warnings.append(
                f"Upstream Dockerfile ATFE_SHA256 changed (`{sha_m.group(1)[:12]}...`)."
            )

    # 5) Board `BOARD_SLEEP_DESIGN` drift (HARD)
    for bt in boards:
        prof = ALL_PROFILES.get(bt)
        if prof is None:
            continue
        hdr = _read_text_if_exists(repo_dir / "include" / "board" / f"board_{bt}.h")
        if hdr is None:
            report.errors.append(f"Missing board header: include/board/board_{bt}.h")
            continue
        m_design = re.search(r"^\s*#define\s+BOARD_SLEEP_DESIGN\s+(\d+)", hdr, re.M)
        upstream_design = int(m_design.group(1)) if m_design else 0
        if upstream_design != prof.required_sleep_design:
            report.errors.append(
                f"BOARD_SLEEP_DESIGN mismatch for `{bt}`: upstream={upstream_design}, "
                f"device_db={prof.required_sleep_design}"
            )

    # 6) Firmware & console parser contract markers (HARD)
    marker_checks: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("scripts/pack_firmware.py", ("0xC0DEA1DE", "0x32000", "<5I20s12sI")),
        ("src/system/hardware.c", ("Watchman v3 ", '"borealis"', "BOARD_ACCEPTS(")),
        ("src/debug/shell_commands.c", ("App ver:", "Radio ver:", "FPGA ver:", '"borealis"')),
        ("src/lighthouse/fpga/fpga_load.c", ("FPGA: Borealis design ",)),
        ("src/lighthouse/schedule_beams.c", ("SS-beams:", "cannot put sensors to sleep")),
    )
    for rel_path, tokens in marker_checks:
        txt = _read_text_if_exists(repo_dir / rel_path)
        if txt is None:
            report.errors.append(f"Expected upstream file missing: {rel_path}")
            continue
        for tok in tokens:
            if tok not in txt:
                report.errors.append(
                    f"Parser contract marker `{tok}` missing from upstream `{rel_path}`."
                )

    # Radio boot log format check (supports either legacy `[radio] version:` or PR #13 `RF: 0x`)
    radio_txt = _read_text_if_exists(repo_dir / "src/radio/radio.c")
    if radio_txt is None:
        report.errors.append("Expected upstream file missing: src/radio/radio.c")
    elif "[radio] version:" not in radio_txt and "RF: 0x" not in radio_txt:
        report.errors.append(
            "Neither `[radio] version:` nor `RF: 0x` radio boot log marker found in src/radio/radio.c."
        )

    return report


def format_canary_markdown(
    *,
    commit: RemoteCommitInfo | None,
    sync_method: str,
    boards: tuple[str, ...],
    audit: RepoAuditReport,
    aurora_result: AuroraSyncResult | None,
    aurora_fatal_error: str | None,
    build_artifacts: dict[str, BuildArtifact],
    build_errors: dict[str, str],
    skipped_compile: bool,
    skipped_aurora: bool,
) -> str:
    """Render a clean Markdown report suitable for stdout or `$GITHUB_STEP_SUMMARY`."""
    all_ok = (
        not audit.errors
        and aurora_fatal_error is None
        and (aurora_result is None or not any(bt in aurora_result.board_errors for bt in boards))
        and not build_errors
    )
    badge = "PASS" if all_ok else "FAIL"
    lines: list[str] = [f"## Upstream Borealis Canary -- **{badge}**", ""]

    if commit is not None:
        same_as_verified = commit.sha.lower() == VERIFIED_BOREALIS_COMMIT.lower()
        ver_note = (
            "matches `VERIFIED_BOREALIS_COMMIT`"
            if same_as_verified
            else f"ahead/different from `VERIFIED_BOREALIS_COMMIT` (`{VERIFIED_BOREALIS_COMMIT[:7]}`)"
        )
        lines.append(
            f"- **Upstream Commit**: [`{commit.short_sha}`]({BOREALIS_REPO_URL}/commit/{commit.sha}) "
            f"({commit.date_iso or 'unknown date'}, method=`{sync_method}`) -- {commit.message or '(no message)'}"
        )
        lines.append(f"- **Baseline Comparison**: {ver_note}")
    lines.append(f"- **Toolchain**: `ATfE {ATFE_VERSION}` (`{'skipped' if skipped_compile else 'verified'}`)")
    lines.append("")

    # Build results table
    lines.append("### Board Build & Validation")
    lines.append("")
    lines.append("| Board | Sources | App Build | Raw Size / 200 KB | Raw CRC-32 | Aurora FPGA |")
    lines.append("| --- | ---: | --- | ---: | --- | --- |")
    for bt in boards:
        src_cnt = str(audit.board_source_counts.get(bt, "-"))
        if skipped_compile:
            build_cell = "Skipped"
            size_cell = "-"
            crc_cell = "-"
        elif bt in build_artifacts:
            art = build_artifacts[bt]
            raw_sz = art.fw_info.raw_size or 0
            pct = (raw_sz / MAX_APP_RAW_SIZE) * 100.0 if MAX_APP_RAW_SIZE else 0.0
            build_cell = "PASS"
            size_cell = f"{raw_sz:,} B ({pct:.1f}%)"
            crc_cell = f"`0x{art.fw_info.raw_crc32:08X}`" if art.fw_info.raw_crc32 is not None else "-"
        else:
            err_short = (build_errors.get(bt) or "unknown error").splitlines()[0][:80]
            build_cell = f"FAIL: {err_short}"
            size_cell = "-"
            crc_cell = "-"

        if skipped_aurora:
            aur_cell = "Skipped"
        elif aurora_fatal_error is not None:
            aur_cell = f"FAIL: {aurora_fatal_error[:60]}"
        elif aurora_result is not None and bt in aurora_result.fpga_files:
            info = aurora_result.fpga_files[bt]
            if info.aurora_design > 0:
                aur_cell = f"PASS (design v{info.aurora_design})"
            else:
                aur_cell = "PASS (unpatched CB132 v2.26)"
        elif aurora_result is not None and bt in aurora_result.board_errors:
            aur_cell = f"FAIL: {aurora_result.board_errors[bt][:60]}"
        else:
            aur_cell = "-"

        lines.append(f"| `{bt}` | {src_cnt} | {build_cell} | {size_cell} | {crc_cell} | {aur_cell} |")

    if aurora_result is not None:
        lines.extend(
            [
                "",
                f"- **Aurora Release**: [`{aurora_result.tag_name}`]({AURORA_RELEASES_URL}/tag/{aurora_result.tag_name}) "
                f"(`{aurora_result.asset_name}`, SHA-256 `{aurora_result.asset_sha256[:16]}...`)",
            ]
        )

    if audit.warnings:
        lines.extend(["", "### Drift Warnings", ""])
        for w in audit.warnings:
            lines.append(f"- {w}")

    all_errors: list[str] = list(audit.errors)
    if aurora_fatal_error:
        all_errors.append(f"Aurora sync failed: {aurora_fatal_error}")
    elif aurora_result is not None:
        for bt in boards:
            if bt in aurora_result.board_errors:
                all_errors.append(f"Aurora [{bt}]: {aurora_result.board_errors[bt]}")
    for bt, err in build_errors.items():
        all_errors.append(f"Build [{bt}]: {err}")

    if all_errors:
        lines.extend(["", "### Failures", ""])
        for e in all_errors:
            lines.append(f"- {e}")

    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify Nyabsi/Borealis upstream compatibility with borealis-swapper."
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=Path(".canary-work"),
        help="Working directory for Borealis source, Aurora cache, and build outputs.",
    )
    parser.add_argument(
        "--toolchain-dir",
        type=Path,
        default=Path(".canary-toolchains"),
        help="Directory for cached ARM LLVM ATfE toolchain.",
    )
    parser.add_argument(
        "--repo-dir",
        type=Path,
        default=None,
        help="Use an existing local Borealis checkout instead of syncing from GitHub.",
    )
    parser.add_argument(
        "--commit",
        type=str,
        default=None,
        help="Optional 40-char upstream commit SHA (defaults to master HEAD).",
    )
    parser.add_argument(
        "--boards",
        nargs="+",
        default=[p.board_type for p in POC_PROFILES],
        help="Board targets to verify.",
    )
    parser.add_argument(
        "--skip-compile",
        action="store_true",
        help="Skip ATfE download and clang compilation (audit & Aurora checks only).",
    )
    parser.add_argument(
        "--skip-aurora",
        action="store_true",
        help="Skip Aurora FPGA release sync/validation.",
    )
    parser.add_argument(
        "--summary-file",
        type=Path,
        default=None,
        help="Markdown summary output path (defaults to $GITHUB_STEP_SUMMARY if set).",
    )
    args = parser.parse_args(argv)

    boards = tuple(dict.fromkeys(args.boards))
    work_dir: Path = args.work_dir.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    toolchain_dir: Path = args.toolchain_dir.resolve()
    toolchain_dir.mkdir(parents=True, exist_ok=True)

    commit_info: RemoteCommitInfo | None = None
    sync_method = "local"
    if args.repo_dir is not None:
        repo_dir = args.repo_dir.resolve()
        commit_info = read_local_commit_meta(repo_dir)
    else:
        repo_dir = work_dir / "borealis-src"
        target_commit = (args.commit or "").strip() or None
        src_res: SourceSyncResult = sync_borealis_source(
            repo_dir,
            commit_sha=target_commit,
        )
        commit_info = src_res.commit
        sync_method = src_res.method

    audit = audit_upstream_repo(repo_dir, boards)

    aurora_result: AuroraSyncResult | None = None
    aurora_fatal_error: str | None = None
    if not args.skip_aurora:
        try:
            aurora_result = sync_aurora_fpga(
                work_dir / "aurora",
                required_boards=boards,
                allow_partial=True,
            )
        except SyncError as exc:
            aurora_fatal_error = str(exc)

    build_artifacts: dict[str, BuildArtifact] = {}
    build_errors: dict[str, str] = {}
    if not args.skip_compile:
        try:
            toolchain = ensure_toolchain(toolchain_dir, log=print)
        except (BuildError, SyncError) as exc:
            for bt in boards:
                build_errors[bt] = f"Toolchain setup failed: {exc}"
        else:
            commit_sha = commit_info.sha if commit_info else "0" * 40
            epoch = commit_info.timestamp_epoch if (commit_info and commit_info.timestamp_epoch) else None
            for bt in boards:
                try:
                    art = build_borealis_firmware(
                        repo_dir=repo_dir,
                        board_type=bt,
                        output_dir=work_dir / "builds" / bt,
                        toolchain=toolchain,
                        commit_sha=commit_sha,
                        build_epoch=epoch,
                        log=print,
                    )
                    build_artifacts[bt] = art
                except BuildError as exc:
                    build_errors[bt] = str(exc)

    md = format_canary_markdown(
        commit=commit_info,
        sync_method=sync_method,
        boards=boards,
        audit=audit,
        aurora_result=aurora_result,
        aurora_fatal_error=aurora_fatal_error,
        build_artifacts=build_artifacts,
        build_errors=build_errors,
        skipped_compile=args.skip_compile,
        skipped_aurora=args.skip_aurora,
    )
    print("\n" + md)

    summary_path = args.summary_file
    if summary_path is None:
        env_summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if env_summary:
            summary_path = Path(env_summary)
    if summary_path is not None:
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        with summary_path.open("a", encoding="utf-8") as fh:
            fh.write(md + "\n")

    aurora_board_failed = aurora_result is not None and any(
        bt in aurora_result.board_errors for bt in boards
    )
    failed = bool(audit.errors or aurora_fatal_error or aurora_board_failed or build_errors)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
