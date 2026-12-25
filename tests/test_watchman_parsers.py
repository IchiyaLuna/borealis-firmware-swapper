"""Tests for Watchman HID report/console parsers and StateStore CRC-32 verdict resolution."""

from __future__ import annotations

import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from borealis_swapper.core.device_db import classify_hwid
from borealis_swapper.core.state_store import StateStore
from borealis_swapper.core.watchman_hid import (
    DeviceSnapshot,
    WatchmanClient,
    classify_radio_version,
    parse_aurora_design_from_log,
    parse_battery_console,
    parse_beam_schedule,
    parse_console_info,
    parse_flash_info,
    parse_radio_version_from_log,
    parse_version_report,
)

SAMPLE_INFO_BOREALIS = """\
S/N: LHR-AABBCCDD
HWID: 0x84020109 (Tracker)
App ver: 0x6b2c1000 1798049792 / 2026-12-25 01:02:20 git: borealis
Radio ver: 0x5c1a2b3c 1545218876
FPGA ver: 0x21a 538
"""

SAMPLE_FLASH_INFO = """\
--- 6 code regions ---
0x00412000 - 0x0042f000 118784   bytes RO code + data
[   bootloader ]: 0x00400000 - 0x00411fff (     0 of  73728 bytes used) CRC: 0x00000000 v1
[  ice40_image ]: 0x00444000 - 0x00457fff ( 78331 of  81920 bytes used) CRC: 0xDEADBEEF v1
[  application ]: 0x00412000 - 0x00443fff (123456 of 204800 bytes used) CRC: 0x12345678 v1
"""

SAMPLE_BEAMS = """\
SS-beams: on, running, still, clock good
SS-beams: 4 sweeps followed, 2.9 of 20 sensors awake
SS-beams: 1200 orders, 0 refused, 1 surprises
"""

SAMPLE_BATTERY = """\
battery:
\tdetected:           yes
\tstate of charge:    84 %
\tvoltage:            4012 mV
\taverage current:    -92 mA
charger:
\tstate:              not charging
"""


class TestWatchmanParsersAndVerdict(unittest.TestCase):
    def test_version_report_parse(self) -> None:
        buf = bytearray(64)
        buf[0] = 0x05
        struct.pack_into("<I", buf, 1, 1798049792)
        struct.pack_into("<I", buf, 41, 0x84020109)
        struct.pack_into("<H", buf, 49, 538)
        buf[51] = 0x01
        buf[52] = 0x02
        vr = parse_version_report(bytes(buf))
        self.assertEqual(vr.fw_timestamp, 1798049792)
        self.assertEqual(vr.hwid, 0x84020109)
        self.assertEqual(vr.fpga_version, 538)

    def test_console_and_flash_parsers(self) -> None:
        ci = parse_console_info(SAMPLE_INFO_BOREALIS)
        self.assertTrue(ci.is_borealis)
        self.assertEqual(ci.serial, "LHR-AABBCCDD")
        self.assertEqual(ci.hwid, 0x84020109)
        self.assertEqual(ci.fpga_version, 538)

        regs = parse_flash_info(SAMPLE_FLASH_INFO)
        self.assertIn("application", regs)
        self.assertIn("ice40_image", regs)
        self.assertEqual(regs["application"].crc32, 0x12345678)
        self.assertEqual(regs["ice40_image"].used_bytes, 78331)

        design = parse_aurora_design_from_log("FPGA: Borealis design 2\nFPGA: ice40 compressed image\n")
        self.assertEqual(design, 2)

        bs = parse_beam_schedule(SAMPLE_BEAMS)
        assert bs is not None
        self.assertEqual(bs.mode, "on")
        self.assertTrue(bs.fpga_can_sleep)
        self.assertAlmostEqual(bs.awake_sensors or 0.0, 2.9)

        bat = parse_battery_console(SAMPLE_BATTERY)
        assert bat is not None
        self.assertEqual(bat.percent, 84)
        self.assertEqual(bat.voltage_mv, 4012)
        self.assertEqual(bat.average_ma, -92)

    def test_verdict_matches_build_commit_crc32(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td) / "state.json")
            store.record_build(
                board_type="vive_tracker_ver3",
                commit_sha="e512bd05a46f8afe37b7b5abf053f6bde6e31f8d",
                build_epoch=1798049792,
                fw_path=Path(td) / "firmware.fw",
                bin_path=Path(td) / "firmware.bin",
                app_raw_size=123456,
                app_raw_crc32=0x12345678,
                fw_sha256="ab" * 32,
            )
            buf = bytearray(64)
            buf[0] = 0x05
            struct.pack_into("<I", buf, 1, 1798049792)
            struct.pack_into("<I", buf, 41, 0x84020109)
            snap = DeviceSnapshot(
                serial="LHR-AABBCCDD",
                usb_path="mock",
                version_report=parse_version_report(bytes(buf)),
                identity=classify_hwid(0x84020109),
                console_info=parse_console_info(SAMPLE_INFO_BOREALIS),
                flash_regions=parse_flash_info(SAMPLE_FLASH_INFO),
                aurora_design_log=2,
                beam_status=parse_beam_schedule(SAMPLE_BEAMS),
                battery=parse_battery_console(SAMPLE_BATTERY),
            )
            verdict = store.resolve_installed_status(snap)
            self.assertEqual(verdict.mode, "borealis_aurora")
            self.assertTrue(verdict.power_saving_active)
            self.assertIn("e512bd0", verdict.app_label)
            self.assertIn("0x12345678", verdict.app_hash_match)
            self.assertEqual(verdict.radio_kind, "stock")
            self.assertIn("[Radio: 순정]", verdict.summary)

    def test_radio_classification_doorman_stock_unknown_and_log_fallback(self) -> None:
        # Doorman Watchman v3 / nRF52 (0x6Axxxxxx)
        dm_wm3 = classify_radio_version(0x6A00003F)
        self.assertTrue(dm_wm3.is_doorman)
        self.assertFalse(dm_wm3.is_stock)
        self.assertEqual(dm_wm3.family, "wm3_nrf52")
        self.assertEqual(dm_wm3.short_tag, "Doorman")
        self.assertIn("0x6A00003F", dm_wm3.label)
        self.assertIn("유지됨", dm_wm3.detail)

        # Doorman Neo / nRF51 (0x0Axxxxxx)
        dm_neo = classify_radio_version(0x0A00002E)
        self.assertTrue(dm_neo.is_doorman)
        self.assertEqual(dm_neo.family, "neo_nrf51")

        # Stock Valve Index / Vive Tracker 3.0 (1562882729 = 0x5D27B2A9, 2019-07-11 UTC)
        st_idx = classify_radio_version(1562882729)
        self.assertTrue(st_idx.is_stock)
        self.assertFalse(st_idx.is_doorman)
        self.assertEqual(st_idx.short_tag, "순정")
        self.assertIn("2019-07-11", st_idx.build_date_utc or "")
        self.assertIn("0x5D27B2A9", st_idx.detail)

        # Stock Tundra / Shiftall (1632527453 = 0x614DC8AD, 2021-09-24 UTC)
        st_tundra = classify_radio_version(1632527453)
        self.assertTrue(st_tundra.is_stock)
        self.assertIn("2021-09-24", st_tundra.build_date_utc or "")

        # Missing / zero radio version
        for missing in (None, 0):
            unk = classify_radio_version(missing)
            self.assertEqual(unk.kind, "unknown")
            self.assertIsNone(unk.version)
            self.assertEqual(unk.short_tag, "미확인")

        # Non-timestamp custom radio version
        custom = classify_radio_version(0x12345678)
        self.assertEqual(custom.kind, "custom_or_unknown")
        self.assertEqual(custom.short_tag, "기타")

        # Console info parser supports both hex and decimal radio versions
        ci_doorman = parse_console_info(
            "S/N: LHR-11223344\nHWID: 0x110f0009 (Index Controller)\n"
            "App ver: 0x6b2c1000 1798049792 / 2026-12-25 01:02:20 git: borealis\n"
            "Radio ver: 0x6a00003f 1778384959\nFPGA ver: 0x21a 538\n"
        )
        self.assertEqual(ci_doorman.radio_version, 0x6A00003F)
        ci_dec = parse_console_info("Radio ver: 1562882729\n")
        self.assertEqual(ci_dec.radio_version, 1562882729)

        # Boot log fallback parser
        self.assertEqual(
            parse_radio_version_from_log("[radio] version: 0\n[radio] version: 1778384959\n"),
            0x6A00003F,
        )
        self.assertEqual(
            parse_radio_version_from_log("[radio] version: 0x6a000012\n"),
            0x6A000012,
        )
        self.assertIsNone(parse_radio_version_from_log("[radio] version: 0\n"))

        # Snapshot falls back to boot log when console Radio ver is 0/missing, and verdict reflects Doorman
        buf = bytearray(64)
        buf[0] = 0x05
        struct.pack_into("<I", buf, 1, 1798049792)
        struct.pack_into("<I", buf, 41, 0x110F0009)
        snap = DeviceSnapshot(
            serial="LHR-11223344",
            usb_path="mock",
            version_report=parse_version_report(bytes(buf)),
            identity=classify_hwid(0x110F0009),
            console_info=parse_console_info("S/N: LHR-11223344\nRadio ver: 0x0 0\n"),
            flash_regions={},
            aurora_design_log=None,
            beam_status=None,
            battery=None,
            radio_version_log=0x6A00003F,
        )
        self.assertEqual(snap.effective_radio_version, 0x6A00003F)
        self.assertTrue(snap.radio_status.is_doorman)
        with tempfile.TemporaryDirectory() as td:
            verdict = StateStore(Path(td) / "state.json").resolve_installed_status(snap)
            self.assertEqual(verdict.radio_kind, "doorman")
            self.assertIn("Doorman", verdict.radio_label)
            self.assertIn("[Radio: Doorman]", verdict.summary)

        # Unknown radio omits bracket clutter from summary headline
        snap_no_radio = DeviceSnapshot(
            serial="LHR-11223344",
            usb_path="mock",
            version_report=parse_version_report(bytes(buf)),
            identity=classify_hwid(0x110F0009),
            console_info=parse_console_info("S/N: LHR-11223344\nRadio ver: 0x0 0\n"),
            flash_regions={},
            aurora_design_log=None,
            beam_status=None,
            battery=None,
            radio_version_log=None,
        )
        with tempfile.TemporaryDirectory() as td:
            verdict_unk = StateStore(Path(td) / "state.json").resolve_installed_status(snap_no_radio)
            self.assertEqual(verdict_unk.radio_kind, "unknown")
            self.assertNotIn("[Radio:", verdict_unk.summary)

    def test_watchman_client_open_serializes_concurrent_hid_access(self) -> None:
        active = 0
        max_concurrent = 0
        guard = threading.Lock()

        class _FakeTransport:
            def get_feature(self, report_id: int) -> bytes:
                return bytes([report_id]) + bytes(63)

            def set_feature(self, data: bytes) -> None:
                pass

            def close(self) -> None:
                nonlocal active
                with guard:
                    active -= 1

        def fake_open(_path: str) -> _FakeTransport:
            nonlocal active, max_concurrent
            with guard:
                active += 1
                max_concurrent = max(max_concurrent, active)
            return _FakeTransport()

        errors: list[Exception] = []

        def worker() -> None:
            try:
                with WatchmanClient.open("mock-path", "LHR-1") as cli:
                    time.sleep(0.04)
                    cli.close()  # Idempotent double-close must not fail
            except Exception as exc:
                errors.append(exc)

        with mock.patch("borealis_swapper.core.watchman_hid.open_hid_transport", side_effect=fake_open):
            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(max_concurrent, 1)
        self.assertEqual(active, 0)

        # Ensure failed open_hid_transport releases the lock cleanly
        with mock.patch(
            "borealis_swapper.core.watchman_hid.open_hid_transport",
            side_effect=OSError("open failed"),
        ):
            with self.assertRaises(OSError):
                WatchmanClient.open("mock-path", "LHR-1")
        with mock.patch("borealis_swapper.core.watchman_hid.open_hid_transport", side_effect=fake_open):
            with WatchmanClient.open("mock-path", "LHR-1"):
                pass


if __name__ == "__main__":
    unittest.main()
