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


if __name__ == "__main__":
    unittest.main()
