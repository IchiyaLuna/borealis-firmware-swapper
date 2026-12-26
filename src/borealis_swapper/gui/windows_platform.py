"""Platform helpers for Windows close-button locking, sleep inhibition, AppUserModelID, and OS links."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def set_windows_app_id(app_id: str = "IchiyaLuna.BorealisSwapper.2") -> None:
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        from ctypes import wintypes

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def set_windows_close_enabled(win_id: int, enabled: bool) -> None:
    """Gray out & disable the native Windows title-bar X button and system Close menu."""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetSystemMenu.argtypes = [wintypes.HWND, wintypes.BOOL]
        user32.GetSystemMenu.restype = wintypes.HMENU
        user32.EnableMenuItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
        user32.EnableMenuItem.restype = wintypes.BOOL
        user32.DrawMenuBar.argtypes = [wintypes.HWND]
        user32.DrawMenuBar.restype = wintypes.BOOL

        hwnd = wintypes.HWND(int(win_id))
        hmenu = user32.GetSystemMenu(hwnd, False)
        if hmenu:
            sc_close = 0xF060
            mf_bycommand = 0x00000000
            mf_enabled = 0x00000000
            mf_grayed = 0x00000001
            flags = mf_bycommand | (mf_enabled if enabled else mf_grayed)
            user32.EnableMenuItem(hmenu, sc_close, flags)
            user32.DrawMenuBar(hwnd)
    except Exception:
        pass


def set_prevent_system_sleep(prevent: bool) -> None:
    """Prevent Windows automatic sleep/standby while flashing or building."""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
        kernel32.SetThreadExecutionState.restype = wintypes.DWORD

        es_continuous = 0x80000000
        es_system_required = 0x00000001
        flags = (es_continuous | es_system_required) if prevent else es_continuous
        kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def open_local_folder(path: Path) -> None:
    p = str(path)
    if sys.platform.startswith("win"):
        os.startfile(p)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", p], start_new_session=True)
