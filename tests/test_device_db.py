"""Tests for Watchman v3 HWID classification and supported board gating."""

from __future__ import annotations

import unittest

from borealis_swapper.core.device_db import (
    INDEX_CONTROLLER,
    POC_PROFILES,
    TUNDRA_TRACKER,
    VIVE_CONTROLLER_PRO,
    VIVE_TRACKER_2,
    VIVE_TRACKER_3,
    classify_hwid,
    format_fpga_version,
)


class TestDeviceDb(unittest.TestCase):
    def test_vive_tracker_3(self) -> None:
        ident = classify_hwid(0x84020109)
        self.assertEqual(ident.profile, VIVE_TRACKER_3)
        self.assertTrue(ident.is_poc_supported)
        self.assertEqual(ident.sensor_type, 9)
        self.assertIn("TS4631", ident.sensor_name)
        self.assertIsNone(ident.hand)
        self.assertTrue(VIVE_TRACKER_3.has_remote_stock_dump)
        self.assertFalse(VIVE_TRACKER_3.requires_unpatched_fpga_for_sleep)

    def test_vive_tracker_2(self) -> None:
        ident = classify_hwid(0x84020006)
        self.assertEqual(ident.profile, VIVE_TRACKER_2)
        self.assertIn(VIVE_TRACKER_2, POC_PROFILES)
        self.assertTrue(ident.is_poc_supported)
        self.assertEqual(ident.sensor_type, 6)
        self.assertIn("TS4231", ident.sensor_name)
        self.assertTrue(ident.beam_scheduling_default_on)
        self.assertIsNone(ident.hand)
        self.assertEqual(VIVE_TRACKER_2.required_sleep_design, 0)
        self.assertEqual(VIVE_TRACKER_2.min_sleep_fpga_version, 0x0218)
        self.assertTrue(VIVE_TRACKER_2.requires_unpatched_fpga_for_sleep)
        self.assertFalse(VIVE_TRACKER_2.has_remote_stock_dump)
        self.assertEqual(VIVE_TRACKER_2.aurora_cache_filename, "ice40cm_hdk_20181219v2_26.fw")
        self.assertEqual(
            VIVE_TRACKER_2.aurora_archive_candidates,
            ("ice40cm_hdk_20181219v2_26.fw", "aurora-vive2.fw", "aurora-vive2"),
        )

    def test_format_fpga_version(self) -> None:
        self.assertEqual(format_fpga_version(0x0213), "v2.19")
        self.assertEqual(format_fpga_version(0x0218), "v2.24")
        self.assertEqual(format_fpga_version(0x021A), "v2.26")
        self.assertEqual(format_fpga_version(0), "미확인")
        self.assertEqual(format_fpga_version(None), "미확인")

    def test_index_controller_left_and_right(self) -> None:
        right = classify_hwid(0x110F0009)
        self.assertEqual(right.profile, INDEX_CONTROLLER)
        self.assertTrue(right.is_poc_supported)
        self.assertEqual(right.hand, "Right")
        self.assertEqual(right.revision, 0x0F)
        self.assertTrue(right.beam_scheduling_default_on)

        left = classify_hwid(0x110D0109)
        self.assertEqual(left.profile, INDEX_CONTROLLER)
        self.assertTrue(left.is_poc_supported)
        self.assertEqual(left.hand, "Left")
        self.assertEqual(left.revision, 0x0D)
        self.assertTrue(left.beam_scheduling_default_on)

        ev2 = classify_hwid(0x11080006)
        self.assertEqual(ev2.profile, INDEX_CONTROLLER)
        self.assertFalse(ev2.beam_scheduling_default_on)

    def test_non_poc_boards_rejected_clearly(self) -> None:
        tundra = classify_hwid(0xF1000009)
        self.assertEqual(tundra.profile, TUNDRA_TRACKER)
        self.assertFalse(tundra.is_poc_supported)

        wand_pro = classify_hwid(0x81020006)
        self.assertEqual(wand_pro.profile, VIVE_CONTROLLER_PRO)
        self.assertFalse(wand_pro.is_poc_supported)

        unknown = classify_hwid(0x12345678)
        self.assertIsNone(unknown.profile)
        self.assertFalse(unknown.is_poc_supported)


if __name__ == "__main__":
    unittest.main()
