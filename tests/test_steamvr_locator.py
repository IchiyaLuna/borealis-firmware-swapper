"""Tests for SteamVR VDF parsing and stock `.fw` auto-discovery."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from borealis_swapper.core.fw_format import pack_application_fw
from borealis_swapper.core.steamvr_locator import (
    discover_stock_firmware,
    parse_libraryfolders_vdf,
)
from tests.test_fw_format import make_fake_ice40_fw, make_fake_samg55_app_bin

SAMPLE_VDF = r'''
"libraryfolders"
{
    "0"
    {
        "path"        "C:\\Program Files (x86)\\Steam"
    }
    "1"
    {
        "path"        "D:\\SteamLibrary"
    }
}
'''


class TestSteamVrLocator(unittest.TestCase):
    def test_parse_libraryfolders_vdf(self) -> None:
        libs = parse_libraryfolders_vdf(SAMPLE_VDF)
        self.assertEqual(len(libs), 2)
        self.assertIn("SteamLibrary", str(libs[1]))

    def test_discover_stock_separates_tracker3_and_index_and_ignores_aurora(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svr = Path(td) / "SteamVR"
            fw_dir = svr / "tools/lighthouse/firmware/watchman_v3"
            idx_dir = svr / "drivers/indexcontroller/resources/firmware"
            fw_dir.mkdir(parents=True)
            idx_dir.mkdir(parents=True)

            # Stock files for Vive Tracker 3.0 (CB132)
            (fw_dir / "vive_tracker_3_app.fw").write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Valve stock vive3"), timestamp_epoch=1610000000)
            )
            (fw_dir / "vive_tracker_3_ice40.fw").write_bytes(
                make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0)
            )
            # Aurora file sitting in same dir MUST be ignored for stock discovery!
            (fw_dir / "aurora-vive3.fw").write_bytes(
                make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=2)
            )

            # Stock files for Index Controller (BG121) + manifest
            (idx_dir / "knuckles_app.fw").write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Valve stock index"), timestamp_epoch=1697000000)
            )
            (idx_dir / "knuckles_ice40.fw").write_bytes(
                make_fake_ice40_fw("iCE40HX8K-BG121", aurora_design=0)
            )
            (idx_dir / "manifest.vrfirmware").write_text(
                json.dumps(
                    {
                        "model_number": "Valve Index Controller",
                        "firmwares": [
                            {"filename": "knuckles_app.fw"},
                            {"filename": "knuckles_ice40.fw"},
                        ],
                    }
                ),
                encoding="utf-8",
            )

            v3_sel = discover_stock_firmware("vive_tracker_ver3", steamvr_dir=svr)
            self.assertTrue(v3_sel.is_complete)
            assert v3_sel.app_fw and v3_sel.app_fw.path
            assert v3_sel.ice40_fw and v3_sel.ice40_fw.path
            self.assertEqual(v3_sel.app_fw.path.name, "vive_tracker_3_app.fw")
            self.assertEqual(v3_sel.ice40_fw.path.name, "vive_tracker_3_ice40.fw")
            self.assertFalse(v3_sel.ice40_fw.is_aurora)

            idx_sel = discover_stock_firmware("index_controller", steamvr_dir=svr)
            self.assertTrue(idx_sel.is_complete)
            assert idx_sel.app_fw and idx_sel.app_fw.path
            assert idx_sel.ice40_fw and idx_sel.ice40_fw.path
            self.assertEqual(idx_sel.app_fw.path.name, "knuckles_app.fw")
            self.assertEqual(idx_sel.ice40_fw.path.name, "knuckles_ice40.fw")
            assert idx_sel.ice40_fw.ice40_header is not None
            self.assertEqual(idx_sel.ice40_fw.ice40_header.part, "iCE40HX8K-BG121")


if __name__ == "__main__":
    unittest.main()
