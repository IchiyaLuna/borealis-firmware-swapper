"""Offscreen PySide6 GUI smoke tests (executed in Windows CI or optional local `.venv`)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication

    HAS_PYSIDE6 = True
except ImportError:
    HAS_PYSIDE6 = False


@unittest.skipUnless(HAS_PYSIDE6, "PySide6 is not installed in this environment")
class TestGuiQtSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def test_main_window_initializes_and_switches_views_cleanly(self) -> None:
        from borealis_swapper.config import AppPaths
        from borealis_swapper.gui.main_window import MainWindow
        from borealis_swapper.gui.theme import DARK_STYLESHEET
        from borealis_swapper.gui.viewmodels import (
            make_done_focus_state,
            make_flashing_focus_state,
            make_preparing_focus_state,
        )

        self._app.setStyleSheet(DARK_STYLESHEET)
        with tempfile.TemporaryDirectory() as td:
            paths = AppPaths(root=Path(td))
            paths.ensure_dirs()
            win = MainWindow(paths=paths)
            try:
                win._poll_timer.stop()
                win._stop_and_wait_scan()

                # Switch between Home and Advanced tabs
                win._switch_tab(2)
                self.assertEqual(win.stack.currentIndex(), 2)
                win._switch_tab(0)
                self.assertEqual(win.stack.currentIndex(), 0)

                # Exercise FocusProgressView states (Preparing -> Flashing -> Done)
                win.progress_view.apply_state(
                    make_preparing_focus_state(
                        headline="준비 중", target_summary="Tracker", will_chain_swap=True
                    )
                )
                self.assertFalse(win.progress_view.usb_warning_box.isVisible())

                win.progress_view.apply_state(
                    make_flashing_focus_state(headline="플래싱 중", target_summary="Tracker")
                )
                self.assertFalse(win.progress_view.usb_warning_box.isHidden())

                win.progress_view.apply_state(
                    make_done_focus_state(
                        headline="완료", subtext="OK", target_summary="Tracker", can_flash_another=True
                    )
                )
                self.assertFalse(win.progress_view.btn_flash_another.isHidden())
            finally:
                win._stop_and_wait_scan()
                win.close()

    def test_update_details_dialog_install_button_runs_after_modal_flag_released(self) -> None:
        from unittest.mock import patch

        from borealis_swapper.config import AppPaths
        from borealis_swapper.core.app_updater import AppReleaseInfo, AppUpdateStatus
        from borealis_swapper.gui.dialogs.update_details_dialog import UpdateDetailsDialog
        from borealis_swapper.gui.main_window import MainWindow

        rel = AppReleaseInfo(
            tag_name="v2.0.1",
            version="2.0.1",
            title="Release v2.0.1",
            body="Bugfix release",
            html_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/tag/v2.0.1",
            published_at="2026-12-26T10:00:00Z",
            prerelease=False,
            exe_asset_name="BorealisSwapper.exe",
            exe_download_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/download/v2.0.1/BorealisSwapper.exe",
            exe_size=123456,
            exe_api_sha256="a" * 64,
            checksum_download_url=None,
        )
        status = AppUpdateStatus(
            current_version="2.0.0",
            latest_release=rel,
            update_available=True,
            can_self_install=True,
            self_install_block_reason="",
            checked_at=1798050000,
        )

        with tempfile.TemporaryDirectory() as td:
            paths = AppPaths(root=Path(td))
            paths.ensure_dirs()
            win = MainWindow(paths=paths)
            try:
                win._poll_timer.stop()
                win._stop_and_wait_scan()
                win.app_update_status = status

                observed: list[tuple[bool, bool]] = []

                def fake_exec(dlg_self: UpdateDetailsDialog) -> int:
                    # Simulate user clicking "지금 업데이트 설치" while inside modal exec()
                    self.assertTrue(win._in_modal_action)
                    self.assertIsNotNone(dlg_self.btn_install)
                    assert dlg_self.btn_install is not None
                    dlg_self.btn_install.click()
                    return int(UpdateDetailsDialog.DialogCode.Accepted)

                def spy_start_install() -> None:
                    observed.append((win.busy, win._in_modal_action))

                with (
                    patch.object(UpdateDetailsDialog, "exec", fake_exec),
                    patch.object(win, "_start_app_update_or_open_releases", side_effect=spy_start_install),
                ):
                    win._open_update_details(initial_tab=1)

                # Must be invoked exactly once AFTER `_in_modal_action` was reset to False!
                self.assertEqual(observed, [(False, False)])
                self.assertFalse(win._in_modal_action)

                # Closing without clicking install must NOT trigger installation
                observed.clear()

                def fake_exec_close(dlg_self: UpdateDetailsDialog) -> int:
                    self.assertFalse(dlg_self.install_requested)
                    return int(UpdateDetailsDialog.DialogCode.Accepted)

                with (
                    patch.object(UpdateDetailsDialog, "exec", fake_exec_close),
                    patch.object(win, "_start_app_update_or_open_releases", side_effect=spy_start_install),
                ):
                    win._open_update_details(initial_tab=1)

                self.assertEqual(observed, [])
                self.assertFalse(win._in_modal_action)
            finally:
                win._stop_and_wait_scan()
                win.close()

    def test_device_cards_update_in_place_without_toplevel_pill_popups(self) -> None:
        from borealis_swapper.gui.viewmodels import BadgeSpec, DeviceCardModel
        from borealis_swapper.gui.views.home_view import HomeView
        from borealis_swapper.gui.widgets.status_badges import StatusPill

        # Constructing an unparented StatusPill and calling set_badge MUST NOT show a top-level window!
        orphan = StatusPill()
        orphan.set_badge(BadgeSpec("테스트", "info"))
        self.assertFalse(orphan.isVisible())
        orphan.deleteLater()

        home = HomeView()
        try:
            home.resize(1040, 720)
            c1 = DeviceCardModel(
                device_key="28de:2300:LHR-A", serial="LHR-A", title="HTC VIVE Tracker 3.0",
                subtitle="S/N LHR-A", category_icon="🎯",
                firmware_badge=BadgeSpec("Borealis + Aurora 절전 적용", "success"),
                update_badge=BadgeSpec("최신 (e512bd0)", "success"),
                radio_badge=BadgeSpec("Doorman 라디오 · 유지됨", "info"),
                telemetry_text="배터리 88%", selectable=True, selected=True,
                locked=False, lock_badge_text="", lock_reason="", is_bootloader=False,
                board_type="vive_tracker_ver3", known_bootloader_board=None,
            )
            c2 = DeviceCardModel(
                device_key="28de:2300:LHR-B", serial="LHR-B", title="Valve Index Controller (왼손)",
                subtitle="S/N LHR-B", category_icon="🎮",
                firmware_badge=BadgeSpec("순정 SteamVR 펌웨어", "muted"),
                update_badge=None,
                radio_badge=BadgeSpec("순정 라디오 · 유지됨", "muted"),
                telemetry_text="", selectable=True, selected=False,
                locked=False, lock_badge_text="", lock_reason="", is_bootloader=False,
                board_type="index_controller", known_bootloader_board=None,
            )
            home.set_devices((c1, c2), ())
            w1_before = home._card_widgets["28de:2300:LHR-A"]
            w2_before = home._card_widgets["28de:2300:LHR-B"]

            # Repeated 3s poll with identical cards -> exact same widget instances reused!
            home.set_devices((c1, c2), ())
            self.assertIs(home._card_widgets["28de:2300:LHR-A"], w1_before)
            self.assertIs(home._card_widgets["28de:2300:LHR-B"], w2_before)

            # Switching selected device -> in-place highlight update without recreating cards!
            from dataclasses import replace

            home.set_devices((replace(c1, selected=False), replace(c2, selected=True)), ())
            self.assertIs(home._card_widgets["28de:2300:LHR-A"], w1_before)
            self.assertIs(home._card_widgets["28de:2300:LHR-B"], w2_before)
            self.assertEqual(w1_before.objectName(), "DeviceCard")
            self.assertEqual(w2_before.objectName(), "DeviceCardSelected")

            # Verify zero stray visible StatusPill top-level windows exist
            stray_pills = [
                w for w in self._app.topLevelWidgets() if isinstance(w, StatusPill) and w.isVisible()
            ]
            self.assertEqual(stray_pills, [])

            # Verify 3 supported Bootloader board selector buttons (3.0 / 2.0 / Index)
            self.assertEqual(
                set(home._board_buttons.keys()),
                {"vive_tracker_ver3", "vive_tracker", "index_controller"},
            )
        finally:
            home.close()

    def test_advanced_view_disables_remote_stock_download_for_vive_tracker_2(self) -> None:
        from borealis_swapper.core.state_store import StateStore
        from borealis_swapper.core.steamvr_locator import StockFirmwareSelection
        from borealis_swapper.gui.views.advanced_view import AdvancedView

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = StateStore(root / "state.json")
            adv = AdvancedView()
            try:
                adv.set_selected_board_type("vive_tracker")
                self.assertEqual(adv.selected_board_type(), "vive_tracker")
                adv.update_steamvr_and_stock(
                    steamvr=None,
                    stock_cache={
                        "vive_tracker": StockFirmwareSelection("vive_tracker", None, None, (), (), "incomplete")
                    },
                    store=store,
                    stock_cache_dir=root / "stock",
                )
                self.assertFalse(adv.btn_download_stock.isEnabled())
                self.assertIn("원격 덤프 미제공", adv.btn_download_stock.text())
                self.assertIn("SteamVR", adv.lbl_stock_app.text())

                adv.set_selected_board_type("vive_tracker_ver3")
                adv.update_steamvr_and_stock(
                    steamvr=None,
                    stock_cache={
                        "vive_tracker_ver3": StockFirmwareSelection(
                            "vive_tracker_ver3", None, None, (), (), "incomplete"
                        )
                    },
                    store=store,
                    stock_cache_dir=root / "stock",
                )
                self.assertTrue(adv.btn_download_stock.isEnabled())
                self.assertIn("Nyabsi", adv.btn_download_stock.text())
            finally:
                adv.close()

    def test_gui_regressions_none_verdict_grid_stretch_and_dialog_html_escape(self) -> None:
        import struct
        from borealis_swapper.core.device_db import classify_hwid
        from borealis_swapper.core.state_store import StateStore
        from borealis_swapper.core.usb_scanner import VALVE_VID, WATCHMAN_V3_APP_PID, UsbSteamVrDevice
        from borealis_swapper.core.watchman_hid import ConsoleInfoStatus, DeviceSnapshot, parse_version_report
        from borealis_swapper.gui.dialogs.confirm_swap_dialog import ConfirmSwapDialog
        from borealis_swapper.gui.viewmodels import BadgeSpec, DeviceCardModel, ScannedDeviceEntry
        from borealis_swapper.gui.views.advanced_view import AdvancedView
        from borealis_swapper.gui.views.home_view import HomeView

        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td) / "state.json")
            # P1-1 regression: AdvancedView MUST NOT raise AssertionError when verdict is None!
            adv = AdvancedView()
            try:
                buf = bytearray(64)
                buf[0] = 0x05
                struct.pack_into("<I", buf, 1, 1700000000)
                struct.pack_into("<I", buf, 41, 0x84020109)
                vr = parse_version_report(bytes(buf))
                snap = DeviceSnapshot(
                    "LHR-NOV01", "mock://nov", vr, classify_hwid(0x84020109),
                    ConsoleInfoStatus("LHR-NOV01", 0x84020109, 1700000000, "stock", None, 538),
                    {}, None, None, None,
                )
                usb = UsbSteamVrDevice(
                    "28de:2300:LHR-NOV01", VALVE_VID, WATCHMAN_V3_APP_PID, "LHR-NOV01",
                    "Watchman", "Valve", "mock://nov", ((0, "mock://nov"),), "watchman_v3_app",
                )
                entry = ScannedDeviceEntry(usb, snap, None, None, False, False, True, "", snap.friendly_name)
                adv.update_device_diagnostics(entry, store=store, upstream=None, can_manual_backup=True)
                self.assertIn("순정", adv.lbl_verdict.text())
            finally:
                adv.close()

        # P2-1 regression: 2-column -> 1-column transition resets columnStretch(1) to 0!
        home = HomeView()
        try:
            home.resize(1040, 720)
            c1 = DeviceCardModel(
                "k1", "LHR-1", "Tracker 1", "S/N LHR-1", "🎯",
                BadgeSpec("순정", "muted"), None, None, "", True, True, False, "", "", False, "vive_tracker_ver3", None,
            )
            c2 = DeviceCardModel(
                "k2", "LHR-2", "Tracker 2", "S/N LHR-2", "🎯",
                BadgeSpec("순정", "muted"), None, None, "", True, False, False, "", "", False, "vive_tracker_ver3", None,
            )
            home.set_devices((c1, c2), ())
            self.assertEqual(home.cards_grid.columnStretch(1), 1)
            home.set_devices((c1,), ())
            self.assertEqual(home.cards_grid.columnStretch(0), 1)
            self.assertEqual(home.cards_grid.columnStretch(1), 0)

            # P2-4 regression: ConfirmSwapDialog escapes HTML special characters
            dlg = ConfirmSwapDialog(
                home,
                device_title="Tracker <Test> & Co",
                serial="LHR-<1>",
                target_mode="borealis",
                firmware_summary="fw_<a&b>.fw",
                radio_label=None,
                is_bootloader=False,
                will_auto_prepare=False,
            )
            try:
                labels = [lbl.text() for lbl in dlg.findChildren(type(home.lbl_dock_target))]
                self.assertTrue(any("&lt;Test&gt; &amp; Co" in t for t in labels))
                self.assertTrue(any("fw_&lt;a&amp;b&gt;.fw" in t for t in labels))
            finally:
                dlg.close()
        finally:
            home.close()


if __name__ == "__main__":
    unittest.main()
