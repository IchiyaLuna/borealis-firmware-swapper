"""SteamVR USB HID device scanner and strict single-device safety interlock.

Prevents flashing whenever:
  - SteamVR (`vrmonitor` / `vrserver`) is running
  - Zero SteamVR devices are attached
  - More than ONE SteamVR/Lighthouse USB device (HMD, dongle, extra tracker/controller)
    is attached, preventing Issue #8 style accidental overwrites by `lighthouse_watchman_update -bw3/-mw3`.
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
TUNDRA_VID = 0x28DE  # Tundra trackers enumerate under Valve VID 0x28DE

STEAMVR_VIDS: frozenset[int] = frozenset({VALVE_VID, HTC_VID, BIGSCREEN_VID})

WATCHMAN_V3_APP_PID = 0x2300
WATCHMAN_V3_BOOTLOADER_PID = 0x2301

# Known Valve PIDs for friendly display
VALVE_PID_NAMES: dict[int, str] = {
    0x2300: "Watchman v3 장치 (Tracker / Index Controller)",
    0x2301: "Watchman v3 Bootloader (복구/플래싱 모드)",
    0x2101: "Watchman 무선 동글 / Steam Receiver",
    0x2102: "SteamVR HMD / Lighthouse Receiver",
    0x2012: "Watchman v2 (Vive 1.0 컨트롤러/트래커)",
    0x2000: "Vive / Watchman HMD Board",
    0x261A: "Valve Index HMD",
}

STEAMVR_PROCESS_NAMES: tuple[str, ...] = (
    "vrmonitor.exe",
    "vrserver.exe",
    "vrcompositor.exe",
    "vrmonitor",
    "vrserver",
)


@dataclass(frozen=True)
class RawHidEntry:
    vid: int
    pid: int
    serial: str
    product_string: str
    manufacturer_string: str
    interface_number: int
    path: str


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
    def display_label(self) -> str:
        if self.vid == VALVE_VID and self.pid in VALVE_PID_NAMES:
            base = VALVE_PID_NAMES[self.pid]
        elif self.product_string:
            base = self.product_string
        elif self.vid == HTC_VID:
            base = "HTC SteamVR / Vive USB 장치"
        elif self.vid == BIGSCREEN_VID:
            base = "Bigscreen Beyond HMD"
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
    if entry.serial and entry.serial not in ("?", ""):
        return f"{entry.vid:04x}:{entry.pid:04x}:{entry.serial}"
    # Windows HID path: \\?\hid#vid_28de&pid_2300&mi_00#7&123456&0&0000#{...}
    norm = entry.path.lower()
    m = re.sub(r"&mi_[0-9a-f]{2}", "", norm)
    # Strip trailing HID interface GUID and collection suffix if present
    m = re.sub(r"&col[0-9a-f]{2}", "", m)
    # Linux hidraw: keep sysfs USB device prefix if present
    m = re.sub(r":\d+\.\d+$", "", m)
    return f"{entry.vid:04x}:{entry.pid:04x}:{m}"


def _classify_usb_kind(vid: int, pid: int) -> str:
    if vid == VALVE_VID and pid == WATCHMAN_V3_APP_PID:
        return "watchman_v3_app"
    if vid == VALVE_VID and pid == WATCHMAN_V3_BOOTLOADER_PID:
        return "watchman_v3_bootloader"
    return "other_steamvr"


def group_steamvr_devices(entries: Iterable[RawHidEntry]) -> tuple[UsbSteamVrDevice, ...]:
    """Filter raw HID entries to SteamVR VIDs and deduplicate by physical device."""
    grouped: dict[str, list[RawHidEntry]] = {}
    for e in entries:
        if e.vid not in STEAMVR_VIDS:
            continue
        key = _physical_device_key(e)
        grouped.setdefault(key, []).append(e)

    devices: list[UsbSteamVrDevice] = []
    for key, items in sorted(grouped.items()):
        # Prefer interface 0 (or -1 on some Windows HID backends) as primary control interface
        items_sorted = sorted(items, key=lambda x: (0 if x.interface_number in (0, -1) else 1, x.interface_number))
        first = items_sorted[0]
        serial = next((x.serial for x in items_sorted if x.serial and x.serial != "?"), "?")
        product = next((x.product_string for x in items_sorted if x.product_string), "")
        mfg = next((x.manufacturer_string for x in items_sorted if x.manufacturer_string), "")
        kind = _classify_usb_kind(first.vid, first.pid)
        devices.append(
            UsbSteamVrDevice(
                device_key=key,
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
                uevent = open(f"{h}/device/uevent", encoding="utf-8", errors="replace").read()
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
            if vid not in STEAMVR_VIDS:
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
        if vid not in STEAMVR_VIDS:
            continue
        p = info.get("path", b"")
        path_str = p.decode("latin1") if isinstance(p, bytes) else str(p)
        out.append(
            RawHidEntry(
                vid=vid,
                pid=int(info.get("product_id", 0)),
                serial=str(info.get("serial_number") or "?"),
                product_string=str(info.get("product_string") or ""),
                manufacturer_string=str(info.get("manufacturer_string") or ""),
                interface_number=int(info.get("interface_number", 0)),
                path=path_str,
            )
        )
    return out


def detect_running_steamvr_processes() -> tuple[str, ...]:
    """Detect whether SteamVR server/monitor processes are currently running."""
    found: list[str] = []
    try:
        if sys.platform.startswith("win"):
            cp = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            lower_out = cp.stdout.lower()
            for name in ("vrmonitor.exe", "vrserver.exe", "vrcompositor.exe"):
                if f'"{name}"' in lower_out:
                    found.append(name)
        else:
            cp = subprocess.run(
                ["ps", "-eo", "comm"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            running = {line.strip().lower() for line in cp.stdout.splitlines()}
            for name in ("vrmonitor", "vrserver", "vrcompositor"):
                if name in running:
                    found.append(name)
    except OSError:
        pass
    return tuple(found)


def evaluate_interlock(
    entries: Iterable[RawHidEntry] | None = None,
    process_detector: Callable[[], tuple[str, ...]] = detect_running_steamvr_processes,
) -> InterlockReport:
    """Evaluate strict single-device + SteamVR-closed safety interlock."""
    raw_entries = list(enumerate_raw_hid()) if entries is None else list(entries)
    devices = group_steamvr_devices(raw_entries)
    procs = process_detector()
    steamvr_running = len(procs) > 0

    reasons: list[str] = []
    if steamvr_running:
        reasons.append(
            f"SteamVR 프로세스가 실행 중입니다 ({', '.join(procs)}). 플래싱 전 SteamVR을 완전히 종료해 주세요."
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
        others = ", ".join(d.display_label for d in devices)
        reasons.append(
            f"SteamVR USB 기기가 {len(devices)}대 동시에 연결되어 있습니다! "
            f"오플래싱 방지를 위해 대상 기기 1대만 남기고 HMD·동글·다른 트래커를 모두 분리해 주세요. "
            f"(감지됨: {others})"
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

    only = devices[0]
    if only.kind == "other_steamvr":
        reasons.append(
            f"연결된 기기({only.display_label})는 Watchman v3 트래커/컨트롤러가 아닙니다."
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
