"""Adversarial red-team failsafe tests proving mis-flashes cannot cause irreversible bricking.

Covers:
  1. Target & architecture attacks: bootloader/radio target injection, non-SAMG55 vectors
     (Watchman v2 / nRF52 / bad SP / non-Thumb / past-EOF Reset_Handler / Lattice in app slot),
     multi-footer parser differentials, Borealis-as-Stock confusion.
  2. Stock auto-discovery poisoning: generic watchman_v3 folder, Vive Tracker 2.0, HMD,
     ambiguous unhinted files, Borealis .fw with `recovery` tag.
  3. Bootloader blind cross-flash attacks:
     - Wrong board selected in Bootloader (Index Controller treated as Vive Tracker 3.0):
       Borealis App flashes FIRST -> BOARD_ACCEPTS() bounces back to Bootloader ->
       SwapEngine ABORTS BEFORE EVER TOUCHING iCE40 FPGA (CB132 never flashed to BG121!).
     - Blind Stock rollback from unknown Bootloader device -> BLOCKED before any flash!
     - Known verified serial in Bootloader -> Stock rollback allowed ONLY for verified board.
  4. Calibration (`stored_conf`) fail-closed backup + restore roundtrip verification.
  5. TOCTOU interlock break right before `lighthouse_watchman_update` execution.
  6. Interlock bypass attempts: duplicate placeholder serials ("LHR BL", "LHR-00000000"),
     collided serials across two physical devices with duplicate interface_number,
     fail-closed process check failure, unlisted VID HMD matched by product keyword.
  7. Supply-chain/build attacks: shifted `linker.ld` FLASH ORIGIN/LENGTH, duplicate C stems,
     Zip-Slip path traversal in archives.
"""

from __future__ import annotations

import hashlib
import json
import struct
import tempfile
import threading
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest.mock import patch

from borealis_swapper.config import AppPaths, resource_path
from borealis_swapper.core.fw_format import (
    FOOTER_STRUCT,
    FW_MAGIC,
    MAX_FW_FILE_SIZE,
    TARGET_APPLICATION,
    TARGET_BOOTLOADER,
    TARGET_RADIO,
    FirmwareFormatError,
    crc32_u32,
    inspect_fw_bytes,
    inspect_fw_file,
    pack_application_fw,
)
from borealis_swapper.core.github_sync import SyncError, _safe_extract_zip
from borealis_swapper.core.native_builder import (
    BuildError,
    _object_path_for_source,
    validate_linker_script,
)
from borealis_swapper.core.single_instance import SingleInstanceGuard
from borealis_swapper.core.state_store import StateStore
from borealis_swapper.core.steamvr_locator import SteamVrInstallation, discover_stock_firmware
from borealis_swapper.core.swap_engine import SwapEngine, SwapError, SwapPlan
from borealis_swapper.core.usb_scanner import (
    PROCESS_CHECK_FAILED_SENTINEL,
    VALVE_VID,
    WATCHMAN_V3_APP_PID,
    WATCHMAN_V3_BOOTLOADER_PID,
    InterlockReport,
    RawHidEntry,
    UsbSteamVrDevice,
    evaluate_interlock,
    is_unique_serial,
)
from borealis_swapper.core.watchman_hid import (
    R_CONF_PIECE,
    R_CONF_START,
    DeviceSnapshot,
    WatchmanClient,
    WatchmanHidError,
)
from tests.test_fw_format import make_fake_ice40_fw, make_fake_samg55_app_bin
from tests.test_swap_engine import _MockDeviceState, _MockWatchmanClient


def _wrap_raw_with_footer(raw: bytes, target: int, tag: bytes = b"test") -> bytes:
    payload = zlib.compress(raw, 9)
    f0 = FOOTER_STRUCT.pack(
        FW_MAGIC, target, len(payload), crc32_u32(payload), 1, b"2026-12-25 00:00:00", tag, 0
    )
    return payload + f0[:52] + struct.pack("<I", crc32_u32(f0))


class _FakeStoredConfTransport:
    """In-memory HidTransport simulating Borealis `stored_config.c` read/write protocol."""

    def __init__(self, initial: bytes = b"") -> None:
        self.stored = initial
        self._reading = False
        self._writing = False
        self._read_pos = 0
        self._write_len = 0
        self._write_buf = bytearray()

    def get_feature(self, report_id: int) -> bytes:
        out = bytearray(64)
        out[0] = report_id
        if report_id == R_CONF_START:
            if not self.stored:
                out[1] = 0xFF
                out[2] = 0xFF
                return bytes(out)
            n = len(self.stored)
            out[1] = (n >> 8) & 0xFF
            out[2] = n & 0xFF
            self._reading = True
            self._read_pos = 0
            return bytes(out)
        if report_id == R_CONF_PIECE and self._reading:
            rem = len(self.stored) - self._read_pos
            n = min(62, rem)
            out[1] = n
            out[2 : 2 + n] = self.stored[self._read_pos : self._read_pos + n]
            self._read_pos += n
            if self._read_pos >= len(self.stored):
                self._reading = False
            return bytes(out)
        raise OSError(f"unexpected GET 0x{report_id:02X}")

    def set_feature(self, data: bytes) -> None:
        rid = data[0]
        if rid == R_CONF_START:
            self._write_len = (data[1] << 8) | data[2]
            self._write_buf = bytearray()
            self._writing = True
            return
        if rid == R_CONF_PIECE and self._writing:
            chunk = data[2 : 2 + 62]
            self._write_buf.extend(chunk)
            if len(self._write_buf) >= self._write_len:
                self.stored = bytes(self._write_buf[: self._write_len])
                self._writing = False
            return
        raise OSError(f"unexpected SET 0x{rid:02X}")

    def close(self) -> None:
        pass


class TestAdversarialFailsafes(unittest.TestCase):
    # ------------------------------------------------------------------ 1. Binary & Target Attacks
    def test_rejects_invalid_samg55_vectors_and_wrong_targets_and_multi_footer(self) -> None:
        # Watchman v2 / wrong flash base (0x00408000 instead of 0x00412000)
        bad_base = make_fake_samg55_app_bin(reset=0x00408109)
        with self.assertRaises(FirmwareFormatError):
            pack_application_fw(bad_base)
        info_bad_base = inspect_fw_bytes(_wrap_raw_with_footer(bad_base, TARGET_APPLICATION))
        self.assertFalse(info_bad_base.is_valid)
        self.assertFalse(info_bad_base.vector_table_valid)

        # nRF52 / non-SAMG55 SRAM SP (0x20040000 > 0x20028000)
        bad_sp = make_fake_samg55_app_bin(sp=0x20040000)
        self.assertFalse(inspect_fw_bytes(_wrap_raw_with_footer(bad_sp, TARGET_APPLICATION)).is_valid)

        # ARM mode (even Reset_Handler, missing Thumb bit 0)
        non_thumb = make_fake_samg55_app_bin(reset=0x00412108)
        self.assertFalse(inspect_fw_bytes(_wrap_raw_with_footer(non_thumb, TARGET_APPLICATION)).is_valid)

        # Reset_Handler pointing past EOF of truncated binary
        past_eof = make_fake_samg55_app_bin(size=512, reset=0x00412801)
        self.assertFalse(inspect_fw_bytes(_wrap_raw_with_footer(past_eof, TARGET_APPLICATION)).is_valid)

        # Lattice FPGA bitstream stuffed into TARGET_APPLICATION footer
        lattice = (
            b"\xff\x00Lattice\x00iCEcube2\x00Part: iCE40HX8K-CB132\x00\x7e\xaa\x99\x7e" + b"\x00" * 512
        )
        self.assertFalse(inspect_fw_bytes(_wrap_raw_with_footer(lattice, TARGET_APPLICATION)).is_valid)

        # Stacked / multi-footer parser differential (inner bootloader, outer application)
        inner_bl = _wrap_raw_with_footer(make_fake_samg55_app_bin(), TARGET_BOOTLOADER)
        outer_f0 = FOOTER_STRUCT.pack(
            FW_MAGIC,
            TARGET_APPLICATION,
            len(inner_bl),
            crc32_u32(inner_bl),
            1,
            b"2026-12-25 00:00:00",
            b"spoof",
            0,
        )
        stacked = inner_bl + outer_f0[:52] + struct.pack("<I", crc32_u32(outer_f0))
        info_stacked = inspect_fw_bytes(stacked)
        self.assertFalse(info_stacked.is_valid)
        self.assertEqual(len(info_stacked.footers), 2)

    # ------------------------------------------------------------------ 2. Stock Discovery Poisoning
    def test_stock_discovery_refuses_ambiguous_cross_board_and_borealis_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svr = Path(td) / "SteamVR"
            fw_dir = svr / "tools/lighthouse/firmware/watchman_v3"
            fw_dir.mkdir(parents=True)

            # Ambiguous file inside `watchman_v3/` MUST NOT be auto-selected for Vive Tracker 3.0!
            (fw_dir / "unknown_device_app.fw").write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Valve generic"), timestamp_epoch=1610000000)
            )
            # Vive Tracker 2.0 & Vive Controller Pro MUST be rejected for Tracker 3.0 & Index!
            (fw_dir / "vive_tracker_pro_app.fw").write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Valve v2"), timestamp_epoch=1610000000)
            )
            (fw_dir / "vive_controller_pro_app.fw").write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Valve wand"), timestamp_epoch=1610000000)
            )
            # Borealis firmware named like vive_tracker_3 with `recovery` tag MUST be rejected as stock!
            (fw_dir / "vive_tracker_3_custom.fw").write_bytes(
                pack_application_fw(
                    make_fake_samg55_app_bin(b"Watchman v3 borealis vive3"),
                    timestamp_epoch=1798000000,
                    builder_tag=b"recovery",
                )
            )
            # Unhinted CB132 FPGA file MUST NOT be guessed blindly
            (fw_dir / "mystery_fpga.fw").write_bytes(
                make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0)
            )

            v3_sel = discover_stock_firmware("vive_tracker_ver3", steamvr_dir=svr)
            self.assertFalse(v3_sel.is_complete)
            self.assertIsNone(v3_sel.app_fw)
            self.assertIsNone(v3_sel.ice40_fw)

            idx_sel = discover_stock_firmware("index_controller", steamvr_dir=svr)
            self.assertFalse(idx_sel.is_complete)
            self.assertIsNone(idx_sel.app_fw)
            self.assertIsNone(idx_sel.ice40_fw)

    # ------------------------------------------------------------------ 3. Bootloader Wrong-Board Defense
    def test_wrong_board_in_bootloader_bounces_before_fpga_is_ever_flashed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = AppPaths(root=root / "data")
            paths.ensure_dirs()
            store = StateStore(paths.state_db_path)
            lwu = root / "lighthouse_watchman_update.exe"
            lwu.write_text("fake", encoding="utf-8")
            steamvr = SteamVrInstallation(steamvr_dir=root, lwu_exe=lwu, ld_library_path=None)

            borealis_v3 = root / "borealis_vive3.fw"
            borealis_v3.write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Watchman v3 borealis vive3"), timestamp_epoch=1798049792)
            )
            aurora_v3 = root / "aurora-vive3.fw"
            aurora_v3.write_bytes(make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=2))
            stock_v3_app = root / "stock_vive3.fw"
            stock_v3_app.write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Valve stock vive3"), timestamp_epoch=1610000000)
            )
            stock_v3_ice = root / "stock_ice40_v3.fw"
            stock_v3_ice.write_bytes(make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0))

            # Physically this is a Valve Index Controller (0x110F0009, BG121!) stuck in Bootloader!
            state = _MockDeviceState(
                hwid=0x110F0009,
                app_crc=0,
                is_borealis=False,
                aurora_design=None,
            )
            state.serial = "LHR BL"  # Unknown bootloader placeholder serial
            state.mode = "ready_bootloader"

            def lwu_runner(cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
                if "--target=application" in cmd:
                    state.flashed_targets.append(("application", Path(cmd[-1])))
                    # Simulate Borealis hardware.c: BOARD_ACCEPTS(0x110F0009) FAILS for vive_tracker_ver3
                    # and immediately calls reset_to_bootloader() BEFORE driving any pins or FPGA!
                    state.mode = "ready_bootloader"
                    return 0, "Successfully updated firmware"
                if "--target=ice40" in cmd:
                    state.flashed_targets.append(("ice40", Path(cmd[-1])))
                    return 0, "Successfully updated firmware"
                return 0, "OK"

            engine = SwapEngine(
                paths=paths,
                store=store,
                steamvr=steamvr,
                interlock_fn=state.interlock,
                client_factory=lambda _p, _s: _MockWatchmanClient(state),  # type: ignore[arg-type,return-value]
                lwu_runner=lwu_runner,
                sleep_fn=lambda _s: None,
            )

            # Attack A: User accidentally picks Vive Tracker 3.0 Borealis+Aurora for Index Controller in Bootloader
            with self.assertRaisesRegex(SwapError, "Bootloader\\(28DE:2301\\)로 복귀"):
                engine.execute_swap(
                    SwapPlan(
                        target_mode="borealis",
                        board_type="vive_tracker_ver3",
                        ice40_fw_path=aurora_v3,
                        app_fw_path=borealis_v3,
                        allow_bootloader_entry=True,
                    ),
                    log=lambda _m: None,
                )
            # CRITICAL PROOF: Wrong CB132 FPGA was NEVER flashed to the BG121 Index Controller!
            self.assertEqual([t[0] for t in state.flashed_targets], ["application"])

            # Attack B: Blind Stock rollback from unknown Bootloader device MUST be blocked BEFORE ANY flash!
            state.flashed_targets.clear()
            with self.assertRaisesRegex(SwapError, "미확인 기기의 순정 롤백을 차단"):
                engine.execute_swap(
                    SwapPlan(
                        target_mode="stock",
                        board_type="vive_tracker_ver3",
                        ice40_fw_path=stock_v3_ice,
                        app_fw_path=stock_v3_app,
                        allow_bootloader_entry=True,
                    ),
                    log=lambda _m: None,
                )
            self.assertEqual(state.flashed_targets, [])

            # Attack C: Bootloader target (.fw with TARGET_BOOTLOADER or TARGET_RADIO) MUST be blocked!
            bl_fw = root / "evil_bootloader.fw"
            bl_fw.write_bytes(_wrap_raw_with_footer(make_fake_samg55_app_bin(), TARGET_BOOTLOADER))
            radio_fw = root / "evil_radio.fw"
            radio_fw.write_bytes(_wrap_raw_with_footer(make_fake_samg55_app_bin(), TARGET_RADIO))
            for evil in (bl_fw, radio_fw):
                with self.assertRaisesRegex(SwapError, "잘못된 타겟"):
                    engine.validate_plan_files(
                        SwapPlan("stock", "vive_tracker_ver3", stock_v3_ice, evil)
                    )

            # Attack D: Borealis app mistakenly passed to Stock rollback MUST be blocked!
            with self.assertRaisesRegex(SwapError, "Borealis Application"):
                engine.validate_plan_files(
                    SwapPlan("stock", "vive_tracker_ver3", stock_v3_ice, borealis_v3)
                )

            # Attack E: Stock app mistakenly passed to Borealis swap MUST be blocked!
            with self.assertRaisesRegex(SwapError, "Borealis 시그니처"):
                engine.validate_plan_files(
                    SwapPlan("borealis", "vive_tracker_ver3", aurora_v3, stock_v3_app)
                )

    # ------------------------------------------------------------------ 4. Calibration Fail-Closed & Restore
    def test_calibration_backup_fail_closed_and_restore_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = AppPaths(root=root / "data")
            paths.ensure_dirs()
            store = StateStore(paths.state_db_path)
            lwu = root / "lighthouse_watchman_update.exe"
            lwu.write_text("fake", encoding="utf-8")
            steamvr = SteamVrInstallation(steamvr_dir=root, lwu_exe=lwu, ld_library_path=None)

            borealis_v3 = root / "borealis_vive3.fw"
            borealis_v3.write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Watchman v3 borealis vive3"), timestamp_epoch=1798049792)
            )
            aurora_v3 = root / "aurora-vive3.fw"
            aurora_v3.write_bytes(make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=2))

            state = _MockDeviceState(0x84020109, 0x11111111, False, None)

            class _FailingBackupClient(_MockWatchmanClient):
                def read_stored_config(self) -> tuple[bytes, str]:
                    raise WatchmanHidError("HID read timeout")

            lwu_called = False

            def lwu_runner(_cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
                nonlocal lwu_called
                lwu_called = True
                return 0, "OK"

            engine = SwapEngine(
                paths=paths,
                store=store,
                steamvr=steamvr,
                interlock_fn=state.interlock,
                client_factory=lambda _p, _s: _FailingBackupClient(state),  # type: ignore[arg-type,return-value]
                lwu_runner=lwu_runner,
                sleep_fn=lambda _s: None,
            )

            with self.assertRaisesRegex(SwapError, "캘리브레이션\\(stored_conf\\) 백업 실패"):
                engine.execute_swap(
                    SwapPlan("borealis", "vive_tracker_ver3", aurora_v3, borealis_v3),
                    log=lambda _m: None,
                )
            self.assertFalse(lwu_called, "Flashing MUST NOT start when calibration backup fails!")

        # Verify write_stored_config roundtrip and rejection of corrupted payloads
        orig_json = json.dumps({"device_serial_number": "LHR-TEST01", "imu": {"bias": [1, 2, 3]}})
        comp = zlib.compress(orig_json.encode("utf-8"), 9)
        transport = _FakeStoredConfTransport()
        cli = WatchmanClient(transport, serial="LHR-TEST01")
        cli.write_stored_config(comp)
        got_comp, got_text = cli.read_stored_config()
        self.assertEqual(got_comp, comp)
        self.assertEqual(got_text, orig_json)

        with self.assertRaises(WatchmanHidError):
            cli.write_stored_config(b"not-valid-zlib")

    # ------------------------------------------------------------------ 5. Multi-Device TOCTOU & Issue #8 Attacks
    def test_toctou_second_bootloader_and_diff_topology_and_bw3_and_hmd_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = AppPaths(root=root / "data")
            paths.ensure_dirs()
            store = StateStore(paths.state_db_path)
            lwu = root / "lighthouse_watchman_update.exe"
            lwu.write_text("fake", encoding="utf-8")
            steamvr = SteamVrInstallation(steamvr_dir=root, lwu_exe=lwu, ld_library_path=None)

            borealis_v3 = root / "borealis_vive3.fw"
            borealis_v3.write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Watchman v3 borealis vive3"), timestamp_epoch=1798049792)
            )
            aurora_v3 = root / "aurora-vive3.fw"
            aurora_v3.write_bytes(make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=2))

            # Attack 5A: Another 28DE:2301 Bootloader appears right after backup (before 0x16 / lwu) -> ABORT!
            state_a = _MockDeviceState(0x84020109, 0x11111111, False, None)
            lwu_calls = 0

            class _PlugBootloaderDuringBackupClient(_MockWatchmanClient):
                def read_stored_config(self) -> tuple[bytes, str]:
                    res = super().read_stored_config()
                    state_a.extra_bootloader = True
                    return res

            def lwu_runner(_cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
                nonlocal lwu_calls
                lwu_calls += 1
                return 0, "OK"

            engine_a = SwapEngine(
                paths=paths,
                store=store,
                steamvr=steamvr,
                interlock_fn=state_a.interlock,
                client_factory=lambda _p, _s: _PlugBootloaderDuringBackupClient(state_a),  # type: ignore[arg-type,return-value]
                lwu_runner=lwu_runner,
                sleep_fn=lambda _s: None,
            )
            with self.assertRaisesRegex(SwapError, "TOCTOU"):
                engine_a.execute_swap(
                    SwapPlan(
                        "borealis",
                        "vive_tracker_ver3",
                        aurora_v3,
                        borealis_v3,
                        target_device_key=f"28de:2300:{state_a.serial}",
                    ),
                    log=lambda _m: None,
                )
            self.assertEqual(lwu_calls, 0)

            # Attack 5B: Non-target 28DE:2300 disappears while LHR BL appears -> diff topology proof FAILS!
            target_b = _MockDeviceState(0x84020109, 0x11111111, False, None)
            target_b.serial = "LHR-TARGET1"
            bystander_present = {"alive": True}
            bl_serial_override = {"serial": "LHR BL"}
            lwu_calls_b = 0

            def interlock_b() -> InterlockReport:
                devs: list[UsbSteamVrDevice] = []
                if bystander_present["alive"]:
                    devs.append(
                        UsbSteamVrDevice(
                            device_key="28de:2300:LHR-BYSTND",
                            vid=VALVE_VID,
                            pid=WATCHMAN_V3_APP_PID,
                            serial="LHR-BYSTND",
                            product_string="Watchman",
                            manufacturer_string="Valve",
                            primary_path="mock://byst",
                            interface_paths=((0, "mock://byst"),),
                            kind="watchman_v3_app",
                        )
                    )
                if target_b.mode == "ready_bootloader":
                    devs.append(
                        UsbSteamVrDevice(
                            device_key="28de:2301:mock://bl",
                            vid=VALVE_VID,
                            pid=WATCHMAN_V3_BOOTLOADER_PID,
                            serial=bl_serial_override["serial"],
                            product_string="Watchman Bootloader",
                            manufacturer_string="Valve",
                            primary_path="mock://bl",
                            interface_paths=((0, "mock://bl"),),
                            kind="watchman_v3_bootloader",
                        )
                    )
                else:
                    devs.append(
                        UsbSteamVrDevice(
                            device_key="28de:2300:LHR-TARGET1",
                            vid=VALVE_VID,
                            pid=WATCHMAN_V3_APP_PID,
                            serial="LHR-TARGET1",
                            product_string="Watchman",
                            manufacturer_string="Valve",
                            primary_path="mock://tgt",
                            interface_paths=((0, "mock://tgt"),),
                            kind="watchman_v3_app",
                        )
                    )
                return InterlockReport(
                    devices=tuple(devs),
                    steamvr_running=False,
                    steamvr_processes=(),
                    safe_for_flash=True,
                    safe_mode="ready_multi" if len(devs) > 1 else target_b.mode,
                    target_device=devs[0] if len(devs) == 1 else None,
                    block_reasons=(),
                )

            class _DropBystanderOnRebootClient(_MockWatchmanClient):
                def restart(self, bootloader: bool = False) -> None:
                    target_b.mode = "ready_bootloader"
                    bystander_present["alive"] = False  # Adversary/glitch drops non-target 2300!

            def lwu_runner_b(_cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
                nonlocal lwu_calls_b
                lwu_calls_b += 1
                return 0, "OK"

            engine_b = SwapEngine(
                paths=paths,
                store=store,
                steamvr=steamvr,
                interlock_fn=interlock_b,
                client_factory=lambda _p, _s: _DropBystanderOnRebootClient(target_b),  # type: ignore[arg-type,return-value]
                lwu_runner=lwu_runner_b,
                sleep_fn=lambda _s: None,
            )
            with self.assertRaisesRegex(SwapError, "차분 토폴로지 증명 실패|비대상 Watchman v3"):
                engine_b.execute_swap(
                    SwapPlan(
                        "borealis",
                        "vive_tracker_ver3",
                        aurora_v3,
                        borealis_v3,
                        target_device_key="28de:2300:LHR-TARGET1",
                    ),
                    log=lambda _m: None,
                )
            self.assertEqual(lwu_calls_b, 0)

            # Attack 5C: Bootloader reports a DIFFERENT unique serial -> BLOCKED before -mw3!
            target_b.mode = "ready_app"
            bystander_present["alive"] = True
            bl_serial_override["serial"] = "LHR-WRONG99"

            class _WrongSerialBootloaderClient(_MockWatchmanClient):
                def restart(self, bootloader: bool = False) -> None:
                    target_b.mode = "ready_bootloader"

            engine_c = SwapEngine(
                paths=paths,
                store=store,
                steamvr=steamvr,
                interlock_fn=interlock_b,
                client_factory=lambda _p, _s: _WrongSerialBootloaderClient(target_b),  # type: ignore[arg-type,return-value]
                lwu_runner=lwu_runner_b,
                sleep_fn=lambda _s: None,
            )
            with self.assertRaisesRegex(SwapError, "시리얼이 대상 기기와 불일치"):
                engine_c.execute_swap(
                    SwapPlan(
                        "borealis",
                        "vive_tracker_ver3",
                        aurora_v3,
                        borealis_v3,
                        target_device_key="28de:2300:LHR-TARGET1",
                    ),
                    log=lambda _m: None,
                )
            self.assertEqual(lwu_calls_b, 0)

            # Attack 5D: Multiple 28DE:2300 connected & 0x16 fails without 2301 -> -bw3 MUST NEVER RUN!
            target_b.mode = "ready_app"
            bystander_present["alive"] = True
            bw3_called = False

            class _Failing0x16Client(_MockWatchmanClient):
                def restart(self, bootloader: bool = False) -> None:
                    raise WatchmanHidError("0x16 rejected")

            def lwu_check_no_bw3(cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
                nonlocal bw3_called
                if "-bw3" in cmd:
                    bw3_called = True
                return 0, "OK"

            engine_d = SwapEngine(
                paths=paths,
                store=store,
                steamvr=steamvr,
                interlock_fn=interlock_b,
                client_factory=lambda _p, _s: _Failing0x16Client(target_b),  # type: ignore[arg-type,return-value]
                lwu_runner=lwu_check_no_bw3,
                sleep_fn=lambda _s: None,
            )
            with self.assertRaisesRegex(SwapError, "`-bw3` 대체를 차단"):
                engine_d.execute_swap(
                    SwapPlan(
                        "borealis",
                        "vive_tracker_ver3",
                        aurora_v3,
                        borealis_v3,
                        target_device_key="28de:2300:LHR-TARGET1",
                    ),
                    log=lambda _m: None,
                )
            self.assertFalse(bw3_called, "-bw3 MUST NEVER run when other 28DE:2300 devices are connected!")

            # Attack 5E: 28DE:2300 HMD (device_class == "hmd") even with Vive Tracker 3.0 HWID -> BLOCKED!
            state_e = _MockDeviceState(0x84020109, 0x11111111, False, None)
            lwu_calls_e = 0

            class _SpoofedHmdClient(_MockWatchmanClient):
                def inspect_device(self) -> DeviceSnapshot:
                    base = super().inspect_device()
                    return DeviceSnapshot(
                        serial=base.serial,
                        usb_path=base.usb_path,
                        version_report=base.version_report,
                        identity=base.identity,
                        console_info=base.console_info,
                        flash_regions=base.flash_regions,
                        aurora_design_log=base.aurora_design_log,
                        beam_status=base.beam_status,
                        battery=base.battery,
                        device_class="hmd",
                        model_number="Beyond 2e",
                        manufacturer="Bigscreen",
                        console_skipped=True,
                    )

            def lwu_runner_e(_cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
                nonlocal lwu_calls_e
                lwu_calls_e += 1
                return 0, "OK"

            engine_e = SwapEngine(
                paths=paths,
                store=store,
                steamvr=steamvr,
                interlock_fn=state_e.interlock,
                client_factory=lambda _p, _s: _SpoofedHmdClient(state_e),  # type: ignore[arg-type,return-value]
                lwu_runner=lwu_runner_e,
                sleep_fn=lambda _s: None,
            )
            with self.assertRaisesRegex(SwapError, "보호 잠금"):
                engine_e.execute_swap(
                    SwapPlan("borealis", "vive_tracker_ver3", aurora_v3, borealis_v3),
                    log=lambda _m: None,
                )
            self.assertEqual(lwu_calls_e, 0)

    # ------------------------------------------------------------------ 6. USB Interlock Bypass Attacks
    def test_interlock_blocks_placeholder_and_collided_serials_and_process_check_failure(self) -> None:
        self.assertFalse(is_unique_serial("LHR BL"))
        self.assertFalse(is_unique_serial("LHR-00000000"))
        self.assertFalse(is_unique_serial("00000000"))
        self.assertTrue(is_unique_serial("LHR-99887766"))

        # Two physical devices in bootloader BOTH reporting placeholder serial "LHR BL" -> BLOCKED!
        two_bl = [
            RawHidEntry(VALVE_VID, WATCHMAN_V3_BOOTLOADER_PID, "LHR BL", "Watchman BL", "Valve", 0, r"\\?\hid#vid_28de&pid_2301#7&aaa"),
            RawHidEntry(VALVE_VID, WATCHMAN_V3_BOOTLOADER_PID, "LHR BL", "Watchman BL", "Valve", 0, r"\\?\hid#vid_28de&pid_2301#7&bbb"),
        ]
        rep = evaluate_interlock(two_bl, process_detector=lambda: ())
        self.assertFalse(rep.safe_for_flash)
        self.assertEqual(len(rep.devices), 2)

        # Two physical devices reporting the SAME real-looking serial (duplicate interface 0!) -> BLOCKED!
        collided = [
            RawHidEntry(VALVE_VID, WATCHMAN_V3_APP_PID, "LHR-DUPE1234", "Watchman", "Valve", 0, r"\\?\hid#vid_28de&pid_2300&mi_00#7&aaa"),
            RawHidEntry(VALVE_VID, WATCHMAN_V3_APP_PID, "LHR-DUPE1234", "Watchman", "Valve", 0, r"\\?\hid#vid_28de&pid_2300&mi_00#7&bbb"),
        ]
        rep_col = evaluate_interlock(collided, process_detector=lambda: ())
        self.assertFalse(rep_col.safe_for_flash)
        self.assertEqual(len(rep_col.devices), 2)

        # Unlisted VID device with Lighthouse product string alongside a valid tracker ->
        # safely separated into other_vr_devices (never treated as flashable Watchman v3 target)
        unlisted_hmd = [
            RawHidEntry(VALVE_VID, WATCHMAN_V3_APP_PID, "LHR-11223344", "Watchman", "Valve", 0, r"\\?\hid#vid_28de&pid_2300&mi_00#7&aaa"),
            RawHidEntry(0x1234, 0x5678, "HMD-001", "Custom Lighthouse HMD", "AcmeVR", 0, r"\\?\hid#vid_1234&pid_5678#7&ccc"),
        ]
        rep_hmd = evaluate_interlock(unlisted_hmd, process_detector=lambda: ())
        self.assertTrue(rep_hmd.safe_for_flash)
        self.assertEqual(len(rep_hmd.watchman_v3_devices), 1)
        self.assertEqual(len(rep_hmd.other_vr_devices), 1)
        self.assertEqual(rep_hmd.other_vr_devices[0].vid, 0x1234)

        # Fail-CLOSED when process detector fails!
        one_tracker = [
            RawHidEntry(VALVE_VID, WATCHMAN_V3_APP_PID, "LHR-11223344", "Watchman", "Valve", 0, r"\\?\hid#vid_28de&pid_2300&mi_00#7&aaa"),
        ]
        rep_fail = evaluate_interlock(one_tracker, process_detector=lambda: (PROCESS_CHECK_FAILED_SENTINEL,))
        self.assertFalse(rep_fail.safe_for_flash)
        self.assertTrue(rep_fail.process_check_failed)
        self.assertTrue(any("Fail-Closed" in r for r in rep_fail.block_reasons))

    # ------------------------------------------------------------------ 7. Build & Supply-Chain Attacks
    def test_linker_guard_object_collision_prevention_and_zip_slip_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()

            # Valid linker.ld passes
            (repo / "linker.ld").write_text(
                "MEMORY { FLASH (rx) : ORIGIN = 0x00412000, LENGTH = 0x00032000 }\n",
                encoding="utf-8",
            )
            validate_linker_script(repo)

            # Shifted ORIGIN overlapping bootloader (0x00400000) MUST fail!
            (repo / "linker.ld").write_text(
                "MEMORY { FLASH (rx) : ORIGIN = 0x00400000, LENGTH = 0x00032000 }\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(BuildError, "부트로더 영역 침범"):
                validate_linker_script(repo)

            # Oversized LENGTH overflowing into ice40_image MUST fail!
            (repo / "linker.ld").write_text(
                "MEMORY { FLASH (rx) : ORIGIN = 0x00412000, LENGTH = 0x00040000 }\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(BuildError, "초과"):
                validate_linker_script(repo)

            # Duplicate C basenames in different folders MUST yield distinct .o files
            obj_dir = Path(td) / "obj"
            a = repo / "src" / "a" / "utils.c"
            b = repo / "src" / "b" / "utils.c"
            a.parent.mkdir(parents=True)
            b.parent.mkdir(parents=True)
            a.write_text("", encoding="utf-8")
            b.write_text("", encoding="utf-8")
            self.assertNotEqual(
                _object_path_for_source(repo, obj_dir, a),
                _object_path_for_source(repo, obj_dir, b),
            )

            # Zip-Slip path traversal MUST be rejected!
            evil_zip = Path(td) / "evil.zip"
            with zipfile.ZipFile(evil_zip, "w") as zf:
                zf.writestr("../../escaped.txt", "pwned")
            with zipfile.ZipFile(evil_zip) as zf:
                with self.assertRaisesRegex(SyncError, "Zip-Slip"):
                    _safe_extract_zip(zf, Path(td) / "out")

    # ------------------------------------------------------------------ 8. Single-Instance, Thread-Safety, OOM & Icon
    def test_single_instance_guard_blocks_second_instance_until_released(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_dir = Path(td)
            g1 = SingleInstanceGuard("BorealisTestSingleInstance_v1", lock_dir)
            g2 = SingleInstanceGuard("BorealisTestSingleInstance_v1", lock_dir)
            try:
                self.assertTrue(g1.acquire())
                self.assertFalse(g2.acquire(), "Second instance MUST be blocked while first is active!")
                g1.release()
                self.assertTrue(g2.acquire(), "Second instance MUST succeed once first releases lock!")
            finally:
                g1.release()
                g2.release()

    def test_state_store_concurrent_writes_stay_atomic_and_valid_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td) / "state.json")
            errors: list[Exception] = []

            def writer(tid: int) -> None:
                try:
                    for i in range(15):
                        store.record_device_identity(f"LHR-{tid:02d}{i:04d}", "vive_tracker_ver3", 0x84020109)
                        store.record_build(
                            board_type="vive_tracker_ver3",
                            commit_sha=f"{tid:02x}{i:05x}" + "a" * 33,
                            build_epoch=1798049792 + i,
                            fw_path=Path(td) / "fw.fw",
                            bin_path=Path(td) / "fw.bin",
                            app_raw_size=1024,
                            app_raw_crc32=0x10000000 + tid * 100 + i,
                            fw_sha256="cc" * 32,
                        )
                        _ = store.get_source_info()
                        _ = store.get_aurora_info()
                        _ = store.latest_build("vive_tracker_ver3")
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=writer, args=(t,)) for t in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15.0)

            self.assertEqual(errors, [])
            reloaded = json.loads((Path(td) / "state.json").read_text(encoding="utf-8"))
            self.assertIsInstance(reloaded, dict)
            self.assertIn("devices", reloaded)
            self.assertIn("builds", reloaded)

    def test_oversized_fw_file_rejected_before_oom_and_bootloader_bounce_during_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            huge = root / "huge_fake.fw"
            huge.write_bytes(b"\x00" * (MAX_FW_FILE_SIZE + 16))
            info = inspect_fw_file(huge)
            self.assertFalse(info.is_valid)
            self.assertTrue(any("허용 한도" in e for e in info.validation_errors))

            # Verify bootloader bounce during post-flash HID retry aborts before touching iCE40!
            paths = AppPaths(root=root / "data")
            paths.ensure_dirs()
            store = StateStore(paths.state_db_path)
            lwu = root / "lighthouse_watchman_update.exe"
            lwu.write_text("fake", encoding="utf-8")
            steamvr = SteamVrInstallation(steamvr_dir=root, lwu_exe=lwu, ld_library_path=None)

            borealis_v3 = root / "borealis_vive3.fw"
            borealis_v3.write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Watchman v3 borealis vive3"), timestamp_epoch=1798049792)
            )
            aurora_v3 = root / "aurora-vive3.fw"
            aurora_v3.write_bytes(make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=2))

            state = _MockDeviceState(0x84020109, 0x11111111, False, None)
            after_app_flashed = {"done": False}

            class _BounceOnRetryClient(_MockWatchmanClient):
                def inspect_device(self):
                    if after_app_flashed["done"]:
                        # First post-flash inspect fails transiently, then device bounces to bootloader!
                        state.mode = "ready_bootloader"
                        raise WatchmanHidError("HID GET 0x05 응답 없음: read error")
                    return super().inspect_device()

            def lwu_runner(cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
                if "--target=application" in cmd:
                    state.flashed_targets.append(("application", Path(cmd[-1])))
                    state.mode = "ready_app"
                    after_app_flashed["done"] = True
                elif "--target=ice40" in cmd:
                    state.flashed_targets.append(("ice40", Path(cmd[-1])))
                return 0, "OK"

            engine = SwapEngine(
                paths=paths,
                store=store,
                steamvr=steamvr,
                interlock_fn=state.interlock,
                client_factory=lambda _p, _s: _BounceOnRetryClient(state),  # type: ignore[arg-type,return-value]
                lwu_runner=lwu_runner,
                sleep_fn=lambda _s: None,
            )
            with self.assertRaisesRegex(SwapError, "Bootloader\\(28DE:2301\\)로 복귀"):
                engine.execute_swap(
                    SwapPlan("borealis", "vive_tracker_ver3", aurora_v3, borealis_v3),
                    log=lambda _m: None,
                )
            self.assertEqual([t[0] for t in state.flashed_targets], ["application"])

    def test_exe_icon_assets_are_valid_multiresolution_ico_and_png(self) -> None:
        ico_path = resource_path("assets/borealis_swapper.ico")
        png_path = resource_path("assets/borealis_swapper.png")
        self.assertTrue(ico_path.is_file(), f"Missing EXE icon: {ico_path}")
        self.assertTrue(png_path.is_file(), f"Missing PNG icon: {png_path}")

        ico_bytes = ico_path.read_bytes()
        reserved, ico_type, count = struct.unpack_from("<HHH", ico_bytes, 0)
        self.assertEqual((reserved, ico_type), (0, 1))
        self.assertGreaterEqual(count, 6)
        sizes = set()
        for i in range(count):
            w, h = struct.unpack_from("<BB", ico_bytes, 6 + i * 16)
            sizes.add(256 if w == 0 else w)
            self.assertEqual(w, h)
        self.assertTrue({16, 32, 48, 256}.issubset(sizes))

        png_bytes = png_path.read_bytes()
        self.assertTrue(png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
        pw, ph = struct.unpack_from(">II", png_bytes, 16)
        self.assertEqual((pw, ph), (256, 256))

    # ------------------------------------------------------------------ 9. VIVE Tracker 2.0 Cross-FPGA & Bootloader Guards
    def test_vive_tracker_2_cross_fpga_and_v219_and_bootloader_attacks_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = AppPaths(root=root / "data")
            paths.ensure_dirs()
            store = StateStore(paths.state_db_path)
            lwu = root / "lighthouse_watchman_update.exe"
            lwu.write_text("fake", encoding="utf-8")
            steamvr = SteamVrInstallation(steamvr_dir=root, lwu_exe=lwu, ld_library_path=None)

            borealis_v2 = root / "borealis_vive2.fw"
            borealis_v2.write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Watchman v3 borealis vive2"), timestamp_epoch=1798272603)
            )
            borealis_v3 = root / "borealis_vive3.fw"
            borealis_v3.write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Watchman v3 borealis vive3"), timestamp_epoch=1798272603)
            )
            aurora_v3_brls = root / "aurora-vive3.fw"
            aurora_v3_brls.write_bytes(make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=2))
            unpatched_v226 = root / "aurora-vive2.fw"
            unpatched_v226_bytes = make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0)
            unpatched_v226.write_bytes(unpatched_v226_bytes)
            stock_v2_app = root / "watchmanv3_app_20181109_v1541806442.fw"
            stock_v2_app.write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"HTC stock tracker 2.0"), timestamp_epoch=1541806442)
            )

            # Physically a VIVE Tracker 3.0 (0x84020109) stuck in Bootloader with unknown serial!
            state = _MockDeviceState(0x84020109, 0, False, None)
            state.serial = "LHR BL"
            state.mode = "ready_bootloader"

            def lwu_runner(cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
                if "--target=application" in cmd:
                    state.flashed_targets.append(("application", Path(cmd[-1])))
                    # Simulate BOARD_ACCEPTS((0x84020109 >> 8) == 0x840200) FAIL -> immediate bootloader bounce!
                    state.mode = "ready_bootloader"
                    return 0, "Successfully updated firmware"
                if "--target=ice40" in cmd:
                    state.flashed_targets.append(("ice40", Path(cmd[-1])))
                    return 0, "Successfully updated firmware"
                return 0, "OK"

            engine = SwapEngine(
                paths=paths,
                store=store,
                steamvr=steamvr,
                interlock_fn=state.interlock,
                client_factory=lambda _p, _s: _MockWatchmanClient(state),  # type: ignore[arg-type,return-value]
                lwu_runner=lwu_runner,
                sleep_fn=lambda _s: None,
            )

            # Attack 9A: 3.0 BRLS Aurora FPGA passed to 2.0 Borealis mode MUST be blocked!
            with self.assertRaisesRegex(SwapError, "BRLS 패치된 Aurora FPGA"):
                engine.validate_plan_files(
                    SwapPlan("borealis", "vive_tracker", aurora_v3_brls, borealis_v2)
                )

            # Attack 9B: 2.0 unpatched CB132 FPGA passed to 3.0 Borealis mode MUST be blocked!
            with self.assertRaisesRegex(SwapError, "Aurora design v2 이상"):
                engine.validate_plan_files(
                    SwapPlan("borealis", "vive_tracker_ver3", unpatched_v226, borealis_v3)
                )

            # Attack 9C: Factory v2.19 CB132 FPGA passed to 2.0 Borealis mode MUST be blocked!
            fake_v219_sha = hashlib.sha256(unpatched_v226_bytes).hexdigest()
            with patch("borealis_swapper.core.swap_engine.VIVE_TRACKER_2_STOCK_V219_FPGA_SHA256", fake_v219_sha):
                with self.assertRaisesRegex(SwapError, "구버전 v2.19"):
                    engine.validate_plan_files(
                        SwapPlan("borealis", "vive_tracker", unpatched_v226, borealis_v2)
                    )

            # Attack 9C-2 (P1-3): Unwhitelisted CB132 / Index HMD `corelv` bitstream MUST be blocked!
            hmd_corelv = root / "ice40cm_corelv_20181219v2_26.fw"
            hmd_corelv.write_bytes(unpatched_v226_bytes)
            with self.assertRaisesRegex(SwapError, "HMD 전용"):
                engine.validate_plan_files(
                    SwapPlan("borealis", "vive_tracker", hmd_corelv, borealis_v2)
                )
            with self.assertRaisesRegex(SwapError, "HMD 전용"):
                engine.validate_plan_files(
                    SwapPlan("stock", "vive_tracker", hmd_corelv, stock_v2_app)
                )
            with self.assertRaisesRegex(SwapError, "화이트리스트"):
                engine.validate_plan_files(
                    SwapPlan("borealis", "vive_tracker", unpatched_v226, borealis_v2)
                )

            # Attack 9D: Blind 2.0 Stock rollback from unknown Bootloader MUST be blocked before ANY flash!
            with self.assertRaisesRegex(SwapError, "미확인 기기의 순정 롤백을 차단"):
                engine.execute_swap(
                    SwapPlan(
                        "stock",
                        "vive_tracker",
                        unpatched_v226,
                        stock_v2_app,
                        allow_bootloader_entry=True,
                    ),
                    log=lambda _m: None,
                )
            self.assertEqual(state.flashed_targets, [])

            # Attack 9E: User picks 2.0 Borealis for a 3.0 in Bootloader -> BOARD_ACCEPTS() bounces before iCE40!
            with patch(
                "borealis_swapper.core.swap_engine.VIVE_TRACKER_2_SLEEP_FPGA_SHA256",
                hashlib.sha256(unpatched_v226_bytes).hexdigest(),
            ):
                with self.assertRaisesRegex(SwapError, "Bootloader\\(28DE:2301\\)로 복귀"):
                    engine.execute_swap(
                        SwapPlan(
                            "borealis",
                            "vive_tracker",
                            unpatched_v226,
                            borealis_v2,
                            allow_bootloader_entry=True,
                        ),
                        log=lambda _m: None,
                    )
            self.assertEqual([t[0] for t in state.flashed_targets], ["application"])

    def test_stock_rollback_post_verify_fails_closed_when_console_unresponsive_and_zero_brls_rejected(
        self,
    ) -> None:
        """P0-3 & P2-8 regression: unresponsive console fails CLOSED; zero-design BRLS & zip-bomb blocked."""
        from borealis_swapper.core.fw_format import BRLS_TAG, TARGET_ICE40
        from borealis_swapper.core.watchman_hid import ConsoleInfoStatus

        # 1) Zero-design BRLS tag (`BRLS\x00\x00\x00\x00`) must fail validation
        raw_ice = (
            b"\xff\x00Lattice\x00iCEcube2\x00Part: iCE40HX8K-CB132\x00\x7e\xaa\x99\x7e" + b"\x00" * 512
        )
        pl = zlib.compress(raw_ice, 9) + BRLS_TAG + struct.pack("<HH", 0, 0)
        f0 = FOOTER_STRUCT.pack(
            FW_MAGIC, TARGET_ICE40, len(pl), crc32_u32(pl), 1, b"2026-12-25 00:00:00", b"spoof", 0
        )
        zero_brls = pl + f0[:52] + struct.pack("<I", crc32_u32(f0))
        info_zb = inspect_fw_bytes(zero_brls)
        self.assertFalse(info_zb.is_valid)
        self.assertTrue(any("zero-version BRLS" in e for e in info_zb.validation_errors))

        # 2) Zip-bomb stored_conf (>256 KB decompressed) must be rejected cleanly
        bomb_comp = zlib.compress(b"{" + b" " * (300 * 1024) + b"}", 9)
        cli_bomb = WatchmanClient(_FakeStoredConfTransport(bomb_comp), serial="LHR-BOMB")
        with self.assertRaisesRegex(WatchmanHidError, "safety limit"):
            cli_bomb.read_stored_config(max_attempts=1, retry_delay_s=0.0)

        # 3) Stock rollback with unresponsive post-flash console MUST FAIL CLOSED!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = AppPaths(root=root / "data")
            paths.ensure_dirs()
            store = StateStore(paths.state_db_path)
            lwu = root / "lighthouse_watchman_update.exe"
            lwu.write_text("fake", encoding="utf-8")
            steamvr = SteamVrInstallation(root, lwu, None)

            stock_fw = root / "stock_v3.fw"
            stock_fw.write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Valve stock", size=4096), timestamp_epoch=1610000000)
            )
            stock_ice = root / "stock_ice.fw"
            stock_ice.write_bytes(make_fake_ice40_fw("iCE40HX8K-CB132", 0))

            state = _MockDeviceState(0x84020109, 0x99999999, True, 2)
            stage_b_done = {"v": False}

            class _UnresponsivePostConsoleClient(_MockWatchmanClient):
                def inspect_device(self) -> DeviceSnapshot:
                    snap = super().inspect_device()
                    if stage_b_done["v"]:
                        return DeviceSnapshot(
                            serial=snap.serial,
                            usb_path=snap.usb_path,
                            version_report=snap.version_report,
                            identity=snap.identity,
                            console_info=ConsoleInfoStatus(None, None, None, None, None, None),
                            flash_regions={},
                            aurora_design_log=None,
                            beam_status=None,
                            battery=None,
                        )
                    return snap

            def lwu_runner(cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
                if "--target=application" in cmd:
                    stage_b_done["v"] = True
                state.mode = "ready_app"
                return 0, "OK"

            engine = SwapEngine(
                paths=paths,
                store=store,
                steamvr=steamvr,
                interlock_fn=state.interlock,
                client_factory=lambda _p, _s: _UnresponsivePostConsoleClient(state),  # type: ignore[arg-type,return-value]
                lwu_runner=lwu_runner,
                sleep_fn=lambda _s: None,
            )
            with self.assertRaisesRegex(SwapError, "Fail-Closed"):
                engine.execute_swap(
                    SwapPlan("stock", "vive_tracker_ver3", stock_ice, stock_fw),
                    log=lambda _m: None,
                )


if __name__ == "__main__":
    unittest.main()
