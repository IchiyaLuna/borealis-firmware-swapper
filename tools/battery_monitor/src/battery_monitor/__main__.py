"""CLI / PyInstaller entry point for Borealis Battery Monitor."""

from __future__ import annotations

import sys

from battery_monitor.gui.app import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
