# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for building standalone Windows BorealisBatteryMonitor.exe."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_all

block_cipher = None
TOOL_ROOT = Path(SPECPATH)
REPO_ROOT = TOOL_ROOT.parents[1]

openvr_datas, openvr_binaries, openvr_hiddenimports = collect_all("openvr")

# Optional Windows icon reuse if present in repo assets
icon_path = REPO_ROOT / "assets" / "borealis_swapper.ico"
exe_icon = str(icon_path) if icon_path.is_file() else None

a = Analysis(
    [str(TOOL_ROOT / "src" / "battery_monitor" / "__main__.py")],
    pathex=[str(TOOL_ROOT / "src")],
    binaries=openvr_binaries,
    datas=openvr_datas,
    hiddenimports=list(openvr_hiddenimports)
    + [
        "openvr",
        "hid",
        "sqlite3",
        "battery_monitor.config",
        "battery_monitor.analytics",
        "battery_monitor.storage",
        "battery_monitor.process_guard",
        "battery_monitor.openvr_poller",
        "battery_monitor.watchman_battery_hid",
        "battery_monitor.monitor_engine",
        "battery_monitor.gui.theme",
        "battery_monitor.gui.charts",
        "battery_monitor.gui.widgets",
        "battery_monitor.gui.worker",
        "battery_monitor.gui.main_window",
        "battery_monitor.gui.app",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pytest", "borealis_swapper"],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="BorealisBatteryMonitor",
    icon=exe_icon,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
)
