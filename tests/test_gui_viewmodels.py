"""Pure-Python unit tests for Phase 3 GUI ViewModels, card states, readiness, and packaging."""

from __future__ import annotations

import ast
import struct
import tempfile
import unittest
from pathlib import Path

from borealis_swapper import __version__
from borealis_swapper.config import resource_path
from borealis_swapper.core.device_db import classify_hwid
from borealis_swapper.core.github_sync import RemoteCommitInfo, UpstreamUpdateStatus
from borealis_swapper.core.state_store import StateStore
from borealis_swapper.core.steamvr_locator import SteamVrInstallation, StockFirmwareSelection
from borealis_swapper.core.swap_engine import SwapResult
from borealis_swapper.core.usb_scanner import (
    DOORMAN_DONGLE_PID,
    DOORMAN_VID,
    VALVE_VID,
    WATCHMAN_V3_APP_PID,
    WATCHMAN_V3_BOOTLOADER_PID,
    InterlockReport,
    UsbSteamVrDevice,
)
from borealis_swapper.core.watchman_hid import (
    BatteryStatus,
    BeamScheduleStatus,
    ConsoleInfoStatus,
    DeviceSnapshot,
    FlashRegionStatus,
    parse_version_report,
)
from borealis_swapper.gui.viewmodels import (
    ScannedDeviceEntry,
    ScanOutcome,
    apply_swap_result_to_scan_outcome,
    build_device_card_models,
    build_other_vr_items,
    build_safety_banner_model,
    compute_overall_swap_percent,
    evaluate_action_readiness,
    make_done_focus_state,
    make_error_focus_state,
    make_flashing_focus_state,
    make_preparing_focus_state,
    pick_default_selected_device_key,
)


def _make_snapshot(
    *,
    serial: str,
    hwid: int,
    is_borealis: bool,
    aurora_design: int | None,
    app_crc: int = 0x12345678,
    radio_version: int | None = 0x6A00003F,
    fpga_version: int = 538,
    device_class: str | None = None,
    model_number: str | None = None,
    manufacturer: str | None = None,
) -> DeviceSnapshot:
    buf = bytearray(64)
    buf[0] = 0x05
    struct.pack_into("<I", buf, 1, 1798049792)
    struct.pack_into("<I", buf, 41, hwid)
    struct.pack_into("<H", buf, 49, fpga_version)
    vr = parse_version_report(bytes(buf))
    ident = classify_hwid(hwid)
    if ident.profile and ident.profile.requires_unpatched_fpga_for_sleep:
        can_sleep = (not aurora_design) and (fpga_version >= ident.profile.min_sleep_fpga_version)
        total_sensors = ident.profile.sensor_count
    else:
        can_sleep = bool(aurora_design)
        total_sensors = ident.profile.sensor_count if ident.profile else 20
    return DeviceSnapshot(
        serial=serial,
        usb_path=f"mock://{serial}",
        version_report=vr,
        identity=ident,
        console_info=ConsoleInfoStatus(
            serial=serial,
            hwid=hwid,
            app_version=vr.fw_timestamp,
            git_tag="borealis" if is_borealis else "stock",
            radio_version=radio_version,
            fpga_version=fpga_version,
        ),
        flash_regions={
            "application": FlashRegionStatus("application", 0x412000, 0x443FFF, 120000, 204800, app_crc, 1),
            "ice40_image": FlashRegionStatus("ice40_image", 0x444000, 0x457FFF, 78000, 81920, 0xABCDEF01, 1),
        },
        aurora_design_log=aurora_design,
        beam_status=(
            BeamScheduleStatus("on", "running", "still", "good", can_sleep, 4, 3.0, total_sensors, "")
            if is_borealis
            else None
        ),
        battery=BatteryStatus(88, 4050, -80, "not charging", ""),
        device_class=device_class,
        model_number=model_number,
        manufacturer=manufacturer,
        console_skipped=bool(device_class == "hmd"),
    )


class TestGuiViewModels(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = StateStore(self.root / "state.json")
        self.lwu = self.root / "lighthouse_watchman_update.exe"
        self.lwu.write_text("fake", encoding="utf-8")
        self.steamvr = SteamVrInstallation(self.root, self.lwu, None)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_device_cards_render_badges_locks_and_other_vr_peripherals(self) -> None:
        old_sha = "1111111" + "a" * 33
        new_sha = "2222222" + "b" * 33
        fake_fw = self.root / "borealis_v3.fw"
        fake_fw.write_bytes(b"fw")
        self.store.record_build(
            board_type="vive_tracker_ver3",
            commit_sha=old_sha,
            build_epoch=1798049792,
            fw_path=fake_fw,
            bin_path=self.root / "fw.bin",
            app_raw_size=1024,
            app_raw_crc32=0x12345678,
            fw_sha256="aa" * 32,
        )
        upstream = UpstreamUpdateStatus(
            remote_commit=RemoteCommitInfo(new_sha, new_sha[:7], 1798050000, "2026-12-26T00:00:00Z", "New fix"),
            local_commit_sha=old_sha,
            source_update_available=True,
            compare_status="update_available",
            ahead_by=2,
            compare_url="https://github.com/Nyabsi/Borealis",
            recent_commits=(),
            remote_aurora=None,
            local_aurora_tag=None,
            local_aurora_sha256=None,
            aurora_update_available=False,
            checked_at=1798050000,
        )

        # 1) Vive Tracker 3.0 on older Borealis + Doorman radio
        snap_trk = _make_snapshot(
            serial="LHR-TRK01",
            hwid=0x84020109,
            is_borealis=True,
            aurora_design=2,
            app_crc=0x12345678,
            radio_version=0x6A00003F,
        )
        verdict_trk = self.store.resolve_installed_status(snap_trk)
        usb_trk = UsbSteamVrDevice(
            "28de:2300:LHR-TRK01", VALVE_VID, WATCHMAN_V3_APP_PID, "LHR-TRK01", "Watchman", "Valve",
            "mock://LHR-TRK01", ((0, "mock://LHR-TRK01"),), "watchman_v3_app",
        )
        entry_trk = ScannedDeviceEntry(
            usb_device=usb_trk, snapshot=snap_trk, verdict=verdict_trk, inspect_error=None,
            is_hmd_locked=False, is_unsupported_locked=False, is_swappable=True, lock_reason="",
            display_name=snap_trk.friendly_name,
        )

        # 2) Wired Bigscreen Beyond 2e HMD sharing 28DE:2300 -> HMD protected lock!
        snap_hmd = _make_snapshot(
            serial="LHR-BSB01",
            hwid=0x99000001,
            is_borealis=False,
            aurora_design=None,
            radio_version=None,
            device_class="hmd",
            manufacturer="Bigscreen",
            model_number="Beyond 2e",
        )
        usb_hmd = UsbSteamVrDevice(
            "28de:2300:LHR-BSB01", VALVE_VID, WATCHMAN_V3_APP_PID, "LHR-BSB01", "Beyond", "Bigscreen",
            "mock://LHR-BSB01", ((0, "mock://LHR-BSB01"),), "watchman_v3_app",
        )
        entry_hmd = ScannedDeviceEntry(
            usb_device=usb_hmd, snapshot=snap_hmd, verdict=None, inspect_error=None,
            is_hmd_locked=True, is_unsupported_locked=False, is_swappable=False,
            lock_reason="유선 VR 헤드셋(HMD)은 보호 잠금되어 있습니다.",
            display_name=snap_hmd.friendly_name,
        )

        # 3) Doorman dongle in other_vr_devices
        doorman = UsbSteamVrDevice(
            "6767:0727:DM01", DOORMAN_VID, DOORMAN_DONGLE_PID, "DM01", "Doorman", "openhouse",
            "mock://dm", ((0, "mock://dm"),), "other_steamvr",
        )

        rep = InterlockReport(
            devices=(usb_trk, usb_hmd, doorman),
            steamvr_running=False,
            steamvr_processes=(),
            safe_for_flash=True,
            safe_mode="ready_multi",
            target_device=None,
            block_reasons=(),
        )
        outcome = ScanOutcome(
            interlock=rep,
            device_entries=(entry_trk, entry_hmd),
            other_vr_devices=(doorman,),
            scanned_at=1798050000,
        )

        sel_key = pick_default_selected_device_key(outcome.device_entries, None)
        self.assertEqual(sel_key, "28de:2300:LHR-TRK01")

        banner = build_safety_banner_model(outcome)
        self.assertEqual(banner.tone, "safe")
        self.assertIn("1대", banner.title)

        cards = build_device_card_models(
            outcome, selected_device_key=sel_key, store=self.store, upstream=upstream
        )
        self.assertEqual(len(cards), 2)

        c_trk, c_hmd = cards
        self.assertTrue(c_trk.selected)
        self.assertEqual(c_trk.firmware_badge.tone, "success")
        self.assertIsNotNone(c_trk.update_badge)
        assert c_trk.update_badge is not None
        self.assertIn("업데이트 가능", c_trk.update_badge.text)
        self.assertIsNotNone(c_trk.radio_badge)
        assert c_trk.radio_badge is not None
        self.assertIn("Doorman", c_trk.radio_badge.text)
        self.assertIn("배터리 88%", c_trk.telemetry_text)

        self.assertTrue(c_hmd.locked)
        self.assertFalse(c_hmd.selectable)
        self.assertIn("HMD 보호 잠금", c_hmd.lock_badge_text)
        self.assertEqual(c_hmd.title, "Bigscreen Beyond 2e HMD")

        others = build_other_vr_items(outcome)
        self.assertEqual(len(others), 1)
        self.assertEqual(others[0].role_label, "Doorman 동글")

    def test_action_readiness_auto_chained_prep_and_blind_bootloader_stock_guard(self) -> None:
        # 1) Normal Vive Tracker 3.0 with NO local Borealis build & NO local stock files yet:
        #    Q3 Option A enables one-click auto-chained preparation for BOTH Borealis and Stock!
        snap_trk = _make_snapshot(
            serial="LHR-NEW01", hwid=0x84020109, is_borealis=False, aurora_design=None
        )
        verdict_trk = self.store.resolve_installed_status(snap_trk)
        usb_trk = UsbSteamVrDevice(
            "28de:2300:LHR-NEW01", VALVE_VID, WATCHMAN_V3_APP_PID, "LHR-NEW01", "Watchman", "Valve",
            "mock://trk", ((0, "mock://trk"),), "watchman_v3_app",
        )
        entry_trk = ScannedDeviceEntry(
            usb_trk, snap_trk, verdict_trk, None, False, False, True, "", snap_trk.friendly_name
        )
        outcome_trk = ScanOutcome(
            interlock=InterlockReport((usb_trk,), False, (), True, "ready_app", usb_trk, ()),
            device_entries=(entry_trk,),
            other_vr_devices=(),
        )
        empty_stock = {
            "vive_tracker_ver3": StockFirmwareSelection("vive_tracker_ver3", None, None, (), (), "incomplete")
        }
        rd = evaluate_action_readiness(
            outcome=outcome_trk,
            selected_device_key=usb_trk.device_key,
            bootloader_board_choice="vive_tracker_ver3",
            store=self.store,
            steamvr=self.steamvr,
            stock_cache=empty_stock,
            upstream=None,
        )
        self.assertTrue(rd.borealis_enabled)
        self.assertTrue(rd.borealis_needs_auto_prepare)
        self.assertIn("준비 후", rd.borealis_button_text)
        self.assertTrue(rd.stock_enabled)
        self.assertTrue(rd.stock_needs_auto_prepare)
        self.assertIn("다운로드 후", rd.stock_button_text)

        # 2) Unknown Bootloader (`LHR BL`): shows board picker & locks Stock via Blind Bootloader Stock Guard!
        usb_bl = UsbSteamVrDevice(
            "28de:2301:mock://bl", VALVE_VID, WATCHMAN_V3_BOOTLOADER_PID, "LHR BL", "Watchman BL", "Valve",
            "mock://bl", ((0, "mock://bl"),), "watchman_v3_bootloader",
        )
        entry_bl = ScannedDeviceEntry(
            usb_bl, None, None, None, False, False, True, "", "Watchman v3 복구 모드", None
        )
        outcome_bl = ScanOutcome(
            interlock=InterlockReport((usb_bl,), False, (), True, "ready_bootloader", usb_bl, ()),
            device_entries=(entry_bl,),
            other_vr_devices=(),
        )
        rd_bl = evaluate_action_readiness(
            outcome=outcome_bl,
            selected_device_key=usb_bl.device_key,
            bootloader_board_choice="index_controller",
            store=self.store,
            steamvr=self.steamvr,
            stock_cache=empty_stock,
            upstream=None,
        )
        self.assertTrue(rd_bl.show_bootloader_board_picker)
        self.assertTrue(rd_bl.borealis_enabled)
        self.assertFalse(rd_bl.stock_allowed_by_bootloader_guard)
        self.assertFalse(rd_bl.stock_enabled)
        self.assertIn("Borealis로 안전 복구", rd_bl.bootloader_guard_note)

    def test_focus_view_states_separate_preparing_vs_flashing_and_percent_mapping(self) -> None:
        prep = make_preparing_focus_state(
            headline="1단계: 펌웨어 준비 중",
            target_summary="HTC VIVE Tracker 3.0 (LHR-1)",
            will_chain_swap=True,
        )
        self.assertEqual(prep.mode, "preparing")
        self.assertEqual(prep.phase_tone, "info")
        self.assertFalse(prep.show_usb_warning)
        self.assertTrue(prep.is_close_locked)
        self.assertTrue(prep.is_sleep_inhibited)

        flash = make_flashing_focus_state(
            headline="2단계: 플래싱 진행 중",
            target_summary="HTC VIVE Tracker 3.0 (LHR-1)",
        )
        self.assertEqual(flash.mode, "flashing")
        self.assertEqual(flash.phase_tone, "warn")
        self.assertTrue(flash.show_usb_warning)
        self.assertTrue(flash.is_close_locked)

        done = make_done_focus_state(
            headline="완료", subtext="검증 통과", target_summary="HTC VIVE Tracker 3.0", can_flash_another=True
        )
        self.assertEqual(done.percent, 100)
        self.assertFalse(done.is_close_locked)
        self.assertTrue(done.can_flash_another)

        err = make_error_focus_state(
            headline="오류", error_detail="boom", target_summary="Tracker", was_flashing=True
        )
        self.assertFalse(err.is_close_locked)
        self.assertEqual(err.phase_tone, "danger")

        # Monotonic percent progression across 6 steps + lwu % inside steps 3 and 4
        p1 = compute_overall_swap_percent(1, 6, None)
        p3_0 = compute_overall_swap_percent(3, 6, 0)
        p3_50 = compute_overall_swap_percent(3, 6, 50)
        p3_100 = compute_overall_swap_percent(3, 6, 100)
        p4_50 = compute_overall_swap_percent(4, 6, 50)
        p6 = compute_overall_swap_percent(6, 6, None)
        self.assertTrue(p1 < p3_0 < p3_50 < p3_100 <= p4_50 < p6 <= 99)

    def test_v2_version_and_modular_gui_files_compile_and_match_spec(self) -> None:
        self.assertTrue(__version__.startswith("2."))
        repo_root = Path(__file__).resolve().parents[1]
        pyproject_text = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn(f'version = "{__version__}"', pyproject_text)
        spec_text = (repo_root / "borealis_swapper.spec").read_text(encoding="utf-8")
        expected_gui_modules = [
            "src/borealis_swapper/gui/theme.py",
            "src/borealis_swapper/gui/viewmodels.py",
            "src/borealis_swapper/gui/windows_platform.py",
            "src/borealis_swapper/gui/widgets/status_badges.py",
            "src/borealis_swapper/gui/widgets/device_card.py",
            "src/borealis_swapper/gui/views/home_view.py",
            "src/borealis_swapper/gui/views/progress_view.py",
            "src/borealis_swapper/gui/views/advanced_view.py",
            "src/borealis_swapper/gui/dialogs/confirm_swap_dialog.py",
            "src/borealis_swapper/gui/dialogs/update_details_dialog.py",
            "src/borealis_swapper/gui/main_window.py",
            "src/borealis_swapper/gui/app.py",
        ]
        for rel in expected_gui_modules:
            fp = repo_root / rel
            self.assertTrue(fp.is_file(), f"Missing modular GUI file: {rel}")
            # Parse AST to prove valid Python syntax across every GUI module even without PySide6
            ast.parse(fp.read_text(encoding="utf-8"), filename=str(fp))

        self.assertIn("borealis_swapper.gui.views.home_view", spec_text)
        self.assertIn("borealis_swapper.gui.views.progress_view", spec_text)
        self.assertIn("borealis_swapper.gui.views.advanced_view", spec_text)
        self.assertTrue(resource_path("assets/borealis_swapper.ico").is_file())

    def test_apply_swap_result_immediately_refreshes_home_cards_and_bootloader_recovery(self) -> None:
        # 1) Normal app swap: Stock -> Borealis + Aurora updates target card immediately without waiting for rescan
        pre_snap = _make_snapshot(
            serial="LHR-SWP01", hwid=0x84020109, is_borealis=False, aurora_design=None
        )
        other_snap = _make_snapshot(
            serial="LHR-OTH02", hwid=0x84020109, is_borealis=False, aurora_design=None
        )
        usb1 = UsbSteamVrDevice(
            "28de:2300:LHR-SWP01", VALVE_VID, WATCHMAN_V3_APP_PID, "LHR-SWP01", "Watchman", "Valve",
            "mock://1", ((0, "mock://1"),), "watchman_v3_app",
        )
        usb2 = UsbSteamVrDevice(
            "28de:2300:LHR-OTH02", VALVE_VID, WATCHMAN_V3_APP_PID, "LHR-OTH02", "Watchman", "Valve",
            "mock://2", ((0, "mock://2"),), "watchman_v3_app",
        )
        outcome = ScanOutcome(
            interlock=InterlockReport((usb1, usb2), False, (), True, "ready_multi", None, ()),
            device_entries=(
                ScannedDeviceEntry(usb1, pre_snap, self.store.resolve_installed_status(pre_snap), None, False, False, True, "", pre_snap.friendly_name),
                ScannedDeviceEntry(usb2, other_snap, self.store.resolve_installed_status(other_snap), None, False, False, True, "", other_snap.friendly_name),
            ),
            other_vr_devices=(),
        )
        post_snap = _make_snapshot(
            serial="LHR-SWP01", hwid=0x84020109, is_borealis=True, aurora_design=2
        )
        post_verdict = self.store.resolve_installed_status(post_snap)
        res = SwapResult(
            success=True,
            serial="LHR-SWP01",
            board_type="vive_tracker_ver3",
            target_mode="borealis",
            backup_path=None,
            post_snapshot=post_snap,
            verdict=post_verdict,
            warnings=(),
        )
        updated, updated_key = apply_swap_result_to_scan_outcome(
            outcome, res, completed_device_key=usb1.device_key
        )
        assert updated is not None
        self.assertEqual(updated_key, "28de:2300:LHR-SWP01")
        cards = build_device_card_models(updated, selected_device_key=updated_key, store=self.store, upstream=None)
        self.assertEqual(cards[0].firmware_badge.text, "Borealis + Aurora 절전 적용")
        self.assertEqual(cards[0].firmware_badge.tone, "success")
        self.assertEqual(cards[1].firmware_badge.text, "순정 SteamVR 펌웨어")

        # 2) Bootloader recovery (28DE:2301 -> 28DE:2300) updates key, card, and unlocks coexisting 2300 card!
        usb_bl = UsbSteamVrDevice(
            "28de:2301:mock://bl", VALVE_VID, WATCHMAN_V3_BOOTLOADER_PID, "LHR BL", "Watchman BL", "Valve",
            "mock://bl", ((0, "mock://bl"),), "watchman_v3_bootloader",
        )
        bl_outcome = ScanOutcome(
            interlock=InterlockReport((usb_bl, usb2), False, (), True, "ready_multi", None, ()),
            device_entries=(
                ScannedDeviceEntry(usb_bl, None, None, None, False, False, True, "", "Watchman v3 복구 모드"),
                ScannedDeviceEntry(
                    usb2, other_snap, self.store.resolve_installed_status(other_snap), None,
                    False, False, False, "Bootloader(28DE:2301) 기기가 연결되어 있어 먼저 복구해야 합니다.",
                    other_snap.friendly_name,
                ),
            ),
            other_vr_devices=(),
        )
        recov_snap = _make_snapshot(
            serial="LHR-REC99", hwid=0x84020109, is_borealis=True, aurora_design=2
        )
        recov_res = SwapResult(
            success=True,
            serial="LHR-REC99",
            board_type="vive_tracker_ver3",
            target_mode="borealis",
            backup_path=None,
            post_snapshot=recov_snap,
            verdict=self.store.resolve_installed_status(recov_snap),
            warnings=(),
        )
        upd_bl, upd_bl_key = apply_swap_result_to_scan_outcome(
            bl_outcome, recov_res, completed_device_key=usb_bl.device_key
        )
        assert upd_bl is not None
        self.assertEqual(upd_bl_key, "28de:2300:LHR-REC99")
        self.assertEqual(len(upd_bl.interlock.bootloader_devices), 0)
        self.assertEqual(len(upd_bl.interlock.app_devices), 2)
        self.assertTrue(upd_bl.device_entries[0].is_swappable)
        self.assertFalse(upd_bl.device_entries[0].is_bootloader)
        # Coexisting tracker unlocked immediately!
        self.assertTrue(upd_bl.device_entries[1].is_swappable)
        self.assertEqual(upd_bl.device_entries[1].lock_reason, "")

    def test_vive_tracker_2_cards_badges_and_manual_stock_readiness(self) -> None:
        # 1) Borealis + CB132 v2.26 (0x021A) -> tracker icon 🎯 + v2.26 success badge
        snap_ok = _make_snapshot(
            serial="LHR-V2OK1",
            hwid=0x84020006,
            is_borealis=True,
            aurora_design=None,
            fpga_version=0x021A,
        )
        verdict_ok = self.store.resolve_installed_status(snap_ok)
        usb_ok = UsbSteamVrDevice(
            "28de:2300:LHR-V2OK1", VALVE_VID, WATCHMAN_V3_APP_PID, "LHR-V2OK1", "Watchman", "Valve",
            "mock://v2ok", ((0, "mock://v2ok"),), "watchman_v3_app",
        )
        entry_ok = ScannedDeviceEntry(
            usb_ok, snap_ok, verdict_ok, None, False, False, True, "", snap_ok.friendly_name
        )

        # 2) Borealis + old v2.19 (0x0213) -> warn badge prompting FPGA v2.26 update
        snap_old = _make_snapshot(
            serial="LHR-V2OLD",
            hwid=0x84020006,
            is_borealis=True,
            aurora_design=None,
            fpga_version=0x0213,
        )
        verdict_old = self.store.resolve_installed_status(snap_old)
        usb_old = UsbSteamVrDevice(
            "28de:2300:LHR-V2OLD", VALVE_VID, WATCHMAN_V3_APP_PID, "LHR-V2OLD", "Watchman", "Valve",
            "mock://v2old", ((0, "mock://v2old"),), "watchman_v3_app",
        )
        entry_old = ScannedDeviceEntry(
            usb_old, snap_old, verdict_old, None, False, False, True, "", snap_old.friendly_name
        )

        outcome = ScanOutcome(
            interlock=InterlockReport((usb_ok, usb_old), False, (), True, "ready_multi", None, ()),
            device_entries=(entry_ok, entry_old),
            other_vr_devices=(),
        )
        cards = build_device_card_models(
            outcome, selected_device_key=usb_ok.device_key, store=self.store, upstream=None
        )
        self.assertEqual(cards[0].category_icon, "🎯")
        self.assertEqual(cards[0].firmware_badge.text, "Borealis + v2.26 절전 적용")
        self.assertEqual(cards[0].firmware_badge.tone, "success")
        self.assertEqual(cards[1].category_icon, "🎯")
        self.assertEqual(cards[1].firmware_badge.text, "Borealis (FPGA v2.26 필요 · 절전 꺼짐)")
        self.assertEqual(cards[1].firmware_badge.tone, "warn")

        # 3) Missing local 2.0 stock files -> stock_needs_manual_setup=True & no misleading dump message!
        incomplete_v2_stock = {
            "vive_tracker": StockFirmwareSelection("vive_tracker", None, None, (), (), "incomplete")
        }
        rd = evaluate_action_readiness(
            outcome=outcome,
            selected_device_key=usb_ok.device_key,
            bootloader_board_choice="vive_tracker",
            store=self.store,
            steamvr=self.steamvr,
            stock_cache=incomplete_v2_stock,
            upstream=None,
        )
        self.assertFalse(rd.stock_can_auto_download)
        self.assertFalse(rd.stock_enabled)
        self.assertTrue(rd.stock_needs_manual_setup)
        self.assertIn("순정 .fw 직접 지정", rd.readiness_summary)
        self.assertNotIn("공식 덤프", rd.readiness_summary)

    def test_stock_device_and_bootloader_auto_prepare_when_upstream_is_ahead_of_local_build(self) -> None:
        """Decision 3 regression: always pull & build latest commit even when target is on Stock/Bootloader."""
        old_sha = "1" * 40
        new_sha = "2" * 40
        fake_fw = self.root / "borealis_v3_old.fw"
        fake_fw.write_bytes(b"fw")
        fake_aur = self.root / "aurora-vive3.fw"
        fake_aur.write_bytes(b"aur")
        self.store.record_build(
            board_type="vive_tracker_ver3",
            commit_sha=old_sha,
            build_epoch=1798049000,
            fw_path=fake_fw,
            bin_path=self.root / "old.bin",
            app_raw_size=1024,
            app_raw_crc32=0x11111111,
            fw_sha256="aa" * 32,
        )
        self.store.record_aurora(
            tag_name="v0.0.1-fpga",
            asset_name="Aurora.zip",
            asset_sha256="bb" * 32,
            extracted_dir=self.root,
            files_meta={"vive_tracker_ver3": {"path": str(fake_aur)}},
        )
        upstream_newer = UpstreamUpdateStatus(
            remote_commit=RemoteCommitInfo(new_sha, new_sha[:7], 1798060000, "2026-12-26T12:00:00Z", "New fix"),
            local_commit_sha=old_sha,
            source_update_available=True,
            compare_status="update_available",
            ahead_by=1,
            compare_url="https://github.com/Nyabsi/Borealis",
            recent_commits=(),
            remote_aurora=None,
            local_aurora_tag="v0.0.1-fpga",
            local_aurora_sha256="bb" * 32,
            aurora_update_available=False,
            checked_at=1798060000,
        )

        # Stock tracker with existing older local build -> MUST auto-prepare latest commit!
        snap_stock = _make_snapshot(
            serial="LHR-STK01", hwid=0x84020109, is_borealis=False, aurora_design=None
        )
        usb_stock = UsbSteamVrDevice(
            "28de:2300:LHR-STK01", VALVE_VID, WATCHMAN_V3_APP_PID, "LHR-STK01", "Watchman", "Valve",
            "mock://stk", ((0, "mock://stk"),), "watchman_v3_app",
        )
        entry_stock = ScannedDeviceEntry(
            usb_stock, snap_stock, self.store.resolve_installed_status(snap_stock),
            None, False, False, True, "", snap_stock.friendly_name,
        )
        outcome_stock = ScanOutcome(
            interlock=InterlockReport((usb_stock,), False, (), True, "ready_app", usb_stock, ()),
            device_entries=(entry_stock,),
            other_vr_devices=(),
        )
        rd = evaluate_action_readiness(
            outcome=outcome_stock,
            selected_device_key=usb_stock.device_key,
            bootloader_board_choice="vive_tracker_ver3",
            store=self.store,
            steamvr=self.steamvr,
            stock_cache={},
            upstream=upstream_newer,
        )
        self.assertTrue(rd.borealis_files_ready)
        self.assertTrue(rd.borealis_needs_auto_prepare)
        self.assertEqual(rd.borealis_button_text, "최신 Borealis 빌드 후 적용")

        # When local build matches upstream head -> no redundant rebuild required!
        upstream_same = UpstreamUpdateStatus(
            remote_commit=RemoteCommitInfo(old_sha, old_sha[:7], 1798049000, "2026-12-26T00:00:00Z", "Same"),
            local_commit_sha=old_sha,
            source_update_available=False,
            compare_status="up_to_date",
            ahead_by=0,
            compare_url="https://github.com/Nyabsi/Borealis",
            recent_commits=(),
            remote_aurora=None,
            local_aurora_tag="v0.0.1-fpga",
            local_aurora_sha256="bb" * 32,
            aurora_update_available=False,
            checked_at=1798060000,
        )
        rd_same = evaluate_action_readiness(
            outcome=outcome_stock,
            selected_device_key=usb_stock.device_key,
            bootloader_board_choice="vive_tracker_ver3",
            store=self.store,
            steamvr=self.steamvr,
            stock_cache={},
            upstream=upstream_same,
        )
        self.assertFalse(rd_same.borealis_needs_auto_prepare)
        self.assertEqual(rd_same.borealis_button_text, "Borealis 절전 펌웨어 적용")

        # P0-3 regression: unresponsive console (git_tag=None, app_version=None, empty flash_regions)
        # MUST resolve to `mixed_or_unknown`, NEVER falsely to `stock`!
        unresp_snap = DeviceSnapshot(
            serial="LHR-UNR01",
            usb_path="mock://unr",
            version_report=snap_stock.version_report,
            identity=snap_stock.identity,
            console_info=ConsoleInfoStatus(None, None, None, None, None, None),
            flash_regions={},
            aurora_design_log=None,
            beam_status=None,
            battery=None,
        )
        unresp_verdict = self.store.resolve_installed_status(unresp_snap)
        self.assertEqual(unresp_verdict.mode, "mixed_or_unknown")
        self.assertIn("콘솔 응답 없음", unresp_verdict.summary)


if __name__ == "__main__":
    unittest.main()
