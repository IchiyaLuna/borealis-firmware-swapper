"""Tests for pinned stock firmware dump download, verification, caching, and priority."""

from __future__ import annotations

import hashlib
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from borealis_swapper.config import (
    STOCK_DUMP_SPECS,
    StockDumpBoardSpec,
    StockDumpFileSpec,
)
from borealis_swapper.core.device_db import POC_PROFILES
from borealis_swapper.core.fw_format import pack_application_fw
from borealis_swapper.core.github_sync import SyncError, sync_stock_firmware_dump
from borealis_swapper.core.steamvr_locator import discover_stock_firmware
from tests.test_fw_format import make_fake_ice40_fw, make_fake_samg55_app_bin


class _FakeHttpResponse:
    def __init__(self, payload: bytes) -> None:
        self._buf = io.BytesIO(payload)
        self.headers = {"Content-Length": str(len(payload))}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TestStockDumpSync(unittest.TestCase):
    def test_stock_dump_specs_cover_all_poc_boards_with_pinned_digests(self) -> None:
        hex40 = re.compile(r"^[0-9a-f]{40}$")
        hex64 = re.compile(r"^[0-9a-f]{64}$")
        for profile in POC_PROFILES:
            self.assertIn(profile.board_type, STOCK_DUMP_SPECS)
            spec = STOCK_DUMP_SPECS[profile.board_type]
            self.assertRegex(spec.commit_sha, hex40)
            for fspec in (spec.app, spec.ice40):
                self.assertRegex(fspec.sha256, hex64)
                self.assertTrue(fspec.filename.endswith(".fw"))
                self.assertGreaterEqual(len(fspec.urls), 2)
                for url in fspec.urls:
                    self.assertTrue(url.startswith("https://"))
                    self.assertNotIn(" ", url)
                    self.assertIn(spec.commit_sha, url)

    def test_sync_downloads_verifies_caches_and_integrates_with_locator(self) -> None:
        app_bytes = pack_application_fw(
            make_fake_samg55_app_bin(b"HTC stock tracker3"),
            timestamp_epoch=1592875850,
            builder_tag=b"14540fae",
        )
        ice_bytes = make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0)
        fake_spec = StockDumpBoardSpec(
            board_type="vive_tracker_ver3",
            source_label="Nyabsi/lighthouse_flash_dumps@test",
            commit_sha="0" * 40,
            app=StockDumpFileSpec(
                filename="vive_tracker_ver3_application_v1592875850.fw",
                repo_path="HTC Vive Tracker MV 3.0/firmware/vive_tracker_ver3_application_v1592875850.fw",
                sha256=_sha256(app_bytes),
            ),
            ice40=StockDumpFileSpec(
                filename="vive_tracker_ver3_fpga.fw",
                repo_path="HTC Vive Tracker MV 3.0/firmware/vive_tracker_ver3_fpga.fw",
                sha256=_sha256(ice_bytes),
            ),
        )
        url_map = {
            **{u: app_bytes for u in fake_spec.app.urls},
            **{u: ice_bytes for u in fake_spec.ice40.urls},
        }
        calls: list[str] = []

        def fake_urlopen(req, timeout=60):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            calls.append(url)
            return _FakeHttpResponse(url_map[url])

        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td) / "stock-firmware"
            with (
                patch.dict("borealis_swapper.core.github_sync.STOCK_DUMP_SPECS", {"vive_tracker_ver3": fake_spec}),
                patch("borealis_swapper.core.github_sync.urllib.request.urlopen", side_effect=fake_urlopen),
            ):
                res1 = sync_stock_firmware_dump("vive_tracker_ver3", cache_dir)
                self.assertTrue(res1.downloaded_app)
                self.assertTrue(res1.downloaded_ice40)
                self.assertEqual(len(calls), 2)
                self.assertTrue(res1.app_fw.is_valid)
                self.assertTrue(res1.ice40_fw.is_valid)
                assert res1.app_fw.path and res1.ice40_fw.path
                self.assertTrue(res1.app_fw.path.is_file())
                self.assertTrue(res1.ice40_fw.path.is_file())

                # Second call must reuse verified local cache without network calls
                res2 = sync_stock_firmware_dump("vive_tracker_ver3", cache_dir)
                self.assertFalse(res2.downloaded_app)
                self.assertFalse(res2.downloaded_ice40)
                self.assertEqual(len(calls), 2)

            sel = discover_stock_firmware("vive_tracker_ver3", steamvr_dir=None, extra_dirs=(cache_dir,))
            self.assertTrue(sel.is_complete)
            self.assertEqual(sel.source, "auto_cache")
            assert sel.app_fw and sel.app_fw.path and sel.ice40_fw and sel.ice40_fw.path
            self.assertEqual(sel.app_fw.path.name, "vive_tracker_ver3_application_v1592875850.fw")
            self.assertEqual(sel.ice40_fw.path.name, "vive_tracker_ver3_fpga.fw")

    def test_steamvr_manifest_files_take_priority_over_cached_dumps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svr = Path(td) / "SteamVR"
            idx_dir = svr / "drivers/indexcontroller/resources/firmware"
            idx_dir.mkdir(parents=True)
            cache_dir = Path(td) / "stock-firmware/index_controller"
            cache_dir.mkdir(parents=True)

            (idx_dir / "knuckles_app.fw").write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"SteamVR index"), timestamp_epoch=1697000000)
            )
            (idx_dir / "knuckles_ice40.fw").write_bytes(make_fake_ice40_fw("iCE40HX8K-BG121", aurora_design=0))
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
            (cache_dir / "index_controller_application_v1693638519.fw").write_bytes(
                pack_application_fw(make_fake_samg55_app_bin(b"Dump index"), timestamp_epoch=1693638519)
            )
            (cache_dir / "index_controller_fpga.fw").write_bytes(
                make_fake_ice40_fw("iCE40HX8K-BG121", aurora_design=0)
            )

            sel = discover_stock_firmware(
                "index_controller",
                steamvr_dir=svr,
                extra_dirs=(Path(td) / "stock-firmware",),
            )
            self.assertTrue(sel.is_complete)
            self.assertEqual(sel.source, "auto_steamvr")
            assert sel.app_fw and sel.app_fw.path
            self.assertEqual(sel.app_fw.path.name, "knuckles_app.fw")

    def test_sync_rejects_sha256_mismatch_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td) / "stock-firmware"
            with patch(
                "borealis_swapper.core.github_sync.urllib.request.urlopen",
                side_effect=lambda req, timeout=60: _FakeHttpResponse(b"tampered payload"),
            ):
                with self.assertRaises(SyncError) as ctx:
                    sync_stock_firmware_dump("vive_tracker_ver3", cache_dir)
                self.assertIn("SHA-256", str(ctx.exception))
            self.assertEqual(list(cache_dir.rglob("*.fw")), [])
            self.assertEqual(list(cache_dir.rglob("*.part")), [])

    def test_sync_rejects_borealis_or_wrong_fpga_part_even_if_hash_matches(self) -> None:
        good_app = pack_application_fw(make_fake_samg55_app_bin(b"Stock tracker3"))
        wrong_part_ice = make_fake_ice40_fw("iCE40HX8K-BG121", aurora_design=0)  # Index part for Tracker 3!
        bad_spec = StockDumpBoardSpec(
            board_type="vive_tracker_ver3",
            source_label="bad@test",
            commit_sha="1" * 40,
            app=StockDumpFileSpec("vive_tracker_ver3_app.fw", "a.fw", _sha256(good_app)),
            ice40=StockDumpFileSpec("vive_tracker_ver3_fpga.fw", "b.fw", _sha256(wrong_part_ice)),
        )
        url_map = {
            **{u: good_app for u in bad_spec.app.urls},
            **{u: wrong_part_ice for u in bad_spec.ice40.urls},
        }
        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td) / "stock-firmware"
            with (
                patch.dict("borealis_swapper.core.github_sync.STOCK_DUMP_SPECS", {"vive_tracker_ver3": bad_spec}),
                patch(
                    "borealis_swapper.core.github_sync.urllib.request.urlopen",
                    side_effect=lambda req, timeout=60: _FakeHttpResponse(url_map[req.full_url]),
                ),
            ):
                with self.assertRaises(SyncError) as ctx:
                    sync_stock_firmware_dump("vive_tracker_ver3", cache_dir)
                self.assertIn("FPGA 패키지 불일치", str(ctx.exception))
            # Bad FPGA file must be deleted on validation failure
            self.assertFalse((cache_dir / "vive_tracker_ver3/vive_tracker_ver3_fpga.fw").exists())

    def test_sync_rejects_unsupported_board(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(SyncError):
                sync_stock_firmware_dump("tl448k6d", Path(td))


if __name__ == "__main__":
    unittest.main()
