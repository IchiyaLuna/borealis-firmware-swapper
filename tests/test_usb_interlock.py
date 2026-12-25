"""Tests for SteamVR USB device deduplication and strict single-device safety interlock."""

from __future__ import annotations

import unittest

from borealis_swapper.core.usb_scanner import (
    BIGSCREEN_VID,
    VALVE_VID,
    WATCHMAN_V3_APP_PID,
    WATCHMAN_V3_BOOTLOADER_PID,
    RawHidEntry,
    evaluate_interlock,
)


def _tracker_interfaces(serial: str = "LHR-12345678") -> list[RawHidEntry]:
    """One physical Vive Tracker 3.0 exposes 3 HID interfaces on Windows."""
    return [
        RawHidEntry(
            vid=VALVE_VID,
            pid=WATCHMAN_V3_APP_PID,
            serial=serial,
            product_string="Watchman",
            manufacturer_string="Valve",
            interface_number=i,
            path=f"\\\\?\\hid#vid_28de&pid_2300&mi_0{i}#7&abc&0&0000#{{4d1e55b2}}",
        )
        for i in (0, 1, 2)
    ]


class TestUsbInterlock(unittest.TestCase):
    def test_single_tracker_multi_interface_passes(self) -> None:
        rep = evaluate_interlock(_tracker_interfaces(), process_detector=lambda: ())
        self.assertTrue(rep.safe_for_flash)
        self.assertEqual(rep.safe_mode, "ready_app")
        self.assertEqual(len(rep.devices), 1)
        assert rep.target_device is not None
        self.assertEqual(rep.target_device.serial, "LHR-12345678")
        self.assertIn("mi_00", rep.target_device.primary_path)

    def test_single_bootloader_passes_in_bootloader_mode(self) -> None:
        bl = [
            RawHidEntry(
                vid=VALVE_VID,
                pid=WATCHMAN_V3_BOOTLOADER_PID,
                serial="LHR-BL",
                product_string="Watchman Bootloader",
                manufacturer_string="Valve",
                interface_number=0,
                path="\\\\?\\hid#vid_28de&pid_2301#7&xyz",
            )
        ]
        rep = evaluate_interlock(bl, process_detector=lambda: ())
        self.assertTrue(rep.safe_for_flash)
        self.assertEqual(rep.safe_mode, "ready_bootloader")

    def test_blocks_when_bigscreen_hmd_also_connected(self) -> None:
        entries = _tracker_interfaces() + [
            RawHidEntry(
                vid=BIGSCREEN_VID,
                pid=0x0101,
                serial="BSB2E-001",
                product_string="Bigscreen Beyond 2e",
                manufacturer_string="Bigscreen",
                interface_number=0,
                path="\\\\?\\hid#vid_35bd&pid_0101#1",
            )
        ]
        rep = evaluate_interlock(entries, process_detector=lambda: ())
        self.assertFalse(rep.safe_for_flash)
        self.assertEqual(len(rep.devices), 2)
        self.assertTrue(any("2대 동시에 연결" in r for r in rep.block_reasons))

    def test_blocks_when_dongle_also_connected(self) -> None:
        entries = _tracker_interfaces() + [
            RawHidEntry(
                vid=VALVE_VID,
                pid=0x2101,
                serial="DONGLE-1",
                product_string="Watchman Dongle",
                manufacturer_string="Valve",
                interface_number=0,
                path="\\\\?\\hid#vid_28de&pid_2101#1",
            )
        ]
        rep = evaluate_interlock(entries, process_detector=lambda: ())
        self.assertFalse(rep.safe_for_flash)
        self.assertTrue(any("Watchman 무선 동글" in r and "블루투스" in r for r in rep.block_reasons))

    def test_two_2102_receivers_give_clear_radio_guidance_without_serial_bloat(self) -> None:
        entries = [
            RawHidEntry(
                vid=VALVE_VID,
                pid=0x2102,
                serial="08E7571CC2-RYB",
                product_string="Valve VR Radio",
                manufacturer_string="Valve",
                interface_number=0,
                path="\\\\?\\hid#vid_28de&pid_2102#7&aaa",
            ),
            RawHidEntry(
                vid=VALVE_VID,
                pid=0x2102,
                serial="C07399C788-RYB",
                product_string="Valve VR Radio",
                manufacturer_string="Valve",
                interface_number=0,
                path="\\\\?\\hid#vid_28de&pid_2102#7&bbb",
            ),
        ]
        rep = evaluate_interlock(entries, process_detector=lambda: ())
        self.assertFalse(rep.safe_for_flash)
        self.assertEqual(len(rep.devices), 2)
        self.assertIn("Watchman 무선 리시버", rep.devices[0].display_label)
        self.assertNotIn("Lighthouse Receiver", rep.devices[0].display_label)
        joined = "\n".join(rep.block_reasons)
        self.assertIn("Watchman 무선 동글 또는 HMD USB 케이블", joined)
        self.assertIn("PC 블루투스", joined)
        # Banner guidance must stay compact and avoid repeating every raw serial inline
        self.assertNotIn("08E7571CC2-RYB", joined)
        self.assertNotIn("C07399C788-RYB", joined)

    def test_single_2102_receiver_explains_radio_not_tracker(self) -> None:
        entries = [
            RawHidEntry(
                vid=VALVE_VID,
                pid=0x2102,
                serial="08E7571CC2-RYB",
                product_string="Valve VR Radio",
                manufacturer_string="Valve",
                interface_number=0,
                path="\\\\?\\hid#vid_28de&pid_2102#7&aaa",
            )
        ]
        rep = evaluate_interlock(entries, process_detector=lambda: ())
        self.assertFalse(rep.safe_for_flash)
        joined = "\n".join(rep.block_reasons)
        self.assertIn("Watchman 무선 리시버", joined)
        self.assertIn("PC 블루투스", joined)

    def test_blocks_when_steamvr_running(self) -> None:
        rep = evaluate_interlock(
            _tracker_interfaces(),
            process_detector=lambda: ("vrmonitor.exe", "vrserver.exe"),
        )
        self.assertFalse(rep.safe_for_flash)
        self.assertTrue(rep.steamvr_running)
        self.assertTrue(any("SteamVR" in r for r in rep.block_reasons))

    def test_blocks_when_two_index_controllers_connected(self) -> None:
        entries = _tracker_interfaces("LHR-LEFT0001") + _tracker_interfaces("LHR-RGHT0002")
        rep = evaluate_interlock(entries, process_detector=lambda: ())
        self.assertFalse(rep.safe_for_flash)
        self.assertEqual(len(rep.devices), 2)


if __name__ == "__main__":
    unittest.main()
