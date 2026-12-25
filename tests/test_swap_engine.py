"""End-to-end mocked tests for SwapEngine (Stock <-> Borealis+Aurora & safety rejection)."""

from __future__ import annotations

import json
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

from borealis_swapper.config import AppPaths
from borealis_swapper.core.device_db import classify_hwid
from borealis_swapper.core.fw_format import crc32_u32, inspect_fw_file, pack_application_fw
from borealis_swapper.core.state_store import StateStore
from borealis_swapper.core.steamvr_locator import SteamVrInstallation
from borealis_swapper.core.swap_engine import SwapEngine, SwapError, SwapPlan
from borealis_swapper.core.usb_scanner import (
    VALVE_VID,
    WATCHMAN_V3_APP_PID,
    WATCHMAN_V3_BOOTLOADER_PID,
    InterlockReport,
    UsbSteamVrDevice,
)
from borealis_swapper.core.watchman_hid import (
    BeamScheduleStatus,
    ConsoleInfoStatus,
    DeviceSnapshot,
    FlashRegionStatus,
    parse_version_report,
)
from tests.test_fw_format import make_fake_ice40_fw, make_fake_samg55_app_bin


class _MockDeviceState:
    def __init__(self, hwid: int, app_crc: int, is_borealis: bool, aurora_design: int | None) -> None:
        self.serial = "LHR-99887766"
        self.hwid = hwid
        self.mode = "ready_app"  # or "ready_bootloader"
        self.app_crc = app_crc
        self.ice40_crc = 0x11223344
        self.is_borealis = is_borealis
        self.aurora_design = aurora_design
        self.steamvr_running = False
        self.extra_device = False
        self.flashed_targets: list[tuple[str, Path]] = []

    def interlock(self) -> InterlockReport:
        pid = WATCHMAN_V3_BOOTLOADER_PID if self.mode == "ready_bootloader" else WATCHMAN_V3_APP_PID
        kind = "watchman_v3_bootloader" if self.mode == "ready_bootloader" else "watchman_v3_app"
        dev = UsbSteamVrDevice(
            device_key=f"28de:{pid:04x}:{self.serial}",
            vid=VALVE_VID,
            pid=pid,
            serial=self.serial,
            product_string="Watchman",
            manufacturer_string="Valve",
            primary_path="mock://dev0",
            interface_paths=((0, "mock://dev0"),),
            kind=kind,
        )
        devices = (dev,)
        if self.extra_device:
            other = UsbSteamVrDevice(
                device_key="35bd:0101:BSB",
                vid=0x35BD,
                pid=0x0101,
                serial="BSB",
                product_string="Bigscreen Beyond",
                manufacturer_string="Bigscreen",
                primary_path="mock://hmd",
                interface_paths=((0, "mock://hmd"),),
                kind="other_steamvr",
            )
            devices = (dev, other)
        safe = (len(devices) == 1) and not self.steamvr_running
        return InterlockReport(
            devices=devices,
            steamvr_running=self.steamvr_running,
            steamvr_processes=("vrmonitor.exe",) if self.steamvr_running else (),
            safe_for_flash=safe,
            safe_mode=self.mode if safe else "blocked",
            target_device=dev if safe else None,
            block_reasons=() if safe else ("blocked",),
        )


class _MockWatchmanClient:
    def __init__(self, state: _MockDeviceState) -> None:
        self.state = state

    def __enter__(self) -> _MockWatchmanClient:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def restart(self, bootloader: bool = False) -> None:
        self.state.mode = "ready_bootloader" if bootloader else "ready_app"

    def read_stored_config(self) -> tuple[bytes, str]:
        txt = json.dumps({"device_serial_number": self.state.serial, "imu": {"acc_bias": [0, 0, 0]}})
        return zlib.compress(txt.encode("utf-8"), 9), txt

    def inspect_device(self) -> DeviceSnapshot:
        buf = bytearray(64)
        buf[0] = 0x05
        struct.pack_into("<I", buf, 1, 1798049792 if self.state.is_borealis else 1610000000)
        struct.pack_into("<I", buf, 41, self.state.hwid)
        struct.pack_into("<H", buf, 49, 538)
        vr = parse_version_report(bytes(buf))
        beam = (
            BeamScheduleStatus(
                mode="on",
                state="running",
                motion="still",
                clock="good",
                fpga_can_sleep=bool(self.state.aurora_design and self.state.aurora_design >= 2),
                sweeps_followed=4,
                awake_sensors=2.9,
                total_sensors=20,
                raw_text="",
            )
            if self.state.is_borealis
            else None
        )
        return DeviceSnapshot(
            serial=self.state.serial,
            usb_path="mock://dev0",
            version_report=vr,
            identity=classify_hwid(self.state.hwid),
            console_info=ConsoleInfoStatus(
                serial=self.state.serial,
                hwid=self.state.hwid,
                app_version=vr.fw_timestamp,
                git_tag="borealis" if self.state.is_borealis else "valve-stock",
                radio_version=1545218876,
                fpga_version=538,
            ),
            flash_regions={
                "application": FlashRegionStatus(
                    "application", 0x412000, 0x443FFF, 120000, 204800, self.state.app_crc, 1
                ),
                "ice40_image": FlashRegionStatus(
                    "ice40_image", 0x444000, 0x457FFF, 78331, 81920, self.state.ice40_crc, 1
                ),
            },
            aurora_design_log=self.state.aurora_design,
            beam_status=beam,
            battery=None,
        )


class TestSwapEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.paths = AppPaths(root=root / "data")
        self.paths.ensure_dirs()
        self.store = StateStore(self.paths.state_db_path)

        lwu = root / "lighthouse_watchman_update.exe"
        lwu.write_text("fake", encoding="utf-8")
        self.steamvr = SteamVrInstallation(steamvr_dir=root, lwu_exe=lwu, ld_library_path=None)

        self.borealis_raw = make_fake_samg55_app_bin(b"Watchman v3 borealis vive3", size=4096)
        self.borealis_app_fw = root / "borealis_vive3.fw"
        self.borealis_app_fw.write_bytes(pack_application_fw(self.borealis_raw, timestamp_epoch=1798049792))
        self.aurora_v3_fw = root / "aurora-vive3.fw"
        self.aurora_v3_fw.write_bytes(make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=2))
        self.aurora_idx_fw = root / "aurora-index.fw"
        self.aurora_idx_fw.write_bytes(make_fake_ice40_fw("iCE40HX8K-BG121", aurora_design=2))

        self.stock_raw = make_fake_samg55_app_bin(b"Valve stock watchman vive3", size=4096)
        self.stock_app_fw = root / "stock_vive3.fw"
        self.stock_app_fw.write_bytes(pack_application_fw(self.stock_raw, timestamp_epoch=1610000000))
        self.stock_ice_fw = root / "stock_ice40_v3.fw"
        self.stock_ice_fw.write_bytes(make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0))

        self.store.record_build(
            board_type="vive_tracker_ver3",
            commit_sha="e512bd05a46f8afe37b7b5abf053f6bde6e31f8d",
            build_epoch=1798049792,
            fw_path=self.borealis_app_fw,
            bin_path=root / "firmware.bin",
            app_raw_size=len(self.borealis_raw),
            app_raw_crc32=crc32_u32(self.borealis_raw),
            fw_sha256="ab" * 32,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_engine(self, state: _MockDeviceState) -> SwapEngine:
        def lwu_runner(cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
            if "--target=ice40" in cmd:
                fw_path = Path(cmd[-1])
                info = inspect_fw_file(fw_path)
                state.flashed_targets.append(("ice40", fw_path))
                state.aurora_design = info.aurora_design if info.aurora_design > 0 else None
                state.ice40_crc = info.file_crc32 ^ 0x55555555  # Simulate installer 56B footer
                state.mode = "ready_app"
                return 0, "Successfully updated firmware"
            if "--target=application" in cmd:
                fw_path = Path(cmd[-1])
                info = inspect_fw_file(fw_path)
                state.flashed_targets.append(("application", fw_path))
                state.app_crc = info.raw_crc32 or 0
                state.is_borealis = "borealis" in fw_path.name
                state.mode = "ready_app"
                return 0, "Successfully updated firmware"
            return 0, "OK"

        return SwapEngine(
            paths=self.paths,
            store=self.store,
            steamvr=self.steamvr,
            interlock_fn=state.interlock,
            client_factory=lambda _p, _s: _MockWatchmanClient(state),  # type: ignore[arg-type,return-value]
            lwu_runner=lwu_runner,
            sleep_fn=lambda _s: None,
        )

    def test_full_swap_stock_to_borealis_and_rollback(self) -> None:
        state = _MockDeviceState(
            hwid=0x84020109,
            app_crc=crc32_u32(self.stock_raw),
            is_borealis=False,
            aurora_design=None,
        )
        engine = self._make_engine(state)
        logs: list[str] = []

        # 1) Stock -> Borealis + Aurora
        plan_borealis = SwapPlan(
            target_mode="borealis",
            board_type="vive_tracker_ver3",
            ice40_fw_path=self.aurora_v3_fw,
            app_fw_path=self.borealis_app_fw,
            commit_sha="e512bd05a46f8afe37b7b5abf053f6bde6e31f8d",
            aurora_tag="v0.0.1-fpga",
        )
        res1 = engine.execute_swap(plan_borealis, log=logs.append)
        self.assertTrue(res1.success)
        self.assertIsNotNone(res1.backup_path)
        assert res1.backup_path is not None
        self.assertTrue(res1.backup_path.is_file())
        self.assertEqual(res1.verdict.mode, "borealis_aurora")
        self.assertTrue(res1.verdict.power_saving_active)
        # Borealis flashes application FIRST (for BOARD_ACCEPTS HWID check), then Aurora ice40!
        self.assertEqual([t[0] for t in state.flashed_targets], ["application", "ice40"])

        # 2) Borealis + Aurora -> Stock rollback
        state.flashed_targets.clear()
        plan_stock = SwapPlan(
            target_mode="stock",
            board_type="vive_tracker_ver3",
            ice40_fw_path=self.stock_ice_fw,
            app_fw_path=self.stock_app_fw,
        )
        res2 = engine.execute_swap(plan_stock, log=logs.append)
        self.assertTrue(res2.success)
        self.assertEqual(res2.verdict.mode, "stock")
        self.assertFalse(res2.verdict.power_saving_active)
        # Stock rollback flashes stock ice40 FIRST (while Borealis runs cleanly), then stock app!
        self.assertEqual([t[0] for t in state.flashed_targets], ["ice40", "application"])

    def test_rejects_wrong_fpga_package_and_wrong_board_and_aurora_on_rollback(self) -> None:
        state = _MockDeviceState(0x84020109, crc32_u32(self.stock_raw), False, None)
        engine = self._make_engine(state)

        # Wrong FPGA package (BG121 Index FPGA on Vive Tracker 3.0)
        with self.assertRaisesRegex(SwapError, "FPGA 패키지 불일치"):
            engine.execute_swap(
                SwapPlan("borealis", "vive_tracker_ver3", self.aurora_idx_fw, self.borealis_app_fw),
                log=lambda _m: None,
            )

        # Aurora FPGA mistakenly passed to stock rollback
        with self.assertRaisesRegex(SwapError, "Aurora 패치 FPGA"):
            engine.execute_swap(
                SwapPlan("stock", "vive_tracker_ver3", self.aurora_v3_fw, self.stock_app_fw),
                log=lambda _m: None,
            )

        # Extra HMD connected -> interlock blocks before flashing
        state.extra_device = True
        with self.assertRaisesRegex(SwapError, "안전 인터락 차단"):
            engine.execute_swap(
                SwapPlan("borealis", "vive_tracker_ver3", self.aurora_v3_fw, self.borealis_app_fw),
                log=lambda _m: None,
            )


if __name__ == "__main__":
    unittest.main()
