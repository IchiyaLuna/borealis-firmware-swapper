"""Tests for SteamVR USB device deduplication and multi-device fail-closed safety interlock."""

from __future__ import annotations

import unittest

from borealis_swapper.core.usb_scanner import (
    BIGSCREEN_VID,
    DOORMAN_DONGLE_PID,
    DOORMAN_VID,
    STEAMVR_LINUX_PROCESSES,
    STEAMVR_WINDOWS_PROCESSES,
    VALVE_VID,
    WATCHMAN_V3_APP_PID,
    WATCHMAN_V3_BOOTLOADER_PID,
    RawHidEntry,
    _parse_linux_ps_comm_args,
    classify_other_vr_role,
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

    def test_allows_tracker_when_non_watchman_hmd_connected_and_separates_other_vr(self) -> None:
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
        self.assertTrue(rep.safe_for_flash)
        self.assertEqual(rep.safe_mode, "ready_app")
        self.assertEqual(len(rep.devices), 2)
        self.assertEqual(len(rep.watchman_v3_devices), 1)
        self.assertEqual(len(rep.other_vr_devices), 1)
        self.assertEqual(classify_other_vr_role(rep.other_vr_devices[0]), "hmd")
        assert rep.target_device is not None
        self.assertEqual(rep.target_device.serial, "LHR-12345678")

    def test_allows_tracker_when_watchman_and_doorman_dongles_connected(self) -> None:
        entries = _tracker_interfaces() + [
            RawHidEntry(
                vid=VALVE_VID,
                pid=0x2101,
                serial="DONGLE-1",
                product_string="Watchman Dongle",
                manufacturer_string="Valve",
                interface_number=0,
                path="\\\\?\\hid#vid_28de&pid_2101#1",
            ),
            RawHidEntry(
                vid=DOORMAN_VID,
                pid=DOORMAN_DONGLE_PID,
                serial="DOORMAN-01",
                product_string="Doorman Dongle",
                manufacturer_string="openhouse",
                interface_number=0,
                path="\\\\?\\hid#vid_6767&pid_0727#1",
            ),
        ]
        rep = evaluate_interlock(entries, process_detector=lambda: ())
        self.assertTrue(rep.safe_for_flash)
        self.assertEqual(rep.safe_mode, "ready_app")
        self.assertEqual(len(rep.watchman_v3_devices), 1)
        self.assertEqual(len(rep.other_vr_devices), 2)
        roles = {classify_other_vr_role(d) for d in rep.other_vr_devices}
        self.assertEqual(roles, {"watchman_radio", "doorman_dongle"})
        doorman = next(d for d in rep.other_vr_devices if d.vid == DOORMAN_VID)
        self.assertIn("Doorman 무선 동글", doorman.display_label)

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
        self.assertEqual(len(rep.watchman_v3_devices), 0)
        self.assertEqual(len(rep.other_vr_devices), 2)
        self.assertIn("Watchman 무선 리시버", rep.devices[0].display_label)
        joined = "\n".join(rep.block_reasons)
        self.assertIn("무선 동글/리시버", joined)
        self.assertIn("꽂아 두셔도", joined)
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
        self.assertEqual(len(rep.other_vr_devices), 1)
        joined = "\n".join(rep.block_reasons)
        self.assertIn("무선 동글/리시버", joined)
        self.assertIn("USB 데이터 케이블", joined)

    def test_blocks_when_steamvr_running(self) -> None:
        rep = evaluate_interlock(
            _tracker_interfaces(),
            process_detector=lambda: ("vrmonitor.exe", "vrserver.exe"),
        )
        self.assertFalse(rep.safe_for_flash)
        self.assertTrue(rep.steamvr_running)
        self.assertTrue(any("SteamVR" in r for r in rep.block_reasons))

    def test_two_watchman_v3_devices_yield_ready_multi_and_allow_targeted_selection(self) -> None:
        entries = _tracker_interfaces("LHR-LEFT0001") + _tracker_interfaces("LHR-RGHT0002")
        rep_multi = evaluate_interlock(entries, process_detector=lambda: ())
        self.assertTrue(rep_multi.safe_for_flash)
        self.assertEqual(rep_multi.safe_mode, "ready_multi")
        self.assertIsNone(rep_multi.target_device)
        self.assertEqual(len(rep_multi.watchman_v3_devices), 2)

        left_key = rep_multi.watchman_v3_devices[0].device_key
        rep_targeted = evaluate_interlock(
            entries,
            process_detector=lambda: (),
            target_device_key=left_key,
        )
        self.assertTrue(rep_targeted.safe_for_flash)
        self.assertEqual(rep_targeted.safe_mode, "ready_app")
        assert rep_targeted.target_device is not None
        self.assertEqual(rep_targeted.target_device.device_key, left_key)

    def test_blocks_normal_app_target_when_any_bootloader_coexists(self) -> None:
        entries = _tracker_interfaces("LHR-APP0001") + [
            RawHidEntry(
                vid=VALVE_VID,
                pid=WATCHMAN_V3_BOOTLOADER_PID,
                serial="LHR BL",
                product_string="Watchman Bootloader",
                manufacturer_string="Valve",
                interface_number=0,
                path=r"\\?\hid#vid_28de&pid_2301#7&bl1",
            )
        ]
        rep_all = evaluate_interlock(entries, process_detector=lambda: ())
        self.assertTrue(rep_all.safe_for_flash)
        self.assertEqual(rep_all.safe_mode, "ready_multi")

        app_key = rep_all.app_devices[0].device_key
        bl_key = rep_all.bootloader_devices[0].device_key

        # Invariant 1: Normal 2300 target MUST be blocked while ANY 2301 bootloader is present!
        rep_app = evaluate_interlock(entries, process_detector=lambda: (), target_device_key=app_key)
        self.assertFalse(rep_app.safe_for_flash)
        self.assertTrue(any("28DE:2301" in r for r in rep_app.block_reasons))

        # Bootloader itself CAN be targeted for recovery when it's the sole 2301
        rep_bl = evaluate_interlock(entries, process_detector=lambda: (), target_device_key=bl_key)
        self.assertTrue(rep_bl.safe_for_flash)
        self.assertEqual(rep_bl.safe_mode, "ready_bootloader")

    def test_blocks_globally_when_two_bootloaders_connected(self) -> None:
        entries = [
            RawHidEntry(
                vid=VALVE_VID,
                pid=WATCHMAN_V3_BOOTLOADER_PID,
                serial="LHR-BL1",
                product_string="Watchman Bootloader",
                manufacturer_string="Valve",
                interface_number=0,
                path=r"\\?\hid#vid_28de&pid_2301#7&bl1",
            ),
            RawHidEntry(
                vid=VALVE_VID,
                pid=WATCHMAN_V3_BOOTLOADER_PID,
                serial="LHR-BL2",
                product_string="Watchman Bootloader",
                manufacturer_string="Valve",
                interface_number=0,
                path=r"\\?\hid#vid_28de&pid_2301#7&bl2",
            ),
        ]
        rep = evaluate_interlock(entries, process_detector=lambda: ())
        self.assertFalse(rep.safe_for_flash)
        self.assertTrue(any("2대 동시에" in r for r in rep.block_reasons))

    def test_control_interface_flag_and_vendor_usage_page_priority(self) -> None:
        # When Windows PnP enumerates mi_01/mi_02 before mi_00 on reboot, has_control_interface is False
        partial = [
            RawHidEntry(
                vid=VALVE_VID,
                pid=WATCHMAN_V3_APP_PID,
                serial="LHR-9FDA032F",
                product_string="Watchman",
                manufacturer_string="Valve",
                interface_number=1,
                path=r"\\?\hid#vid_28de&pid_2300&mi_01#7&abc&0&0000#{4d1e55b2}",
            ),
            RawHidEntry(
                vid=VALVE_VID,
                pid=WATCHMAN_V3_APP_PID,
                serial="LHR-9FDA032F",
                product_string="Watchman",
                manufacturer_string="Valve",
                interface_number=2,
                path=r"\\?\hid#vid_28de&pid_2300&mi_02#7&abc&0&0000#{4d1e55b2}",
            ),
        ]
        rep_partial = evaluate_interlock(partial, process_detector=lambda: ())
        assert rep_partial.target_device is not None
        self.assertFalse(rep_partial.target_device.has_control_interface)

        # Once mi_00 appears with multiple collections, vendor usage_page (0xFF00) wins primary_path
        full = partial + [
            RawHidEntry(
                vid=VALVE_VID,
                pid=WATCHMAN_V3_APP_PID,
                serial="LHR-9FDA032F",
                product_string="Watchman",
                manufacturer_string="Valve",
                interface_number=0,
                path=r"\\?\hid#vid_28de&pid_2300&mi_00&col01#7&abc&0&0000#{4d1e55b2}",
                usage_page=0x0001,
            ),
            RawHidEntry(
                vid=VALVE_VID,
                pid=WATCHMAN_V3_APP_PID,
                serial="LHR-9FDA032F",
                product_string="Watchman",
                manufacturer_string="Valve",
                interface_number=0,
                path=r"\\?\hid#vid_28de&pid_2300&mi_00&col02#7&abc&0&0000#{4d1e55b2}",
                usage_page=0xFF00,
            ),
        ]
        rep_full = evaluate_interlock(full, process_detector=lambda: ())
        assert rep_full.target_device is not None
        self.assertTrue(rep_full.target_device.has_control_interface)
        self.assertIn("col02", rep_full.target_device.primary_path)

    def test_openhouse_and_doorman_companion_processes_are_monitored(self) -> None:
        for proc in (
            "vrservice.exe",
            "vrwebhelper.exe",
            "monado-service.exe",
            "openhouse-installer.exe",
            "openhouse-updater.exe",
            "openhouse-check.exe",
            "update-checker.exe",
            "doorman-dongle-manager.exe",
            "openhouse-overlay.exe",
        ):
            self.assertIn(proc, STEAMVR_WINDOWS_PROCESSES)
        for proc in (
            "vrwebhelper",
            "monado-service",
            "wivrn-server",
            "openhouse-installer",
            "openhouse-updater",
            "openhouse-check",
            "update-checker",
            "doorman-dongle-manager",
            "openhouse-overlay",
        ):
            self.assertIn(proc, STEAMVR_LINUX_PROCESSES)

        for blocked_proc in ("openhouse-installer.exe", "vrservice.exe", "monado-service.exe", "openhouse-check.exe"):
            rep = evaluate_interlock(
                _tracker_interfaces(),
                process_detector=lambda p=blocked_proc: (p,),
            )
            self.assertFalse(rep.safe_for_flash)
            self.assertTrue(rep.steamvr_running)
            self.assertTrue(any(blocked_proc in r for r in rep.block_reasons))

    def test_linux_ps_comm_args_matches_long_process_names_and_hidraw_physical_id_dedups_bootloader(
        self,
    ) -> None:
        # P2-5 regression: Linux `comm` truncates at 15 chars, but argv[0] basename matches full names!
        fake_ps = "\n".join(
            [
                "lighthouse_watc /opt/SteamVR/tools/lighthouse/bin/linux64/lighthouse_watchman_update -mw3",
                "openhouse-insta /usr/bin/openhouse-installer --gui",
                "doorman-dongle- /usr/local/bin/doorman-dongle-manager",
                "vrmonitor       /home/user/.steam/steam/steamapps/common/SteamVR/bin/linux64/vrmonitor",
            ]
        )
        running = _parse_linux_ps_comm_args(fake_ps)
        for expected in (
            "lighthouse_watchman_update",
            "openhouse-installer",
            "doorman-dongle-manager",
            "vrmonitor",
        ):
            self.assertIn(expected, running)

        # Linux hidraw multi-node bootloader sharing same USB `physical_id` deduplicates to 1 device!
        hidraw_bl = [
            RawHidEntry(
                vid=VALVE_VID,
                pid=WATCHMAN_V3_BOOTLOADER_PID,
                serial="LHR BL",
                product_string="Watchman Bootloader",
                manufacturer_string="",
                interface_number=0,
                path="/dev/hidraw0",
                physical_id="/sys/devices/pci0000:00/0000:00:14.0/usb1/1-2",
            ),
            RawHidEntry(
                vid=VALVE_VID,
                pid=WATCHMAN_V3_BOOTLOADER_PID,
                serial="LHR BL",
                product_string="Watchman Bootloader",
                manufacturer_string="",
                interface_number=1,
                path="/dev/hidraw1",
                physical_id="/sys/devices/pci0000:00/0000:00:14.0/usb1/1-2",
            ),
        ]
        rep = evaluate_interlock(hidraw_bl, process_detector=lambda: ())
        self.assertTrue(rep.safe_for_flash)
        self.assertEqual(rep.safe_mode, "ready_bootloader")
        self.assertEqual(len(rep.bootloader_devices), 1)


if __name__ == "__main__":
    unittest.main()
