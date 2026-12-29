"""Tests for pinned stock firmware dump download, verification, caching, and priority."""

from __future__ import annotations

import hashlib
import io
import json
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from borealis_swapper.config import (
    APP_NAME,
    STOCK_DUMP_SPECS,
    AppPaths,
    StockDumpBoardSpec,
    StockDumpFileSpec,
)
from borealis_swapper.core.device_db import POC_PROFILES
from borealis_swapper.core.fw_format import pack_application_fw
from borealis_swapper.core.github_sync import (
    AuroraReleaseInfo,
    SyncError,
    sync_aurora_fpga,
    sync_stock_firmware_dump,
)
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
    def test_stock_dump_specs_cover_remote_dump_poc_boards_with_pinned_digests(self) -> None:
        hex40 = re.compile(r"^[0-9a-f]{40}$")
        hex64 = re.compile(r"^[0-9a-f]{64}$")
        for profile in POC_PROFILES:
            if not profile.has_remote_stock_dump:
                self.assertNotIn(profile.board_type, STOCK_DUMP_SPECS)
                continue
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

        # P0-1 regression: default `AppPaths(.../BorealisSwapper).stock_cache_dir` MUST NOT be rejected
        # just because the ancestor app directory contains "Borealis"!
        with tempfile.TemporaryDirectory() as td:
            paths = AppPaths(root=Path(td) / "Local" / APP_NAME)
            paths.ensure_dirs()
            with (
                patch.dict("borealis_swapper.core.github_sync.STOCK_DUMP_SPECS", {"vive_tracker_ver3": fake_spec}),
                patch("borealis_swapper.core.github_sync.urllib.request.urlopen", side_effect=fake_urlopen),
            ):
                sync_stock_firmware_dump("vive_tracker_ver3", paths.stock_cache_dir)
            sel_prod = discover_stock_firmware(
                "vive_tracker_ver3",
                steamvr_dir=None,
                extra_dirs=(paths.stock_cache_dir,),
            )
            self.assertTrue(sel_prod.is_complete)
            self.assertEqual(sel_prod.source, "auto_cache")
            assert sel_prod.app_fw and sel_prod.app_fw.path and sel_prod.ice40_fw and sel_prod.ice40_fw.path
            self.assertEqual(sel_prod.app_fw.path.name, "vive_tracker_ver3_application_v1592875850.fw")
            self.assertEqual(sel_prod.ice40_fw.path.name, "vive_tracker_ver3_fpga.fw")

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

    def test_sync_rejects_unsupported_board_and_guides_vive_tracker_2_to_steamvr(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(SyncError):
                sync_stock_firmware_dump("tl448k6d", Path(td))
            with self.assertRaisesRegex(SyncError, "로컬 SteamVR"):
                sync_stock_firmware_dump("vive_tracker", Path(td))

    def test_sync_aurora_fpga_normalizes_extensionless_vive2_and_blocks_patched_vive2(self) -> None:
        def _build_zip(v3_bytes: bytes, idx_bytes: bytes, v2_bytes: bytes, v2_name: str = "aurora-vive2") -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("aurora-vive3.fw", v3_bytes)
                zf.writestr("aurora-index.fw", idx_bytes)
                zf.writestr(v2_name, v2_bytes)
            return buf.getvalue()

        good_v3 = make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=2)
        good_idx = make_fake_ice40_fw("iCE40HX8K-BG121", aurora_design=2)
        good_v2 = make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0)

        # 1) Valid Nyabsi/Aurora 1.0.0 zip with `ice40cm_hdk_20181219v2_26.fw` matching whitelist!
        zip_v1 = _build_zip(good_v3, good_idx, good_v2, v2_name="ice40cm_hdk_20181219v2_26.fw")
        rel_v1 = AuroraReleaseInfo(
            tag_name="1.0.0",
            asset_name="aurora-1.0.0.zip",
            download_url="https://github.com/Nyabsi/Aurora/releases/download/1.0.0/aurora-1.0.0.zip",
            expected_sha256=_sha256(zip_v1),
            published_at="2026-12-29T07:39:44Z",
            html_url="https://github.com/Nyabsi/Aurora/releases/tag/1.0.0",
        )
        with tempfile.TemporaryDirectory() as td:
            with (
                patch("borealis_swapper.core.github_sync.fetch_latest_aurora_release", return_value=rel_v1),
                patch(
                    "borealis_swapper.core.github_sync.VIVE_TRACKER_2_SLEEP_FPGA_SHA256",
                    _sha256(good_v2),
                ),
                patch(
                    "borealis_swapper.core.github_sync.urllib.request.urlopen",
                    side_effect=lambda req, timeout=60: _FakeHttpResponse(zip_v1),
                ),
            ):
                res_v1 = sync_aurora_fpga(Path(td) / "aurora")
            self.assertIn("vive_tracker", res_v1.fpga_files)
            v2_v1_info = res_v1.fpga_files["vive_tracker"]
            self.assertTrue(v2_v1_info.is_valid)
            self.assertFalse(v2_v1_info.is_aurora)
            self.assertEqual(v2_v1_info.aurora_design, 0)
            assert v2_v1_info.path is not None
            self.assertEqual(v2_v1_info.path.name, "ice40cm_hdk_20181219v2_26.fw")
            self.assertTrue(v2_v1_info.path.is_file())

        # 1a) Renamed unpatched CB132 v2.26 file matching pinned SHA-256 also resolves & normalizes!
        zip_renamed = _build_zip(good_v3, good_idx, good_v2, v2_name="cb132_renamed_v226.fw")
        rel_renamed = AuroraReleaseInfo(
            tag_name="1.0.1",
            asset_name="aurora-1.0.1.zip",
            download_url="https://github.com/Nyabsi/Aurora/releases/download/1.0.1/aurora-1.0.1.zip",
            expected_sha256=_sha256(zip_renamed),
            published_at="2026-12-30T00:00:00Z",
            html_url="https://github.com/Nyabsi/Aurora/releases/tag/1.0.1",
        )
        with tempfile.TemporaryDirectory() as td:
            with (
                patch("borealis_swapper.core.github_sync.fetch_latest_aurora_release", return_value=rel_renamed),
                patch(
                    "borealis_swapper.core.github_sync.VIVE_TRACKER_2_SLEEP_FPGA_SHA256",
                    _sha256(good_v2),
                ),
                patch(
                    "borealis_swapper.core.github_sync.urllib.request.urlopen",
                    side_effect=lambda req, timeout=60: _FakeHttpResponse(zip_renamed),
                ),
            ):
                res_ren = sync_aurora_fpga(Path(td) / "aurora")
            assert res_ren.fpga_files["vive_tracker"].path is not None
            self.assertEqual(res_ren.fpga_files["vive_tracker"].path.name, "ice40cm_hdk_20181219v2_26.fw")

        # 1b) Legacy zip with extensionless `aurora-vive2` matching whitelist -> normalized to `.fw`!
        zip_ok = _build_zip(good_v3, good_idx, good_v2, v2_name="aurora-vive2")
        rel_ok = AuroraReleaseInfo(
            tag_name="v0.0.1-fpga",
            asset_name="Aurora-FPGA-firmware.zip",
            download_url="https://github.com/Nyabsi/Aurora/releases/download/v0.0.1-fpga/Aurora-FPGA-firmware.zip",
            expected_sha256=_sha256(zip_ok),
            published_at="2026-12-20T00:00:00Z",
            html_url="https://github.com/Nyabsi/Aurora/releases/tag/v0.0.1-fpga",
        )
        with tempfile.TemporaryDirectory() as td:
            with (
                patch("borealis_swapper.core.github_sync.fetch_latest_aurora_release", return_value=rel_ok),
                patch(
                    "borealis_swapper.core.github_sync.VIVE_TRACKER_2_SLEEP_FPGA_SHA256",
                    _sha256(good_v2),
                ),
                patch(
                    "borealis_swapper.core.github_sync.urllib.request.urlopen",
                    side_effect=lambda req, timeout=60: _FakeHttpResponse(zip_ok),
                ),
            ):
                res = sync_aurora_fpga(Path(td) / "aurora")
            self.assertIn("vive_tracker", res.fpga_files)
            v2_info = res.fpga_files["vive_tracker"]
            self.assertTrue(v2_info.is_valid)
            self.assertFalse(v2_info.is_aurora)
            self.assertEqual(v2_info.aurora_design, 0)
            assert v2_info.path is not None
            self.assertEqual(v2_info.path.name, "ice40cm_hdk_20181219v2_26.fw")
            self.assertTrue(v2_info.path.is_file())

            # P1-2 regression: re-syncing the same tag with updated `aurora-vive2` MUST overwrite stale normalized `.fw`!
            import struct
            import zlib
            from borealis_swapper.core.fw_format import FOOTER_STRUCT, FW_MAGIC, TARGET_ICE40, crc32_u32

            raw_v2_alt = (
                b"\xff\x00Lattice\x00iCEcube2 2017.08.27940\x00Part: iCE40HX8K-CB132\x00"
                b"Date: Dec 20 2018\x00\x00\xff\x7e\xaa\x99\x7e" + b"\x33" * 512
            )
            pl_alt = zlib.compress(raw_v2_alt, 9)
            f0_alt = FOOTER_STRUCT.pack(
                FW_MAGIC, TARGET_ICE40, len(pl_alt), crc32_u32(pl_alt), 1, b"2026-12-20 00:00:00", b"stock", 0
            )
            good_v2_updated = pl_alt + f0_alt[:52] + struct.pack("<I", crc32_u32(f0_alt))
            zip_updated = _build_zip(good_v3, good_idx, good_v2_updated, v2_name="aurora-vive2")
            rel_updated = AuroraReleaseInfo(
                tag_name="v0.0.1-fpga",
                asset_name="Aurora-FPGA-firmware.zip",
                download_url="https://github.com/Nyabsi/Borealis/releases/download/v0.0.1-fpga/Aurora-FPGA-firmware.zip",
                expected_sha256=_sha256(zip_updated),
                published_at="2026-12-21T00:00:00Z",
                html_url="https://github.com/Nyabsi/Borealis/releases/tag/v0.0.1-fpga",
            )
            with (
                patch("borealis_swapper.core.github_sync.fetch_latest_aurora_release", return_value=rel_updated),
                patch(
                    "borealis_swapper.core.github_sync.VIVE_TRACKER_2_SLEEP_FPGA_SHA256",
                    _sha256(good_v2_updated),
                ),
                patch(
                    "borealis_swapper.core.github_sync.urllib.request.urlopen",
                    side_effect=lambda req, timeout=60: _FakeHttpResponse(zip_updated),
                ),
            ):
                res_upd = sync_aurora_fpga(Path(td) / "aurora")
            self.assertEqual(res_upd.fpga_files["vive_tracker"].file_sha256, _sha256(good_v2_updated))

        # 1b) Unwhitelisted unpatched CB132 bitstream (e.g. Index HMD corelv) MUST be rejected!
        with tempfile.TemporaryDirectory() as td:
            with (
                patch("borealis_swapper.core.github_sync.fetch_latest_aurora_release", return_value=rel_ok),
                patch(
                    "borealis_swapper.core.github_sync.urllib.request.urlopen",
                    side_effect=lambda req, timeout=60: _FakeHttpResponse(zip_ok),
                ),
            ):
                with self.assertRaisesRegex(SyncError, "화이트리스트"):
                    sync_aurora_fpga(Path(td) / "aurora")

        # 2) Tampered `aurora-vive2` containing BRLS design=2 MUST be rejected!
        zip_patched_v2 = _build_zip(good_v3, good_idx, good_v3, v2_name="aurora-vive2")
        rel_bad = AuroraReleaseInfo(
            tag_name="v0.0.1-bad",
            asset_name="Aurora-FPGA-firmware.zip",
            download_url="https://github.com/Nyabsi/Borealis/releases/download/v0.0.1-bad/Aurora-FPGA-firmware.zip",
            expected_sha256=_sha256(zip_patched_v2),
            published_at="2026-12-20T00:00:00Z",
            html_url="https://github.com/Nyabsi/Borealis/releases/tag/v0.0.1-bad",
        )
        with tempfile.TemporaryDirectory() as td:
            with (
                patch("borealis_swapper.core.github_sync.fetch_latest_aurora_release", return_value=rel_bad),
                patch(
                    "borealis_swapper.core.github_sync.urllib.request.urlopen",
                    side_effect=lambda req, timeout=60: _FakeHttpResponse(zip_patched_v2),
                ),
            ):
                with self.assertRaisesRegex(SyncError, "BRLS 패치 FPGA"):
                    sync_aurora_fpga(Path(td) / "aurora")

        # 3) Known pre-v2.24 non-sleeping v2.19 FPGA stuffed into `aurora-vive2` MUST be rejected!
        with tempfile.TemporaryDirectory() as td:
            with (
                patch("borealis_swapper.core.github_sync.fetch_latest_aurora_release", return_value=rel_ok),
                patch(
                    "borealis_swapper.core.github_sync.VIVE_TRACKER_2_STOCK_V219_FPGA_SHA256",
                    _sha256(good_v2),
                ),
                patch(
                    "borealis_swapper.core.github_sync.urllib.request.urlopen",
                    side_effect=lambda req, timeout=60: _FakeHttpResponse(zip_ok),
                ),
            ):
                with self.assertRaisesRegex(SyncError, "v2.19"):
                    sync_aurora_fpga(Path(td) / "aurora")

    def test_sync_aurora_fpga_isolates_per_board_validation_failures_and_cleans_bad_files(self) -> None:
        buf = io.BytesIO()
        good_v3 = make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=2)
        good_idx = make_fake_ice40_fw("iCE40HX8K-BG121", aurora_design=2)
        unwhitelisted_v2 = make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0)
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("aurora-vive3.fw", good_v3)
            zf.writestr("aurora-index.fw", good_idx)
            zf.writestr("aurora-vive2", unwhitelisted_v2)
        zip_bytes = buf.getvalue()
        rel = AuroraReleaseInfo(
            tag_name="v0.0.2-fpga",
            asset_name="Aurora-FPGA-firmware.zip",
            download_url="https://github.com/Nyabsi/Borealis/releases/download/v0.0.2-fpga/Aurora-FPGA-firmware.zip",
            expected_sha256=_sha256(zip_bytes),
            published_at="2026-12-27T00:00:00Z",
            html_url="https://github.com/Nyabsi/Borealis/releases/tag/v0.0.2-fpga",
        )

        with tempfile.TemporaryDirectory() as td:
            aurora_root = Path(td) / "aurora"
            stale_dir = aurora_root / "v0.0.2-fpga"
            stale_dir.mkdir(parents=True)
            stale_norm = stale_dir / "aurora-vive2.fw"
            stale_norm.write_bytes(b"stale file")
            stale_hdk = stale_dir / "ice40cm_hdk_20181219v2_26.fw"
            stale_hdk.write_bytes(b"stale hdk")

            with (
                patch("borealis_swapper.core.github_sync.fetch_latest_aurora_release", return_value=rel),
                patch(
                    "borealis_swapper.core.github_sync.urllib.request.urlopen",
                    side_effect=lambda req, timeout=60: _FakeHttpResponse(zip_bytes),
                ),
            ):
                # 1) Single-board sync for unaffected `vive_tracker_ver3` succeeds & isolates `vive_tracker`!
                res_v3 = sync_aurora_fpga(aurora_root, required_boards=("vive_tracker_ver3",))
                self.assertIn("vive_tracker_ver3", res_v3.fpga_files)
                self.assertIn("index_controller", res_v3.fpga_files)
                self.assertNotIn("vive_tracker", res_v3.fpga_files)
                self.assertIn("vive_tracker", res_v3.board_errors)
                self.assertIn("화이트리스트", res_v3.board_errors["vive_tracker"])
                # Rejected & stale normalized files for `vive_tracker` MUST be deleted from disk!
                self.assertFalse(stale_norm.exists())
                self.assertFalse(stale_hdk.exists())
                self.assertFalse((stale_dir / "aurora-vive2").exists())

                # 2) Requiring the failing board (`vive_tracker`) still fails CLOSED!
                with self.assertRaisesRegex(SyncError, "화이트리스트"):
                    sync_aurora_fpga(aurora_root, required_boards=("vive_tracker",))

                # 3) Multi-board partial sync succeeds for valid boards while recording board_errors
                res_partial = sync_aurora_fpga(aurora_root, allow_partial=True)
                self.assertEqual(set(res_partial.fpga_files.keys()), {"vive_tracker_ver3", "index_controller"})
                self.assertIn("vive_tracker", res_partial.board_errors)

                # 4) Even with allow_partial=True, if ALL requested boards fail -> fails CLOSED!
                with self.assertRaisesRegex(SyncError, "화이트리스트"):
                    sync_aurora_fpga(aurora_root, required_boards=("vive_tracker",), allow_partial=True)


if __name__ == "__main__":
    unittest.main()
