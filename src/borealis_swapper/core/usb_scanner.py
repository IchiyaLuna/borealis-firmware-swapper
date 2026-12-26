"""SteamVR USB HID device scanner and multi-device fail-closed safety interlock.

Allows non-Watchman v3 VR peripherals (wireless dongles, Doorman dongles, non-2300 HMDs)
and multiple Watchman v3 devices to stay connected while enforcing strict fail-closed guards:
  - Competing VR / Watchman processes (`vrmonitor`, `vrserver`, `openhouse-*`, `monado`, etc.)
    and process-check failures ALWAYS block flashing.
  - Two or more simultaneous `28DE:2301` Bootloader devices ALWAYS block flashing globally.
  - Targeting a normal `28DE:2300` device is blocked whenever ANY `28DE:2301` Bootloader exists.
  - Collided serials across distinct physical `28DE:2300` units block flashing (fail-closed).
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
DOORMAN_VID = 0x6767
DOORMAN_DONGLE_PID = 0x0727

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
    "vrservice.exe",
    "vrwebhelper.exe",
    "monado-service.exe",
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
    "openhouse-check.exe",
    "update-checker.exe",
    "doorman-dongle-manager.exe",
    "eoztoolbox.exe",
)

STEAMVR_LINUX_PROCESSES: tuple[str, ...] = (
    "vrmonitor",
    "vrserver",
    "vrcompositor",
    "vrstartup",
    "vrwebhelper",
    "monado-service",
    "wivrn-server",
    "lighthouse_console",
    "lighthouse_watchman_update",
    "openhouse-installer",
    "openhouse-updater",
    "openhouse-overlay",
    "openhouse-viewer",
    "openhouse-check",
    "update-checker",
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


def is_steamvr_hid_entry(
    vid: int,
    product_string: str = "",
    manufacturer_string: str = "",
    *,
    pid: int = 0,
) -> bool:
    if vid in STEAMVR_VIDS:
        return True
    if vid == DOORMAN_VID and pid == DOORMAN_DONGLE_PID:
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
    physical_id: str = ""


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
        elif self.vid == DOORMAN_VID and self.pid == DOORMAN_DONGLE_PID:
            base = "Doorman 무선 동글 (openhouse 2.4GHz)"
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
    safe_mode: str  # "blocked" | "ready_app" | "ready_bootloader" | "ready_multi"
    target_device: UsbSteamVrDevice | None
    block_reasons: tuple[str, ...]
    watchman_v3_devices: tuple[UsbSteamVrDevice, ...] = ()
    other_vr_devices: tuple[UsbSteamVrDevice, ...] = ()
    app_devices: tuple[UsbSteamVrDevice, ...] = ()
    bootloader_devices: tuple[UsbSteamVrDevice, ...] = ()
    process_check_failed: bool = False

    def __post_init__(self) -> None:
        if self.devices and not (self.watchman_v3_devices or self.other_vr_devices):
            apps = tuple(d for d in self.devices if d.kind == "watchman_v3_app")
            bls = tuple(d for d in self.devices if d.kind == "watchman_v3_bootloader")
            others = tuple(d for d in self.devices if d.kind == "other_steamvr")
            object.__setattr__(self, "app_devices", apps)
            object.__setattr__(self, "bootloader_devices", bls)
            object.__setattr__(self, "watchman_v3_devices", apps + bls)
            object.__setattr__(self, "other_vr_devices", others)
        if not self.process_check_failed and PROCESS_CHECK_FAILED_SENTINEL in self.steamvr_processes:
            object.__setattr__(self, "process_check_failed", True)


def _physical_device_key(entry: RawHidEntry) -> str:
    """Group multiple HID interfaces of one physical USB device into a single key."""
    if is_unique_serial(entry.serial):
        return f"{entry.vid:04x}:{entry.pid:04x}:{entry.serial.strip()}"
    if entry.physical_id:
        return f"{entry.vid:04x}:{entry.pid:04x}:{entry.physical_id.lower()}"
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
        if not is_steamvr_hid_entry(e.vid, e.product_string, e.manufacturer_string, pid=e.pid):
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
            if not is_steamvr_hid_entry(vid, product, "", pid=pid):
                continue
            try:
                real = os.path.realpath(f"{h}/device/..")
                iface = int(real.rsplit(".", 1)[-1])
                phys_id = os.path.realpath(f"{h}/device/../..")
            except (ValueError, OSError):
                iface = 0
                phys_id = ""
            entries.append(
                RawHidEntry(
                    vid=vid,
                    pid=pid,
                    serial=serial,
                    product_string=product,
                    manufacturer_string="",
                    interface_number=iface,
                    path="/dev/" + os.path.basename(h),
                    physical_id=phys_id,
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
        pid = int(info.get("product_id", 0))
        prod = str(info.get("product_string") or "")
        mfg = str(info.get("manufacturer_string") or "")
        if not is_steamvr_hid_entry(vid, prod, mfg, pid=pid):
            continue
        p = info.get("path", b"")
        path_str = p.decode("latin1") if isinstance(p, bytes) else str(p)
        out.append(
            RawHidEntry(
                vid=vid,
                pid=pid,
                serial=str(info.get("serial_number") or "?"),
                product_string=prod,
                manufacturer_string=mfg,
                interface_number=int(info.get("interface_number", 0)),
                path=path_str,
                usage_page=int(info.get("usage_page", 0) or 0),
            )
        )
    return out


def _detect_windows_processes_toolhelp() -> set[str] | None:
    """Fast (<1.5ms) zero-subprocess Windows process enumeration via CreateToolhelp32Snapshot."""
    if not sys.platform.startswith("win"):
        return None
    try:
        import ctypes
        from ctypes import wintypes

        th32cs_snapprocess = 0x00000002
        invalid_handle = ctypes.c_void_p(-1).value

        class _PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        kernel32.Process32NextW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        snap = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
        if not snap or snap == invalid_handle:
            return None
        names: set[str] = set()
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                return None
            while True:
                exe = str(entry.szExeFile).strip().lower()
                if exe:
                    names.add(exe)
                if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
        finally:
            kernel32.CloseHandle(snap)
        return names
    except Exception:
        return None


def _parse_linux_ps_comm_args(stdout: str) -> set[str]:
    """Extract both `comm` and full argv[0] basename so >15-char Linux process names match."""
    running: set[str] = set()
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        comm = parts[0].strip().lower()
        if comm:
            running.add(comm)
        if len(parts) > 1:
            args_str = parts[1].strip()
            if args_str:
                argv0 = args_str.split(None, 1)[0].strip().strip("[]").lstrip("-").rstrip(":")
                if argv0:
                    base = os.path.basename(argv0).lower()
                    if base:
                        running.add(base)
    return running


def detect_running_steamvr_processes() -> tuple[str, ...]:
    """Detect competing SteamVR/Watchman processes. Fails CLOSED on subprocess/OS errors."""
    found: list[str] = []
    try:
        if sys.platform.startswith("win"):
            win_names = _detect_windows_processes_toolhelp()
            if win_names is not None:
                for name in STEAMVR_WINDOWS_PROCESSES:
                    if name in win_names:
                        found.append(name)
                return tuple(found)
            # Fallback to `tasklist` only if Toolhelp32 API unexpectedly fails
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
                ["ps", "-eo", "comm=,args="],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=5,
                check=False,
            )
            if cp.returncode != 0:
                return (PROCESS_CHECK_FAILED_SENTINEL,)
            running = _parse_linux_ps_comm_args(cp.stdout)
            for name in STEAMVR_LINUX_PROCESSES:
                if name in running:
                    found.append(name)
    except (OSError, subprocess.SubprocessError):
        return (PROCESS_CHECK_FAILED_SENTINEL,)
    return tuple(found)


def _is_watchman_radio(dev: UsbSteamVrDevice) -> bool:
    return dev.vid == VALVE_VID and dev.pid in WATCHMAN_RADIO_PIDS


def _is_doorman_dongle(dev: UsbSteamVrDevice) -> bool:
    return dev.vid == DOORMAN_VID and dev.pid == DOORMAN_DONGLE_PID


def _is_hmd_device(dev: UsbSteamVrDevice) -> bool:
    if dev.vid in (HTC_VID, BIGSCREEN_VID, PIMAX_VID, VARJO_VID):
        return True
    return dev.vid == VALVE_VID and dev.pid in VALVE_HMD_PIDS


def classify_other_vr_role(dev: UsbSteamVrDevice) -> str:
    """Classify a non-Watchman-v3 VR peripheral for clear consumer UI display."""
    if _is_doorman_dongle(dev):
        return "doorman_dongle"
    if _is_watchman_radio(dev):
        return "watchman_radio"
    if _is_hmd_device(dev):
        return "hmd"
    if dev.vid == VALVE_VID and dev.pid == 0x2012:
        return "watchman_v2"
    return "other_vr"


def find_app_serial_collisions(app_devices: tuple[UsbSteamVrDevice, ...]) -> tuple[str, ...]:
    """Return any duplicate non-empty serial numbers shared across multiple physical 28DE:2300 devices."""
    seen: dict[str, int] = {}
    for d in app_devices:
        sn = d.serial.strip().lower()
        if not sn or sn == "?":
            continue
        seen[sn] = seen.get(sn, 0) + 1
    return tuple(sorted(sn for sn, count in seen.items() if count > 1))


def _build_no_watchman_v3_reason(other_vr_devices: tuple[UsbSteamVrDevice, ...]) -> str:
    if not other_vr_devices:
        return (
            "연결된 Watchman v3 기기가 없습니다. "
            "작업할 Vive Tracker 3.0 · 2.0(2018) 또는 Valve Index Controller를 USB 데이터 케이블로 PC에 직결해 주세요."
        )
    has_radio = any(_is_watchman_radio(d) or _is_doorman_dongle(d) for d in other_vr_devices)
    has_hmd = any(_is_hmd_device(d) for d in other_vr_devices)
    parts: list[str] = []
    if has_radio:
        parts.append("무선 동글/리시버")
    if has_hmd:
        parts.append("VR 헤드셋(HMD)")
    if not parts:
        parts.append("기타 VR 장치")
    label = " · ".join(parts)
    return (
        f"현재 감지된 장치({label} {len(other_vr_devices)}대)는 스왑 대상(Watchman v3)이 아닙니다. "
        "기존 동글·HMD는 꽂아 두셔도 되며, 작업할 Vive Tracker 3.0 · 2.0(2018) 또는 Index Controller를 USB 데이터 케이블로 연결해 주세요."
    )


def evaluate_interlock(
    entries: Iterable[RawHidEntry] | None = None,
    process_detector: Callable[[], tuple[str, ...]] = detect_running_steamvr_processes,
    *,
    target_device_key: str | None = None,
) -> InterlockReport:
    """Evaluate multi-device coexistence & fail-closed safety interlock."""
    raw_entries = list(enumerate_raw_hid()) if entries is None else list(entries)
    devices = group_steamvr_devices(raw_entries)
    app_devices = tuple(d for d in devices if d.kind == "watchman_v3_app")
    bootloader_devices = tuple(d for d in devices if d.kind == "watchman_v3_bootloader")
    watchman_v3_devices = app_devices + bootloader_devices
    other_vr_devices = tuple(d for d in devices if d.kind == "other_steamvr")

    try:
        procs = process_detector()
    except Exception:
        procs = (PROCESS_CHECK_FAILED_SENTINEL,)
    process_check_failed = PROCESS_CHECK_FAILED_SENTINEL in procs
    steamvr_running = len(procs) > 0

    reasons: list[str] = []
    if process_check_failed:
        reasons.append(
            "실행 중인 SteamVR/VR 프로세스를 확인하지 못했습니다(Fail-Closed 차단). 관리자 권한 또는 시스템 상태를 확인해 주세요."
        )
    elif steamvr_running:
        reasons.append(
            f"SteamVR 또는 충돌 가능한 VR 유틸리티가 실행 중입니다 ({', '.join(procs)}). 플래싱 전 모두 종료해 주세요."
        )

    def _make_report(
        *,
        safe_for_flash: bool,
        safe_mode: str,
        target_device: UsbSteamVrDevice | None,
        block_reasons: tuple[str, ...],
    ) -> InterlockReport:
        return InterlockReport(
            devices=devices,
            steamvr_running=steamvr_running,
            steamvr_processes=procs,
            safe_for_flash=safe_for_flash,
            safe_mode=safe_mode,
            target_device=target_device,
            block_reasons=block_reasons,
            watchman_v3_devices=watchman_v3_devices,
            other_vr_devices=other_vr_devices,
            app_devices=app_devices,
            bootloader_devices=bootloader_devices,
            process_check_failed=process_check_failed,
        )

    if len(watchman_v3_devices) == 0:
        reasons.append(_build_no_watchman_v3_reason(other_vr_devices))
        return _make_report(
            safe_for_flash=False,
            safe_mode="blocked",
            target_device=None,
            block_reasons=tuple(reasons),
        )

    if len(bootloader_devices) >= 2:
        reasons.append(
            f"Bootloader 모드(28DE:2301) 기기가 {len(bootloader_devices)}대 동시에 연결되어 있습니다. "
            "오플래싱 방지를 위해 복구할 Bootloader 기기 1대만 남기고 나머지를 분리해 주세요."
        )
        return _make_report(
            safe_for_flash=False,
            safe_mode="blocked",
            target_device=None,
            block_reasons=tuple(reasons),
        )

    collided_serials = find_app_serial_collisions(app_devices)
    if collided_serials:
        reasons.append(
            "서로 다른 물리 Watchman v3 기기가 동일한 시리얼 번호를 보고하고 있습니다(시리얼 충돌 — Fail-Closed 차단). "
            "오플래싱 방지를 위해 작업할 기기 1대만 연결해 주세요."
        )
        return _make_report(
            safe_for_flash=False,
            safe_mode="blocked",
            target_device=None,
            block_reasons=tuple(reasons),
        )

    # Resolve target candidate if explicitly selected or uniquely attached
    resolved_target: UsbSteamVrDevice | None = None
    if target_device_key is not None:
        resolved_target = next(
            (d for d in watchman_v3_devices if d.device_key == target_device_key),
            None,
        )
    elif len(watchman_v3_devices) == 1:
        resolved_target = watchman_v3_devices[0]

    if steamvr_running:
        return _make_report(
            safe_for_flash=False,
            safe_mode="blocked",
            target_device=resolved_target,
            block_reasons=tuple(reasons),
        )

    if target_device_key is not None:
        if resolved_target is None:
            reasons.append("선택한 대상 Watchman v3 기기를 현재 USB 목록에서 찾을 수 없습니다.")
            return _make_report(
                safe_for_flash=False,
                safe_mode="blocked",
                target_device=None,
                block_reasons=tuple(reasons),
            )
        if resolved_target.kind == "watchman_v3_app":
            if len(bootloader_devices) > 0:
                reasons.append(
                    "이미 Bootloader(28DE:2301) 상태인 기기가 함께 연결되어 있어 정상 기기 스왑을 차단합니다. "
                    "먼저 Bootloader 기기를 분리하거나 복구해 주세요."
                )
                return _make_report(
                    safe_for_flash=False,
                    safe_mode="blocked",
                    target_device=resolved_target,
                    block_reasons=tuple(reasons),
                )
            if len(app_devices) >= 2 and not is_unique_serial(resolved_target.serial):
                reasons.append(
                    "다중 Watchman v3 기기 공존 상태에서는 고유 시리얼이 없는 기기를 선별 스왑할 수 없습니다. "
                    "다른 Watchman v3 기기를 잠시 분리한 뒤 다시 시도해 주세요."
                )
                return _make_report(
                    safe_for_flash=False,
                    safe_mode="blocked",
                    target_device=resolved_target,
                    block_reasons=tuple(reasons),
                )
            return _make_report(
                safe_for_flash=True,
                safe_mode="ready_app",
                target_device=resolved_target,
                block_reasons=(),
            )
        return _make_report(
            safe_for_flash=True,
            safe_mode="ready_bootloader",
            target_device=resolved_target,
            block_reasons=(),
        )

    if len(watchman_v3_devices) == 1:
        assert resolved_target is not None
        mode = "ready_app" if resolved_target.kind == "watchman_v3_app" else "ready_bootloader"
        return _make_report(
            safe_for_flash=True,
            safe_mode=mode,
            target_device=resolved_target,
            block_reasons=(),
        )

    # Multiple Watchman v3 devices attached (<= 1 bootloader, no serial collisions, processes safe)
    return _make_report(
        safe_for_flash=True,
        safe_mode="ready_multi",
        target_device=None,
        block_reasons=(),
    )
