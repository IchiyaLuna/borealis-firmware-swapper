"""SteamVR USB HID device scanner and strict single-device fail-closed safety interlock.

Prevents flashing whenever:
  - SteamVR (`vrmonitor` / `vrserver` / `vrstartup` / competing Watchman tools) is running
  - Process verification itself fails (FAIL-CLOSED)
  - Zero SteamVR/Lighthouse devices are attached
  - More than ONE SteamVR/Lighthouse USB device (HMD, dongle, extra tracker/controller)
    is attached, preventing Issue #8 style accidental overwrites by `lighthouse_watchman_update -bw3/-mw3`.
  - Two physical devices share a placeholder serial or duplicate interface numbers
    (refuses to collapse them into one device — FAIL-CLOSED).
"""

from __future__ import annotations

import glob
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Callable, Iterable

# Known SteamVR / Lighthouse USB Vendor IDs
VALVE_VID = 0x28DE
HTC_VID = 0x0BB4
BIGSCREEN_VID = 0x35BD
PIMAX_VID = 0x34A4
VARJO_VID = 0x3082
TUNDRA_VID = 0x28DE  # Tundra trackers enumerate under Valve VID 0x28DE

STEAMVR_VIDS: frozenset[int] = frozenset({VALVE_VID, HTC_VID, BIGSCREEN_VID, PIMAX_VID, VARJO_VID})

# Fallback product/manufacturer keywords to catch unlisted Lighthouse VR devices
STEAMVR_PRODUCT_KEYWORDS: tuple[str, ...] = (
    "watchman",
    "lighthouse",
    "steamvr",
    "vive tracker",
    "index controller",
    "knuckles",
    "tundra tracker",
    "bigscreen beyond",
)

WATCHMAN_V3_APP_PID = 0x2300
WATCHMAN_V3_BOOTLOADER_PID = 0x2301
WATCHMAN_RADIO_PIDS: frozenset[int] = frozenset({0x2101, 0x2102})
VALVE_HMD_PIDS: frozenset[int] = frozenset({0x2000, 0x261A})

# Known Valve PIDs for friendly display
VALVE_PID_NAMES: dict[int, str] = {
    0x2300: "Watchman v3 장치 (Tracker / Index Controller)",
    0x2301: "Watchman v3 Bootloader (복구/플래싱 모드)",
    0x2101: "Watchman 무선 동글 (2.4GHz 리시버)",
    0x2102: "Watchman 무선 리시버 (트래커 동글 / HMD 내장)",
    0x2012: "Watchman v2 (Vive 1.0 컨트롤러/트래커)",
    0x2000: "Vive / Watchman HMD Board",
    0x261A: "Valve Index HMD",
}

STEAMVR_WINDOWS_PROCESSES: tuple[str, ...] = (
    "vrmonitor.exe",
    "vrserver.exe",
    "vrcompositor.exe",
    "vrstartup.exe",
    "vrdashboard.exe",
    "lighthouse_console.exe",
    "lighthouse_watchman_update.exe",
    "viveconsole.exe",
    "vivelink.exe",
    "vivehub.exe",
    "openhouse.exe",
    "openhouse-installer.exe",
    "openhouse-updater.exe",
    "openhouse-overlay.exe",
    "openhouse-viewer.exe",
    "doorman-dongle-manager.exe",
    "eoztoolbox.exe",
)

STEAMVR_LINUX_PROCESSES: tuple[str, ...] = (
    "vrmonitor",
    "vrserver",
    "vrcompositor",
    "vrstartup",
    "lighthouse_console",
    "lighthouse_watchman_update",
    "openhouse-installer",
    "openhouse-updater",
    "openhouse-overlay",
    "openhouse-viewer",
    "doorman-dongle-manager",
)

STEAMVR_PROCESS_NAMES: tuple[str, ...] = STEAMVR_WINDOWS_PROCESSES + STEAMVR_LINUX_PROCESSES

PROCESS_CHECK_FAILED_SENTINEL = "<process-check-failed>"

_NON_UNIQUE_SERIALS: frozenset[str] = frozenset(
    {
        "",
        "?",
        "none",
        "null",
        "unknown",
        "0",
        "0000",
        "00000000",
        "lhr-00000000",
        "lhr bl",
        "lhr-bl",
        "watchman",
        "watchman bootloader",
        "12345678",
        "ffffffff",
    }
)


def is_unique_serial(serial: str | None) -> bool:
    """Return True only if `serial` looks like a genuine unique hardware serial number."""
    if not serial:
        return False
    s = serial.strip().lower()
    if len(s) < 4 or s in _NON_UNIQUE_SERIALS:
        return False
    # Reject trivial repeated-character placeholders like "00000000" or "aaaaaaaa"
    alnum = re.sub(r"[^a-z0-9]", "", s)
    if len(alnum) < 4 or len(set(alnum)) <= 1:
        return False
    return True


def is_steamvr_hid_entry(vid: int, product_string: str = "", manufacturer_string: str = "") -> bool:
    if vid in STEAMVR_VIDS:
        return True
    blob = f"{product_string} {manufacturer_string}".lower()
    return any(k in blob for k in STEAMVR_PRODUCT_KEYWORDS)


@dataclass(frozen=True)
class RawHidEntry:
    vid: int
    pid: int
    serial: str
    product_string: str
    manufacturer_string: str
    interface_number: int
    path: str
    usage_page: int = 0


@dataclass(frozen=True)
class UsbSteamVrDevice:
    device_key: str  # Physical device dedup key
    vid: int
    pid: int
    serial: str
    product_string: str
    manufacturer_string: str
    primary_path: str  # Interface 0 (or -1) HID path for Watchman feature reports
    interface_paths: tuple[tuple[int, str], ...]
    kind: str  # "watchman_v3_app" | "watchman_v3_bootloader" | "other_steamvr"

    @property
    def has_control_interface(self) -> bool:
        """True if Watchman v3 App control interface (interface 0 / mi_00) is enumerated."""
        if self.kind != "watchman_v3_app":
            return True
        return any(iface in (0, -1) for iface, _ in self.interface_paths)

    @property
    def display_label(self) -> str:
        if self.vid == VALVE_VID and self.pid in VALVE_PID_NAMES:
            base = VALVE_PID_NAMES[self.pid]
        elif self.product_string:
            base = self.product_string
        elif self.vid == HTC_VID:
            base = "HTC SteamVR / Vive USB 장치"
        elif self.vid == BIGSCREEN_VID:
            base = "Bigscreen Beyond HMD"
        elif self.vid == PIMAX_VID:
            base = "Pimax VR HMD"
        elif self.vid == VARJO_VID:
            base = "Varjo VR HMD"
        else:
            base = f"SteamVR USB 장치 ({self.vid:04X}:{self.pid:04X})"
        sn = f" [{self.serial}]" if self.serial and self.serial != "?" else ""
        return f"{base}{sn} ({self.vid:04X}:{self.pid:04X})"


@dataclass(frozen=True)
class InterlockReport:
    devices: tuple[UsbSteamVrDevice, ...]
    steamvr_running: bool
    steamvr_processes: tuple[str, ...]
    safe_for_flash: bool
    safe_mode: str  # "blocked" | "ready_app" | "ready_bootloader"
    target_device: UsbSteamVrDevice | None
    block_reasons: tuple[str, ...]


def _physical_device_key(entry: RawHidEntry) -> str:
    """Group multiple HID interfaces of one physical USB device into a single key."""
    if is_unique_serial(entry.serial):
        return f"{entry.vid:04x}:{entry.pid:04x}:{entry.serial.strip()}"
    # Non-unique/missing serial: NEVER collapse distinct paths blindly.
    norm = entry.path.lower()
    m = re.sub(r"&mi_[0-9a-f]{2}", "", norm)
    m = re.sub(r"&col[0-9a-f]{2}", "", m)
    m = re.sub(r":\d+\.\d+$", "", m)
    return f"{entry.vid:04x}:{entry.pid:04x}:{m}"


def _classify_usb_kind(vid: int, pid: int) -> str:
    if vid == VALVE_VID and pid == WATCHMAN_V3_APP_PID:
        return "watchman_v3_app"
    if vid == VALVE_VID and pid == WATCHMAN_V3_BOOTLOADER_PID:
        return "watchman_v3_bootloader"
    return "other_steamvr"


def _split_duplicate_interfaces(items: list[RawHidEntry]) -> list[list[RawHidEntry]]:
    """Fail-closed guard: two entries sharing the same interface_number cannot be one physical device.

    On Windows, a single HID interface can expose multiple collections (`&col01`, `&col02`)
    on the same interface_number; those share the exact same `&mi_XX` instance prefix except
    `&colXX`. Distinct physical paths with the same interface_number are split into separate
    devices so two hardware units with collided/placeholder serials can NEVER be merged.
    """
    buckets: list[list[RawHidEntry]] = []
    for item in items:
        item_norm_no_col = re.sub(r"&col[0-9a-f]{2}", "", item.path.lower())
        placed = False
        for bucket in buckets:
            same_iface = [x for x in bucket if x.interface_number == item.interface_number]
            if not same_iface:
                bucket.append(item)
                placed = True
                break
            # Only allow same interface_number in the same physical device if it's a HID collection
            # sibling of the exact same Windows HID interface instance (`&colXX` differs only).
            if any(
                re.sub(r"&col[0-9a-f]{2}", "", x.path.lower()) == item_norm_no_col
                and x.path.lower() != item.path.lower()
                for x in same_iface
            ):
                bucket.append(item)
                placed = True
                break
        if not placed:
            buckets.append([item])
    return buckets


def group_steamvr_devices(entries: Iterable[RawHidEntry]) -> tuple[UsbSteamVrDevice, ...]:
    """Filter raw HID entries to SteamVR devices and deduplicate safely (fail-closed)."""
    grouped: dict[str, list[RawHidEntry]] = {}
    for e in entries:
        if not is_steamvr_hid_entry(e.vid, e.product_string, e.manufacturer_string):
            continue
        key = _physical_device_key(e)
        grouped.setdefault(key, []).append(e)

    devices: list[UsbSteamVrDevice] = []
    for key, raw_items in sorted(grouped.items()):
        subgroups = _split_duplicate_interfaces(raw_items)
        for sub_idx, items in enumerate(subgroups):
            items_sorted = sorted(
                items,
                key=lambda x: (
                    0 if x.interface_number in (0, -1) else 1,
                    0 if x.usage_page >= 0xFF00 else (1 if x.usage_page == 0 else 2),
                    x.interface_number,
                    x.path,
                ),
            )
            first = items_sorted[0]
            serial = next((x.serial for x in items_sorted if x.serial and x.serial != "?"), "?")
            product = next((x.product_string for x in items_sorted if x.product_string), "")
            mfg = next((x.manufacturer_string for x in items_sorted if x.manufacturer_string), "")
            kind = _classify_usb_kind(first.vid, first.pid)
            dev_key = key if len(subgroups) == 1 else f"{key}#{sub_idx}"
            devices.append(
                UsbSteamVrDevice(
                    device_key=dev_key,
                    vid=first.vid,
                    pid=first.pid,
                    serial=serial,
                    product_string=product,
                    manufacturer_string=mfg,
                    primary_path=first.path,
                    interface_paths=tuple((x.interface_number, x.path) for x in items_sorted),
                    kind=kind,
                )
            )
    return tuple(devices)


def enumerate_raw_hid() -> list[RawHidEntry]:
    """Enumerate USB HID devices using Linux hidraw or cross-platform hidapi."""
    if sys.platform.startswith("linux") and glob.glob("/sys/class/hidraw/hidraw*"):
        entries: list[RawHidEntry] = []
        for h in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
            try:
                with open(f"{h}/device/uevent", encoding="utf-8", errors="replace") as f:
                    uevent = f.read()
            except OSError:
                continue
            vid = pid = 0
            serial = "?"
            product = ""
            for line in uevent.splitlines():
                if line.startswith("HID_ID="):
                    # Format: 0003:000028DE:00002300
                    parts = line.split("=", 1)[1].split(":")
                    if len(parts) == 3:
                        vid = int(parts[1], 16)
                        pid = int(parts[2], 16)
                elif line.startswith("HID_UNIQ="):
                    serial = line.split("=", 1)[1].strip() or "?"
                elif line.startswith("HID_NAME="):
                    product = line.split("=", 1)[1].strip()
            if not is_steamvr_hid_entry(vid, product, ""):
                continue
            try:
                real = os.path.realpath(f"{h}/device/..")
                iface = int(real.rsplit(".", 1)[-1])
            except (ValueError, OSError):
                iface = 0
            entries.append(
                RawHidEntry(
                    vid=vid,
                    pid=pid,
                    serial=serial,
                    product_string=product,
                    manufacturer_string="",
                    interface_number=iface,
                    path="/dev/" + os.path.basename(h),
                )
            )
        return entries

    try:
        import hid  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "hidapi 패키지가 설치되어 있지 않습니다. `pip install hidapi`를 실행해 주세요."
        ) from exc

    out: list[RawHidEntry] = []
    for info in hid.enumerate():
        vid = int(info.get("vendor_id", 0))
        prod = str(info.get("product_string") or "")
        mfg = str(info.get("manufacturer_string") or "")
        if not is_steamvr_hid_entry(vid, prod, mfg):
            continue
        p = info.get("path", b"")
        path_str = p.decode("latin1") if isinstance(p, bytes) else str(p)
        out.append(
            RawHidEntry(
                vid=vid,
                pid=int(info.get("product_id", 0)),
                serial=str(info.get("serial_number") or "?"),
                product_string=prod,
                manufacturer_string=mfg,
                interface_number=int(info.get("interface_number", 0)),
                path=path_str,
                usage_page=int(info.get("usage_page", 0) or 0),
            )
        )
    return out


def detect_running_steamvr_processes() -> tuple[str, ...]:
    """Detect competing SteamVR/Watchman processes. Fails CLOSED on subprocess/OS errors."""
    found: list[str] = []
    try:
        if sys.platform.startswith("win"):
            cp = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=5,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if cp.returncode != 0:
                return (PROCESS_CHECK_FAILED_SENTINEL,)
            lower_out = cp.stdout.lower()
            for name in STEAMVR_WINDOWS_PROCESSES:
                if f'"{name}"' in lower_out:
                    found.append(name)
        else:
            cp = subprocess.run(
                ["ps", "-eo", "comm"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=5,
                check=False,
            )
            if cp.returncode != 0:
                return (PROCESS_CHECK_FAILED_SENTINEL,)
            running = {line.strip().lower() for line in cp.stdout.splitlines()}
            for name in STEAMVR_LINUX_PROCESSES:
                if name in running:
                    found.append(name)
    except (OSError, subprocess.SubprocessError):
        return (PROCESS_CHECK_FAILED_SENTINEL,)
    return tuple(found)


def _is_watchman_radio(dev: UsbSteamVrDevice) -> bool:
    return dev.vid == VALVE_VID and dev.pid in WATCHMAN_RADIO_PIDS


def _is_hmd_device(dev: UsbSteamVrDevice) -> bool:
    if dev.vid in (HTC_VID, BIGSCREEN_VID, PIMAX_VID, VARJO_VID):
        return True
    return dev.vid == VALVE_VID and dev.pid in VALVE_HMD_PIDS


def _build_multi_device_reason(devices: tuple[UsbSteamVrDevice, ...]) -> str:
    """Build concise, device-specific disconnect guidance without dumping every serial inline."""
    has_radio = any(_is_watchman_radio(d) for d in devices)
    has_hmd = any(_is_hmd_device(d) for d in devices)
    v3_count = sum(1 for d in devices if d.kind in ("watchman_v3_app", "watchman_v3_bootloader"))
    has_other = any(
        d.kind == "other_steamvr" and not _is_watchman_radio(d) and not _is_hmd_device(d)
        for d in devices
    )

    targets: list[str] = []
    if has_radio:
        targets.append("Watchman 무선 동글 또는 HMD USB 케이블(전원이 꺼져 있어도 내장 리시버 인식됨)")
    if has_hmd:
        targets.append("VR 헤드셋(HMD) USB 케이블")
    if v3_count > 1:
        targets.append("작업 대상 외 추가 트래커/컨트롤러")
    if has_other or not targets:
        targets.append("기타 SteamVR/Lighthouse USB 장치")

    note = (
        "PC 블루투스·베이스 스테이션은 유지해도 됩니다 · 목록은 1번 확인"
        if has_radio
        else "상세 목록은 아래 1번 확인"
    )
    return (
        f"SteamVR USB 기기가 {len(devices)}대 동시에 연결되어 있습니다. "
        f"작업할 기기 1대만 남기고 분리해 주세요: {' / '.join(targets)} ({note})"
    )


def evaluate_interlock(
    entries: Iterable[RawHidEntry] | None = None,
    process_detector: Callable[[], tuple[str, ...]] = detect_running_steamvr_processes,
) -> InterlockReport:
    """Evaluate strict single-device + SteamVR-closed fail-closed safety interlock."""
    raw_entries = list(enumerate_raw_hid()) if entries is None else list(entries)
    devices = group_steamvr_devices(raw_entries)
    try:
        procs = process_detector()
    except Exception:
        procs = (PROCESS_CHECK_FAILED_SENTINEL,)
    steamvr_running = len(procs) > 0

    reasons: list[str] = []
    if PROCESS_CHECK_FAILED_SENTINEL in procs:
        reasons.append(
            "실행 중인 SteamVR/VR 프로세스를 확인하지 못했습니다(Fail-Closed 차단). 관리자 권한 또는 시스템 상태를 확인해 주세요."
        )
    elif steamvr_running:
        reasons.append(
            f"SteamVR 또는 충돌 가능한 VR 유틸리티가 실행 중입니다 ({', '.join(procs)}). 플래싱 전 모두 종료해 주세요."
        )

    if len(devices) == 0:
        reasons.append(
            "연결된 SteamVR 기기가 없습니다. 작업할 Vive Tracker 3.0 또는 Index Controller 1대만 USB 데이터 케이블로 직결해 주세요."
        )
        return InterlockReport(
            devices=devices,
            steamvr_running=steamvr_running,
            steamvr_processes=procs,
            safe_for_flash=False,
            safe_mode="blocked",
            target_device=None,
            block_reasons=tuple(reasons),
        )

    if len(devices) > 1:
        reasons.append(_build_multi_device_reason(devices))
        return InterlockReport(
            devices=devices,
            steamvr_running=steamvr_running,
            steamvr_processes=procs,
            safe_for_flash=False,
            safe_mode="blocked",
            target_device=None,
            block_reasons=tuple(reasons),
        )

    only = devices[0]
    if only.kind == "other_steamvr":
        if _is_watchman_radio(only):
            reasons.append(
                f"감지된 기기({only.display_label})는 Watchman 무선 리시버입니다. "
                "동글 또는 HMD USB 케이블을 분리하고 작업할 기기 1대만 USB 데이터 케이블로 직결해 주세요. "
                "(PC 블루투스·베이스 스테이션은 유지해도 됩니다.)"
            )
        elif _is_hmd_device(only):
            reasons.append(
                f"감지된 기기({only.display_label})는 VR 헤드셋(HMD)입니다. "
                "HMD USB 케이블을 분리하고 작업할 기기 1대만 USB 데이터 케이블로 직결해 주세요."
            )
        else:
            reasons.append(
                f"연결된 기기({only.display_label})는 Watchman v3 트래커/컨트롤러가 아닙니다. "
                "분리 후 작업할 기기 1대만 USB 데이터 케이블로 직결해 주세요."
            )
        return InterlockReport(
            devices=devices,
            steamvr_running=steamvr_running,
            steamvr_processes=procs,
            safe_for_flash=False,
            safe_mode="blocked",
            target_device=None,
            block_reasons=tuple(reasons),
        )

    if steamvr_running:
        return InterlockReport(
            devices=devices,
            steamvr_running=True,
            steamvr_processes=procs,
            safe_for_flash=False,
            safe_mode="blocked",
            target_device=only,
            block_reasons=tuple(reasons),
        )

    mode = "ready_app" if only.kind == "watchman_v3_app" else "ready_bootloader"
    return InterlockReport(
        devices=devices,
        steamvr_running=False,
        steamvr_processes=(),
        safe_for_flash=True,
        safe_mode=mode,
        target_device=only,
        block_reasons=(),
    )
