"""Tests for Watchman HID report/console parsers and StateStore CRC-32 verdict resolution."""

from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from borealis_swapper.core.device_db import classify_hwid
from borealis_swapper.core.state_store import StateStore
from borealis_swapper.core.watchman_hid import (
    DeviceSnapshot,
    parse_aurora_design_from_log,
    parse_battery_console,
    parse_beam_schedule,
    parse_console_info,
    parse_flash_info,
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


if __name__ == "__main__":
    unittest.main()
