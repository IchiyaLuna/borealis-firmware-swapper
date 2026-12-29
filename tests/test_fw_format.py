"""Tests for Watchman `.fw` format parsing, CRC verification, BRLS Aurora tags, and packing."""

from __future__ import annotations

import os
import struct
import unittest
import zlib
from pathlib import Path

from borealis_swapper.core.fw_format import (
    BRLS_TAG,
    FOOTER_STRUCT,
    FW_MAGIC,
    TARGET_APPLICATION,
    TARGET_ICE40,
    crc32_u32,
    inspect_fw_bytes,
    inspect_fw_file,
    pack_application_fw,
)

_AURORA_DIR_ENV = os.environ.get("BOREALIS_TEST_AURORA_DIR")
AURORA_FIXTURE_DIR = Path(_AURORA_DIR_ENV) if _AURORA_DIR_ENV else None


def make_fake_samg55_app_bin(
    marker: bytes = b"Watchman v3 borealis test",
    size: int = 2048,
    sp: int = 0x20027C00,
    reset: int = 0x00412109,
    fault: int = 0x00412121,
) -> bytes:
    """Build a synthetic binary with a valid ATSAMG55 Watchman v3 Cortex-M4 vector table."""
    vec_table = bytearray(264)
    struct.pack_into("<7I", vec_table, 0, sp, reset, fault, fault, fault, fault, fault)
    body = bytearray(max(0, size - len(vec_table)))
    body[: len(marker)] = marker
    return bytes(vec_table) + bytes(body)


def make_fake_ice40_fw(part: str = "iCE40HX8K-CB132", aurora_design: int = 0) -> bytes:
    raw = (
        b"\xff\x00Lattice\x00iCEcube2 2017.08.27940\x00"
        + f"Part: {part}\x00Date: Dec 19 2018 10:33:18".encode("ascii")
        + b"\x00\x00\xff\x7e\xaa\x99\x7e"
        + b"\x00" * 512
    )
    payload = zlib.compress(raw, 9)
    if aurora_design > 0:
        payload += BRLS_TAG + struct.pack("<HH", aurora_design, 0)
    tag = b"aurora" if aurora_design > 0 else b"stock"
    ftr0 = FOOTER_STRUCT.pack(
        FW_MAGIC,
        TARGET_ICE40,
        len(payload),
        crc32_u32(payload),
        1,
        b"2026-12-19 05:18:05",
        tag,
        0,
    )
    ftr = ftr0[:52] + struct.pack("<I", crc32_u32(ftr0))
    return payload + ftr


class TestFwFormat(unittest.TestCase):
    def test_pack_and_inspect_application_roundtrip(self) -> None:
        raw = make_fake_samg55_app_bin(b"Watchman v3 borealis test", size=2048)
        fw = pack_application_fw(raw, timestamp_epoch=1798175000)
        info = inspect_fw_bytes(fw)
        self.assertTrue(info.is_valid, info.validation_errors)
        self.assertTrue(info.vector_table_valid)
        self.assertTrue(info.is_borealis_app)
        self.assertEqual(info.target, TARGET_APPLICATION)
        self.assertEqual(info.raw_size, len(raw))
        self.assertEqual(info.raw_crc32, crc32_u32(raw))
        self.assertEqual(info.aurora_design, 0)
        self.assertFalse(info.is_aurora)

    def test_corrupted_payload_detected(self) -> None:
        raw = make_fake_samg55_app_bin(b"Valve stock test", size=2048)
        fw = bytearray(pack_application_fw(raw, timestamp_epoch=1798175000))
        fw[10] ^= 0xFF
        info = inspect_fw_bytes(bytes(fw))
        self.assertFalse(info.is_valid)
        self.assertTrue(any("CRC" in e for e in info.validation_errors))

    def test_synthetic_ice40_stock_and_aurora(self) -> None:
        stock = inspect_fw_bytes(make_fake_ice40_fw("iCE40HX8K-CB132", aurora_design=0))
        self.assertTrue(stock.is_valid)
        self.assertFalse(stock.is_aurora)
        self.assertEqual(stock.aurora_design, 0)
        self.assertIsNotNone(stock.ice40_header)
        assert stock.ice40_header is not None
        self.assertEqual(stock.ice40_header.part, "iCE40HX8K-CB132")

        aurora = inspect_fw_bytes(make_fake_ice40_fw("iCE40HX8K-BG121", aurora_design=2))
        self.assertTrue(aurora.is_valid)
        self.assertTrue(aurora.is_aurora)
        self.assertEqual(aurora.aurora_design, 2)
        assert aurora.ice40_header is not None
        self.assertEqual(aurora.ice40_header.part, "iCE40HX8K-BG121")

    def test_real_aurora_release_files_if_present(self) -> None:
        if AURORA_FIXTURE_DIR is None:
            self.skipTest("BOREALIS_TEST_AURORA_DIR is not set")
        v3 = AURORA_FIXTURE_DIR / "aurora-vive3.fw"
        idx = AURORA_FIXTURE_DIR / "aurora-index.fw"
        v2 = AURORA_FIXTURE_DIR / "ice40cm_hdk_20181219v2_26.fw"
        if not v2.is_file():
            v2 = AURORA_FIXTURE_DIR / "aurora-vive2"
        if not v3.is_file():
            self.skipTest("Aurora release fixture files not present")

        info_v3 = inspect_fw_file(v3)
        self.assertTrue(info_v3.is_valid, info_v3.validation_errors)
        self.assertTrue(info_v3.is_aurora)
        self.assertEqual(info_v3.aurora_design, 2)
        assert info_v3.ice40_header is not None
        self.assertEqual(info_v3.ice40_header.part, "iCE40HX8K-CB132")

        info_idx = inspect_fw_file(idx)
        self.assertTrue(info_idx.is_valid, info_idx.validation_errors)
        self.assertTrue(info_idx.is_aurora)
        self.assertEqual(info_idx.aurora_design, 2)
        assert info_idx.ice40_header is not None
        self.assertEqual(info_idx.ice40_header.part, "iCE40HX8K-BG121")

        info_v2 = inspect_fw_file(v2)
        self.assertTrue(info_v2.is_valid, info_v2.validation_errors)
        self.assertFalse(info_v2.is_aurora)
        self.assertEqual(info_v2.aurora_design, 0)


if __name__ == "__main__":
    unittest.main()
