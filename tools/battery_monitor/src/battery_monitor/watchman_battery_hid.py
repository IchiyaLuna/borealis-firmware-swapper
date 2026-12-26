"""Read-only Watchman v3 USB HID battery telemetry reader for Borealis charging integration.

Safety guarantees:
  - Strictly read-only diagnostic commands (`R_VERSION 0x05`, `R_CONF_START/PIECE 0x10/0x11`,
    `R_TEXT 0x21` `info` and `battery`). Never implements reboot/bootloader (`0x16`) or flash writes.
  - Automatically skips wired HMDs (`device_class == "hmd"`) that share VID:PID `28DE:2300`
    without sending console commands to them.
  - If ANY `28DE:2301` Bootloader device is present on USB, aborts the poll cycle immediately.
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

VALVE_VID = 0x28DE
WATCHMAN_V3_APP_PID = 0x2300
WATCHMAN_V3_BOOTLOADER_PID = 0x2301

R_VERSION = 0x05
R_CONF_START = 0x10
R_CONF_PIECE = 0x11
R_TEXT = 0x21

_MAX_STORED_CONF_BYTES = 256 * 1024
_HID_IO_LOCK = threading.Lock()


@dataclass(frozen=True)
class WiredBatteryReading:
    serial: str
    usb_path: str
    model_name: str
    board_type: str
    device_class: str  # "controller" | "tracker" | "other"
    role: str
    is_borealis: bool
    battery_pct: float
    voltage_mv: int | None
    current_ma: int | None
    charger_state: str
    is_charging: bool
    ts: float


@dataclass(frozen=True)
class WiredPollResult:
    readings: list[WiredBatteryReading]
    bootloader_present: bool = False
    error: str = ""


class WiredBackend(Protocol):
    @property
    def is_available(self) -> bool: ...

    def poll(self, now_ts: float | None = None) -> WiredPollResult: ...


def classify_watchman_hwid(hwid: int) -> tuple[str, str, str, str]:
    """Return `(board_type, model_name, device_class, role)` from 32-bit Watchman v3 HWID."""
    if (hwid >> 8) == 0x840201:
        return ("vive_tracker_ver3", "HTC VIVE Tracker 3.0", "tracker", "")
    if (hwid >> 8) == 0x840200:
        return ("vive_tracker", "HTC VIVE Tracker (2018 / 2.0)", "tracker", "")
    top16 = (hwid >> 16) & 0xFFFF
    if 0x1108 <= top16 <= 0x110F:
        variant = (hwid >> 8) & 0xFF
        hand = "Left" if (variant & 1) else "Right"
        return ("index_controller", "Valve Index Controller", "controller", hand)
    top8 = (hwid >> 24) & 0xFF
    if top8 in (0xE0, 0xE1, 0xE2, 0xE3, 0xE4, 0xE5, 0xF0, 0xF1):
        return ("other", "Tundra Tracker", "tracker", "")
    if (hwid >> 8) in (0x810200, 0x830200):
        return ("other", "HTC VIVE Controller (2018)", "controller", "")
    return ("other", f"Watchman v3 (0x{hwid:08X})", "other", "")


def parse_battery_output(text: str) -> tuple[float | None, int | None, int | None, str]:
    """Parse Borealis / Watchman `battery` console output."""
    if "state of charge:" not in text and "voltage:" not in text:
        return (None, None, None, "")
    pct_m = re.search(r"state of charge:\s*(\d+(?:\.\d+)?)\s*%", text)
    mv_m = re.search(r"voltage:\s*(\d+)\s*mV", text)
    ma_m = re.search(r"average current:\s*(-?\d+)\s*mA", text)
    st_m = re.search(r"state:\s*(not charging|pre charging|fast charging|charge term)", text)
    pct = float(pct_m.group(1)) if pct_m else None
    mv = int(mv_m.group(1)) if mv_m else None
    ma = int(ma_m.group(1)) if ma_m else None
    st = st_m.group(1) if st_m else ""
    return (pct, mv, ma, st)


def parse_info_output(text: str) -> tuple[str | None, bool]:
    serial_m = re.search(r"S/N:\s*(\S+)", text)
    git_m = re.search(r"App ver:\s*0x[0-9a-fA-F]+.*?git:\s*(\S+)", text)
    serial = serial_m.group(1).strip() if serial_m else None
    is_borealis = bool(git_m and git_m.group(1).strip().lower() == "borealis")
    return serial, is_borealis


def _decompress_stored_conf(compressed: bytes) -> dict | None:
    try:
        dobj = zlib.decompressobj()
        raw = dobj.decompress(compressed, _MAX_STORED_CONF_BYTES + 1)
        if len(raw) > _MAX_STORED_CONF_BYTES or dobj.unconsumed_tail:
            return None
        tail = dobj.flush()
        if len(raw) + len(tail) > _MAX_STORED_CONF_BYTES:
            return None
        obj = json.loads((raw + tail).decode("utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _windows_physical_key(path: str, serial: str) -> str:
    low = path.lower()
    m = re.search(r"vid_[0-9a-f]{4}&pid_[0-9a-f]{4}(?:&mi_[0-9a-f]{2})?#([^#]+)", low)
    if m:
        return m.group(1)
    return serial.strip().lower() or low


def _windows_interface_from_path(path: str, reported: int) -> int:
    if reported >= 0:
        return reported
    m = re.search(r"mi_([0-9a-f]{2})", path.lower())
    if m:
        return int(m.group(1), 16)
    return -1


class _HidHandle:
    """Short-lived read-only HID feature report transport."""

    def __init__(self, hid_mod: object, path: str) -> None:
        self._size = 65 if os.name == "nt" else 64
        self._working_set_size: int | None = None
        raw_path = path.encode("latin1") if isinstance(path, str) else path
        if hasattr(hid_mod, "device"):
            self._dev = hid_mod.device()  # type: ignore[attr-defined]
            self._dev.open_path(raw_path)
            self._kind = 1
        else:
            self._dev = hid_mod.Device(path=raw_path)  # type: ignore[attr-defined]
            self._kind = 2

    def get_feature(self, report_id: int) -> bytes:
        r = self._dev.get_feature_report(report_id, self._size)
        if not r:
            raise OSError(f"empty feature report 0x{report_id:02X}")
        raw = bytes(r)
        if os.name != "nt" and raw[0] != report_id:
            raw = bytes([report_id]) + raw
        return raw + bytes(max(0, 64 - len(raw)))

    def _set_sized(self, data: bytes, size: int) -> None:
        padded = (bytes(data) + bytes(max(0, size - len(data))))[:size]
        res = self._dev.send_feature_report(list(padded) if self._kind == 1 else padded)
        if res is not None and res < 0:
            raise OSError("send_feature_report failed")

    def set_feature(self, data: bytes) -> None:
        if os.name == "nt":
            sizes = (self._working_set_size,) if self._working_set_size else (65, 64)
            last_exc: OSError | None = None
            for sz in sizes:
                try:
                    self._set_sized(data, sz)
                    self._working_set_size = sz
                    return
                except OSError as exc:
                    last_exc = exc
            if last_exc is not None:
                raise last_exc
        self._set_sized(data, self._working_set_size or self._size)

    def close(self) -> None:
        try:
            self._dev.close()
        except Exception:
            pass

    def __enter__(self) -> _HidHandle:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def get_report(self, report_id: int, tries: int = 20, delay_s: float = 0.02) -> bytes:
        last_err: Exception | None = None
        for i in range(tries):
            try:
                return self.get_feature(report_id)
            except Exception as exc:
                last_err = exc
                if i + 1 < tries:
                    time.sleep(delay_s)
        raise OSError(f"GET 0x{report_id:02X} failed: {last_err}")

    def set_report(self, data: bytes, tries: int = 20, delay_s: float = 0.02) -> None:
        last_err: Exception | None = None
        for i in range(tries):
            try:
                self.set_feature(data)
                return
            except Exception as exc:
                last_err = exc
                if i + 1 < tries:
                    time.sleep(delay_s)
        raise OSError(f"SET 0x{data[0]:02X} failed: {last_err}")

    def read_hwid(self) -> int:
        buf = self.get_report(R_VERSION, tries=15, delay_s=0.02)
        if len(buf) < 45:
            raise OSError("R_VERSION too short")
        return int(struct.unpack_from("<I", buf, 41)[0])

    def read_stored_conf_dict(self) -> dict | None:
        try:
            header = self.get_report(R_CONF_START, tries=10, delay_s=0.02)
            if header[0] != R_CONF_START:
                return None
            length = (header[1] << 8) | header[2]
            if length in (0, 0xFFFF) or length > 8192:
                return None
            raw = bytearray()
            for _ in range((length // 62) + 12):
                if len(raw) >= length:
                    break
                piece = self.get_report(R_CONF_PIECE, tries=10, delay_s=0.02)
                if piece[0] != R_CONF_PIECE or not piece[1]:
                    break
                chunk_len = min(piece[1], max(0, len(piece) - 2))
                raw.extend(piece[2 : 2 + chunk_len])
            if len(raw) < length:
                return None
            return _decompress_stored_conf(bytes(raw[:length]))
        except Exception:
            return None

    def _drain_text(self) -> str:
        chunks = bytearray()
        for _ in range(250):
            b = self.get_report(R_TEXT, tries=10, delay_s=0.015)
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

    def send_readonly_command(self, line: str, wait_s: float = 0.35) -> str:
        self._drain_text()
        encoded = (line + "\r").encode("latin1")
        for i in range(0, len(encoded), 61):
            part = encoded[i : i + 61]
            self.set_report(bytes([R_TEXT, 0, len(part)]) + part)
        collected: list[str] = []
        elapsed = 0.0
        quiet = 0.0
        step = 0.025
        while elapsed < wait_s:
            time.sleep(step)
            elapsed += step
            chunk = self._drain_text()
            if chunk:
                collected.append(chunk)
                quiet = 0.0
            elif collected:
                quiet += step
                if quiet >= 0.055:
                    break
        if not collected:
            tail = self._drain_text()
            if tail:
                collected.append(tail)
        return "".join(collected)


@dataclass(frozen=True)
class _CachedUsbIdentity:
    serial: str
    board_type: str
    model_name: str
    device_class: str
    role: str
    is_borealis: bool
    excluded_hmd: bool


class WatchmanHidWiredBackend:
    """Polls USB-attached Watchman v3 devices via read-only `battery` console command."""

    def __init__(self) -> None:
        try:
            import hid  # type: ignore[import-not-found]

            self._hid = hid
        except Exception:
            self._hid = None
        self._identity_cache: dict[str, _CachedUsbIdentity] = {}

    @property
    def is_available(self) -> bool:
        return self._hid is not None

    def _enumerate_watchman_paths(self) -> tuple[list[tuple[str, str]], bool]:
        """Return `([(usb_path, usb_serial), ...], bootloader_present)`."""
        if self._hid is None:
            return [], False
        entries = self._hid.enumerate(VALVE_VID, 0)  # type: ignore[attr-defined]
        bootloader_present = False
        grouped: dict[str, list[tuple[int, str, str]]] = {}

        for ent in entries:
            pid = int(ent.get("product_id") or 0)
            if pid == WATCHMAN_V3_BOOTLOADER_PID:
                bootloader_present = True
                continue
            if pid != WATCHMAN_V3_APP_PID:
                continue
            raw_path = ent.get("path")
            path = raw_path.decode("latin1") if isinstance(raw_path, bytes) else str(raw_path or "")
            if not path:
                continue
            serial = str(ent.get("serial_number") or "").strip()
            iface = _windows_interface_from_path(path, int(ent.get("interface_number", -1)))
            phys = _windows_physical_key(path, serial) if sys.platform.startswith("win") else (serial or path)
            grouped.setdefault(phys, []).append((iface, path, serial))

        selected: list[tuple[str, str]] = []
        for _phys, items in grouped.items():
            # Prefer control interface 0 (or -1) for Watchman feature reports
            items.sort(key=lambda x: (0 if x[0] == 0 else (1 if x[0] == -1 else 2), x[0]))
            best_iface, best_path, best_serial = items[0]
            if best_iface not in (0, -1):
                continue
            selected.append((best_path, best_serial))
        return selected, bootloader_present

    def _probe_identity(self, handle: _HidHandle, fallback_serial: str) -> _CachedUsbIdentity:
        hwid = handle.read_hwid()
        board_type, model_name, dev_class, role = classify_watchman_hwid(hwid)
        conf = handle.read_stored_conf_dict() or {}
        conf_class = str(conf.get("device_class") or "").strip().lower()
        conf_serial = str(conf.get("device_serial_number") or "").strip()
        if conf_class == "hmd":
            return _CachedUsbIdentity(
                serial=conf_serial or fallback_serial or "HMD",
                board_type="other",
                model_name=str(conf.get("model_number") or "Wired HMD"),
                device_class="hmd",
                role="",
                is_borealis=False,
                excluded_hmd=True,
            )

        info_text = ""
        try:
            info_text = handle.send_readonly_command("info", wait_s=0.35)
        except Exception:
            pass
        info_serial, is_borealis = parse_info_output(info_text)
        serial = info_serial or conf_serial or fallback_serial or f"WM3-0x{hwid:08X}"
        return _CachedUsbIdentity(
            serial=serial,
            board_type=board_type,
            model_name=model_name,
            device_class=dev_class,
            role=role,
            is_borealis=is_borealis,
            excluded_hmd=False,
        )

    def poll(self, now_ts: float | None = None) -> WiredPollResult:
        ts = time.time() if now_ts is None else now_ts
        if self._hid is None:
            return WiredPollResult(readings=[], error="hidapi 패키지가 설치되어 있지 않습니다.")

        try:
            targets, bootloader_present = self._enumerate_watchman_paths()
        except Exception as exc:
            return WiredPollResult(readings=[], error=f"USB HID 열거 실패: {exc}")

        if bootloader_present:
            # Never touch HID while any Bootloader device is connected (user may be flashing/recovering)
            return WiredPollResult(readings=[], bootloader_present=True)

        active_paths = {p for p, _ in targets}
        for stale in list(self._identity_cache):
            if stale not in active_paths:
                del self._identity_cache[stale]

        readings: list[WiredBatteryReading] = []
        for usb_path, usb_serial in targets:
            cached = self._identity_cache.get(usb_path)
            if cached is not None and cached.excluded_hmd:
                continue

            with _HID_IO_LOCK:
                try:
                    with _HidHandle(self._hid, usb_path) as handle:
                        if cached is None:
                            cached = self._probe_identity(handle, usb_serial)
                            self._identity_cache[usb_path] = cached
                            if cached.excluded_hmd:
                                continue
                        batt_text = handle.send_readonly_command("battery", wait_s=0.35)
                except Exception:
                    continue

            pct, mv, ma, chg_state = parse_battery_output(batt_text)
            if pct is None:
                continue
            is_charging = chg_state in ("pre charging", "fast charging") or (
                ma is not None and ma > 10 and chg_state != "charge term"
            )
            readings.append(
                WiredBatteryReading(
                    serial=cached.serial,
                    usb_path=usb_path,
                    model_name=cached.model_name,
                    board_type=cached.board_type,
                    device_class=cached.device_class,
                    role=cached.role,
                    is_borealis=cached.is_borealis,
                    battery_pct=pct,
                    voltage_mv=mv,
                    current_ma=ma,
                    charger_state=chg_state,
                    is_charging=is_charging,
                    ts=ts,
                )
            )

        return WiredPollResult(readings=readings, bootloader_present=False)
