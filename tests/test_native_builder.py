"""Tests for Borealis Makefile dynamic parser, CMSIS patch logic, and board input resolution."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from borealis_swapper.core.native_builder import (
    _prepare_patched_cmsis,
    parse_borealis_makefile,
    resolve_board_build_inputs,
)

_BOREALIS_REPO_ENV = os.environ.get("BOREALIS_TEST_REPO_DIR")
BOREALIS_FIXTURE_REPO = Path(_BOREALIS_REPO_ENV) if _BOREALIS_REPO_ENV else None

SAMPLE_MAKEFILE = """\
# Synthetic Borealis Makefile excerpt for unit testing
ASF := sdk/asf-3.29.0
RTOS := sdk/freertos
UZLIB := sdk/uzlib

ASF_SRCS := \\
    sam/drivers/pmc/pmc.c \\
    common/utils/interrupt/interrupt_sam_nvic.c # inline comment

RTOS_SRCS := \\
    tasks.c \\
    queue.c

UZLIB_SRCS := tinflate.c

ASF_INC := \\
    sam/utils \\
    sam/drivers/pmc
"""


class TestNativeBuilderMakefileParser(unittest.TestCase):
    def test_parse_synthetic_makefile_patch_cmsis_and_resolve_boards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "borealis"
            repo.mkdir()
            (repo / "Makefile").write_text(SAMPLE_MAKEFILE, encoding="utf-8")

            # Core sources & board sources
            for rel in (
                "conf/conf_board.h",
                "include/system/identity.h",
                "include/board/board_vive_tracker_ver3.h",
                "include/board/board_vive_tracker.h",
                "include/board/board_index_controller.h",
                "src/main.c",
                "src/lighthouse/sob.c",
                "src/lighthouse/schedule_beams.c",
                "src/board/board_vive_tracker_ver3.c",
                "src/board/board_vive_tracker.c",
                "src/board/board_index_controller.c",
                "src/board/board_tl448k6d.c",
                "thirdparty/json.h/json.h",
                "sdk/asf-3.29.0/sam/drivers/pmc/pmc.c",
                "sdk/asf-3.29.0/common/utils/interrupt/interrupt_sam_nvic.c",
                "sdk/asf-3.29.0/sam/utils/compiler.h",
                "sdk/freertos/tasks.c",
                "sdk/freertos/queue.c",
                "sdk/freertos/include/FreeRTOS.h",
                "sdk/freertos/portable/GCC/ARM_CM4F/portmacro.h",
                "sdk/uzlib/tinflate.c",
            ):
                p = repo / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("/* stub */\n", encoding="utf-8")

            cmsis_src = repo / "sdk/asf-3.29.0/thirdparty/CMSIS/Include"
            cmsis_src.mkdir(parents=True, exist_ok=True)
            (cmsis_src / "core_cmFunc.h").write_text(
                '__ASM volatile ("VMSR fpscr, %0" : : "r" (fpscr) : "vfpcc");\n',
                encoding="utf-8",
            )
            (cmsis_src / "core_cm4.h").write_text("/* cm4 */\n", encoding="utf-8")

            plan = parse_borealis_makefile(repo)
            self.assertEqual(plan.asf_dir, "sdk/asf-3.29.0")
            self.assertEqual(plan.rtos_dir, "sdk/freertos")
            self.assertEqual(plan.uzlib_dir, "sdk/uzlib")
            self.assertEqual(
                plan.asf_srcs,
                ("sam/drivers/pmc/pmc.c", "common/utils/interrupt/interrupt_sam_nvic.c"),
            )
            self.assertEqual(plan.rtos_srcs, ("tasks.c", "queue.c"))
            self.assertEqual(plan.uzlib_srcs, ("tinflate.c",))

            # P2-8 regression: `+=` accumulation and tab-preceded inline comments are supported
            from borealis_swapper.core.native_builder import _parse_makefile_vars

            parsed_plus = _parse_makefile_vars(
                "ASF_SRCS := a.c\t# first\nASF_SRCS += b.c c.c # more\nFOO ?= default\nFOO ?= ignored\n"
            )
            self.assertEqual(parsed_plus["ASF_SRCS"], "a.c b.c c.c")
            self.assertEqual(parsed_plus["FOO"], "default")

            cmsis_out = Path(td) / "patched_cmsis"
            _prepare_patched_cmsis(repo, plan, cmsis_out)
            patched = (cmsis_out / "core_cmFunc.h").read_text(encoding="utf-8")
            self.assertNotIn(' : "vfpcc"', patched)
            self.assertTrue((cmsis_out / "core_cm4.h").is_file())

            for board, other_board in (
                ("vive_tracker_ver3", "index_controller"),
                ("vive_tracker", "vive_tracker_ver3"),
                ("index_controller", "vive_tracker_ver3"),
            ):
                all_srcs, ours_set, inc_dirs = resolve_board_build_inputs(repo, board, cmsis_out)
                names = {p.name for p in all_srcs}
                self.assertIn(f"board_{board}.c", names)
                self.assertNotIn(f"board_{other_board}.c", names)
                self.assertNotIn("board_tl448k6d.c", names)
                self.assertIn("sob.c", names)
                self.assertIn("pmc.c", names)
                self.assertIn("tasks.c", names)
                self.assertIn("tinflate.c", names)
                self.assertIn(repo / "src" / "board" / f"board_{board}.c", ours_set)
                self.assertNotIn(repo / "sdk/freertos/tasks.c", ours_set)
                self.assertTrue(all(d.is_dir() for d in inc_dirs))

    def test_parse_real_borealis_repo_if_configured(self) -> None:
        if BOREALIS_FIXTURE_REPO is None or not (BOREALIS_FIXTURE_REPO / "Makefile").is_file():
            self.skipTest("BOREALIS_TEST_REPO_DIR is not set or Makefile not found")

        plan = parse_borealis_makefile(BOREALIS_FIXTURE_REPO)
        self.assertEqual(plan.asf_dir, "sdk/asf-3.29.0")
        self.assertIn("sam/drivers/pmc/pmc.c", plan.asf_srcs)
        self.assertIn("tasks.c", plan.rtos_srcs)
        self.assertIn("tinflate.c", plan.uzlib_srcs)

        with tempfile.TemporaryDirectory() as td:
            cmsis_dir = Path(td) / "cmsis"
            _prepare_patched_cmsis(BOREALIS_FIXTURE_REPO, plan, cmsis_dir)
            cm_func = (cmsis_dir / "core_cmFunc.h").read_text(encoding="utf-8")
            self.assertNotIn(' : "vfpcc"', cm_func)

            for board in ("vive_tracker_ver3", "vive_tracker", "index_controller"):
                all_srcs, ours_set, inc_dirs = resolve_board_build_inputs(
                    BOREALIS_FIXTURE_REPO, board, cmsis_dir
                )
                names = {p.name for p in all_srcs}
                self.assertIn(f"board_{board}.c", names)
                self.assertIn("sob.c", names)
                self.assertIn("schedule_beams.c", names)
                self.assertIn("system_samg55.c", names)
                self.assertGreater(len(ours_set), 60)
                self.assertTrue(all(d.is_dir() for d in inc_dirs))


if __name__ == "__main__":
    unittest.main()
