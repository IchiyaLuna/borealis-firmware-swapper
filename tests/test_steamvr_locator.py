"""Tests for SteamVR VDF parsing, path normalization, HWID manifest separation, and stock `.fw` discovery."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from borealis_swapper.core.fw_format import inspect_fw_file, pack_application_fw
from borealis_swapper.core.steamvr_locator import (
    discover_all_stock_firmware,
    discover_stock_firmware,
    parse_libraryfolders_vdf,
    resolve_steamvr_dir_selection,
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

    def test_resolve_steamvr_dir_selection_normalizes_parent_and_child_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lib_root = Path(td) / "D_SteamLibrary"
            svr = lib_root / "steamapps/common/SteamVR"
            if sys.platform.startswith("win"):
                lwu = svr / "tools/lighthouse/bin/win32/lighthouse_watchman_update.exe"
            else:
                lwu = svr / "tools/lighthouse/bin/linux64/lighthouse_watchman_update"
            lwu.parent.mkdir(parents=True)
            lwu.write_text("fake lwu", encoding="utf-8")

            # Direct SteamVR root
            res_direct = resolve_steamvr_dir_selection(svr)
            self.assertIsNotNone(res_direct)
            assert res_direct is not None
            self.assertEqual(res_direct.steamvr_dir, svr.resolve())
            self.assertEqual(res_direct.lwu_exe, lwu.resolve())

            # SteamLibrary parent folder -> auto-descends to SteamVR root
            res_lib = resolve_steamvr_dir_selection(lib_root)
            self.assertIsNotNone(res_lib)
            assert res_lib is not None
            self.assertEqual(res_lib.steamvr_dir, svr.resolve())

            # Subfolder inside SteamVR (e.g. `.../win32`) -> auto-ascends to SteamVR root
            res_sub = resolve_steamvr_dir_selection(lwu.parent)
            self.assertIsNotNone(res_sub)
            assert res_sub is not None
            self.assertEqual(res_sub.steamvr_dir, svr.resolve())

            # Unrelated empty directory -> returns None (fail-closed)
            unrelated = Path(td) / "NotSteamVR"
            unrelated.mkdir()
            self.assertIsNone(resolve_steamvr_dir_selection(unrelated))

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

            # Stock files for Index Controller (BG121) + legacy synthetic manifest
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

    def test_real_steamvr_vrfirmware_hwid_separation_zero_cross_matching(self) -> None:
        """Mirrors the real SteamVR manifest layout across lighthouse, indexcontroller, and indexhmd."""
        with tempfile.TemporaryDirectory() as td:
            svr = Path(td) / "SteamVR"
            wm3_dir = svr / "tools/lighthouse/firmware/watchman_v3"
            lh_mf_dir = svr / "drivers/lighthouse/resources/firmware"
            idx_fw_dir = svr / "drivers/indexcontroller/resources/firmware/indexcontroller"
            idx_mf_dir = svr / "drivers/indexcontroller/resources/firmware"
            hmd_fw_dir = svr / "drivers/indexhmd/resources/firmware/fpga"
            hmd_mf_dir = svr / "drivers/indexhmd/resources/firmware"
            for d in (wm3_dir, lh_mf_dir, idx_fw_dir, idx_mf_dir, hmd_fw_dir, hmd_mf_dir):
                d.mkdir(parents=True, exist_ok=True)

            # 1) Watchman v3 files (VIVE Tracker 2.0 vs Vive Pro HMD / Controller vs older unreferenced)
            (wm3_dir / "watchmanv3_app_20181109_v1541806442.fw").write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"HTC Tracker 2.0"), timestamp_epoch=1541806442)
            )
            (wm3_dir / "watchmanv3_app_20180518_v1526689969.fw").write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Vive Pro HMD"), timestamp_epoch=1526689969)
            )
            (wm3_dir / "watchmanv3_fpga_20180123_v2_19.fw").write_bytes(
                make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0)
            )
            (lh_mf_dir / "manifest.vrfirmware").write_text(
                json.dumps(
                    {
                        "jsonid": "vrfirmware",
                        "0x85020006": {
                            "Name": "Vive Pro HMD",
                            "WatchmanBin": "tools/lighthouse/firmware/watchman_v3/watchmanv3_app_20180518_v1526689969.fw",
                            "WatchmanArgs": "--target=application",
                            "WatchmanFPGABin": "tools/lighthouse/firmware/watchman_v3/watchmanv3_fpga_20180123_v2_19.fw",
                            "WatchmanFPGAArgs": "--target=ice40",
                        },
                        "0x81020006": {
                            "Name": "Vive Pro Controller",
                            "VRCBin": "tools/lighthouse/firmware/watchman_v3/watchmanv3_app_20180518_v1526689969.fw",
                            "VRCArgs": "--target=application",
                            "WatchmanFPGABin": "tools/lighthouse/firmware/watchman_v3/watchmanv3_fpga_20180123_v2_19.fw",
                            "WatchmanFPGAArgs": "--target=ice40",
                        },
                        "0x84020006": {
                            "Name": "hTC Tracker 2.0.0",
                            "VRCVersion": "1541806442",
                            "VRCBin": "tools/lighthouse/firmware/watchman_v3/watchmanv3_app_20181109_v1541806442.fw",
                            "VRCArgs": "--target=application",
                            "WatchmanFPGAVersion": "531",
                            "WatchmanFPGABin": "tools/lighthouse/firmware/watchman_v3/watchmanv3_fpga_20180123_v2_19.fw",
                            "WatchmanFPGAArgs": "--target=ice40",
                        },
                        "version": "3",
                    }
                ),
                encoding="utf-8",
            )

            # 2) Index HMD CB132 (`corelv` pinout!) MUST NEVER leak into Tracker 2.0 or 3.0!
            (hmd_fw_dir / "ice40cm_corelv_20181219v2_26.fw").write_bytes(
                make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0)
            )
            (hmd_mf_dir / "manifest.vrfirmware").write_text(
                json.dumps(
                    {
                        "jsonid": "vrfirmware",
                        "0x22143109": {
                            "Name": "Index HMD",
                            "WatchmanFPGABin": "{indexhmd}/firmware/fpga/ice40cm_corelv_20181219v2_26.fw",
                            "WatchmanFPGAArgs": "--target=ice40",
                        },
                        "version": "1",
                    }
                ),
                encoding="utf-8",
            )

            # 3) Index Controller MP vs EV (with `{indexcontroller}` token & Alias entries!)
            (idx_fw_dir / "indexcontroller_app_20230902_v1693638519.fw").write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Index MP"), timestamp_epoch=1693638519)
            )
            (idx_fw_dir / "indexcontroller_app_ev_20231013_v1697193759.fw").write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Index EV"), timestamp_epoch=1697193759)
            )
            (idx_fw_dir / "indexcontroller_fpga_2_26.fw").write_bytes(
                make_fake_ice40_fw("iCE40HX8K-BG121", aurora_design=0)
            )
            (idx_mf_dir / "manifest.vrfirmware").write_text(
                json.dumps(
                    {
                        "jsonid": "vrfirmware",
                        "0x110f0009": {
                            "Name": "Index Controller",
                            "WatchmanFPGABin": "{indexcontroller}/firmware/indexcontroller/indexcontroller_fpga_2_26.fw",
                            "WatchmanFPGAArgs": "--target=ice40",
                            "VRCBin": "{indexcontroller}/firmware/indexcontroller/indexcontroller_app_20230902_v1693638519.fw",
                            "VRCArgs": "--target=application",
                        },
                        "0x110b0209": {
                            "Name": "Index Controller EV",
                            "WatchmanFPGABin": "{indexcontroller}/firmware/indexcontroller/indexcontroller_fpga_2_26.fw",
                            "WatchmanFPGAArgs": "--target=ice40",
                            "VRCBin": "{indexcontroller}/firmware/indexcontroller/indexcontroller_app_ev_20231013_v1697193759.fw",
                            "VRCArgs": "--target=application",
                        },
                        "0x110e0009": {"Alias": "0x110f0009"},
                        "version": "1",
                    }
                ),
                encoding="utf-8",
            )

            # Check VIVE Tracker 2.0: picks EXACT 0x84020006 pair only (zero Vive Pro HMD / Index HMD leaks!)
            v2_sel = discover_stock_firmware("vive_tracker", steamvr_dir=svr)
            self.assertTrue(v2_sel.is_complete)
            self.assertEqual(v2_sel.source, "auto_steamvr")
            self.assertFalse(v2_sel.used_fallback_v226_ice40)
            assert v2_sel.app_fw and v2_sel.app_fw.path
            assert v2_sel.ice40_fw and v2_sel.ice40_fw.path
            self.assertEqual(v2_sel.app_fw.path.name, "watchmanv3_app_20181109_v1541806442.fw")
            self.assertEqual([c.path.name for c in v2_sel.app_candidates if c.path], ["watchmanv3_app_20181109_v1541806442.fw"])
            self.assertEqual(v2_sel.ice40_fw.path.name, "watchmanv3_fpga_20180123_v2_19.fw")
            self.assertEqual([c.path.name for c in v2_sel.ice40_candidates if c.path], ["watchmanv3_fpga_20180123_v2_19.fw"])

            # Check Index Controller: retail MP beats newer EV, and 2.0 `20181109` NEVER leaks via "1109"!
            idx_sel = discover_stock_firmware("index_controller", steamvr_dir=svr)
            self.assertTrue(idx_sel.is_complete)
            assert idx_sel.app_fw and idx_sel.app_fw.path
            self.assertEqual(idx_sel.app_fw.path.name, "indexcontroller_app_20230902_v1693638519.fw")
            self.assertNotIn(
                "watchmanv3_app_20181109_v1541806442.fw",
                [c.path.name for c in idx_sel.app_candidates if c.path],
            )
            # Passing explicit EV HWID selects EV app
            idx_ev = discover_stock_firmware("index_controller", steamvr_dir=svr, hwid=0x110B0209)
            assert idx_ev.app_fw and idx_ev.app_fw.path
            self.assertEqual(idx_ev.app_fw.path.name, "indexcontroller_app_ev_20231013_v1697193759.fw")

            # Check VIVE Tracker 3.0: MUST NOT match 2.0, Vive Pro HMD, or Index HMD!
            v3_sel = discover_stock_firmware("vive_tracker_ver3", steamvr_dir=svr)
            self.assertFalse(v3_sel.is_complete)
            self.assertIsNone(v3_sel.app_fw)
            self.assertIsNone(v3_sel.ice40_fw)

    def test_vive_tracker_2_pinned_v226_fallback_only_when_steamvr_fpga_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svr = Path(td) / "SteamVR"
            wm3_dir = svr / "tools/lighthouse/firmware/watchman_v3"
            lh_mf_dir = svr / "drivers/lighthouse/resources/firmware"
            aurora_dir = Path(td) / "aurora/v0.0.1-fpga"
            wm3_dir.mkdir(parents=True)
            lh_mf_dir.mkdir(parents=True)
            aurora_dir.mkdir(parents=True)

            # SteamVR has 2.0 App, but NO v2.19 FPGA on disk
            (wm3_dir / "watchmanv3_app_20181109_v1541806442.fw").write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"HTC Tracker 2.0"), timestamp_epoch=1541806442)
            )
            (lh_mf_dir / "manifest.vrfirmware").write_text(
                json.dumps(
                    {
                        "jsonid": "vrfirmware",
                        "0x84020006": {
                            "Name": "hTC Tracker 2.0.0",
                            "VRCBin": "tools/lighthouse/firmware/watchman_v3/watchmanv3_app_20181109_v1541806442.fw",
                            "VRCArgs": "--target=application",
                            "WatchmanFPGABin": "tools/lighthouse/firmware/watchman_v3/missing_v219.fw",
                            "WatchmanFPGAArgs": "--target=ice40",
                        },
                    }
                ),
                encoding="utf-8",
            )

            # Unpinned arbitrary CB132 file MUST NOT be accepted as fallback!
            arbitrary_cb132 = make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0)
            (aurora_dir / "random_cb132.fw").write_bytes(arbitrary_cb132)
            sel_none = discover_stock_firmware("vive_tracker", steamvr_dir=svr, extra_dirs=(aurora_dir,))
            self.assertFalse(sel_none.is_complete)
            self.assertIsNone(sel_none.ice40_fw)

            # Pinned-SHA256 Valve CB132 v2.26 IS accepted cleanly as controlled fallback!
            pinned_sha = hashlib.sha256(arbitrary_cb132).hexdigest()
            with patch("borealis_swapper.core.steamvr_locator.VIVE_TRACKER_2_SLEEP_FPGA_SHA256", pinned_sha):
                sel_fb = discover_stock_firmware("vive_tracker", steamvr_dir=svr, extra_dirs=(aurora_dir,))
            self.assertTrue(sel_fb.is_complete)
            self.assertTrue(sel_fb.used_fallback_v226_ice40)
            self.assertEqual(sel_fb.source, "auto_cache")
            assert sel_fb.ice40_fw and sel_fb.ice40_fw.path
            self.assertEqual(sel_fb.ice40_fw.path.name, "random_cb132.fw")

    def test_manifest_path_traversal_outside_steamvr_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            outside = Path(td) / "escaped_app.fw"
            outside.write_bytes(pack_application_fw(make_fake_samg55_app_bin(b"Evil outside"), timestamp_epoch=1600000000))
            svr = Path(td) / "SteamVR"
            lh_mf_dir = svr / "drivers/lighthouse/resources/firmware"
            lh_mf_dir.mkdir(parents=True)
            (lh_mf_dir / "manifest.vrfirmware").write_text(
                json.dumps(
                    {
                        "jsonid": "vrfirmware",
                        "0x84020006": {
                            "Name": "hTC Tracker 2.0.0",
                            "VRCBin": "../../../../../escaped_app.fw",
                            "VRCArgs": "--target=application",
                        },
                    }
                ),
                encoding="utf-8",
            )
            sel = discover_stock_firmware("vive_tracker", steamvr_dir=svr)
            self.assertIsNone(sel.app_fw)

    def test_ancestor_directory_keywords_do_not_poison_discovery_and_batch_scans_once(self) -> None:
        """P0-1 & OPT-2 regression: C:/Users/Aurora/BorealisSwapper ancestor paths & 1x batch inspection."""
        with tempfile.TemporaryDirectory() as td:
            # Ancestor folders contain forbidden keywords ("Aurora", "BorealisSwapper", "Index")
            svr = Path(td) / "Users" / "Aurora" / "BorealisSwapper" / "IndexLib" / "SteamVR"
            wm3_dir = svr / "tools/lighthouse/firmware/watchman_v3"
            lh_mf_dir = svr / "drivers/lighthouse/resources/firmware"
            hmd_fw_dir = svr / "drivers/indexhmd/resources/firmware/fpga"
            wm3_dir.mkdir(parents=True)
            lh_mf_dir.mkdir(parents=True)
            hmd_fw_dir.mkdir(parents=True)

            (wm3_dir / "watchmanv3_app_20181109_v1541806442.fw").write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"HTC 2.0"), timestamp_epoch=1541806442)
            )
            (wm3_dir / "watchmanv3_fpga_20180123_v2_19.fw").write_bytes(
                make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0)
            )
            # Internal HMD corelv MUST STILL be blocked even though ancestor dir hints are ignored!
            (hmd_fw_dir / "ice40cm_corelv_20181219v2_26.fw").write_bytes(
                make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0)
            )
            (lh_mf_dir / "manifest.vrfirmware").write_text(
                json.dumps(
                    {
                        "jsonid": "vrfirmware",
                        "0x84020006": {
                            "Name": "hTC Tracker 2.0.0",
                            "VRCBin": "tools/lighthouse/firmware/watchman_v3/watchmanv3_app_20181109_v1541806442.fw",
                            "VRCArgs": "--target=application",
                            "WatchmanFPGABin": "tools/lighthouse/firmware/watchman_v3/watchmanv3_fpga_20180123_v2_19.fw",
                            "WatchmanFPGAArgs": "--target=ice40",
                        },
                        "0x84020007": {"Alias": "0x84020006"},
                    }
                ),
                encoding="utf-8",
            )

            inspect_calls = 0
            orig_inspect = inspect_fw_file

            def spy_inspect(p: Path):
                nonlocal inspect_calls
                inspect_calls += 1
                return orig_inspect(p)

            with patch("borealis_swapper.core.steamvr_locator.inspect_fw_file", side_effect=spy_inspect):
                batch = discover_all_stock_firmware(
                    ("vive_tracker_ver3", "vive_tracker", "index_controller"),
                    steamvr_dir=svr,
                )
            # Only 2 .fw files under scanned dirs -> parsed ONCE total across all 3 boards!
            self.assertEqual(inspect_calls, 2)
            v2_sel = batch["vive_tracker"]
            self.assertTrue(v2_sel.is_complete)
            self.assertEqual(v2_sel.source, "auto_steamvr")
            assert v2_sel.app_fw and v2_sel.app_fw.path and v2_sel.ice40_fw and v2_sel.ice40_fw.path
            self.assertEqual(v2_sel.app_fw.path.name, "watchmanv3_app_20181109_v1541806442.fw")
            self.assertEqual(v2_sel.ice40_fw.path.name, "watchmanv3_fpga_20180123_v2_19.fw")
            self.assertFalse(batch["vive_tracker_ver3"].is_complete)
            self.assertFalse(batch["index_controller"].is_complete)


if __name__ == "__main__":
    unittest.main()
