"""Tests for Watchman HID report/console parsers and StateStore CRC-32 verdict resolution."""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
import zlib
from pathlib import Path
from unittest import mock

from borealis_swapper.core.device_db import classify_hwid
from borealis_swapper.core.state_store import StateStore
from borealis_swapper.core.watchman_hid import (
    R_COMMAND,
    R_CONF_PIECE,
    R_CONF_START,
    R_TEXT,
    R_VERSION,
    DeviceSnapshot,
    WatchmanCancelledError,
    WatchmanClient,
    WatchmanHidError,
    _HidapiTransport,
    classify_radio_version,
    parse_aurora_design_from_log,
    parse_battery_console,
    parse_beam_schedule,
    parse_console_info,
    parse_flash_info,
    parse_radio_version_from_log,
    parse_stored_config_metadata,
    parse_version_report,
)

SAMPLE_INFO_BOREALIS = """\
S/N: LHR-AABBCCDD
HWID: 0x84020109 (Tracker)
App ver: 0x6b2c1000 1798049792 / 2026-12-25 01:02:20 git: borealis
Radio ver: 0x5c1a2b3c 1545218876
FPGA ver: 0x21a 538
"""

SAMPLE_FLASH_INFO = """\
--- 6 code regions ---
0x00412000 - 0x0042f000 118784   bytes RO code + data
[   bootloader ]: 0x00400000 - 0x00411fff (     0 of  73728 bytes used) CRC: 0x00000000 v1
[  ice40_image ]: 0x00444000 - 0x00457fff ( 78331 of  81920 bytes used) CRC: 0xDEADBEEF v1
[  application ]: 0x00412000 - 0x00443fff (123456 of 204800 bytes used) CRC: 0x12345678 v1
"""

SAMPLE_BEAMS = """\
SS-beams: on, running, still, clock good
SS-beams: 4 sweeps followed, 2.9 of 20 sensors awake
SS-beams: 1200 orders, 0 refused, 1 surprises
"""

SAMPLE_BATTERY = """\
battery:
\tdetected:           yes
\tstate of charge:    84 %
\tvoltage:            4012 mV
\taverage current:    -92 mA
charger:
\tstate:              not charging
"""


class TestWatchmanParsersAndVerdict(unittest.TestCase):
    def test_version_report_parse(self) -> None:
        buf = bytearray(64)
        buf[0] = 0x05
        struct.pack_into("<I", buf, 1, 1798049792)
        struct.pack_into("<I", buf, 41, 0x84020109)
        struct.pack_into("<H", buf, 49, 538)
        buf[51] = 0x01
        buf[52] = 0x02
        vr = parse_version_report(bytes(buf))
        self.assertEqual(vr.fw_timestamp, 1798049792)
        self.assertEqual(vr.hwid, 0x84020109)
        self.assertEqual(vr.fpga_version, 538)

    def test_console_and_flash_parsers(self) -> None:
        ci = parse_console_info(SAMPLE_INFO_BOREALIS)
        self.assertTrue(ci.is_borealis)
        self.assertEqual(ci.serial, "LHR-AABBCCDD")
        self.assertEqual(ci.hwid, 0x84020109)
        self.assertEqual(ci.fpga_version, 538)

        regs = parse_flash_info(SAMPLE_FLASH_INFO)
        self.assertIn("application", regs)
        self.assertIn("ice40_image", regs)
        self.assertEqual(regs["application"].crc32, 0x12345678)
        self.assertEqual(regs["ice40_image"].used_bytes, 78331)

        design = parse_aurora_design_from_log("FPGA: Borealis design 2\nFPGA: ice40 compressed image\n")
        self.assertEqual(design, 2)

        bs = parse_beam_schedule(SAMPLE_BEAMS)
        assert bs is not None
        self.assertEqual(bs.mode, "on")
        self.assertTrue(bs.fpga_can_sleep)
        self.assertAlmostEqual(bs.awake_sensors or 0.0, 2.9)

        bat = parse_battery_console(SAMPLE_BATTERY)
        assert bat is not None
        self.assertEqual(bat.percent, 84)
        self.assertEqual(bat.voltage_mv, 4012)
        self.assertEqual(bat.average_ma, -92)

    def test_verdict_matches_build_commit_crc32(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td) / "state.json")
            store.record_build(
                board_type="vive_tracker_ver3",
                commit_sha="e512bd05a46f8afe37b7b5abf053f6bde6e31f8d",
                build_epoch=1798049792,
                fw_path=Path(td) / "firmware.fw",
                bin_path=Path(td) / "firmware.bin",
                app_raw_size=123456,
                app_raw_crc32=0x12345678,
                fw_sha256="ab" * 32,
            )
            buf = bytearray(64)
            buf[0] = 0x05
            struct.pack_into("<I", buf, 1, 1798049792)
            struct.pack_into("<I", buf, 41, 0x84020109)
            snap = DeviceSnapshot(
                serial="LHR-AABBCCDD",
                usb_path="mock",
                version_report=parse_version_report(bytes(buf)),
                identity=classify_hwid(0x84020109),
                console_info=parse_console_info(SAMPLE_INFO_BOREALIS),
                flash_regions=parse_flash_info(SAMPLE_FLASH_INFO),
                aurora_design_log=2,
                beam_status=parse_beam_schedule(SAMPLE_BEAMS),
                battery=parse_battery_console(SAMPLE_BATTERY),
            )
            verdict = store.resolve_installed_status(snap)
            self.assertEqual(verdict.mode, "borealis_aurora")
            self.assertTrue(verdict.power_saving_active)
            self.assertIn("e512bd0", verdict.app_label)
            self.assertIn("0x12345678", verdict.app_hash_match)
            self.assertEqual(verdict.radio_kind, "stock")
            self.assertIn("[Radio: 순정]", verdict.summary)

    def test_radio_classification_doorman_stock_unknown_and_log_fallback(self) -> None:
        # Doorman Watchman v3 / nRF52 (0x6Axxxxxx)
        dm_wm3 = classify_radio_version(0x6A00003F)
        self.assertTrue(dm_wm3.is_doorman)
        self.assertFalse(dm_wm3.is_stock)
        self.assertEqual(dm_wm3.family, "wm3_nrf52")
        self.assertEqual(dm_wm3.short_tag, "Doorman")
        self.assertIn("0x6A00003F", dm_wm3.label)
        self.assertIn("유지됨", dm_wm3.detail)

        # Doorman Neo / nRF51 (0x0Axxxxxx)
        dm_neo = classify_radio_version(0x0A00002E)
        self.assertTrue(dm_neo.is_doorman)
        self.assertEqual(dm_neo.family, "neo_nrf51")

        # Stock Valve Index / Vive Tracker 3.0 (1562882729 = 0x5D27B2A9, 2019-07-11 UTC)
        st_idx = classify_radio_version(1562882729)
        self.assertTrue(st_idx.is_stock)
        self.assertFalse(st_idx.is_doorman)
        self.assertEqual(st_idx.short_tag, "순정")
        self.assertIn("2019-07-11", st_idx.build_date_utc or "")
        self.assertIn("0x5D27B2A9", st_idx.detail)

        # Stock Tundra / Shiftall (1632527453 = 0x614DC8AD, 2021-09-24 UTC)
        st_tundra = classify_radio_version(1632527453)
        self.assertTrue(st_tundra.is_stock)
        self.assertIn("2021-09-24", st_tundra.build_date_utc or "")

        # Missing / zero radio version
        for missing in (None, 0):
            unk = classify_radio_version(missing)
            self.assertEqual(unk.kind, "unknown")
            self.assertIsNone(unk.version)
            self.assertEqual(unk.short_tag, "미확인")

        # Non-timestamp custom radio version
        custom = classify_radio_version(0x12345678)
        self.assertEqual(custom.kind, "custom_or_unknown")
        self.assertEqual(custom.short_tag, "기타")

        # Console info parser supports both hex and decimal radio versions
        ci_doorman = parse_console_info(
            "S/N: LHR-11223344\nHWID: 0x110f0009 (Index Controller)\n"
            "App ver: 0x6b2c1000 1798049792 / 2026-12-25 01:02:20 git: borealis\n"
            "Radio ver: 0x6a00003f 1778384959\nFPGA ver: 0x21a 538\n"
        )
        self.assertEqual(ci_doorman.radio_version, 0x6A00003F)
        ci_dec = parse_console_info("Radio ver: 1562882729\n")
        self.assertEqual(ci_dec.radio_version, 1562882729)

        # Boot log fallback parser (legacy `[radio] version:` and PR #13 `RF: 0x...`)
        self.assertEqual(
            parse_radio_version_from_log("[radio] version: 0\n[radio] version: 1778384959\n"),
            0x6A00003F,
        )
        self.assertEqual(
            parse_radio_version_from_log("[radio] version: 0x6a000012\n"),
            0x6A000012,
        )
        self.assertIsNone(parse_radio_version_from_log("[radio] version: 0\n"))
        # PR #13 (`67dddca`) Index/HTC format: `RF: 0x%x`
        self.assertEqual(
            parse_radio_version_from_log("RF: 0x6a00003f\nRF: pair\nRF: timeout\n"),
            0x6A00003F,
        )
        self.assertEqual(
            parse_radio_version_from_log("[12:34] RF: 0x5d27b2a9\n"),
            0x5D27B2A9,
        )
        self.assertIsNone(
            parse_radio_version_from_log(
                "RF: 0x0\nRF: Enter DTM failed: 0x12\nRF: bad ID 0x1 2 3\nBARF: 0x1234\nRF: 0x6a00003fextra\n"
            )
        )
        # Mixed persistent ring buffer across upgrade picks the latest non-zero entry
        self.assertEqual(
            parse_radio_version_from_log("[radio] version: 1562882729\nRF: 0x6a00003f\n"),
            0x6A00003F,
        )

        # Snapshot falls back to boot log when console Radio ver is 0/missing, and verdict reflects Doorman
        buf = bytearray(64)
        buf[0] = 0x05
        struct.pack_into("<I", buf, 1, 1798049792)
        struct.pack_into("<I", buf, 41, 0x110F0009)
        snap = DeviceSnapshot(
            serial="LHR-11223344",
            usb_path="mock",
            version_report=parse_version_report(bytes(buf)),
            identity=classify_hwid(0x110F0009),
            console_info=parse_console_info("S/N: LHR-11223344\nRadio ver: 0x0 0\n"),
            flash_regions={},
            aurora_design_log=None,
            beam_status=None,
            battery=None,
            radio_version_log=0x6A00003F,
        )
        self.assertEqual(snap.effective_radio_version, 0x6A00003F)
        self.assertTrue(snap.radio_status.is_doorman)
        with tempfile.TemporaryDirectory() as td:
            verdict = StateStore(Path(td) / "state.json").resolve_installed_status(snap)
            self.assertEqual(verdict.radio_kind, "doorman")
            self.assertIn("Doorman", verdict.radio_label)
            self.assertIn("[Radio: Doorman]", verdict.summary)

        # Unknown radio omits bracket clutter from summary headline
        snap_no_radio = DeviceSnapshot(
            serial="LHR-11223344",
            usb_path="mock",
            version_report=parse_version_report(bytes(buf)),
            identity=classify_hwid(0x110F0009),
            console_info=parse_console_info("S/N: LHR-11223344\nRadio ver: 0x0 0\n"),
            flash_regions={},
            aurora_design_log=None,
            beam_status=None,
            battery=None,
            radio_version_log=None,
        )
        with tempfile.TemporaryDirectory() as td:
            verdict_unk = StateStore(Path(td) / "state.json").resolve_installed_status(snap_no_radio)
            self.assertEqual(verdict_unk.radio_kind, "unknown")
            self.assertNotIn("[Radio:", verdict_unk.summary)

    def test_watchman_client_open_serializes_concurrent_hid_access(self) -> None:
        active = 0
        max_concurrent = 0
        guard = threading.Lock()

        class _FakeTransport:
            def get_feature(self, report_id: int) -> bytes:
                return bytes([report_id]) + bytes(63)

            def set_feature(self, data: bytes) -> None:
                pass

            def close(self) -> None:
                nonlocal active
                with guard:
                    active -= 1

        def fake_open(_path: str) -> _FakeTransport:
            nonlocal active, max_concurrent
            with guard:
                active += 1
                max_concurrent = max(max_concurrent, active)
            return _FakeTransport()

        errors: list[Exception] = []

        def worker() -> None:
            try:
                with WatchmanClient.open("mock-path", "LHR-1") as cli:
                    time.sleep(0.04)
                    cli.close()  # Idempotent double-close must not fail
            except Exception as exc:
                errors.append(exc)

        with mock.patch("borealis_swapper.core.watchman_hid.open_hid_transport", side_effect=fake_open):
            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(max_concurrent, 1)
        self.assertEqual(active, 0)

        # Ensure failed open_hid_transport releases the lock cleanly
        with mock.patch(
            "borealis_swapper.core.watchman_hid.open_hid_transport",
            side_effect=OSError("open failed"),
        ):
            with self.assertRaises(OSError):
                WatchmanClient.open("mock-path", "LHR-1")
        with mock.patch("borealis_swapper.core.watchman_hid.open_hid_transport", side_effect=fake_open):
            with WatchmanClient.open("mock-path", "LHR-1"):
                pass

    def test_restart_uses_single_shot_not_80_retries(self) -> None:
        calls: list[bytes] = []

        class _FailingSetTransport:
            def get_feature(self, report_id: int) -> bytes:
                return bytes([report_id]) + bytes(63)

            def set_feature(self, data: bytes) -> None:
                calls.append(bytes(data))
                raise OSError("send_feature_report(0x16, 65B) failed: Win32 0x1F")

            def close(self) -> None:
                pass

        cli = WatchmanClient(_FailingSetTransport(), serial="LHR-1")
        with self.assertRaisesRegex(WatchmanHidError, "Win32 0x1F"):
            cli.restart(bootloader=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:2], bytes([R_COMMAND, 2]))

    def test_hidapi_transport_captures_hid_error_and_kind2_hid_exception(self) -> None:
        # kind == 1 (cython-hidapi `hid.device()`) with `error()` Win32 diagnostic
        class _FakeCythonDevice:
            def open_path(self, _p: bytes) -> None:
                pass

            def send_feature_report(self, _buf: list[int]) -> int:
                return -1

            def get_feature_report(self, _rid: int, _size: int) -> list[int]:
                return []

            def error(self) -> str:
                return "DeviceIoControl: (0x0000001F) A device attached to the system is not functioning."

            def close(self) -> None:
                pass

        fake_hid_v1 = types.SimpleNamespace(device=_FakeCythonDevice)
        with mock.patch.dict(sys.modules, {"hid": fake_hid_v1}):
            tr1 = _HidapiTransport("mock://p1")
            self.assertEqual(tr1.kind, 1)
            with self.assertRaisesRegex(OSError, "0x0000001F"):
                tr1.set_feature(bytes([R_COMMAND, 2, 0, 0]))
            with self.assertRaisesRegex(OSError, "0x0000001F"):
                tr1.get_feature(0x05)

        # kind == 2 (ctypes `hid.Device`) raising `HIDException` (not a subclass of OSError!)
        class _FakeHIDException(Exception):
            pass

        class _FakeCtypesDevice:
            def __init__(self, path: bytes) -> None:
                self.path = path

            def send_feature_report(self, _buf: bytes) -> int:
                raise _FakeHIDException("hid_send_feature_report failed: invalid parameter")

            def get_feature_report(self, _rid: int, _size: int) -> bytes:
                raise _FakeHIDException("hid_get_feature_report timeout")

            def close(self) -> None:
                pass

        fake_hid_v2 = types.SimpleNamespace(Device=_FakeCtypesDevice, HIDException=_FakeHIDException)
        with mock.patch.dict(sys.modules, {"hid": fake_hid_v2}):
            tr2 = _HidapiTransport("mock://p2")
            self.assertEqual(tr2.kind, 2)
            cli = WatchmanClient(tr2, serial="LHR-2")
            with self.assertRaisesRegex(WatchmanHidError, "invalid parameter"):
                cli.restart(bootloader=True)
            with self.assertRaisesRegex(WatchmanHidError, "timeout"):
                cli.get_report(0x05, tries=1, delay_s=0.0)

    def test_hidapi_transport_windows_65b_to_64b_fallback(self) -> None:
        sent_lengths: list[int] = []

        class _Win64OnlyDevice:
            def open_path(self, _p: bytes) -> None:
                pass

            def send_feature_report(self, buf: list[int]) -> int:
                sent_lengths.append(len(buf))
                if len(buf) == 65:
                    return -1
                return len(buf)

            def error(self) -> str:
                return "ERROR_INVALID_USER_BUFFER (0x000006F8)"

            def close(self) -> None:
                pass

        fake_hid = types.SimpleNamespace(device=_Win64OnlyDevice)
        with (
            mock.patch.dict(sys.modules, {"hid": fake_hid}),
            mock.patch("borealis_swapper.core.watchman_hid.os.name", "nt"),
        ):
            tr = _HidapiTransport("mock://win")
            # Normal report tries 65B -> falls back to 64B and caches 64B
            tr.set_feature(bytes([R_TEXT, 0, 1, ord("i")]))
            tr.set_feature(bytes([R_TEXT, 0, 1, ord("n")]))
            self.assertEqual(sent_lengths, [65, 64, 64])

            # Explicit sized call for R_COMMAND probes exact size requested
            sent_lengths.clear()
            with self.assertRaisesRegex(OSError, "0x000006F8"):
                tr.set_feature_sized(bytes([R_COMMAND, 2, 0, 0]), 65)
            tr.set_feature_sized(bytes([R_COMMAND, 2, 0, 0]), 64)
            self.assertEqual(sent_lengths, [65, 64])

    def test_read_stored_config_retries_full_stream_from_0x10_on_chunk_loss_and_zlib_error(self) -> None:
        payload = json.dumps({"device_serial_number": "LHR-RETRY1", "device_class": "generic_tracker"})
        compressed = zlib.compress(payload.encode("utf-8"), 9)
        start_calls = 0

        class _FlakyConfTransport:
            def __init__(self, fail_modes: list[str]) -> None:
                self.fail_modes = list(fail_modes)
                self.attempt = 0
                self.pos = 0

            def get_feature(self, report_id: int) -> bytes:
                nonlocal start_calls
                out = bytearray(64)
                out[0] = report_id
                if report_id == R_CONF_START:
                    start_calls += 1
                    self.attempt += 1
                    self.pos = 0
                    out[1] = (len(compressed) >> 8) & 0xFF
                    out[2] = len(compressed) & 0xFF
                    return bytes(out)
                if report_id == R_CONF_PIECE:
                    mode = self.fail_modes[self.attempt - 1] if self.attempt <= len(self.fail_modes) else "ok"
                    if mode == "drop_chunk" and self.pos > 0:
                        out[1] = 0  # Premature end of stream
                        return bytes(out)
                    rem = len(compressed) - self.pos
                    n = min(62, rem)
                    chunk = bytearray(compressed[self.pos : self.pos + n])
                    if mode == "corrupt_zlib" and self.pos == 0 and chunk:
                        chunk[0] ^= 0xFF
                    out[1] = n
                    out[2 : 2 + n] = chunk
                    self.pos += n
                    return bytes(out)
                raise OSError("unexpected report")

            def set_feature(self, _data: bytes) -> None:
                pass

            def close(self) -> None:
                pass

        # Attempt 1: premature chunk drop -> Attempt 2: corrupt zlib -> Attempt 3: succeeds!
        cli = WatchmanClient(_FlakyConfTransport(["drop_chunk", "corrupt_zlib", "ok"]), serial="LHR-RETRY1")
        got_comp, got_text = cli.read_stored_config(max_attempts=3, retry_delay_s=0.0)
        self.assertEqual(start_calls, 3)
        self.assertEqual(got_comp, compressed)
        self.assertEqual(got_text, payload)

        # Always failing -> raises after 3 attempts
        start_calls = 0
        cli_fail = WatchmanClient(
            _FlakyConfTransport(["corrupt_zlib", "corrupt_zlib", "corrupt_zlib"]),
            serial="LHR-RETRY2",
        )
        with self.assertRaisesRegex(WatchmanHidError, "3회 시도"):
            cli_fail.read_stored_config(max_attempts=3, retry_delay_s=0.0)
        self.assertEqual(start_calls, 3)

    def test_inspect_device_skips_console_for_hmd_and_unsupported_hwid(self) -> None:
        def _run_light_inspect(hwid: int, conf_dict: dict) -> tuple[DeviceSnapshot, list[int]]:
            compressed = zlib.compress(json.dumps(conf_dict).encode("utf-8"), 9)
            report_ids_seen: list[int] = []

            class _LightTransport:
                def __init__(self) -> None:
                    self.pos = 0

                def get_feature(self, report_id: int) -> bytes:
                    report_ids_seen.append(report_id)
                    out = bytearray(64)
                    out[0] = report_id
                    if report_id == R_VERSION:
                        struct.pack_into("<I", out, 1, 1700000000)
                        struct.pack_into("<I", out, 41, hwid)
                        struct.pack_into("<H", out, 49, 538)
                        return bytes(out)
                    if report_id == R_CONF_START:
                        self.pos = 0
                        out[1] = (len(compressed) >> 8) & 0xFF
                        out[2] = len(compressed) & 0xFF
                        return bytes(out)
                    if report_id == R_CONF_PIECE:
                        rem = len(compressed) - self.pos
                        n = min(62, rem)
                        out[1] = n
                        out[2 : 2 + n] = compressed[self.pos : self.pos + n]
                        self.pos += n
                        return bytes(out)
                    raise AssertionError(f"Console report 0x{report_id:02X} MUST NOT be sent!")

                def set_feature(self, data: bytes) -> None:
                    raise AssertionError(f"SET report 0x{data[0]:02X} MUST NOT be sent!")

                def close(self) -> None:
                    pass

            cli = WatchmanClient(_LightTransport(), serial="LHR-HMD001", usb_path="mock://hmd")
            return cli.inspect_device(), report_ids_seen

        # 1) Wired 28DE:2300 HMD (e.g. Bigscreen Beyond 2e) -> skips ALL console commands!
        snap_hmd, seen_hmd = _run_light_inspect(
            0x99000001,
            {
                "device_class": "hmd",
                "manufacturer": "Bigscreen",
                "model_number": "Beyond 2e",
                "device_serial_number": "LHR-BSB2E001",
            },
        )
        self.assertTrue(snap_hmd.is_hmd)
        self.assertFalse(snap_hmd.is_swappable)
        self.assertTrue(snap_hmd.console_skipped)
        self.assertEqual(snap_hmd.friendly_name, "Bigscreen Beyond 2e HMD")
        self.assertEqual(snap_hmd.serial, "LHR-BSB2E001")
        self.assertNotIn(R_TEXT, seen_hmd)

        # 2) Even if an HMD had a supported Tracker 3.0 HWID, device_class=="hmd" STILL locks & skips console!
        snap_spoof_hmd, seen_spoof = _run_light_inspect(
            0x84020109,
            {"device_class": "hmd", "manufacturer": "Pimax", "model_number": "Dream Air"},
        )
        self.assertTrue(snap_spoof_hmd.is_hmd)
        self.assertFalse(snap_spoof_hmd.is_swappable)
        self.assertTrue(snap_spoof_hmd.console_skipped)
        self.assertNotIn(R_TEXT, seen_spoof)

        # 3) Unsupported Watchman v3 HWID (e.g. Tundra Tracker 0xF1000009) -> skips console!
        snap_tundra, seen_tundra = _run_light_inspect(
            0xF1000009,
            {"device_class": "generic_tracker", "model_number": "Tundra Tracker"},
        )
        self.assertFalse(snap_tundra.is_hmd)
        self.assertFalse(snap_tundra.is_swappable)
        self.assertTrue(snap_tundra.console_skipped)
        self.assertNotIn(R_TEXT, seen_tundra)

        meta = parse_stored_config_metadata(json.dumps({"device_class": "hmd", "model_number": "Beyond"}))
        self.assertEqual(meta.device_class, "hmd")
        self.assertEqual(meta.model_number, "Beyond")

    def test_vive_tracker_2_state_machine_all_six_verdict_cases(self) -> None:
        """Verifies all 6 VIVE Tracker 2.0 (TS4231) App x FPGA combinations in StateStore."""
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td) / "state.json")
            store.record_build(
                board_type="vive_tracker",
                commit_sha="bcee7b0abc55285e70329fcc818c3b054cdb5446",
                build_epoch=1798272603,
                fw_path=Path(td) / "v2_borealis.fw",
                bin_path=Path(td) / "v2_borealis.bin",
                app_raw_size=187332,
                app_raw_crc32=0x6242CECB,
                fw_sha256="11" * 32,
            )

            def _make_v2_snap(
                *,
                is_borealis: bool,
                fpga_ver: int,
                aurora_design_log: int | None,
                fpga_can_sleep: bool | None,
            ) -> DeviceSnapshot:
                buf = bytearray(64)
                buf[0] = 0x05
                struct.pack_into("<I", buf, 1, 1798272603 if is_borealis else 1541806442)
                struct.pack_into("<I", buf, 41, 0x84020006)
                struct.pack_into("<H", buf, 49, fpga_ver)
                vr = parse_version_report(bytes(buf))
                app_crc = 0x6242CECB if is_borealis else 0x815357BB
                info_txt = (
                    f"S/N: LHR-V2TEST01\nHWID: 0x84020006 (Tracker)\n"
                    f"App ver: 0x1 1 / 2026 git: {'borealis' if is_borealis else 'c76f6726'}\n"
                    f"Radio ver: 0x6a00003f 1778384959\n"
                    f"FPGA ver: 0x{fpga_ver:x} {fpga_ver}\n"
                )
                flash_txt = (
                    f"[  ice40_image ]: 0x00444000 - 0x00457fff ( 77330 of  81920 bytes used) CRC: 0x434D357C v1\n"
                    f"[  application ]: 0x00412000 - 0x00443fff (187332 of 204800 bytes used) CRC: 0x{app_crc:08X} v1\n"
                )
                beam = None
                if is_borealis and fpga_can_sleep is not None:
                    beam_txt = (
                        "SS-beams: on, running, still, clock good\n"
                        + ("" if fpga_can_sleep else "SS-beams: the FPGA's design cannot put sensors to sleep\n")
                        + "SS-beams: 4 sweeps followed, 2.5 of 22 sensors awake\n"
                    )
                    beam = parse_beam_schedule(beam_txt)
                return DeviceSnapshot(
                    serial="LHR-V2TEST01",
                    usb_path="mock",
                    version_report=vr,
                    identity=classify_hwid(0x84020006),
                    console_info=parse_console_info(info_txt),
                    flash_regions=parse_flash_info(flash_txt),
                    aurora_design_log=aurora_design_log,
                    beam_status=beam,
                    battery=None,
                )

            # Case 1: Borealis + unpatched v2.26 (0x021A >= 0x0218) -> active sleep (`borealis_aurora`)
            v1 = store.resolve_installed_status(
                _make_v2_snap(is_borealis=True, fpga_ver=0x021A, aurora_design_log=None, fpga_can_sleep=True)
            )
            self.assertEqual(v1.mode, "borealis_aurora")
            self.assertTrue(v1.power_saving_active)
            self.assertIn("v2.26", v1.ice40_label)
            self.assertIn("TS4231 절전 활성", v1.ice40_label)
            self.assertEqual(v1.installed_short_sha, "bcee7b0")

            # Record previous Borealis swap for this serial to prove Stock + v2.26 NEVER becomes mixed_or_unknown!
            store.record_device_swap(
                serial="LHR-V2TEST01",
                board_type="vive_tracker",
                target_mode="borealis",
                app_crc32=0x6242CECB,
                ice40_flash_crc32=0x434D357C,
                app_fw_sha256="aa" * 32,
                ice40_fw_sha256="bb" * 32,
            )
            self.assertEqual(store.data["devices"]["LHR-V2TEST01"]["last_ice40_kind"], "valve_sleep")

            # Case 2: Borealis + factory v2.19 (0x0213 < 0x0218) -> warning (`borealis_no_aurora`)
            v2 = store.resolve_installed_status(
                _make_v2_snap(is_borealis=True, fpga_ver=0x0213, aurora_design_log=None, fpga_can_sleep=False)
            )
            self.assertEqual(v2.mode, "borealis_no_aurora")
            self.assertFalse(v2.power_saving_active)
            self.assertIn("v2.19", v2.ice40_label)

            # Case 3: Borealis + wrongly flashed BRLS design=2 -> warning (`borealis_no_aurora`)
            v3 = store.resolve_installed_status(
                _make_v2_snap(is_borealis=True, fpga_ver=0x021A, aurora_design_log=2, fpga_can_sleep=False)
            )
            self.assertEqual(v3.mode, "borealis_no_aurora")
            self.assertFalse(v3.power_saving_active)
            self.assertIn("design v2", v3.ice40_label)

            # Case 4: Stock App + factory v2.19 (0x0213) -> `stock`
            v4 = store.resolve_installed_status(
                _make_v2_snap(is_borealis=False, fpga_ver=0x0213, aurora_design_log=None, fpga_can_sleep=None)
            )
            self.assertEqual(v4.mode, "stock")
            self.assertFalse(v4.power_saving_active)
            self.assertIn("v2.19", v4.ice40_label)

            # Case 5: Stock App + unpatched Valve CB132 v2.26 (0x021A) -> `stock` (NOT mixed_or_unknown!)
            v5 = store.resolve_installed_status(
                _make_v2_snap(is_borealis=False, fpga_ver=0x021A, aurora_design_log=None, fpga_can_sleep=None)
            )
            self.assertEqual(v5.mode, "stock")
            self.assertFalse(v5.power_saving_active)
            self.assertIn("v2.26", v5.ice40_label)

            # Case 6: Stock App + patched BRLS design=2 -> `mixed_or_unknown`
            v6 = store.resolve_installed_status(
                _make_v2_snap(is_borealis=False, fpga_ver=0x021A, aurora_design_log=2, fpga_can_sleep=None)
            )
            self.assertEqual(v6.mode, "mixed_or_unknown")
            self.assertFalse(v6.power_saving_active)

    def test_watchman_client_cooperative_cancel_aborts_immediately(self) -> None:
        cancel = threading.Event()
        attempts = 0

        class _SlowFailingTransport:
            def get_feature(self, _rid: int) -> bytes:
                nonlocal attempts
                attempts += 1
                cancel.set()  # Cancel during first retry sleep
                raise OSError("transient busy")

            def set_feature(self, _data: bytes) -> None:
                pass

            def close(self) -> None:
                pass

        cli = WatchmanClient(_SlowFailingTransport(), serial="LHR-C1", cancel_event=cancel)
        with self.assertRaises(WatchmanCancelledError):
            cli.get_report(R_VERSION, tries=50, delay_s=5.0)
        self.assertEqual(attempts, 1)

    def test_send_command_returns_early_when_response_settles_and_respects_max_wait(self) -> None:
        # Fast responder: emits reply on first poll after command -> returns well before wait_s!
        class _FastConsoleTransport:
            def __init__(self) -> None:
                self.pending_chunks: list[bytes] = []

            def set_feature(self, data: bytes) -> None:
                if data[0] == R_TEXT and b"info" in data:
                    self.pending_chunks.append(b"S/N: LHR-FAST01\n")

            def get_feature(self, report_id: int) -> bytes:
                out = bytearray(64)
                out[0] = report_id
                if report_id == R_TEXT and self.pending_chunks:
                    chunk = self.pending_chunks.pop(0)
                    out[1] = len(chunk)
                    out[2 : 2 + len(chunk)] = chunk
                return bytes(out)

            def close(self) -> None:
                pass

        cli = WatchmanClient(_FastConsoleTransport(), serial="LHR-FAST01")
        t0 = time.monotonic()
        reply = cli.send_command("info", wait_s=0.45, poll_interval_s=0.015, settle_s=0.03)
        elapsed = time.monotonic() - t0
        self.assertIn("LHR-FAST01", reply)
        self.assertLess(elapsed, 0.25, f"Expected early adaptive return, took {elapsed:.3f}s")

        # Slow responder: reply only arrives after 4 empty polls -> still captured before max wait_s
        class _SlowConsoleTransport:
            def __init__(self) -> None:
                self.polls_after_cmd = 0
                self.armed = False

            def set_feature(self, data: bytes) -> None:
                if data[0] == R_TEXT and b"battery" in data:
                    self.armed = True
                    self.polls_after_cmd = 0

            def get_feature(self, report_id: int) -> bytes:
                out = bytearray(64)
                out[0] = report_id
                if report_id == R_TEXT and self.armed:
                    self.polls_after_cmd += 1
                    if self.polls_after_cmd == 4:
                        chunk = b"state of charge: 90 %\n"
                        out[1] = len(chunk)
                        out[2 : 2 + len(chunk)] = chunk
                return bytes(out)

            def close(self) -> None:
                pass

        cli_slow = WatchmanClient(_SlowConsoleTransport(), serial="LHR-SLOW01")
        slow_reply = cli_slow.send_command("battery", wait_s=0.35, poll_interval_s=0.015, settle_s=0.03)
        self.assertIn("90 %", slow_reply)


if __name__ == "__main__":
    unittest.main()
