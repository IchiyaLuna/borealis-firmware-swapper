"""End-to-end mocked tests for SwapEngine (Stock <-> Borealis+Aurora & safety rejection)."""

from __future__ import annotations

import hashlib
import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from borealis_swapper.config import AppPaths
from borealis_swapper.core.device_db import classify_hwid
from borealis_swapper.core.fw_format import crc32_u32, inspect_fw_file, pack_application_fw
from borealis_swapper.core.state_store import StateStore
from borealis_swapper.core.steamvr_locator import SteamVrInstallation
from borealis_swapper.core.swap_engine import (
    BOOTLOADER_PNP_SETTLE_S,
    SwapEngine,
    SwapError,
    SwapPlan,
    _default_lwu_runner_streaming,
    parse_lwu_progress_percent,
)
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
    WatchmanHidError,
    parse_version_report,
)
from tests.test_fw_format import make_fake_ice40_fw, make_fake_samg55_app_bin


class _MockDeviceState:
    def __init__(
        self,
        hwid: int,
        app_crc: int,
        is_borealis: bool,
        aurora_design: int | None,
        radio_version: int = 1545218876,
        fpga_version: int = 538,
    ) -> None:
        self.serial = "LHR-99887766"
        self.hwid = hwid
        self.mode = "ready_app"  # or "ready_bootloader"
        self.app_crc = app_crc
        self.ice40_crc = 0x11223344
        self.is_borealis = is_borealis
        self.aurora_design = aurora_design
        self.radio_version = radio_version
        self.fpga_version = fpga_version
        self.steamvr_running = False
        self.extra_device = False  # Adds a non-Watchman Bigscreen Beyond HMD (coexistence allowed)
        self.extra_bootloader = False  # Adds a coexisting 28DE:2301 Bootloader (blocked by Invariant 1/3)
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
        devices: list[UsbSteamVrDevice] = [dev]
        if self.extra_device:
            devices.append(
                UsbSteamVrDevice(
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
            )
        if self.extra_bootloader:
            devices.append(
                UsbSteamVrDevice(
                    device_key="28de:2301:mock://other_bl",
                    vid=VALVE_VID,
                    pid=WATCHMAN_V3_BOOTLOADER_PID,
                    serial="LHR BL",
                    product_string="Watchman Bootloader",
                    manufacturer_string="Valve",
                    primary_path="mock://other_bl",
                    interface_paths=((0, "mock://other_bl"),),
                    kind="watchman_v3_bootloader",
                )
            )
        bl_count = sum(1 for d in devices if d.kind == "watchman_v3_bootloader")
        safe = (not self.steamvr_running) and (bl_count <= 1)
        return InterlockReport(
            devices=tuple(devices),
            steamvr_running=self.steamvr_running,
            steamvr_processes=("vrmonitor.exe",) if self.steamvr_running else (),
            safe_for_flash=safe,
            safe_mode=(
                "blocked"
                if not safe
                else ("ready_multi" if self.extra_bootloader else self.mode)
            ),
            target_device=None if (not safe or self.extra_bootloader) else dev,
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
        struct.pack_into("<H", buf, 49, self.state.fpga_version)
        vr = parse_version_report(bytes(buf))
        ident = classify_hwid(self.state.hwid)
        if ident.profile and ident.profile.requires_unpatched_fpga_for_sleep:
            can_sleep = (not self.state.aurora_design) and (
                self.state.fpga_version >= ident.profile.min_sleep_fpga_version
            )
            sensor_cnt = ident.profile.sensor_count
        else:
            can_sleep = bool(self.state.aurora_design and self.state.aurora_design >= 2)
            sensor_cnt = ident.profile.sensor_count if ident.profile else 20
        beam = (
            BeamScheduleStatus(
                mode="on",
                state="running",
                motion="still",
                clock="good",
                fpga_can_sleep=can_sleep,
                sweeps_followed=4,
                awake_sensors=2.9,
                total_sensors=sensor_cnt,
                raw_text="",
            )
            if self.state.is_borealis
            else None
        )
        return DeviceSnapshot(
            serial=self.state.serial,
            usb_path="mock://dev0",
            version_report=vr,
            identity=ident,
            console_info=ConsoleInfoStatus(
                serial=self.state.serial,
                hwid=self.state.hwid,
                app_version=vr.fw_timestamp,
                git_tag="borealis" if self.state.is_borealis else "valve-stock",
                radio_version=self.state.radio_version,
                fpga_version=self.state.fpga_version,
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

        # Pre-existing Bootloader (28DE:2301) coexisting with normal app -> Invariant 1 blocks!
        state.extra_bootloader = True
        with self.assertRaisesRegex(SwapError, "안전 인터락 차단"):
            engine.execute_swap(
                SwapPlan(
                    "borealis",
                    "vive_tracker_ver3",
                    self.aurora_v3_fw,
                    self.borealis_app_fw,
                    target_device_key=f"28de:2300:{state.serial}",
                ),
                log=lambda _m: None,
            )

        # Untargeted swap when multiple Watchman v3 devices coexist -> blocked!
        with self.assertRaisesRegex(SwapError, "안전 인터락 차단"):
            engine.execute_swap(
                SwapPlan("borealis", "vive_tracker_ver3", self.aurora_v3_fw, self.borealis_app_fw),
                log=lambda _m: None,
            )
        state.extra_bootloader = False

        # Non-Watchman HMD (35BD:0101) coexisting -> ALLOWED in v2.0.0!
        state.extra_device = True
        res = engine.execute_swap(
            SwapPlan(
                "borealis",
                "vive_tracker_ver3",
                self.aurora_v3_fw,
                self.borealis_app_fw,
                commit_sha="e512bd05a46f8afe37b7b5abf053f6bde6e31f8d",
                aurora_tag="v0.0.1-fpga",
            ),
            log=lambda _m: None,
        )
        self.assertTrue(res.success)

    def test_recovers_from_post_reboot_mi00_delay_and_transient_hid_0x05_read_error(self) -> None:
        state = _MockDeviceState(0x84020109, crc32_u32(self.stock_raw), False, None)
        post_flash_polls = {"remaining_no_mi00": 0, "remaining_read_errors": 0}

        def flaky_interlock() -> InterlockReport:
            rep = state.interlock()
            if (
                rep.safe_mode == "ready_app"
                and rep.target_device is not None
                and post_flash_polls["remaining_no_mi00"] > 0
            ):
                post_flash_polls["remaining_no_mi00"] -= 1
                partial_dev = UsbSteamVrDevice(
                    device_key=rep.target_device.device_key,
                    vid=rep.target_device.vid,
                    pid=rep.target_device.pid,
                    serial=rep.target_device.serial,
                    product_string=rep.target_device.product_string,
                    manufacturer_string=rep.target_device.manufacturer_string,
                    primary_path="mock://mi_01",
                    interface_paths=((1, "mock://mi_01"),),
                    kind="watchman_v3_app",
                )
                return InterlockReport(
                    devices=(partial_dev,),
                    steamvr_running=False,
                    steamvr_processes=(),
                    safe_for_flash=True,
                    safe_mode="ready_app",
                    target_device=partial_dev,
                    block_reasons=(),
                )
            return rep

        class _FlakyPostRebootClient(_MockWatchmanClient):
            def __init__(self, st: _MockDeviceState, path: str) -> None:
                super().__init__(st)
                self.path = path

            def inspect_device(self) -> DeviceSnapshot:
                if self.path != "mock://dev0":
                    raise WatchmanHidError("HID GET 0x05 응답 없음: wrong interface")
                if post_flash_polls["remaining_read_errors"] > 0:
                    post_flash_polls["remaining_read_errors"] -= 1
                    raise WatchmanHidError("HID GET 0x05 응답 없음: read error")
                return super().inspect_device()

        def lwu_runner(cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
            fw_path = Path(cmd[-1])
            info = inspect_fw_file(fw_path)
            if "--target=ice40" in cmd:
                state.flashed_targets.append(("ice40", fw_path))
                state.aurora_design = info.aurora_design if info.is_aurora else None
            elif "--target=application" in cmd:
                state.flashed_targets.append(("application", fw_path))
                state.app_crc = info.raw_crc32 or 0
                state.is_borealis = info.is_borealis_app
            state.mode = "ready_app"
            # Simulate Windows PnP exposing mi_01 before mi_00 + 2 transient HID 0x05 read errors
            post_flash_polls["remaining_no_mi00"] = 2
            post_flash_polls["remaining_read_errors"] = 2
            return 0, "Successfully updated firmware"

        engine = SwapEngine(
            paths=self.paths,
            store=self.store,
            steamvr=self.steamvr,
            interlock_fn=flaky_interlock,
            client_factory=lambda path, _s: _FlakyPostRebootClient(state, path),  # type: ignore[arg-type,return-value]
            lwu_runner=lwu_runner,
            sleep_fn=lambda _s: None,
        )

        logs: list[str] = []
        res = engine.execute_swap(
            SwapPlan(
                target_mode="borealis",
                board_type="vive_tracker_ver3",
                ice40_fw_path=self.aurora_v3_fw,
                app_fw_path=self.borealis_app_fw,
                commit_sha="e512bd05a46f8afe37b7b5abf053f6bde6e31f8d",
                aurora_tag="v0.0.1-fpga",
            ),
            log=logs.append,
        )
        self.assertTrue(res.success)
        self.assertEqual(res.verdict.mode, "borealis_aurora")
        self.assertEqual([t[0] for t in state.flashed_targets], ["application", "ice40"])
        self.assertEqual(post_flash_polls["remaining_no_mi00"], 0)
        self.assertEqual(post_flash_polls["remaining_read_errors"], 0)
        self.assertTrue(any("핸들 재오픈 재시도" in m for m in logs))

    def test_swap_preserves_and_reports_doorman_radio_firmware(self) -> None:
        state = _MockDeviceState(
            hwid=0x84020109,
            app_crc=crc32_u32(self.stock_raw),
            is_borealis=False,
            aurora_design=None,
            radio_version=0x6A00003F,
        )
        engine = self._make_engine(state)
        logs: list[str] = []
        res = engine.execute_swap(
            SwapPlan(
                target_mode="borealis",
                board_type="vive_tracker_ver3",
                ice40_fw_path=self.aurora_v3_fw,
                app_fw_path=self.borealis_app_fw,
                commit_sha="e512bd05a46f8afe37b7b5abf053f6bde6e31f8d",
                aurora_tag="v0.0.1-fpga",
            ),
            log=logs.append,
        )
        self.assertTrue(res.success)
        self.assertEqual(res.verdict.radio_kind, "doorman")
        self.assertIn("[Radio: Doorman]", res.verdict.summary)
        self.assertTrue(any("라디오 펌웨어 유지 확인 완료" in m and "Doorman" in m for m in logs))
        saved_dev = self.store.data["devices"][state.serial]
        self.assertEqual(saved_dev["last_radio_kind"], "doorman")
        self.assertEqual(saved_dev["last_radio_version"], "0x6A00003F")

    def test_set_0x16_error_after_instant_reboot_detects_bootloader_and_skips_bw3(self) -> None:
        state = _MockDeviceState(
            hwid=0x84020109,
            app_crc=crc32_u32(self.stock_raw),
            is_borealis=False,
            aurora_design=None,
            radio_version=0x6A00003F,
        )
        lwu_cmds: list[list[str]] = []

        class _InstantRebootErrorClient(_MockWatchmanClient):
            def restart(self, bootloader: bool = False, *, report_size: int | None = None) -> None:
                # Device immediately reboots into 28DE:2301 AND Windows HidD_SetFeature returns -1 (0x1F)
                state.mode = "ready_bootloader"
                raise WatchmanHidError("HID SET 0x16 전송 실패: send_feature_report(0x16, 65B) failed: Win32 0x1F")

        def lwu_runner(cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
            lwu_cmds.append(list(cmd))
            if "-bw3" in cmd:
                raise AssertionError("-bw3 MUST NOT be called when 0x16 already transitioned to 2301!")
            fw_path = Path(cmd[-1])
            info = inspect_fw_file(fw_path)
            if "--target=application" in cmd:
                state.app_crc = info.raw_crc32 or 0
                state.is_borealis = info.is_borealis_app
            elif "--target=ice40" in cmd:
                state.aurora_design = info.aurora_design if info.is_aurora else None
            state.mode = "ready_app"
            return 0, "Updating... 25%\nUpdating... 100%\nSuccessfully updated firmware"

        percents: list[int] = []
        logs: list[str] = []
        engine = SwapEngine(
            paths=self.paths,
            store=self.store,
            steamvr=self.steamvr,
            interlock_fn=state.interlock,
            client_factory=lambda _p, _s: _InstantRebootErrorClient(state),  # type: ignore[arg-type,return-value]
            lwu_runner=lwu_runner,
            sleep_fn=lambda _s: None,
            platform_name="nt",
        )
        res = engine.execute_swap(
            SwapPlan(
                target_mode="borealis",
                board_type="vive_tracker_ver3",
                ice40_fw_path=self.aurora_v3_fw,
                app_fw_path=self.borealis_app_fw,
                commit_sha="e512bd05a46f8afe37b7b5abf053f6bde6e31f8d",
                aurora_tag="v0.0.1-fpga",
            ),
            log=logs.append,
            lwu_progress_cb=lambda pct, _line: percents.append(pct),
        )
        self.assertTrue(res.success)
        self.assertFalse(any("-bw3" in c for c in lwu_cmds))
        self.assertTrue(any("`-bw3` 대체를 생략" in m for m in logs))
        self.assertEqual(percents, [25, 100, 25, 100])

    def test_enter_bootloader_iterates_mi00_candidates_and_64b_fallback(self) -> None:
        state = _MockDeviceState(0x84020109, crc32_u32(self.stock_raw), False, None)
        attempts: list[tuple[str, int | None]] = []

        def multi_col_interlock() -> InterlockReport:
            rep = state.interlock()
            if rep.safe_mode == "ready_app" and rep.target_device is not None:
                dev = UsbSteamVrDevice(
                    device_key=rep.target_device.device_key,
                    vid=VALVE_VID,
                    pid=WATCHMAN_V3_APP_PID,
                    serial=state.serial,
                    product_string="Watchman",
                    manufacturer_string="Valve",
                    primary_path="mock://mi00_col01",
                    interface_paths=(
                        (0, "mock://mi00_col01"),
                        (0, "mock://mi00_col02"),
                        (1, "mock://mi01"),
                    ),
                    kind="watchman_v3_app",
                )
                return InterlockReport(
                    devices=(dev,),
                    steamvr_running=False,
                    steamvr_processes=(),
                    safe_for_flash=True,
                    safe_mode="ready_app",
                    target_device=dev,
                    block_reasons=(),
                )
            return rep

        class _MultiCandidateClient(_MockWatchmanClient):
            def __init__(self, path: str) -> None:
                super().__init__(state)
                self.path = path

            def restart(self, bootloader: bool = False, *, report_size: int | None = None) -> None:
                attempts.append((self.path, report_size))
                if self.path == "mock://mi00_col02" and report_size == 64:
                    state.mode = "ready_bootloader"
                    return
                raise WatchmanHidError("invalid buffer size")

        engine = SwapEngine(
            paths=self.paths,
            store=self.store,
            steamvr=self.steamvr,
            interlock_fn=multi_col_interlock,
            client_factory=lambda path, _s: _MultiCandidateClient(path),  # type: ignore[arg-type,return-value]
            lwu_runner=lambda cmd, _env: (1, "should not run -bw3") if "-bw3" in cmd else (0, "OK"),
            sleep_fn=lambda _s: None,
            platform_name="nt",
        )
        rep = multi_col_interlock()
        assert rep.target_device is not None
        bl_rep, _baseline = engine._enter_bootloader(rep.target_device, rep, log=lambda _m: None)
        self.assertEqual(len(bl_rep.bootloader_devices), 1)
        self.assertEqual(
            attempts,
            [
                ("mock://mi00_col01", None),
                ("mock://mi00_col01", 64),
                ("mock://mi00_col02", None),
                ("mock://mi00_col02", 64),
            ],
        )

    def test_bootloader_pnp_settle_wait_runs_before_mw3(self) -> None:
        state = _MockDeviceState(0x84020109, crc32_u32(self.stock_raw), False, None)
        events: list[tuple[str, object]] = []

        def fake_sleep(sec: float) -> None:
            events.append(("sleep", sec))

        def lwu_runner(cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
            events.append(("lwu", cmd[1] if len(cmd) > 1 else ""))
            fw_path = Path(cmd[-1])
            info = inspect_fw_file(fw_path)
            if "--target=application" in cmd:
                state.app_crc = info.raw_crc32 or 0
                state.is_borealis = info.is_borealis_app
            elif "--target=ice40" in cmd:
                state.aurora_design = info.aurora_design if info.is_aurora else None
            state.mode = "ready_app"
            return 0, "Successfully updated firmware"

        engine = SwapEngine(
            paths=self.paths,
            store=self.store,
            steamvr=self.steamvr,
            interlock_fn=state.interlock,
            client_factory=lambda _p, _s: _MockWatchmanClient(state),  # type: ignore[arg-type,return-value]
            lwu_runner=lwu_runner,
            sleep_fn=fake_sleep,
        )
        engine.execute_swap(
            SwapPlan(
                target_mode="borealis",
                board_type="vive_tracker_ver3",
                ice40_fw_path=self.aurora_v3_fw,
                app_fw_path=self.borealis_app_fw,
            ),
            log=lambda _m: None,
        )
        lwu_indices = [idx for idx, ev in enumerate(events) if ev == ("lwu", "-mw3")]
        self.assertEqual(len(lwu_indices), 2)
        for idx in lwu_indices:
            self.assertGreater(idx, 0)
            prev_kind, prev_val = events[idx - 1]
            self.assertEqual(prev_kind, "sleep")
            self.assertGreaterEqual(float(prev_val), BOOTLOADER_PNP_SETTLE_S)

    def test_lwu_streaming_sets_cwd_parses_percent_and_enforces_timeout(self) -> None:
        self.assertEqual(parse_lwu_progress_percent("Flashing firmware: 42%"), 42)
        self.assertEqual(parse_lwu_progress_percent("Writing 99.8%"), 99)
        self.assertEqual(parse_lwu_progress_percent("150%"), 100)
        self.assertIsNone(parse_lwu_progress_percent("No percentage here"))

        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td).resolve()
            script = (
                "import os, sys; "
                "sys.stdout.write('CWD=' + os.getcwd() + '\\n'); "
                "sys.stdout.write('Writing 10%\\rWriting 55%\\rWriting 100%\\n'); "
                "sys.stdout.flush()"
            )
            streamed: list[str] = []
            rc, out = _default_lwu_runner_streaming(
                [sys.executable, "-c", script],
                {},
                cwd=work_dir,
                on_line=streamed.append,
                timeout_s=10.0,
            )
            self.assertEqual(rc, 0)
            self.assertIn(f"CWD={work_dir}", out)
            pcts = [p for p in (parse_lwu_progress_percent(line) for line in streamed) if p is not None]
            self.assertEqual(pcts, [10, 55, 100])

            with self.assertRaisesRegex(SwapError, "시간 초과"):
                _default_lwu_runner_streaming(
                    [sys.executable, "-c", "import time; time.sleep(5)"],
                    {},
                    cwd=work_dir,
                    timeout_s=0.3,
                )

    def test_multi_device_selective_swap_with_lhr_bl_differential_topology_proof(self) -> None:
        """Swaps ONLY selected tracker while 2nd tracker, Index Controller, wired 2300 HMD & dongles stay plugged."""
        target = _MockDeviceState(0x84020109, crc32_u32(self.stock_raw), False, None)
        target.serial = "LHR-TRK001"
        bystander_trk = _MockDeviceState(0x84020109, crc32_u32(self.stock_raw), False, None)
        bystander_trk.serial = "LHR-TRK002"
        bystander_idx = _MockDeviceState(0x110F0109, 0x22222222, False, None)
        bystander_idx.serial = "LHR-IDX003"
        bystander_hmd_dev = UsbSteamVrDevice(
            device_key="28de:2300:LHR-BSB2E",
            vid=VALVE_VID,
            pid=WATCHMAN_V3_APP_PID,
            serial="LHR-BSB2E",
            product_string="Bigscreen Beyond 2e",
            manufacturer_string="Bigscreen",
            primary_path="mock://hmd_2300",
            interface_paths=((0, "mock://hmd_2300"),),
            kind="watchman_v3_app",
        )
        dongle_dev = UsbSteamVrDevice(
            device_key="6767:0727:DOORMAN1",
            vid=0x6767,
            pid=0x0727,
            serial="DOORMAN1",
            product_string="Doorman Dongle",
            manufacturer_string="openhouse",
            primary_path="mock://doorman",
            interface_paths=((0, "mock://doorman"),),
            kind="other_steamvr",
        )

        # Track whether target's reboot is briefly delayed while bystanders sit in ready_app
        reboot_delay = {"polls": 0}
        opened_paths: list[str] = []

        def bus_interlock() -> InterlockReport:
            devs: list[UsbSteamVrDevice] = [bystander_hmd_dev, dongle_dev]
            for st, path in ((bystander_trk, "mock://trk2"), (bystander_idx, "mock://idx3")):
                devs.append(
                    UsbSteamVrDevice(
                        device_key=f"28de:2300:{st.serial}",
                        vid=VALVE_VID,
                        pid=WATCHMAN_V3_APP_PID,
                        serial=st.serial,
                        product_string="Watchman",
                        manufacturer_string="Valve",
                        primary_path=path,
                        interface_paths=((0, path),),
                        kind="watchman_v3_app",
                    )
                )
            if target.mode == "ready_bootloader":
                # Simulate real Watchman bootloader reporting non-unique placeholder serial "LHR BL"
                devs.append(
                    UsbSteamVrDevice(
                        device_key="28de:2301:mock://bl_target",
                        vid=VALVE_VID,
                        pid=WATCHMAN_V3_BOOTLOADER_PID,
                        serial="LHR BL",
                        product_string="Watchman Bootloader",
                        manufacturer_string="Valve",
                        primary_path="mock://bl_target",
                        interface_paths=((0, "mock://bl_target"),),
                        kind="watchman_v3_bootloader",
                    )
                )
            elif reboot_delay["polls"] > 0:
                # Target is mid-reboot (absent from bus) while bystanders remain in 2300!
                reboot_delay["polls"] -= 1
            else:
                devs.append(
                    UsbSteamVrDevice(
                        device_key=f"28de:2300:{target.serial}",
                        vid=VALVE_VID,
                        pid=WATCHMAN_V3_APP_PID,
                        serial=target.serial,
                        product_string="Watchman",
                        manufacturer_string="Valve",
                        primary_path="mock://trk1",
                        interface_paths=((0, "mock://trk1"),),
                        kind="watchman_v3_app",
                    )
                )
            return InterlockReport(
                devices=tuple(devs),
                steamvr_running=False,
                steamvr_processes=(),
                safe_for_flash=True,
                safe_mode="ready_multi",
                target_device=None,
                block_reasons=(),
            )

        def client_factory(path: str, _serial: str) -> _MockWatchmanClient:
            opened_paths.append(path)
            if path != "mock://trk1":
                raise AssertionError(f"MUST ONLY open selected target path, got {path}!")
            return _MockWatchmanClient(target)

        def lwu_runner(cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
            fw_path = Path(cmd[-1])
            info = inspect_fw_file(fw_path)
            if "--target=application" in cmd:
                target.flashed_targets.append(("application", fw_path))
                target.app_crc = info.raw_crc32 or 0
                target.is_borealis = info.is_borealis_app
            elif "--target=ice40" in cmd:
                target.flashed_targets.append(("ice40", fw_path))
                target.aurora_design = info.aurora_design if info.is_aurora else None
            target.mode = "ready_app"
            # Delay target's reappearance by 2 polls to prove bystanders in 2300 are NEVER mistaken!
            reboot_delay["polls"] = 2
            return 0, "Successfully updated firmware"

        engine = SwapEngine(
            paths=self.paths,
            store=self.store,
            steamvr=self.steamvr,
            interlock_fn=bus_interlock,
            client_factory=client_factory,  # type: ignore[arg-type]
            lwu_runner=lwu_runner,
            sleep_fn=lambda _s: None,
        )

        res = engine.execute_swap(
            SwapPlan(
                target_mode="borealis",
                board_type="vive_tracker_ver3",
                ice40_fw_path=self.aurora_v3_fw,
                app_fw_path=self.borealis_app_fw,
                commit_sha="e512bd05a46f8afe37b7b5abf053f6bde6e31f8d",
                aurora_tag="v0.0.1-fpga",
                target_device_key="28de:2300:LHR-TRK001",
                target_serial="LHR-TRK001",
                target_hid_path="mock://trk1",
            ),
            log=lambda _m: None,
        )
        self.assertTrue(res.success)
        self.assertEqual(res.serial, "LHR-TRK001")
        self.assertEqual(res.verdict.mode, "borealis_aurora")
        self.assertEqual(reboot_delay["polls"], 0)
        self.assertTrue(all(p == "mock://trk1" for p in opened_paths))
        self.assertFalse(bystander_trk.is_borealis)
        self.assertFalse(bystander_idx.is_borealis)

    def test_bootloader_recovery_from_lhr_bl_with_coexisting_2300_identifies_new_device(self) -> None:
        """Recovers an LHR BL bootloader device while another 28DE:2300 tracker stays connected."""
        recovering = _MockDeviceState(0x84020109, 0, False, None)
        recovering.serial = "LHR-RECOV99"
        recovering.mode = "ready_bootloader"

        bystander = UsbSteamVrDevice(
            device_key="28de:2300:LHR-BYSTND1",
            vid=VALVE_VID,
            pid=WATCHMAN_V3_APP_PID,
            serial="LHR-BYSTND1",
            product_string="Watchman",
            manufacturer_string="Valve",
            primary_path="mock://bystander",
            interface_paths=((0, "mock://bystander"),),
            kind="watchman_v3_app",
        )

        def bus_interlock() -> InterlockReport:
            devs = [bystander]
            if recovering.mode == "ready_bootloader":
                devs.append(
                    UsbSteamVrDevice(
                        device_key="28de:2301:mock://bl_recov",
                        vid=VALVE_VID,
                        pid=WATCHMAN_V3_BOOTLOADER_PID,
                        serial="LHR BL",
                        product_string="Watchman Bootloader",
                        manufacturer_string="Valve",
                        primary_path="mock://bl_recov",
                        interface_paths=((0, "mock://bl_recov"),),
                        kind="watchman_v3_bootloader",
                    )
                )
            else:
                devs.append(
                    UsbSteamVrDevice(
                        device_key=f"28de:2300:{recovering.serial}",
                        vid=VALVE_VID,
                        pid=WATCHMAN_V3_APP_PID,
                        serial=recovering.serial,
                        product_string="Watchman",
                        manufacturer_string="Valve",
                        primary_path="mock://recov_app",
                        interface_paths=((0, "mock://recov_app"),),
                        kind="watchman_v3_app",
                    )
                )
            return InterlockReport(
                devices=tuple(devs),
                steamvr_running=False,
                steamvr_processes=(),
                safe_for_flash=True,
                safe_mode="ready_multi",
                target_device=None,
                block_reasons=(),
            )

        def client_factory(path: str, _serial: str) -> _MockWatchmanClient:
            if path != "mock://recov_app":
                raise AssertionError(f"Opened wrong device during recovery: {path}")
            return _MockWatchmanClient(recovering)

        def lwu_runner(cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
            fw_path = Path(cmd[-1])
            info = inspect_fw_file(fw_path)
            if "--target=application" in cmd:
                recovering.app_crc = info.raw_crc32 or 0
                recovering.is_borealis = info.is_borealis_app
            elif "--target=ice40" in cmd:
                recovering.aurora_design = info.aurora_design if info.is_aurora else None
            recovering.mode = "ready_app"
            return 0, "Successfully updated firmware"

        engine = SwapEngine(
            paths=self.paths,
            store=self.store,
            steamvr=self.steamvr,
            interlock_fn=bus_interlock,
            client_factory=client_factory,  # type: ignore[arg-type]
            lwu_runner=lwu_runner,
            sleep_fn=lambda _s: None,
        )
        res = engine.execute_swap(
            SwapPlan(
                target_mode="borealis",
                board_type="vive_tracker_ver3",
                ice40_fw_path=self.aurora_v3_fw,
                app_fw_path=self.borealis_app_fw,
                commit_sha="e512bd05a46f8afe37b7b5abf053f6bde6e31f8d",
                aurora_tag="v0.0.1-fpga",
                allow_bootloader_entry=True,
                target_device_key="28de:2301:mock://bl_recov",
            ),
            log=lambda _m: None,
        )
        self.assertTrue(res.success)
        self.assertEqual(res.serial, "LHR-RECOV99")
        self.assertEqual(res.verdict.mode, "borealis_aurora")

    def test_vive_tracker_2_full_swap_v219_to_borealis_v226_and_stock_rollback(self) -> None:
        """Full roundtrip for VIVE Tracker 2.0: Stock(v2.19) -> Borealis + CB132 v2.26 -> Stock(v2.19)."""
        root = Path(self._tmp.name)
        borealis_v2_raw = make_fake_samg55_app_bin(b"Watchman v3 borealis vive2", size=4096)
        borealis_v2_fw = root / "borealis_vive2.fw"
        borealis_v2_fw.write_bytes(pack_application_fw(borealis_v2_raw, timestamp_epoch=1798272603))
        cb132_v226_fw = root / "aurora-vive2.fw"
        cb132_v226_fw.write_bytes(make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0))

        stock_v2_raw = make_fake_samg55_app_bin(b"HTC stock tracker 2.0", size=4096)
        stock_v2_fw = root / "watchmanv3_app_20181109_v1541806442.fw"
        stock_v2_fw.write_bytes(pack_application_fw(stock_v2_raw, timestamp_epoch=1541806442))
        stock_v219_fw = root / "watchmanv3_fpga_20180123_v2_19.fw"
        stock_v219_fw.write_bytes(make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0))

        self.store.record_build(
            board_type="vive_tracker",
            commit_sha="bcee7b0abc55285e70329fcc818c3b054cdb5446",
            build_epoch=1798272603,
            fw_path=borealis_v2_fw,
            bin_path=root / "v2.bin",
            app_raw_size=len(borealis_v2_raw),
            app_raw_crc32=crc32_u32(borealis_v2_raw),
            fw_sha256="cc" * 32,
        )

        # Starts on Stock App + factory v2.19 (0x0213 = 531) + Doorman radio
        state = _MockDeviceState(
            hwid=0x84020006,
            app_crc=crc32_u32(stock_v2_raw),
            is_borealis=False,
            aurora_design=None,
            radio_version=0x6A00003F,
            fpga_version=0x0213,
        )

        def lwu_runner_v2(cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
            fw_path = Path(cmd[-1])
            info = inspect_fw_file(fw_path)
            if "--target=application" in cmd:
                state.flashed_targets.append(("application", fw_path))
                state.app_crc = info.raw_crc32 or 0
                state.is_borealis = info.is_borealis_app
            elif "--target=ice40" in cmd:
                state.flashed_targets.append(("ice40", fw_path))
                state.aurora_design = info.aurora_design if info.aurora_design > 0 else None
                state.fpga_version = 0x0213 if "v2_19" in fw_path.name else 0x021A
                state.ice40_crc = info.file_crc32 ^ 0x55555555
            state.mode = "ready_app"
            return 0, "Successfully updated firmware"

        engine = SwapEngine(
            paths=self.paths,
            store=self.store,
            steamvr=self.steamvr,
            interlock_fn=state.interlock,
            client_factory=lambda _p, _s: _MockWatchmanClient(state),  # type: ignore[arg-type,return-value]
            lwu_runner=lwu_runner_v2,
            sleep_fn=lambda _s: None,
        )

        # 1) Stock(v2.19) -> Borealis + CB132 v2.26 (app first, then ice40!)
        logs: list[str] = []
        v226_sha = hashlib.sha256(cb132_v226_fw.read_bytes()).hexdigest()
        with patch("borealis_swapper.core.swap_engine.VIVE_TRACKER_2_SLEEP_FPGA_SHA256", v226_sha):
            res_b = engine.execute_swap(
                SwapPlan(
                    target_mode="borealis",
                    board_type="vive_tracker",
                    ice40_fw_path=cb132_v226_fw,
                    app_fw_path=borealis_v2_fw,
                    commit_sha="bcee7b0abc55285e70329fcc818c3b054cdb5446",
                    aurora_tag="v0.0.1-fpga",
                ),
                log=logs.append,
            )
        self.assertTrue(res_b.success)
        self.assertEqual([t[0] for t in state.flashed_targets], ["application", "ice40"])
        self.assertEqual(res_b.verdict.mode, "borealis_aurora")
        self.assertTrue(res_b.verdict.power_saving_active)
        self.assertEqual(res_b.verdict.radio_kind, "doorman")
        self.assertEqual(res_b.warnings, ())
        self.assertTrue(any("TS4231 절전 활성 확인 완료" in m for m in logs))
        self.assertEqual(self.store.data["devices"][state.serial]["last_ice40_kind"], "valve_sleep")

        # 2) Borealis -> Stock rollback (ice40 v2.19 first, then stock app!)
        state.flashed_targets.clear()
        res_s = engine.execute_swap(
            SwapPlan(
                target_mode="stock",
                board_type="vive_tracker",
                ice40_fw_path=stock_v219_fw,
                app_fw_path=stock_v2_fw,
            ),
            log=logs.append,
        )
        self.assertTrue(res_s.success)
        self.assertEqual([t[0] for t in state.flashed_targets], ["ice40", "application"])
        self.assertEqual(res_s.verdict.mode, "stock")
        self.assertFalse(res_s.verdict.power_saving_active)
        self.assertEqual(res_s.post_snapshot.version_report.fpga_version, 0x0213)
        self.assertEqual(res_s.verdict.radio_kind, "doorman")

    def test_lingering_bootloader_after_stage_a_is_debounced_without_false_abort(self) -> None:
        """P0-2 regression: 2-3 polls of lingering 28DE:2301 after lwu exits MUST NOT cause false abort."""
        state = _MockDeviceState(0x84020109, crc32_u32(self.stock_raw), False, None)
        linger = {"polls": 0}

        def interlock_with_linger() -> InterlockReport:
            rep = state.interlock()
            if linger["polls"] > 0:
                linger["polls"] -= 1
                if linger["polls"] == 0:
                    state.mode = "ready_app"
            return rep

        def lwu_runner(cmd: list[str], _env: dict[str, str]) -> tuple[int, str]:
            fw_path = Path(cmd[-1])
            info = inspect_fw_file(fw_path)
            if "--target=application" in cmd:
                state.flashed_targets.append(("application", fw_path))
                state.app_crc = info.raw_crc32 or 0
                state.is_borealis = info.is_borealis_app
                # Simulate 3 lingering 28DE:2301 polls before USB re-enumerates as 28DE:2300
                state.mode = "ready_bootloader"
                linger["polls"] = 3
            elif "--target=ice40" in cmd:
                state.flashed_targets.append(("ice40", fw_path))
                state.aurora_design = info.aurora_design if info.is_aurora else None
                state.mode = "ready_app"
            return 0, "Successfully updated firmware"

        engine = SwapEngine(
            paths=self.paths,
            store=self.store,
            steamvr=self.steamvr,
            interlock_fn=interlock_with_linger,
            client_factory=lambda _p, _s: _MockWatchmanClient(state),  # type: ignore[arg-type,return-value]
            lwu_runner=lwu_runner,
            sleep_fn=lambda _s: None,
        )
        res = engine.execute_swap(
            SwapPlan(
                target_mode="borealis",
                board_type="vive_tracker_ver3",
                ice40_fw_path=self.aurora_v3_fw,
                app_fw_path=self.borealis_app_fw,
            ),
            log=lambda _m: None,
        )
        self.assertTrue(res.success)
        self.assertEqual([t[0] for t in state.flashed_targets], ["application", "ice40"])
        self.assertEqual(linger["polls"], 0)

    def test_stale_target_hid_path_falls_back_to_fresh_enumerated_path(self) -> None:
        """P1-4 regression: dead plan.target_hid_path is ignored when absent from fresh target_dev."""
        state = _MockDeviceState(0x84020109, crc32_u32(self.stock_raw), False, None)
        opened: list[str] = []

        def cf(path: str, _s: str) -> _MockWatchmanClient:
            opened.append(path)
            if path != "mock://dev0":
                raise OSError(f"Dead stale HID path: {path}")
            return _MockWatchmanClient(state)

        engine = SwapEngine(
            paths=self.paths,
            store=self.store,
            steamvr=self.steamvr,
            interlock_fn=state.interlock,
            client_factory=cf,  # type: ignore[arg-type]
            lwu_runner=self._make_engine(state).lwu_runner,
            sleep_fn=lambda _s: None,
        )
        res = engine.execute_swap(
            SwapPlan(
                target_mode="borealis",
                board_type="vive_tracker_ver3",
                ice40_fw_path=self.aurora_v3_fw,
                app_fw_path=self.borealis_app_fw,
                target_device_key=f"28de:2300:{state.serial}",
                target_hid_path="mock://stale_dead_path",
            ),
            log=lambda _m: None,
        )
        self.assertTrue(res.success)
        self.assertNotIn("mock://stale_dead_path", opened)
        self.assertTrue(all(p == "mock://dev0" for p in opened))


if __name__ == "__main__":
    unittest.main()
