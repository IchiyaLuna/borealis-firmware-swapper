# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for building standalone Windows BorealisSwapper.exe."""

from pathlib import Path

block_cipher = None
ROOT = Path(SPECPATH)

a = Analysis(
    [str(ROOT / "src" / "borealis_swapper" / "__main__.py")],
    pathex=[str(ROOT / "src")],
    binaries=[],
    datas=[
        (str(ROOT / "assets" / "borealis_swapper.ico"), "assets"),
        (str(ROOT / "assets" / "borealis_swapper.png"), "assets"),
    ],
    hiddenimports=[
        "hid",
        "PySide6.QtNetwork",
        "borealis_swapper.gui.theme",
        "borealis_swapper.gui.viewmodels",
        "borealis_swapper.gui.windows_platform",
        "borealis_swapper.gui.widgets.status_badges",
        "borealis_swapper.gui.widgets.device_card",
        "borealis_swapper.gui.views.home_view",
        "borealis_swapper.gui.views.progress_view",
        "borealis_swapper.gui.views.advanced_view",
        "borealis_swapper.gui.dialogs.confirm_swap_dialog",
        "borealis_swapper.gui.dialogs.update_details_dialog",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pytest"],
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
    name="BorealisSwapper",
    icon=str(ROOT / "assets" / "borealis_swapper.ico"),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
)
