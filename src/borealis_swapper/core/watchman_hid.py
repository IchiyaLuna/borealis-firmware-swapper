"""Watchman v3 USB HID protocol client and diagnostic parsers.

Based on the verified Borealis / Valve Watchman v3 HID feature report protocol:
  - 0x05 (R_VERSION): firmware timestamp, HWID, FPGA version/id
  - 0x10 / 0x11 (R_CONF_START / R_CONF_PIECE): compressed stored_conf JSON backup/restore
  - 0x16 (R_COMMAND): 1 = restart, 2 = reboot into bootloader
  - 0x21 / 0x22 (R_TEXT / R_TEXT_WHERE): interactive console (info, flash_info, schedule beams, battery)
"""

from __future__ import annotations

import json
import os
import re
import struct
import sys
import threading
import time
import zlib
from dataclasses import dataclass
from typing import Protocol

from borealis_swapper.core.device_db import HardwareIdentity, classify_hwid

_HID_IO_LOCK = threading.Lock()

R_VERSION = 0x05
R_CONF_START = 0x10
R_CONF_PIECE = 0x11
R_COMMAND = 0x16
R_TEXT = 0x21
R_TEXT_WHERE = 0x22

# Doorman radio firmware version prefixes (openhouse `src/common/radio_image.hpp`):
#   - 0x6Axxxxxx: Watchman v3 / nRF52832 family (Index Controller, Vive Tracker 3.0 / 2018, Tundra)
#   - 0x0Axxxxxx: HTC nRF51822 family (Vive Tracker 1.0, Vive Wand)
DOORMAN_RADIO_PREFIX_WM3 = 0x6A
DOORMAN_RADIO_PREFIX_NEO = 0x0A
# Stock Valve/HTC Watchman radio versions are Unix build timestamps (2014-01-01 .. 2035-01-01)
_STOCK_RADIO_TS_MIN = 1388534400
_STOCK_RADIO_TS_MAX = 2051222400


class WatchmanHidError(RuntimeError):
    """Raised when HID communication with a Watchman v3 device fails."""


class HidTransport(Protocol):
    def get_feature(self, report_id: int) -> bytes: ...
    def set_feature(self, data: bytes) -> None: ...
    def close(self) -> None: ...


class _LinuxHidrawTransport:
    def __init__(self, node: str) -> None:
        try:
            self.fd = os.open(node, os.O_RDWR)
        except PermissionError as exc:
            raise WatchmanHidError(
                f"{node} 접근 권한이 없습니다. SteamVR udev 규칙을 확인하거나 관리자 권한으로 실행하세요."
            ) from exc

    def _ioctl(self, data: bytes, get: bool) -> bytes:
        import fcntl

        buf = bytearray(data) + bytearray(max(0, 64 - len(data)))
        req = 0xC0000000 | (len(buf) << 16) | (ord("H") << 8) | (7 if get else 6)
        fcntl.ioctl(self.fd, req, buf, True)
        return bytes(buf)

    def get_feature(self, report_id: int) -> bytes:
        return self._ioctl(bytes([report_id]), True)

    def set_feature(self, data: bytes) -> None:
        self._ioctl(data, False)

    def close(self) -> None:
        os.close(self.fd)


class _HidapiTransport:
    def __init__(self, path: str) -> None:
        try:
            import hid  # type: ignore[import-not-found]
        except ImportError as exc:
            raise WatchmanHidError("hidapi 패키지가 설치되어 있지 않습니다.") from exc

        self.size = 65 if os.name == "nt" else 64
        raw_path = path.encode("latin1") if isinstance(path, str) else path
        if hasattr(hid, "device"):
            self.dev = hid.device()
            self.dev.open_path(raw_path)
            self.kind = 1
        else:
            self.dev = hid.Device(path=raw_path)
            self.kind = 2

    def get_feature(self, report_id: int) -> bytes:
        r = self.dev.get_feature_report(report_id, self.size)
        if not r:
            raise OSError("empty feature report")
        raw = bytes(r)
        if os.name != "nt" and raw[0] != report_id:
            raw = bytes([report_id]) + raw
        return raw + bytes(max(0, 64 - len(raw)))

    def set_feature(self, data: bytes) -> None:
        padded = bytes(data) + bytes(max(0, self.size - len(data)))
        res = self.dev.send_feature_report(list(padded) if self.kind == 1 else padded)
        if res is not None and res < 0:
            raise OSError("send_feature_report failed")

    def close(self) -> None:
        self.dev.close()


def open_hid_transport(path: str) -> HidTransport:
    if sys.platform.startswith("linux") and path.startswith("/dev/hidraw"):
        return _LinuxHidrawTransport(path)
    return _HidapiTransport(path)


@dataclass(frozen=True)
class VersionReport:
    fw_timestamp: int
    fw_date_utc: str
    hwid: int
    fpga_version: int
    fpga_id_low: int
    fpga_id_high: int
    raw: bytes


@dataclass(frozen=True)
class FlashRegionStatus:
    name: str
    start_addr: int
    end_addr: int
    used_bytes: int
    size_bytes: int
    crc32: int
    version: int


@dataclass(frozen=True)
class ConsoleInfoStatus:
    serial: str | None
    hwid: int | None
    app_version: int | None
    git_tag: str | None
    radio_version: int | None
    fpga_version: int | None

    @property
    def is_borealis(self) -> bool:
        return (self.git_tag or "").lower() == "borealis"


@dataclass(frozen=True)
class BeamScheduleStatus:
    mode: str  # "on" | "off" | "test" | "unsupported"
    state: str  # "running" | "waiting" | ""
    motion: str  # "still" | "moving" | ""
    clock: str
    fpga_can_sleep: bool
    sweeps_followed: int | None
    awake_sensors: float | None
    total_sensors: int | None
    raw_text: str


@dataclass(frozen=True)
class BatteryStatus:
    percent: int | None
    voltage_mv: int | None
    average_ma: int | None
    charging_state: str | None
    raw_text: str


@dataclass(frozen=True)
class RadioFirmwareStatus:
    version: int | None
    kind: str  # "doorman" | "stock" | "custom_or_unknown" | "unknown"
    family: str  # "wm3_nrf52" | "neo_nrf51" | ""
    label: str
    detail: str
    short_tag: str
    build_date_utc: str | None = None

    @property
    def is_doorman(self) -> bool:
        return self.kind == "doorman"

    @property
    def is_stock(self) -> bool:
        return self.kind == "stock"


def classify_radio_version(version: int | None) -> RadioFirmwareStatus:
    """Classify Watchman radio firmware version as Doorman (openhouse), Stock Valve/HTC, or unknown."""
    if version is None or version <= 0:
        return RadioFirmwareStatus(
            version=None,
            kind="unknown",
            family="",
            label="미확인 (라디오 미응답)",
            detail="콘솔에서 라디오 버전을 읽지 못했습니다",
            short_tag="미확인",
        )

    ver = version & 0xFFFFFFFF
    prefix = (ver >> 24) & 0xFF
    if prefix == DOORMAN_RADIO_PREFIX_WM3:
        rev = ver & 0x00FFFFFF
        rev_txt = f"rev 0x{rev:04X}" if rev <= 0xFFFF else f"0x{ver:08X}"
        return RadioFirmwareStatus(
            version=ver,
            kind="doorman",
            family="wm3_nrf52",
            label=f"Doorman (openhouse, 0x{ver:08X})",
            detail=f"openhouse Doorman nRF52 프로토콜 ({rev_txt} · 스왑 시 유지됨)",
            short_tag="Doorman",
        )
    if prefix == DOORMAN_RADIO_PREFIX_NEO:
        rev = ver & 0x00FFFFFF
        rev_txt = f"rev 0x{rev:04X}" if rev <= 0xFFFF else f"0x{ver:08X}"
        return RadioFirmwareStatus(
            version=ver,
            kind="doorman",
            family="neo_nrf51",
            label=f"Doorman (openhouse nRF51, 0x{ver:08X})",
            detail=f"openhouse Doorman nRF51 프로토콜 ({rev_txt} · 스왑 시 유지됨)",
            short_tag="Doorman",
        )
    if _STOCK_RADIO_TS_MIN <= ver <= _STOCK_RADIO_TS_MAX:
        try:
            date_utc = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ver))
        except (OSError, OverflowError, ValueError):
            date_utc = "unknown"
        return RadioFirmwareStatus(
            version=ver,
            kind="stock",
            family="wm3_nrf52",
            label="순정 Valve/HTC Watchman 라디오",
            detail=f"버전 0x{ver:08X} ({ver}, 빌드: {date_utc})",
            short_tag="순정",
            build_date_utc=date_utc,
        )
    return RadioFirmwareStatus(
        version=ver,
        kind="custom_or_unknown",
        family="",
        label=f"알 수 없는/커스텀 라디오 (0x{ver:08X})",
        detail=f"버전 0x{ver:08X} ({ver})",
        short_tag="기타",
    )


@dataclass(frozen=True)
class DeviceSnapshot:
    serial: str
    usb_path: str
    version_report: VersionReport
    identity: HardwareIdentity
    console_info: ConsoleInfoStatus
    flash_regions: dict[str, FlashRegionStatus]
    aurora_design_log: int | None  # Parsed from boot log "FPGA: Borealis design N"
    beam_status: BeamScheduleStatus | None
    battery: BatteryStatus | None
    radio_version_log: int | None = None  # Fallback parsed from boot log "[radio] version: N"

    @property
    def app_region(self) -> FlashRegionStatus | None:
        return self.flash_regions.get("application")

    @property
    def ice40_region(self) -> FlashRegionStatus | None:
        return self.flash_regions.get("ice40_image")

    @property
    def is_borealis(self) -> bool:
        return self.console_info.is_borealis

    @property
    def effective_radio_version(self) -> int | None:
        if self.console_info.radio_version:
            return self.console_info.radio_version
        if self.radio_version_log:
            return self.radio_version_log
        return None

    @property
    def radio_status(self) -> RadioFirmwareStatus:
        return classify_radio_version(self.effective_radio_version)


def parse_version_report(buf: bytes) -> VersionReport:
    if len(buf) < 53:
        raise WatchmanHidError(f"R_VERSION report too short ({len(buf)} bytes)")
    # Report 0x05 layout (identity.c):
    # [0]=0x05, [1..4]=fw_timestamp, [41..44]=hwid, [49..50]=fpga_ver, [51]=id_low, [52]=id_high
    fw_ts = struct.unpack_from("<I", buf, 1)[0]
    hwid = struct.unpack_from("<I", buf, 41)[0]
    fpga_ver = struct.unpack_from("<H", buf, 49)[0]
    id_low = buf[51]
    id_high = buf[52]
    try:
        date_str = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(fw_ts))
    except (OSError, OverflowError, ValueError):
        date_str = "unknown"
    return VersionReport(
        fw_timestamp=fw_ts,
        fw_date_utc=date_str,
        hwid=hwid,
        fpga_version=fpga_ver,
        fpga_id_low=id_low,
        fpga_id_high=id_high,
        raw=buf[:53],
    )


def parse_console_info(text: str) -> ConsoleInfoStatus:
    serial_m = re.search(r"S/N:\s*(\S+)", text)
    hwid_m = re.search(r"HWID:\s*0x([0-9a-fA-F]+)", text)
    app_m = re.search(r"App ver:\s*0x([0-9a-fA-F]+).*?git:\s*(\S+)", text)
    radio_m = re.search(r"Radio ver:\s*(?:0x([0-9a-fA-F]+)|(\d+))", text)
    fpga_m = re.search(r"FPGA ver:\s*0x([0-9a-fA-F]+)", text)
    radio_ver: int | None = None
    if radio_m:
        if radio_m.group(1) is not None:
            radio_ver = int(radio_m.group(1), 16)
        elif radio_m.group(2) is not None:
            radio_ver = int(radio_m.group(2), 10)
    return ConsoleInfoStatus(
        serial=serial_m.group(1) if serial_m else None,
        hwid=int(hwid_m.group(1), 16) if hwid_m else None,
        app_version=int(app_m.group(1), 16) if app_m else None,
        git_tag=app_m.group(2) if app_m else None,
        radio_version=radio_ver,
        fpga_version=int(fpga_m.group(1), 16) if fpga_m else None,
    )


_FLASH_LINE_RE = re.compile(
    r"\[\s*([a-zA-Z0-9_]+)\s*\]:\s*0x([0-9a-fA-F]+)\s*-\s*0x([0-9a-fA-F]+)\s*"
    r"\(\s*(\d+)\s+of\s+(\d+)\s+bytes used\)\s*CRC:\s*0x([0-9a-fA-F]+)\s*v(\d+)"
)


def parse_flash_info(text: str) -> dict[str, FlashRegionStatus]:
    regions: dict[str, FlashRegionStatus] = {}
    for m in _FLASH_LINE_RE.finditer(text):
        name = m.group(1)
        regions[name] = FlashRegionStatus(
            name=name,
            start_addr=int(m.group(2), 16),
            end_addr=int(m.group(3), 16),
            used_bytes=int(m.group(4)),
            size_bytes=int(m.group(5)),
            crc32=int(m.group(6), 16),
            version=int(m.group(7)),
        )
    return regions


def parse_aurora_design_from_log(text: str) -> int | None:
    """Parse `FPGA: Borealis design N` from the retained ring-buffer text log."""
    matches = re.findall(r"FPGA:\s*Borealis design\s+(\d+)", text)
    if matches:
        return int(matches[-1])
    return None


def parse_radio_version_from_log(text: str) -> int | None:
    """Parse `[radio] version: <num>` from the retained ring-buffer boot log."""
    matches = re.findall(r"\[radio\]\s*version:\s*(0x[0-9a-fA-F]+|-?\d+)", text)
    for raw in reversed(matches):
        try:
            val = int(raw, 0) & 0xFFFFFFFF
        except ValueError:
            continue
        if val != 0:
            return val
    return None


def parse_beam_schedule(text: str) -> BeamScheduleStatus | None:
    m = re.search(
        r"SS-beams:\s*(off|on|test),\s*(running|waiting),\s*(still|moving),\s*clock\s+([^\n]+)",
        text,
    )
    if not m:
        return None
    can_sleep = "cannot put sensors to sleep" not in text
    sw_m = re.search(
        r"SS-beams:\s*(\d+)\s+sweeps followed,\s*(\d+\.\d+)\s+of\s+(\d+)\s+sensors awake",
        text,
    )
    return BeamScheduleStatus(
        mode=m.group(1),
        state=m.group(2),
        motion=m.group(3),
        clock=m.group(4).strip(),
        fpga_can_sleep=can_sleep,
        sweeps_followed=int(sw_m.group(1)) if sw_m else None,
        awake_sensors=float(sw_m.group(2)) if sw_m else None,
        total_sensors=int(sw_m.group(3)) if sw_m else None,
        raw_text=text.strip(),
    )


def parse_battery_console(text: str) -> BatteryStatus | None:
    if "state of charge:" not in text and "voltage:" not in text:
        return None
    pct_m = re.search(r"state of charge:\s*(\d+)\s*%", text)
    mv_m = re.search(r"voltage:\s*(\d+)\s*mV", text)
    ma_m = re.search(r"average current:\s*(-?\d+)\s*mA", text)
    st_m = re.search(r"state:\s*(not charging|pre charging|fast charging|charge term)", text)
    return BatteryStatus(
        percent=int(pct_m.group(1)) if pct_m else None,
        voltage_mv=int(mv_m.group(1)) if mv_m else None,
        average_ma=int(ma_m.group(1)) if ma_m else None,
        charging_state=st_m.group(1) if st_m else None,
        raw_text=text.strip(),
    )


class WatchmanClient:
    """High-level Watchman v3 HID client for inspection, backup, and reboot."""

    def __init__(
        self,
        transport: HidTransport,
        serial: str = "?",
        usb_path: str = "",
        *,
        _owns_io_lock: bool = False,
    ) -> None:
        self.transport = transport
        self.serial = serial
        self.usb_path = usb_path
        self._owns_io_lock = _owns_io_lock
        self._closed = False

    @classmethod
    def open(cls, path: str, serial: str = "?") -> WatchmanClient:
        _HID_IO_LOCK.acquire()
        try:
            transport = open_hid_transport(path)
        except Exception:
            _HID_IO_LOCK.release()
            raise
        return cls(transport, serial=serial, usb_path=path, _owns_io_lock=True)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.transport.close()
        finally:
            if self._owns_io_lock:
                # Brief settle before releasing lock so Windows HID stack completes handle teardown.
                time.sleep(0.02)
                self._owns_io_lock = False
                _HID_IO_LOCK.release()

    def __enter__(self) -> WatchmanClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def get_report(self, report_id: int, tries: int = 80, delay_s: float = 0.025) -> bytes:
        last_err: Exception | None = None
        for _ in range(tries):
            try:
                return self.transport.get_feature(report_id)
            except OSError as exc:
                last_err = exc
                time.sleep(delay_s)
        raise WatchmanHidError(f"HID GET 0x{report_id:02X} 응답 없음: {last_err}")

    def set_report(self, data: bytes, tries: int = 80, delay_s: float = 0.025) -> None:
        last_err: Exception | None = None
        for _ in range(tries):
            try:
                self.transport.set_feature(data)
                return
            except OSError as exc:
                last_err = exc
                time.sleep(delay_s)
        raise WatchmanHidError(f"HID SET 0x{data[0]:02X} 전송 실패: {last_err}")

    def read_version(self) -> VersionReport:
        # Fail fast (~0.75s) on a single handle so callers can close, re-enumerate USB,
        # and reopen a fresh handle if Windows PnP or post-flash reboot invalidated it.
        return parse_version_report(self.get_report(R_VERSION, tries=30, delay_s=0.025))

    def read_text(self, from_oldest: bool = False) -> str:
        if from_oldest:
            self.set_report(bytes([R_TEXT_WHERE, 2, 0]))
            time.sleep(0.05)
        chunks = bytearray()
        for _ in range(400):
            b = self.get_report(R_TEXT)
            if b[0] != R_TEXT:
                break
            if b[1]:
                n, at = b[1], 2
            elif b[2]:
                n, at = b[2], 3
            else:
                break
            chunks.extend(b[at : at + n])
        return chunks.decode("latin1").replace("\r", "")

    def send_command(self, line: str, wait_s: float = 0.45) -> str:
        self.read_text(from_oldest=False)
        encoded = (line + "\r").encode("latin1")
        for i in range(0, len(encoded), 61):
            part = encoded[i : i + 61]
            self.set_report(bytes([R_TEXT, 0, len(part)]) + part)
        time.sleep(wait_s)
        return self.read_text(from_oldest=False)

    def restart(self, bootloader: bool = False) -> None:
        self.set_report(bytes([R_COMMAND, 2 if bootloader else 1, 0, 0]))

    def read_stored_config(self) -> tuple[bytes, str]:
        """Read compressed `stored_conf` JSON from flash and verify decompression + JSON."""
        header = self.get_report(R_CONF_START)
        length = (header[1] << 8) | header[2]
        if length in (0, 0xFFFF):
            raise WatchmanHidError("트래커에 저장된 캘리브레이션 설정(stored_conf)이 없습니다.")
        raw = bytearray()
        while len(raw) < length:
            piece = self.get_report(R_CONF_PIECE)
            if piece[0] != R_CONF_PIECE or not piece[1]:
                break
            raw.extend(piece[2 : 2 + piece[1]])
        compressed = bytes(raw[:length])
        try:
            text = zlib.decompress(compressed).decode("utf-8")
            json.loads(text)
        except (zlib.error, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WatchmanHidError(f"읽어온 캘리브레이션 설정 검증 실패: {exc}") from exc
        return compressed, text

    def write_stored_config(self, compressed: bytes) -> None:
        """Restore a verified zlib-compressed `stored_conf` JSON blob and read back to confirm.

        Matches Watchman v3 / Borealis `src/watchman/stored_config.c` (`R_CONF_START=0x10`,
        62-byte `R_CONF_PIECE=0x11` chunks, max 8128 bytes).
        """
        max_conf_bytes = 0x2000 - 64
        if not compressed or len(compressed) > max_conf_bytes:
            raise WatchmanHidError(
                f"캘리브레이션 복구 데이터 크기가 올바르지 않습니다 ({len(compressed)}B, 최대 {max_conf_bytes}B)."
            )
        try:
            text = zlib.decompress(compressed).decode("utf-8")
            parsed = json.loads(text)
            if not isinstance(parsed, dict):
                raise ValueError("JSON root must be an object")
        except (zlib.error, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise WatchmanHidError(f"복구할 캘리브레이션 백업 검증 실패: {exc}") from exc

        length = len(compressed)
        self.set_report(bytes([R_CONF_START, (length >> 8) & 0xFF, length & 0xFF]))
        for i in range(0, length, 62):
            chunk = compressed[i : i + 62]
            padded = chunk + bytes(62 - len(chunk))
            self.set_report(bytes([R_CONF_PIECE, len(chunk)]) + padded)

        time.sleep(0.25)
        verify_comp, _verify_text = self.read_stored_config()
        if verify_comp != compressed:
            raise WatchmanHidError("캘리브레이션 복구 후 재읽기 검증(바이트 비교)이 일치하지 않습니다.")

    def inspect_device(self) -> DeviceSnapshot:
        """Collect complete firmware, partition CRC-32, boot log, and telemetry snapshot."""
        ver = self.read_version()
        identity = classify_hwid(ver.hwid)

        boot_log = ""
        try:
            boot_log = self.read_text(from_oldest=True)
        except WatchmanHidError:
            pass

        info_text = ""
        flash_text = ""
        beams_text = ""
        batt_text = ""
        try:
            info_text = self.send_command("info", wait_s=0.35)
            flash_text = self.send_command("flash_info", wait_s=0.45)
        except WatchmanHidError:
            pass

        console_info = parse_console_info(info_text)
        flash_regions = parse_flash_info(flash_text)
        aurora_design = parse_aurora_design_from_log(boot_log)
        radio_ver_log = parse_radio_version_from_log(boot_log)

        if console_info.is_borealis:
            try:
                beams_text = self.send_command("schedule beams", wait_s=0.35)
                batt_text = self.send_command("battery", wait_s=0.35)
            except WatchmanHidError:
                pass
        else:
            try:
                batt_text = self.send_command("battery", wait_s=0.35)
            except WatchmanHidError:
                pass

        serial = console_info.serial or self.serial
        return DeviceSnapshot(
            serial=serial,
            usb_path=self.usb_path,
            version_report=ver,
            identity=identity,
            console_info=console_info,
            flash_regions=flash_regions,
            aurora_design_log=aurora_design,
            beam_status=parse_beam_schedule(beams_text) if beams_text else None,
            battery=parse_battery_console(batt_text) if batt_text else None,
            radio_version_log=radio_ver_log,
        )
