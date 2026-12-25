"""Tests for Watchman v3 HWID classification and PoC board support gating."""

from __future__ import annotations

import unittest

from borealis_swapper.core.device_db import INDEX_CONTROLLER, VIVE_TRACKER_3, classify_hwid


class TestDeviceDb(unittest.TestCase):
    def test_vive_tracker_3(self) -> None:
        ident = classify_hwid(0x84020109)
        self.assertEqual(ident.profile, VIVE_TRACKER_3)
        self.assertTrue(ident.is_poc_supported)
        self.assertEqual(ident.sensor_type, 9)
        self.assertIn("TS4631", ident.sensor_name)
        self.assertIsNone(ident.hand)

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
        self.assertIsNotNone(tundra.profile)
        self.assertFalse(tundra.is_poc_supported)

        v2 = classify_hwid(0x84020006)
        self.assertIsNotNone(v2.profile)
        self.assertFalse(v2.is_poc_supported)

        unknown = classify_hwid(0x12345678)
        self.assertIsNone(unknown.profile)
        self.assertFalse(unknown.is_poc_supported)


if __name__ == "__main__":
    unittest.main()
