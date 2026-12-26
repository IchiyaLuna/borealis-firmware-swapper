"""Tests for verified Borealis commit pinning, automatic fallback pipeline, and upstream canary."""

from __future__ import annotations

import importlib.util
import io
import json
import re
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from borealis_swapper.config import (
    ATFE_LINUX_X64,
    ATFE_VERSION,
    VERIFIED_BOREALIS_COMMIT,
    VERIFIED_BOREALIS_COMMIT_DATE,
    AppPaths,
)
from borealis_swapper.core.build_pipeline import run_sync_and_build
from borealis_swapper.core.fw_format import inspect_fw_file, pack_application_fw
from borealis_swapper.core.github_sync import (
    COMMIT_META_FILE,
    AuroraSyncResult,
    RemoteCommitInfo,
    SourceSyncResult,
    SyncError,
    sync_borealis_source,
)
from borealis_swapper.core.native_builder import BuildArtifact, BuildError, ToolchainBinaries
from borealis_swapper.core.state_store import StateStore
from tests.test_fw_format import make_fake_ice40_fw, make_fake_samg55_app_bin


def _load_canary_module():
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "upstream_canary.py"
    spec = importlib.util.spec_from_file_location("upstream_canary", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_fake_borealis_artifact(out_dir: Path, board_type: str, commit_sha: str) -> BuildArtifact:
    out_dir.mkdir(parents=True, exist_ok=True)
    raw = make_fake_samg55_app_bin(f"Watchman v3 Application borealis {board_type} {commit_sha[:7]}".encode())
    fw_bytes = pack_application_fw(raw, timestamp_epoch=1798272603)
    bin_path = out_dir / "firmware.bin"
    fw_path = out_dir / "firmware.fw"
    elf_path = out_dir / "firmware.elf"
    bin_path.write_bytes(raw)
    fw_path.write_bytes(fw_bytes)
    elf_path.write_bytes(b"ELF")
    return BuildArtifact(
        board_type=board_type,
        commit_sha=commit_sha,
        build_epoch=1798272603,
        elf_path=elf_path,
        bin_path=bin_path,
        fw_path=fw_path,
        fw_info=inspect_fw_file(fw_path),
        size_summary="ok",
    )


def _make_fake_aurora_result(
    td: Path,
    *,
    boards: tuple[str, ...] = ("vive_tracker_ver3", "vive_tracker", "index_controller"),
    board_errors: dict[str, str] | None = None,
) -> AuroraSyncResult:
    aur_dir = td / "aurora" / "v0.0.1-fpga"
    aur_dir.mkdir(parents=True, exist_ok=True)
    specs = {
        "vive_tracker_ver3": ("aurora-vive3.fw", "iCE40HX8K-CB132", 2),
        "vive_tracker": ("aurora-vive2.fw", "iCE40HX8K-CB132", 0),
        "index_controller": ("aurora-index.fw", "iCE40HX8K-BG121", 2),
    }
    fpga_files = {}
    for bt in boards:
        fname, part, design = specs[bt]
        p = aur_dir / fname
        p.write_bytes(make_fake_ice40_fw(part, aurora_design=design))
        fpga_files[bt] = inspect_fw_file(p)
    return AuroraSyncResult(
        tag_name="v0.0.1-fpga",
        asset_name="Aurora-FPGA-firmware.zip",
        asset_sha256="aa" * 32,
        extracted_dir=aur_dir,
        fpga_files=fpga_files,
        board_errors=dict(board_errors or {}),
    )


def _create_synthetic_upstream_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "Makefile").write_text(
        """\
ASF := sdk/asf-3.29.0
RTOS := thirdparty/freertos-9.0.0/Source
UZLIB := thirdparty/uzlib-2.9.5/src
ASF_SRCS := sam/drivers/pmc/pmc.c
RTOS_SRCS := tasks.c
UZLIB_SRCS := tinflate.c
ASF_INC := sam/utils
$(OUT)/sob.o: CFLAGS += -ffp-contract=off
$(OUT)/system_samg55.o: CFLAGS += -DSystemInit=asf_SystemInit
$(OUT)/identity.o: CFLAGS += -DBUILD_TIME=1u
""",
        encoding="utf-8",
    )
    (repo / "Dockerfile").write_text(
        f"ARG ATFE_URL=https://artifacts.tools.arm.com/llvm-embedded/{ATFE_VERSION}/ATfE-{ATFE_VERSION}-Linux-x86_64.tar.xz\n"
        f"ARG ATFE_SHA256={ATFE_LINUX_X64.sha256}\n",
        encoding="utf-8",
    )
    (repo / "linker.ld").write_text(
        "MEMORY { FLASH (rx) : ORIGIN = 0x00412000, LENGTH = 0x00032000 }\n",
        encoding="utf-8",
    )
    files = {
        "conf/conf_board.h": "/* conf */\n",
        "include/board/board_vive_tracker_ver3.h": "#define BOARD_SLEEP_DESIGN 2\n",
        "include/board/board_vive_tracker.h": "/* TS4231 unpatched FPGA */\n",
        "include/board/board_index_controller.h": "#define BOARD_SLEEP_DESIGN 2\n",
        "src/main.c": "int main(void) { return 0; }\n",
        "src/board/board_vive_tracker_ver3.c": "/* v3 */\n",
        "src/board/board_vive_tracker.c": "/* v2 */\n",
        "src/board/board_index_controller.c": "/* idx */\n",
        "src/system/hardware.c": 'if (!BOARD_ACCEPTS(id)) {} printf("Watchman v3 %s", "borealis");\n',
        "src/debug/shell_commands.c": 'printf("App ver: git: %s Radio ver: FPGA ver:", "borealis");\n',
        "src/lighthouse/fpga/fpga_load.c": 'debug_log("FPGA: Borealis design %u\\n", d);\n',
        "src/lighthouse/schedule_beams.c": 'debug_log("SS-beams: the FPGA\'s design cannot put sensors to sleep\\n");\n',
        "src/radio/radio.c": 'debug_log("RF: 0x%x\\n", ver);\n',
        "scripts/pack_firmware.py": "struct.pack('<5I20s12sI', 0xC0DEA1DE, 2, 0, 0, 1, b'', b'', 0); 0x32000\n",
        "thirdparty/json.h/json.h": "/* json */\n",
        "sdk/asf-3.29.0/sam/drivers/pmc/pmc.c": "/* pmc */\n",
        "sdk/asf-3.29.0/sam/utils/compiler.h": "/* utils */\n",
        "sdk/asf-3.29.0/thirdparty/CMSIS/Include/core_cmFunc.h": ' : "vfpcc"\n',
        "thirdparty/freertos-9.0.0/Source/tasks.c": "/* tasks */\n",
        "thirdparty/freertos-9.0.0/Source/include/FreeRTOS.h": "/* rtos */\n",
        "thirdparty/freertos-9.0.0/Source/portable/GCC/ARM_CM4F/portmacro.h": "/* port */\n",
        "thirdparty/uzlib-2.9.5/src/tinflate.c": "/* uzlib */\n",
    }
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


class TestUpstreamHardening(unittest.TestCase):
    def test_verified_borealis_commit_constant_is_valid_sha40(self) -> None:
        self.assertRegex(VERIFIED_BOREALIS_COMMIT, re.compile(r"^[0-9a-f]{40}$"))
        self.assertTrue(VERIFIED_BOREALIS_COMMIT_DATE.endswith("Z"))

    def test_sync_borealis_source_supports_pinned_commit_sha_cache_and_zipball_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td) / "borealis-src"

            # 1) Invalid commit SHA rejected immediately
            with self.assertRaisesRegex(SyncError, "유효하지 않은"):
                sync_borealis_source(repo_dir, commit_sha="not-a-sha")

            # 2) Build a tiny zipball for VERIFIED_BOREALIS_COMMIT and simulate API rate-limit fallback
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr(f"Borealis-{VERIFIED_BOREALIS_COMMIT}/Makefile", "ASF := sdk/asf-3.29.0\n")
            zip_payload = zbuf.getvalue()

            def fake_download(urls, dest, expected_sha256=None, label="", progress=None, timeout=60):
                self.assertIn(VERIFIED_BOREALIS_COMMIT, urls[0])
                dest.write_bytes(zip_payload)
                return "00" * 32

            with (
                patch(
                    "borealis_swapper.core.github_sync.fetch_borealis_commit",
                    side_effect=SyncError("GitHub API 한도 초과"),
                ),
                patch("borealis_swapper.core.github_sync.shutil.which", return_value=None),
                patch("borealis_swapper.core.github_sync.download_file_verified", side_effect=fake_download),
            ):
                res = sync_borealis_source(repo_dir, commit_sha=VERIFIED_BOREALIS_COMMIT)
            self.assertEqual(res.commit.sha, VERIFIED_BOREALIS_COMMIT)
            self.assertEqual(res.method, "zipball")
            self.assertTrue(res.updated)
            self.assertTrue((repo_dir / "Makefile").is_file())
            meta = json.loads((repo_dir / COMMIT_META_FILE).read_text(encoding="utf-8"))
            self.assertEqual(meta["sha"], VERIFIED_BOREALIS_COMMIT)

            # 3) Second call hits local cache with ZERO network calls
            with patch(
                "borealis_swapper.core.github_sync.fetch_borealis_commit",
                side_effect=AssertionError("Should not hit GitHub API on pinned cache hit"),
            ):
                res_cached = sync_borealis_source(repo_dir, commit_sha=VERIFIED_BOREALIS_COMMIT)
            self.assertEqual(res_cached.method, "cached")
            self.assertFalse(res_cached.updated)
            self.assertEqual(res_cached.commit.sha, VERIFIED_BOREALIS_COMMIT)

    def test_build_pipeline_falls_back_to_verified_commit_when_master_build_breaks(self) -> None:
        broken_master_sha = "f" * 40
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = AppPaths(root=root / "app")
            paths.ensure_dirs()
            store = StateStore(paths.state_db_path)
            fake_tc = ToolchainBinaries(
                root=root / "tc",
                clang=root / "tc/clang",
                objcopy=root / "tc/objcopy",
                size=root / "tc/size",
            )
            aur_res = _make_fake_aurora_result(
                root,
                boards=("vive_tracker_ver3", "index_controller"),
                board_errors={"vive_tracker": "aurora-vive2.fw SHA-256 화이트리스트 불일치"},
            )
            sync_calls: list[str | None] = []
            logs: list[str] = []

            def fake_sync_source(repo_dir: Path, progress=None, *, commit_sha: str | None = None):
                sync_calls.append(commit_sha)
                sha = commit_sha or broken_master_sha
                repo_dir.mkdir(parents=True, exist_ok=True)
                return SourceSyncResult(
                    repo_dir=repo_dir,
                    commit=RemoteCommitInfo(
                        sha=sha,
                        short_sha=sha[:7],
                        timestamp_epoch=1798272603,
                        date_iso=VERIFIED_BOREALIS_COMMIT_DATE,
                        message="broken master" if sha == broken_master_sha else "verified baseline",
                    ),
                    method="zipball",
                    updated=True,
                )

            def fake_build(
                *,
                repo_dir: Path,
                board_type: str,
                output_dir: Path,
                toolchain: ToolchainBinaries,
                commit_sha: str,
                build_epoch=None,
                progress=None,
                log=None,
            ):
                if commit_sha == broken_master_sha:
                    raise BuildError("Makefile에서 필수 변수를 파싱하지 못했습니다: ASF_SRCS")
                return _make_fake_borealis_artifact(output_dir, board_type, commit_sha)

            with (
                patch("borealis_swapper.core.build_pipeline.sync_borealis_source", side_effect=fake_sync_source),
                patch("borealis_swapper.core.build_pipeline.sync_aurora_fpga", return_value=aur_res),
                patch("borealis_swapper.core.build_pipeline.ensure_toolchain", return_value=fake_tc),
                patch("borealis_swapper.core.build_pipeline.build_borealis_firmware", side_effect=fake_build),
            ):
                outcome = run_sync_and_build(
                    paths,
                    store,
                    ("vive_tracker_ver3",),
                    log=logs.append,
                )

            # Tried master first, then fell back cleanly to VERIFIED_BOREALIS_COMMIT!
            self.assertEqual(sync_calls, [None, VERIFIED_BOREALIS_COMMIT])
            self.assertTrue(outcome.used_verified_fallback)
            self.assertEqual(outcome.failed_master_sha, broken_master_sha)
            self.assertEqual(outcome.source.commit.sha, VERIFIED_BOREALIS_COMMIT)
            self.assertIn("Makefile", outcome.fallback_reason)
            self.assertIn("vive_tracker_ver3", outcome.artifacts)
            self.assertEqual(store.get_source_info()["commit_sha"], VERIFIED_BOREALIS_COMMIT)
            latest_v3 = store.latest_build("vive_tracker_ver3")
            assert latest_v3 is not None
            self.assertEqual(latest_v3["commit_sha"], VERIFIED_BOREALIS_COMMIT)
            # Isolated Aurora failure for vive_tracker was NOT stored into aurora files, but logged as warning!
            self.assertNotIn("vive_tracker", store.get_aurora_info()["files"])
            self.assertIn("vive_tracker_ver3", store.get_aurora_info()["files"])
            self.assertGreaterEqual(len(outcome.warnings), 2)

            # Second run when master is STILL broken reuses cached verified build without recompiling!
            compile_calls: list[str] = []

            def fake_build_second(**kwargs):
                compile_calls.append(kwargs["commit_sha"])
                if kwargs["commit_sha"] == broken_master_sha:
                    raise BuildError("still broken")
                raise AssertionError("Verified fallback build should have been reused from cache!")

            with (
                patch("borealis_swapper.core.build_pipeline.sync_borealis_source", side_effect=fake_sync_source),
                patch("borealis_swapper.core.build_pipeline.sync_aurora_fpga", return_value=aur_res),
                patch("borealis_swapper.core.build_pipeline.ensure_toolchain", return_value=fake_tc),
                patch("borealis_swapper.core.build_pipeline.build_borealis_firmware", side_effect=fake_build_second),
            ):
                outcome2 = run_sync_and_build(paths, store, ("vive_tracker_ver3",))
            self.assertTrue(outcome2.used_verified_fallback)
            self.assertEqual(outcome2.reused_boards, ("vive_tracker_ver3",))
            self.assertEqual(compile_calls, [broken_master_sha])

            # When ALREADY on VERIFIED_BOREALIS_COMMIT, BuildError propagates Fail-Closed (no retry loop)
            def fake_sync_verified(repo_dir: Path, progress=None, *, commit_sha: str | None = None):
                return SourceSyncResult(
                    repo_dir=repo_dir,
                    commit=RemoteCommitInfo(
                        sha=VERIFIED_BOREALIS_COMMIT,
                        short_sha=VERIFIED_BOREALIS_COMMIT[:7],
                        timestamp_epoch=1798272603,
                        date_iso=VERIFIED_BOREALIS_COMMIT_DATE,
                        message="verified",
                    ),
                    method="cached",
                    updated=False,
                )

            with (
                patch("borealis_swapper.core.build_pipeline.sync_borealis_source", side_effect=fake_sync_verified),
                patch("borealis_swapper.core.build_pipeline.sync_aurora_fpga", return_value=aur_res),
                patch("borealis_swapper.core.build_pipeline.ensure_toolchain", return_value=fake_tc),
                patch(
                    "borealis_swapper.core.build_pipeline.build_borealis_firmware",
                    side_effect=BuildError("local compiler error"),
                ),
            ):
                with self.assertRaisesRegex(BuildError, "local compiler error"):
                    run_sync_and_build(paths, store, ("vive_tracker_ver3",), force_rebuild=True)

    def test_upstream_canary_audits_valid_repo_and_flags_drift_and_breaks(self) -> None:
        canary = _load_canary_module()
        boards = ("vive_tracker_ver3", "vive_tracker", "index_controller")

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "Borealis"
            _create_synthetic_upstream_repo(repo)
            summary_md = Path(td) / "summary.md"

            # 1) Clean repo passes audit & CLI exits 0
            rep = canary.audit_upstream_repo(repo, boards)
            self.assertEqual(rep.errors, [])
            self.assertEqual(rep.warnings, [])
            self.assertEqual(set(rep.board_source_counts.keys()), set(boards))

            rc = canary.main(
                [
                    "--repo-dir",
                    str(repo),
                    "--work-dir",
                    str(Path(td) / "work"),
                    "--skip-compile",
                    "--skip-aurora",
                    "--summary-file",
                    str(summary_md),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertIn("**PASS**", summary_md.read_text(encoding="utf-8"))

            # 2) Drift warnings (Dockerfile ATfE bump + Makefile ifdef + new per-file CFLAGS)
            (repo / "Dockerfile").write_text(
                "ARG ATFE_URL=https://artifacts.tools.arm.com/llvm-embedded/24.0.0/ATfE-24.0.0-Linux-x86_64.tar.xz\n"
                "ARG ATFE_SHA256=" + "1" * 64 + "\n",
                encoding="utf-8",
            )
            with (repo / "Makefile").open("a", encoding="utf-8") as fh:
                fh.write("ifdef FEATURE_OPENHOUSE\nCFLAGS += -DFEATURE_OPENHOUSE\nendif\n")
                fh.write("$(OUT)/new_driver.o: CFLAGS += -O2\n")
            rep_drift = canary.audit_upstream_repo(repo, boards)
            self.assertEqual(rep_drift.errors, [])
            self.assertTrue(any("24.0.0" in w for w in rep_drift.warnings))
            self.assertTrue(any("conditional directives" in w for w in rep_drift.warnings))
            self.assertTrue(any("new_driver.o" in w for w in rep_drift.warnings))

            # 3) Hard breaks (BOARD_SLEEP_DESIGN bump + missing radio marker) fail audit & CLI exits 1
            (repo / "include/board/board_vive_tracker_ver3.h").write_text(
                "#define BOARD_SLEEP_DESIGN 3\n", encoding="utf-8"
            )
            (repo / "src/radio/radio.c").write_text('debug_log("radio started\\n");\n', encoding="utf-8")
            rep_fail = canary.audit_upstream_repo(repo, boards)
            self.assertTrue(any("BOARD_SLEEP_DESIGN" in e for e in rep_fail.errors))
            self.assertTrue(any("radio.c" in e for e in rep_fail.errors))

            rc_fail = canary.main(
                [
                    "--repo-dir",
                    str(repo),
                    "--work-dir",
                    str(Path(td) / "work2"),
                    "--skip-compile",
                    "--skip-aurora",
                ]
            )
            self.assertEqual(rc_fail, 1)


if __name__ == "__main__":
    unittest.main()
