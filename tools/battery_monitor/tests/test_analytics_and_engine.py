"""Unit tests for auto-switching engine, Swapper HID yield, early-drop detection, and read-only HID safety."""

from __future__ import annotations

import ast
import inspect
import tempfile
import unittest
from pathlib import Path

from battery_monitor import watchman_battery_hid
from battery_monitor.config import MonitorSettings
from battery_monitor.monitor_engine import (
    MODE_IDLE,
    MODE_PAUSED_SWAPPER,
    MODE_WIRED_CHARGE,
    MODE_WIRELESS_OPENVR,
    BatteryMonitorEngine,
)
from battery_monitor.openvr_poller import (
    OpenVrWirelessBackend,
    WirelessDeviceReading,
    _friendly_role_from_controller_type,
)
from battery_monitor.process_guard import ProcessEnvironment, SingleInstanceGuard
from battery_monitor.storage import BatteryStorage
from battery_monitor.watchman_battery_hid import (
    WatchmanHidWiredBackend,
    WiredBatteryReading,
    WiredPollResult,
    classify_watchman_hwid,
    parse_battery_output,
    parse_info_output,
)


class _FakeWirelessBackend:
    def __init__(self) -> None:
        self.available = True
        self.connected = False
        self.last_err = ""
        self.readings: list[WirelessDeviceReading] = []
        self.quit_flag = False
        self.disconnect_calls = 0

    @property
    def is_available(self) -> bool:
        return self.available

    @property
    def is_connected(self) -> bool:
        return self.connected

    @property
    def last_error(self) -> str:
        return self.last_err

    def connect(self) -> bool:
        self.connected = True
        return True

    def disconnect(self) -> None:
        self.connected = False
        self.disconnect_calls += 1

    def poll(self, now_ts: float | None = None) -> tuple[list[WirelessDeviceReading], bool]:
        if self.quit_flag:
            self.disconnect()
            return [], True
        return list(self.readings), False


class _FakeWiredBackend:
    def __init__(self) -> None:
        self.available = True
        self.poll_count = 0
        self.result = WiredPollResult(readings=[])

    @property
    def is_available(self) -> bool:
        return self.available

    def poll(self, now_ts: float | None = None) -> WiredPollResult:
        self.poll_count += 1
        return self.result


def _env(
    *,
    steamvr: bool = False,
    swapper: bool = False,
    blockers: tuple[str, ...] = (),
    failed: bool = False,
) -> ProcessEnvironment:
    return ProcessEnvironment(
        steamvr_running=steamvr,
        steamvr_processes=("vrserver.exe",) if steamvr else (),
        hid_blocking_processes=blockers or (("BorealisSwapper",) if swapper else ()),
        swapper_detected=swapper,
        process_check_failed=failed,
    )


class TestWatchmanReadOnlySafety(unittest.TestCase):
    def test_hid_module_contains_no_reboot_or_write_primitives(self) -> None:
        src = inspect.getsource(watchman_battery_hid)
        tree = ast.parse(src)
        int_literals = {
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool)
        }
        names = {
            node.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Name)
        } | {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        # Must never contain Watchman reboot/bootloader command (0x16) or flash write primitives
        self.assertNotIn(0x16, int_literals)
        self.assertNotIn("R_COMMAND", names)
        self.assertNotIn("write_stored_config", names)
        self.assertNotIn("restart", names)

    def test_parsers_and_hwid_classification(self) -> None:
        sample = """\
battery:
\tdetected:           yes
\tstate of charge:    62 %
\tvoltage:            3965 mV
\taverage current:    435 mA
charger:
\tstate:              fast charging
"""
        pct, mv, ma, st = parse_battery_output(sample)
        self.assertEqual(pct, 62.0)
        self.assertEqual(mv, 3965)
        self.assertEqual(ma, 435)
        self.assertEqual(st, "fast charging")

        info = """\
S/N: LHR-AABBCCDD
HWID: 0x84020109 (Tracker)
App ver: 0x6b2c1000 1798049792 / 2026-12-25 01:02:20 git: borealis
"""
        sn, is_b = parse_info_output(info)
        self.assertEqual(sn, "LHR-AABBCCDD")
        self.assertTrue(is_b)

        self.assertEqual(classify_watchman_hwid(0x84020109)[0], "vive_tracker_ver3")
        self.assertEqual(classify_watchman_hwid(0x84020006)[0], "vive_tracker")
        bt, _, cls, hand = classify_watchman_hwid(0x110B0109)
        self.assertEqual(bt, "index_controller")
        self.assertEqual(cls, "controller")
        self.assertEqual(hand, "Left")
        self.assertEqual(_friendly_role_from_controller_type("vive_tracker_waist"), "허리 (Waist)")

    def test_hmd_is_excluded_without_console_commands(self) -> None:
        sent_commands: list[str] = []

        class _FakeHmdHandle:
            def read_hwid(self) -> int:
                return 0x84020109

            def read_stored_conf_dict(self) -> dict:
                return {
                    "device_class": "hmd",
                    "model_number": "Bigscreen Beyond 2e",
                    "device_serial_number": "BSB-0001",
                }

            def send_readonly_command(self, line: str, wait_s: float = 0.35) -> str:
                sent_commands.append(line)
                return ""

        backend = WatchmanHidWiredBackend()
        ident = backend._probe_identity(_FakeHmdHandle(), "BSB-0001")  # type: ignore[arg-type]
        self.assertTrue(ident.excluded_hmd)
        self.assertEqual(ident.device_class, "hmd")
        self.assertEqual(sent_commands, [])

    def test_single_instance_guard_and_openvr_graceful_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            g1 = SingleInstanceGuard("TestBatteryMonitorLock", Path(td))
            g2 = SingleInstanceGuard("TestBatteryMonitorLock", Path(td))
            self.assertTrue(g1.acquire())
            self.assertFalse(g2.acquire())
            g1.release()
            self.assertTrue(g2.acquire())
            g2.release()

        ov = OpenVrWirelessBackend()
        if not ov.is_available:
            self.assertFalse(ov.connect())
            self.assertEqual(ov.poll(100.0), ([], False))


class TestMonitorEngineStateMachine(unittest.TestCase):
    def test_swapper_yields_wired_hid_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = BatteryStorage(Path(td) / "battery.db")
            try:
                wireless = _FakeWirelessBackend()
                wired = _FakeWiredBackend()
                current_env = [_env(swapper=True)]
                engine = BatteryMonitorEngine(
                    db,
                    MonitorSettings(),
                    wireless,
                    wired,
                    process_detector=lambda: current_env[0],
                )
                snap = engine.tick(now_ts=100.0)
                self.assertEqual(snap.mode, MODE_PAUSED_SWAPPER)
                self.assertEqual(wired.poll_count, 0)

                # Fail-closed when process check fails
                current_env[0] = _env(failed=True)
                snap2 = engine.tick(now_ts=105.0)
                self.assertEqual(snap2.mode, MODE_PAUSED_SWAPPER)
                self.assertEqual(wired.poll_count, 0)
            finally:
                db.close()

    def test_bootloader_device_pauses_wired_hid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = BatteryStorage(Path(td) / "battery.db")
            try:
                wireless = _FakeWirelessBackend()
                wired = _FakeWiredBackend()
                wired.result = WiredPollResult(readings=[], bootloader_present=True)
                engine = BatteryMonitorEngine(
                    db,
                    MonitorSettings(),
                    wireless,
                    wired,
                    process_detector=lambda: _env(),
                )
                snap = engine.tick(now_ts=100.0)
                self.assertEqual(snap.mode, MODE_PAUSED_SWAPPER)
                self.assertTrue(snap.wired_bootloader_pause)
            finally:
                db.close()

    def test_wireless_monitoring_cycles_notifications_and_early_drop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = BatteryStorage(Path(td) / "battery.db")
            try:
                wireless = _FakeWirelessBackend()
                wired = _FakeWiredBackend()
                current_env = [_env(steamvr=True)]
                settings = MonitorSettings(
                    low_battery_warn_pct=20,
                    low_battery_crit_pct=10,
                    early_drop_threshold_pct=15,
                    early_drop_confirm_s=60.0,
                )
                engine = BatteryMonitorEngine(
                    db,
                    settings,
                    wireless,
                    wired,
                    process_detector=lambda: current_env[0],
                )

                # 4 samples dropping 30% -> 24% -> 19% (triggers low_warn once) -> 18%
                for t, pct in ((1000.0, 30.0), (1100.0, 24.0), (1200.0, 19.0), (1300.0, 18.0)):
                    wireless.readings = [
                        WirelessDeviceReading(
                            serial="LHR-TRK1",
                            model_name="VIVE Tracker 3.0",
                            board_type="vive_tracker_ver3",
                            device_class="tracker",
                            role="허리 (Waist)",
                            battery_pct=pct,
                            is_charging=False,
                            is_wireless=True,
                            tracking_valid=True,
                            ts=t,
                        )
                    ]
                    snap = engine.tick(now_ts=t)
                    self.assertEqual(snap.mode, MODE_WIRELESS_OPENVR)
                    self.assertEqual(wired.poll_count, 0)
                    if pct == 19.0:
                        self.assertEqual([n.kind for n in snap.notifications], ["low_warn"])
                    elif pct == 18.0:
                        # Deduped: must NOT spam low_warn again
                        self.assertEqual(snap.notifications, ())

                dev = db.get_device("LHR-TRK1")
                assert dev is not None
                self.assertAlmostEqual(dev.cumulative_discharge_pct, 12.0)

                # Sudden disconnect at 18% while SteamVR keeps running -> early drop after 60s
                wireless.readings = []
                snap_disc = engine.tick(now_ts=1310.0)
                self.assertEqual(snap_disc.notifications, ())
                snap_conf = engine.tick(now_ts=1375.0)
                self.assertEqual([n.kind for n in snap_conf.notifications], ["early_drop"])
                dev_after = db.get_device("LHR-TRK1")
                assert dev_after is not None
                self.assertEqual(dev_after.early_drop_count, 1)

                # Now simulate normal SteamVR exit with another device at 50% -> MUST NOT mark early drop
                wireless.readings = [
                    WirelessDeviceReading(
                        serial="LHR-TRK2",
                        model_name="VIVE Tracker 3.0",
                        board_type="vive_tracker_ver3",
                        device_class="tracker",
                        role="",
                        battery_pct=50.0,
                        is_charging=False,
                        is_wireless=True,
                        tracking_valid=True,
                        ts=1400.0,
                    )
                ]
                engine.tick(now_ts=1400.0)
                wireless.quit_flag = True
                snap_quit = engine.tick(now_ts=1410.0)
                self.assertEqual(snap_quit.mode, MODE_IDLE)
                self.assertEqual(db.get_device("LHR-TRK2").early_drop_count, 0)  # type: ignore[union-attr]
            finally:
                db.close()

    def test_wired_borealis_charge_integration_and_overnight_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = BatteryStorage(Path(td) / "battery.db")
            try:
                wireless = _FakeWirelessBackend()
                wired = _FakeWiredBackend()
                engine = BatteryMonitorEngine(
                    db,
                    MonitorSettings(min_charge_delta_pct_for_wear=20.0),
                    wireless,
                    wired,
                    process_detector=lambda: _env(),
                )

                # Simulate Vive Tracker 3.0 (740 mAh) charging 20% -> 100% over 3600s at 500 mA
                t0 = 2000.0
                steps = 120
                complete_notifs = []
                for i in range(steps + 1):
                    t = t0 + i * 30.0
                    pct = 20.0 + (80.0 * i / steps)
                    is_done = i == steps
                    wired.result = WiredPollResult(
                        readings=[
                            WiredBatteryReading(
                                serial="LHR-CHARGE1",
                                usb_path="usb://1",
                                model_name="HTC VIVE Tracker 3.0",
                                board_type="vive_tracker_ver3",
                                device_class="tracker",
                                role="",
                                is_borealis=True,
                                battery_pct=pct,
                                voltage_mv=4000,
                                current_ma=0 if is_done else 500,
                                charger_state="charge term" if is_done else "fast charging",
                                is_charging=not is_done,
                                ts=t,
                            )
                        ]
                    )
                    snap = engine.tick(now_ts=t)
                    self.assertEqual(snap.mode, MODE_WIRED_CHARGE)
                    complete_notifs.extend(snap.notifications)

                self.assertEqual([n.kind for n in complete_notifs], ["charge_complete"])
                sessions = db.list_sessions(serial="LHR-CHARGE1", mode="wired_charge")
                self.assertEqual(len(sessions), 1)
                self.assertTrue(sessions[0].completed)
                self.assertEqual(sessions[0].confidence, "high")
                sample_cnt_at_complete = sessions[0].sample_count

                # Stay plugged in overnight at 100% charge term -> must NOT append idle samples or re-notify
                for extra in range(5):
                    t_idle = t0 + 3600.0 + (extra + 1) * 30.0
                    wired.result = WiredPollResult(
                        readings=[
                            WiredBatteryReading(
                                serial="LHR-CHARGE1",
                                usb_path="usb://1",
                                model_name="HTC VIVE Tracker 3.0",
                                board_type="vive_tracker_ver3",
                                device_class="tracker",
                                role="",
                                is_borealis=True,
                                battery_pct=100.0,
                                voltage_mv=4320,
                                current_ma=0,
                                charger_state="charge term",
                                is_charging=False,
                                ts=t_idle,
                            )
                        ]
                    )
                    snap_idle = engine.tick(now_ts=t_idle)
                    self.assertEqual(snap_idle.notifications, ())

                # Unplug -> must preserve completed session & notes="charge_complete"
                wired.result = WiredPollResult(readings=[])
                snap_unplug = engine.tick(now_ts=t0 + 4000.0)
                self.assertEqual(snap_unplug.mode, MODE_IDLE)

                final_sess = db.list_sessions(serial="LHR-CHARGE1", mode="wired_charge")[0]
                self.assertEqual(final_sess.sample_count, sample_cnt_at_complete)
                self.assertEqual(final_sess.notes, "charge_complete")
                self.assertAlmostEqual(final_sess.estimated_soh_pct or 0.0, 84.2, delta=0.8)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
