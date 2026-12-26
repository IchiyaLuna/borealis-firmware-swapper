"""Pure-Python GUI view models and state transitions (zero PySide6 dependency for unittestability)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from borealis_swapper.config import STOCK_DUMP_SPECS
from borealis_swapper.core.device_db import ALL_PROFILES
from borealis_swapper.core.github_sync import UpstreamUpdateStatus
from borealis_swapper.core.state_store import InstalledVerdict, StateStore
from borealis_swapper.core.steamvr_locator import SteamVrInstallation, StockFirmwareSelection
from borealis_swapper.core.swap_engine import SwapResult
from borealis_swapper.core.usb_scanner import (
    VALVE_VID,
    WATCHMAN_V3_APP_PID,
    InterlockReport,
    UsbSteamVrDevice,
    classify_other_vr_role,
    is_unique_serial,
)
from borealis_swapper.core.watchman_hid import DeviceSnapshot


@dataclass(frozen=True)
class ScannedDeviceEntry:
    """Per-device scan snapshot & lock classification for each 28DE:2300 / 28DE:2301 unit."""

    usb_device: UsbSteamVrDevice
    snapshot: DeviceSnapshot | None
    verdict: InstalledVerdict | None
    inspect_error: str | None
    is_hmd_locked: bool
    is_unsupported_locked: bool
    is_swappable: bool
    lock_reason: str
    display_name: str
    known_bootloader_board: str | None = None

    @property
    def device_key(self) -> str:
        return self.usb_device.device_key

    @property
    def serial(self) -> str:
        if self.snapshot is not None and self.snapshot.serial and self.snapshot.serial != "?":
            return self.snapshot.serial
        return self.usb_device.serial

    @property
    def is_bootloader(self) -> bool:
        return self.usb_device.kind == "watchman_v3_bootloader"

    @property
    def detected_board_type(self) -> str | None:
        if (
            self.snapshot is not None
            and self.snapshot.is_swappable
            and self.snapshot.identity.profile is not None
        ):
            return self.snapshot.identity.profile.board_type
        if self.is_bootloader and self.known_bootloader_board:
            return self.known_bootloader_board
        return None


@dataclass(frozen=True)
class ScanOutcome:
    interlock: InterlockReport
    device_entries: tuple[ScannedDeviceEntry, ...] = ()
    other_vr_devices: tuple[UsbSteamVrDevice, ...] = ()
    scanned_at: int = 0
    # Convenience fields for single-target compatibility
    snapshot: DeviceSnapshot | None = None
    verdict: InstalledVerdict | None = None
    inspect_error: str | None = None


@dataclass(frozen=True)
class BadgeSpec:
    text: str
    tone: str  # "success" | "info" | "warn" | "danger" | "muted"


@dataclass(frozen=True)
class SafetyBannerModel:
    tone: str  # "safe" | "warn" | "blocked"
    title: str
    detail: str
    compact: bool


@dataclass(frozen=True)
class DeviceCardModel:
    device_key: str
    serial: str
    title: str
    subtitle: str
    category_icon: str
    firmware_badge: BadgeSpec
    update_badge: BadgeSpec | None
    radio_badge: BadgeSpec | None
    telemetry_text: str
    selectable: bool
    selected: bool
    locked: bool
    lock_badge_text: str
    lock_reason: str
    is_bootloader: bool
    board_type: str | None
    known_bootloader_board: str | None


@dataclass(frozen=True)
class OtherVrDeviceItem:
    device_key: str
    title: str
    role_label: str
    vid_pid: str


@dataclass(frozen=True)
class ActionReadinessModel:
    selected_device_key: str | None
    selected_title: str
    selected_serial: str
    selected_is_bootloader: bool
    effective_board_type: str | None
    show_bootloader_board_picker: bool
    has_lwu: bool
    borealis_files_ready: bool
    borealis_needs_auto_prepare: bool
    borealis_update_available: bool
    borealis_button_text: str
    borealis_enabled: bool
    stock_files_ready: bool
    stock_can_auto_download: bool
    stock_needs_auto_prepare: bool
    stock_allowed_by_bootloader_guard: bool
    stock_button_text: str
    stock_enabled: bool
    readiness_summary: str
    readiness_tone: str  # "safe" | "info" | "warn" | "muted"
    bootloader_guard_note: str
    can_manual_backup: bool
    stock_needs_manual_setup: bool = False


@dataclass(frozen=True)
class FocusViewState:
    mode: str  # "preparing" | "flashing" | "done" | "error"
    phase_badge: str
    phase_tone: str  # "info" | "warn" | "success" | "danger"
    headline: str
    subtext: str
    target_summary: str
    radio_note: str
    step_current: int
    step_total: int
    step_title: str
    percent: int  # -1 for indeterminate, 0..100 for determinate
    is_close_locked: bool
    is_sleep_inhibited: bool
    show_usb_warning: bool
    can_flash_another: bool
    warnings: tuple[str, ...] = ()
    error_detail: str = ""


def format_bytes_human(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "-"
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def _remote_commit_sha(store: StateStore, upstream: UpstreamUpdateStatus | None) -> tuple[str, str]:
    if upstream is not None:
        return upstream.remote_commit.sha, upstream.remote_commit.short_sha
    cached = store.get_upstream_check()
    return str(cached.get("remote_sha") or ""), str(cached.get("remote_short_sha") or "")


def pick_default_selected_device_key(
    entries: tuple[ScannedDeviceEntry, ...],
    prev_selected_key: str | None,
) -> str | None:
    """Keep previous selection if still present & swappable; else auto-select best candidate."""
    if prev_selected_key:
        for e in entries:
            if e.device_key == prev_selected_key and e.is_swappable:
                return e.device_key
    # Prefer bootloader recovery card first if one is waiting, otherwise first swappable app device
    for e in entries:
        if e.is_bootloader and e.is_swappable:
            return e.device_key
    for e in entries:
        if e.is_swappable:
            return e.device_key
    return None


def apply_swap_result_to_scan_outcome(
    outcome: ScanOutcome | None,
    result: SwapResult,
    *,
    completed_device_key: str | None = None,
) -> tuple[ScanOutcome | None, str]:
    """Immediately patch `last_scan` with the verified post-swap snapshot and verdict.

    Eliminates stale pre-flash device cards when returning to Home right after a swap
    (including Bootloader 28DE:2301 -> 28DE:2300 recovery transitions and unlocking any
    coexisting 28DE:2300 cards). Returns `(updated_outcome, updated_device_key)`.
    """
    post_snap = result.post_snapshot
    new_device_key = f"28de:2300:{result.serial}"
    if outcome is None:
        return None, new_device_key

    matched_idx: int | None = None
    was_bootloader_recovery = False
    for idx, entry in enumerate(outcome.device_entries):
        if completed_device_key and entry.device_key == completed_device_key:
            matched_idx = idx
            was_bootloader_recovery = entry.is_bootloader
            break
    if matched_idx is None:
        for idx, entry in enumerate(outcome.device_entries):
            if entry.serial == result.serial:
                matched_idx = idx
                was_bootloader_recovery = entry.is_bootloader
                break

    if matched_idx is None:
        return outcome, completed_device_key or new_device_key

    old_entry = outcome.device_entries[matched_idx]
    eff_path = post_snap.usb_path or old_entry.usb_device.primary_path
    if old_entry.is_bootloader:
        updated_usb = UsbSteamVrDevice(
            device_key=new_device_key,
            vid=VALVE_VID,
            pid=WATCHMAN_V3_APP_PID,
            serial=result.serial,
            product_string=old_entry.usb_device.product_string or "Watchman",
            manufacturer_string=old_entry.usb_device.manufacturer_string or "Valve",
            primary_path=eff_path,
            interface_paths=((0, eff_path),),
            kind="watchman_v3_app",
        )
    else:
        new_device_key = old_entry.device_key
        updated_usb = UsbSteamVrDevice(
            device_key=old_entry.device_key,
            vid=old_entry.usb_device.vid,
            pid=old_entry.usb_device.pid,
            serial=result.serial,
            product_string=old_entry.usb_device.product_string,
            manufacturer_string=old_entry.usb_device.manufacturer_string,
            primary_path=eff_path,
            interface_paths=old_entry.usb_device.interface_paths,
            kind="watchman_v3_app",
        )

    updated_entry = ScannedDeviceEntry(
        usb_device=updated_usb,
        snapshot=post_snap,
        verdict=result.verdict,
        inspect_error=None,
        is_hmd_locked=False,
        is_unsupported_locked=False,
        is_swappable=True,
        lock_reason="",
        display_name=post_snap.friendly_name,
        known_bootloader_board=None,
    )

    new_entries: list[ScannedDeviceEntry] = []
    for idx, entry in enumerate(outcome.device_entries):
        if idx == matched_idx:
            new_entries.append(updated_entry)
        elif (
            was_bootloader_recovery
            and not entry.is_hmd_locked
            and not entry.is_unsupported_locked
            and not entry.is_bootloader
            and entry.snapshot is not None
            and entry.snapshot.is_swappable
            and "Bootloader" in entry.lock_reason
        ):
            new_entries.append(
                ScannedDeviceEntry(
                    usb_device=entry.usb_device,
                    snapshot=entry.snapshot,
                    verdict=entry.verdict,
                    inspect_error=entry.inspect_error,
                    is_hmd_locked=False,
                    is_unsupported_locked=False,
                    is_swappable=True,
                    lock_reason="",
                    display_name=entry.display_name,
                    known_bootloader_board=entry.known_bootloader_board,
                )
            )
        else:
            new_entries.append(entry)

    updated_v3 = tuple(e.usb_device for e in new_entries)
    updated_all = updated_v3 + outcome.other_vr_devices
    updated_apps = tuple(d for d in updated_v3 if d.kind == "watchman_v3_app")
    updated_bls = tuple(d for d in updated_v3 if d.kind == "watchman_v3_bootloader")
    if not outcome.interlock.safe_for_flash:
        safe_mode = outcome.interlock.safe_mode
    elif len(updated_v3) > 1:
        safe_mode = "ready_multi"
    elif len(updated_apps) == 1:
        safe_mode = "ready_app"
    else:
        safe_mode = "ready_bootloader"

    updated_interlock = InterlockReport(
        devices=updated_all,
        steamvr_running=outcome.interlock.steamvr_running,
        steamvr_processes=outcome.interlock.steamvr_processes,
        safe_for_flash=outcome.interlock.safe_for_flash,
        safe_mode=safe_mode,
        target_device=updated_v3[0] if len(updated_v3) == 1 else None,
        block_reasons=outcome.interlock.block_reasons,
        watchman_v3_devices=updated_v3,
        other_vr_devices=outcome.other_vr_devices,
        app_devices=updated_apps,
        bootloader_devices=updated_bls,
        process_check_failed=outcome.interlock.process_check_failed,
    )
    first_entry = new_entries[0] if len(new_entries) == 1 else None
    updated_outcome = ScanOutcome(
        interlock=updated_interlock,
        device_entries=tuple(new_entries),
        other_vr_devices=outcome.other_vr_devices,
        scanned_at=outcome.scanned_at,
        snapshot=first_entry.snapshot if first_entry else None,
        verdict=first_entry.verdict if first_entry else None,
        inspect_error=first_entry.inspect_error if first_entry else None,
    )
    return updated_outcome, new_device_key


def build_safety_banner_model(outcome: ScanOutcome | None) -> SafetyBannerModel:
    if outcome is None:
        return SafetyBannerModel(
            tone="warn",
            title="연결된 VR 기기를 확인하고 있습니다...",
            detail="잠시만 기다려 주세요.",
            compact=True,
        )
    rep = outcome.interlock
    if rep.process_check_failed:
        return SafetyBannerModel(
            tone="blocked",
            title="VR 프로세스 상태를 확인할 수 없어 스왑이 잠겨 있습니다",
            detail=rep.block_reasons[0] if rep.block_reasons else "시스템 권한을 확인해 주세요.",
            compact=False,
        )
    if rep.steamvr_running:
        procs = ", ".join(rep.steamvr_processes)
        return SafetyBannerModel(
            tone="blocked",
            title="SteamVR 또는 VR 유틸리티를 먼저 종료해 주세요",
            detail=f"감지된 프로그램: {procs} — 종료하면 자동으로 스왑이 활성화됩니다.",
            compact=False,
        )
    if len(rep.bootloader_devices) >= 2:
        return SafetyBannerModel(
            tone="blocked",
            title=f"복구 모드(Bootloader) 기기가 {len(rep.bootloader_devices)}대 동시에 연결되어 있습니다",
            detail="안전을 위해 복구할 Bootloader 기기 1대만 남기고 나머지를 분리해 주세요.",
            compact=False,
        )
    if not rep.safe_for_flash and rep.watchman_v3_devices:
        return SafetyBannerModel(
            tone="blocked",
            title="안전 인터락에 의해 스왑이 차단되었습니다",
            detail=" ".join(rep.block_reasons),
            compact=False,
        )
    if not rep.watchman_v3_devices:
        other_cnt = len(rep.other_vr_devices)
        detail = (
            f"기타 VR 장치 {other_cnt}대는 꽂아 두셔도 됩니다. 작업할 트래커 또는 컨트롤러를 USB 데이터 케이블로 연결하세요."
            if other_cnt > 0
            else "작업할 Vive Tracker 3.0 · 2.0(2018) 또는 Valve Index Controller를 USB 데이터 케이블로 연결하세요."
        )
        return SafetyBannerModel(
            tone="warn",
            title="스왑 가능한 트래커·컨트롤러를 기다리는 중",
            detail=detail,
            compact=True,
        )

    swappable_cnt = sum(1 for e in outcome.device_entries if e.is_swappable)
    if len(rep.bootloader_devices) == 1 and len(rep.app_devices) > 0:
        return SafetyBannerModel(
            tone="warn",
            title="복구 모드(Bootloader) 기기가 연결되어 있습니다",
            detail="먼저 Bootloader 기기를 복구하거나 분리하면 다른 정상 기기도 스왑할 수 있습니다.",
            compact=False,
        )
    if swappable_cnt == 0:
        return SafetyBannerModel(
            tone="warn",
            title="지원 기기 대기 중 (감지된 기기는 보호 잠금 또는 미지원 대상)",
            detail="Vive Tracker 3.0 · 2.0(2018) 또는 Valve Index Controller를 USB 데이터 케이블로 연결해 주세요.",
            compact=True,
        )
    return SafetyBannerModel(
        tone="safe",
        title=f"안전 준비 완료 · 스왑 가능 기기 {swappable_cnt}대",
        detail="SteamVR 종료 확인됨 · 무선 동글과 HMD는 연결을 유지해도 안전합니다.",
        compact=True,
    )


def _category_icon_for_entry(entry: ScannedDeviceEntry) -> str:
    if entry.is_bootloader:
        return "🛠️"
    if entry.is_hmd_locked:
        return "🥽"
    bt = entry.detected_board_type
    if bt in ("vive_tracker_ver3", "vive_tracker"):
        return "🎯"
    if bt == "index_controller":
        return "🎮"
    return "🔌"


def _device_friendly_title(entry: ScannedDeviceEntry) -> str:
    if entry.is_bootloader:
        if entry.known_bootloader_board and entry.known_bootloader_board in ALL_PROFILES:
            prof = ALL_PROFILES[entry.known_bootloader_board]
            return f"{prof.display_name} (복구 모드)"
        return "Watchman v3 복구 모드"
    snap = entry.snapshot
    if snap is not None:
        if snap.is_hmd:
            return snap.friendly_name
        if snap.identity.profile is not None:
            name = snap.identity.profile.display_name
            if snap.identity.hand == "Left":
                return f"{name} (왼손)"
            if snap.identity.hand == "Right":
                return f"{name} (오른손)"
            return name
        return snap.friendly_name
    return entry.display_name


def _firmware_and_update_badges(
    entry: ScannedDeviceEntry,
    store: StateStore,
    upstream: UpstreamUpdateStatus | None,
) -> tuple[BadgeSpec, BadgeSpec | None]:
    if entry.is_bootloader:
        return BadgeSpec("복구 모드 (Bootloader 28DE:2301)", "warn"), None
    if entry.is_hmd_locked:
        return BadgeSpec("유선 HMD · 스왑 대상 아님", "muted"), None
    if entry.is_unsupported_locked:
        return BadgeSpec("미지원 기종", "muted"), None
    if entry.snapshot is None or entry.verdict is None:
        if entry.inspect_error:
            return BadgeSpec("상태 확인 재시도 필요", "warn"), None
        if entry.lock_reason and "확인하는 중" in entry.lock_reason:
            return BadgeSpec("연결됨 · 상태 확인 중...", "info"), None
        return BadgeSpec("상태 확인 대기 중", "muted"), None

    v = entry.verdict
    snap = entry.snapshot
    remote_sha, remote_short = _remote_commit_sha(store, upstream)
    bt = entry.detected_board_type or ""
    latest_local = store.latest_build(bt) if bt else None
    inst_sha = (v.installed_commit_sha or "").lower()

    update_badge: BadgeSpec | None = None
    if snap.is_borealis:
        if inst_sha and remote_sha:
            if inst_sha == remote_sha.lower():
                update_badge = BadgeSpec(f"최신 ({v.installed_short_sha})", "success")
            else:
                update_badge = BadgeSpec(
                    f"업데이트 가능 ({v.installed_short_sha} → {remote_short})",
                    "info",
                )
        elif inst_sha and latest_local and str(latest_local.get("commit_sha") or "").lower() != inst_sha:
            update_badge = BadgeSpec(
                f"업데이트 가능 (→ {latest_local['short_sha']})",
                "info",
            )
        elif v.installed_short_sha:
            update_badge = BadgeSpec(f"커밋 {v.installed_short_sha}", "muted")

    prof = ALL_PROFILES.get(bt)
    uses_unpatched_sleep = bool(prof is not None and prof.requires_unpatched_fpga_for_sleep)
    if v.mode == "borealis_aurora":
        fw_badge = BadgeSpec(
            "Borealis + v2.26 절전 적용" if uses_unpatched_sleep else "Borealis + Aurora 절전 적용",
            "success",
        )
    elif v.mode == "borealis_no_aurora":
        fw_badge = BadgeSpec(
            "Borealis (FPGA v2.26 필요 · 절전 꺼짐)" if uses_unpatched_sleep else "Borealis (순정 FPGA · 절전 꺼짐)",
            "warn",
        )
    elif v.mode == "stock":
        fw_badge = BadgeSpec("순정 SteamVR 펌웨어", "muted")
    else:
        fw_badge = BadgeSpec("혼합 / 미확인 펌웨어", "warn")
    return fw_badge, update_badge


def _radio_badge_for_entry(entry: ScannedDeviceEntry) -> BadgeSpec | None:
    if entry.snapshot is None or entry.is_hmd_locked or entry.is_unsupported_locked:
        return None
    radio = entry.snapshot.radio_status
    if radio.kind == "doorman":
        return BadgeSpec("Doorman 라디오 · 유지됨", "info")
    if radio.kind == "stock":
        return BadgeSpec("순정 라디오 · 유지됨", "muted")
    if radio.kind == "custom_or_unknown":
        return BadgeSpec("커스텀 라디오 · 유지됨", "muted")
    return None


def _telemetry_summary(entry: ScannedDeviceEntry) -> str:
    snap = entry.snapshot
    if snap is None or entry.is_hmd_locked or entry.is_unsupported_locked:
        return ""
    parts: list[str] = []
    if snap.battery and snap.battery.percent is not None:
        parts.append(f"배터리 {snap.battery.percent}%")
    if snap.beam_status:
        if snap.beam_status.fpga_can_sleep and snap.beam_status.mode == "on":
            parts.append("절전 활성")
        elif not snap.beam_status.fpga_can_sleep:
            parts.append("절전 미적용")
    return " · ".join(parts)


def build_device_card_models(
    outcome: ScanOutcome | None,
    *,
    selected_device_key: str | None,
    store: StateStore,
    upstream: UpstreamUpdateStatus | None,
) -> tuple[DeviceCardModel, ...]:
    if outcome is None:
        return ()
    cards: list[DeviceCardModel] = []
    for entry in outcome.device_entries:
        fw_badge, upd_badge = _firmware_and_update_badges(entry, store, upstream)
        radio_badge = _radio_badge_for_entry(entry)
        locked = not entry.is_swappable
        lock_badge = ""
        if entry.is_hmd_locked:
            lock_badge = "HMD 보호 잠금"
        elif entry.is_unsupported_locked:
            lock_badge = "미지원 · 보호 잠금"
        elif locked and entry.lock_reason:
            lock_badge = "확인 중..." if "확인하는 중" in entry.lock_reason else "일시 잠금"

        serial_disp = entry.serial if entry.serial and entry.serial != "?" else "시리얼 미표기"
        subtitle = (
            f"S/N {serial_disp}"
            if not entry.is_bootloader
            else f"S/N {serial_disp} · 28DE:2301"
        )
        cards.append(
            DeviceCardModel(
                device_key=entry.device_key,
                serial=serial_disp,
                title=_device_friendly_title(entry),
                subtitle=subtitle,
                category_icon=_category_icon_for_entry(entry),
                firmware_badge=fw_badge,
                update_badge=upd_badge,
                radio_badge=radio_badge,
                telemetry_text=_telemetry_summary(entry),
                selectable=entry.is_swappable,
                selected=(entry.is_swappable and entry.device_key == selected_device_key),
                locked=locked,
                lock_badge_text=lock_badge,
                lock_reason=entry.lock_reason,
                is_bootloader=entry.is_bootloader,
                board_type=entry.detected_board_type,
                known_bootloader_board=entry.known_bootloader_board,
            )
        )
    return tuple(cards)


def build_other_vr_items(outcome: ScanOutcome | None) -> tuple[OtherVrDeviceItem, ...]:
    if outcome is None:
        return ()
    role_names = {
        "doorman_dongle": "Doorman 동글",
        "watchman_radio": "무선 리시버",
        "hmd": "VR 헤드셋",
        "watchman_v2": "Watchman v2",
        "other_vr": "기타 VR 장치",
    }
    items: list[OtherVrDeviceItem] = []
    for d in outcome.other_vr_devices:
        role = classify_other_vr_role(d)
        items.append(
            OtherVrDeviceItem(
                device_key=d.device_key,
                title=d.display_label,
                role_label=role_names.get(role, "기타 VR 장치"),
                vid_pid=f"{d.vid:04X}:{d.pid:04X}",
            )
        )
    return tuple(items)


def evaluate_action_readiness(
    *,
    outcome: ScanOutcome | None,
    selected_device_key: str | None,
    bootloader_board_choice: str,
    store: StateStore,
    steamvr: SteamVrInstallation | None,
    stock_cache: dict[str, StockFirmwareSelection],
    upstream: UpstreamUpdateStatus | None,
) -> ActionReadinessModel:
    has_lwu = steamvr is not None and steamvr.lwu_exe is not None
    selected_entry: ScannedDeviceEntry | None = None
    if outcome is not None and selected_device_key:
        selected_entry = next(
            (e for e in outcome.device_entries if e.device_key == selected_device_key),
            None,
        )

    if selected_entry is None or not selected_entry.is_swappable:
        return ActionReadinessModel(
            selected_device_key=None,
            selected_title="선택된 기기 없음",
            selected_serial="-",
            selected_is_bootloader=False,
            effective_board_type=None,
            show_bootloader_board_picker=False,
            has_lwu=has_lwu,
            borealis_files_ready=False,
            borealis_needs_auto_prepare=False,
            borealis_update_available=False,
            borealis_button_text="Borealis 절전 펌웨어 적용",
            borealis_enabled=False,
            stock_files_ready=False,
            stock_can_auto_download=False,
            stock_needs_auto_prepare=False,
            stock_allowed_by_bootloader_guard=False,
            stock_button_text="순정 SteamVR로 되돌리기",
            stock_enabled=False,
            readiness_summary=(
                "SteamVR 경로가 확인되지 않았습니다. 아래 'SteamVR 폴더 지정' 또는 '고급 · 진단'에서 SteamVR 폴더를 지정해 주세요."
                if not has_lwu
                else "위 목록에서 스왑할 Vive Tracker 3.0 · 2.0(2018) 또는 Index Controller 카드를 선택하세요."
            ),
            readiness_tone="warn" if not has_lwu else "muted",
            bootloader_guard_note="",
            can_manual_backup=False,
        )

    is_bl = selected_entry.is_bootloader
    bt = (
        selected_entry.detected_board_type
        if (not is_bl and selected_entry.detected_board_type)
        else bootloader_board_choice
    )
    if bt not in ALL_PROFILES:
        bt = "vive_tracker_ver3"

    # Borealis + Aurora readiness
    latest_b = store.latest_build(bt)
    aur_entry = store.get_aurora_info().get("files", {}).get(bt, {})
    borealis_files_ready = bool(
        latest_b
        and Path(str(latest_b.get("fw_path") or "")).is_file()
        and aur_entry.get("path")
        and Path(str(aur_entry.get("path") or "")).is_file()
    )

    remote_sha, _remote_short = _remote_commit_sha(store, upstream)
    snap = selected_entry.snapshot
    verdict = selected_entry.verdict
    local_build_sha = str(latest_b.get("commit_sha") or "").lower() if latest_b else ""
    device_borealis_outdated = False
    if snap is not None and verdict is not None and snap.is_borealis:
        inst_sha = (verdict.installed_commit_sha or "").lower()
        if verdict.mode == "borealis_no_aurora":
            device_borealis_outdated = True
        elif inst_sha and remote_sha and inst_sha != remote_sha.lower():
            device_borealis_outdated = True
        elif inst_sha and local_build_sha and local_build_sha != inst_sha:
            device_borealis_outdated = True

    # Always pull & build fresh whenever local build/Aurora is missing OR behind upstream master,
    # regardless of whether the target device currently runs Stock, Borealis, or Bootloader.
    upstream_ahead_of_local = bool(
        (upstream is not None and upstream.any_update_available)
        or (remote_sha and local_build_sha != remote_sha.lower())
    )
    borealis_needs_auto_prepare = has_lwu and (
        (not borealis_files_ready) or upstream_ahead_of_local
    )

    if not has_lwu:
        borealis_btn_text = "Borealis 절전 펌웨어 적용"
    elif is_bl:
        if not borealis_files_ready:
            borealis_btn_text = "Borealis 준비 후 안전 복구"
        elif borealis_needs_auto_prepare:
            borealis_btn_text = "최신 Borealis 빌드 후 안전 복구"
        else:
            borealis_btn_text = "Borealis로 안전 복구"
    elif device_borealis_outdated:
        borealis_btn_text = (
            "최신 Borealis 빌드 후 업데이트"
            if borealis_needs_auto_prepare
            else "Borealis 최신 버전으로 업데이트"
        )
    elif borealis_needs_auto_prepare and borealis_files_ready:
        borealis_btn_text = "최신 Borealis 빌드 후 적용"
    elif borealis_files_ready:
        borealis_btn_text = "Borealis 절전 펌웨어 적용"
    else:
        borealis_btn_text = "Borealis 준비 후 바로 적용"

    # Stock readiness + Blind Bootloader Stock Guard
    stock_sel = stock_cache.get(bt)
    stock_files_ready = bool(stock_sel and stock_sel.is_complete)
    stock_can_auto_download = bt in STOCK_DUMP_SPECS

    stock_allowed_bl = True
    bl_guard_note = ""
    if is_bl:
        raw_sn = selected_entry.usb_device.serial
        known_bt = store.get_known_device_board(raw_sn) if is_unique_serial(raw_sn) else None
        stock_allowed_bl = known_bt == bt
        if not stock_allowed_bl:
            bl_guard_note = (
                "미확인 Bootloader 기기는 하드웨어 보호를 위해 순정 롤백이 잠겨 있습니다. "
                "먼저 'Borealis로 안전 복구'로 기종(HWID)을 자동 검증한 뒤 순정으로 되돌릴 수 있습니다."
            )

    stock_needs_auto_prepare = (
        has_lwu and stock_allowed_bl and (not stock_files_ready) and stock_can_auto_download
    )
    stock_needs_manual_setup = (
        has_lwu and stock_allowed_bl and (not stock_files_ready) and (not stock_can_auto_download)
    )
    if stock_files_ready or not stock_can_auto_download:
        stock_btn_text = "순정 SteamVR로 되돌리기"
    else:
        stock_btn_text = "순정 다운로드 후 되돌리기"

    borealis_enabled = has_lwu
    stock_enabled = has_lwu and stock_allowed_bl and (stock_files_ready or stock_can_auto_download)

    prof_sel = ALL_PROFILES.get(bt)
    borealis_pair_label = (
        "Borealis + CB132 v2.26"
        if (prof_sel is not None and prof_sel.requires_unpatched_fpga_for_sleep)
        else "Borealis + Aurora"
    )

    if not has_lwu:
        summary = "SteamVR(lighthouse_watchman_update.exe)을 찾지 못했습니다. 'SteamVR 폴더 지정'으로 설치 폴더를 선택해 주세요."
        tone = "warn"
    elif is_bl and not stock_allowed_bl:
        summary = "Bootloader 복구 모드: 실제 기종을 선택한 뒤 'Borealis로 안전 복구'를 진행하세요."
        tone = "warn"
    elif borealis_files_ready and not borealis_needs_auto_prepare and stock_files_ready:
        summary = f"{borealis_pair_label} 및 순정 펌웨어가 모두 준비되어 즉시 스왑할 수 있습니다."
        tone = "safe"
    elif borealis_files_ready and borealis_needs_auto_prepare and stock_files_ready:
        summary = (
            "GitHub 최신 Borealis/Aurora 업데이트가 있어 적용 시 자동 빌드 후 진행합니다 · "
            "순정 복구는 즉시 가능합니다."
        )
        tone = "info"
    elif stock_needs_manual_setup and (not borealis_files_ready or borealis_needs_auto_prepare):
        summary = (
            "Borealis 적용 클릭 시 최신 빌드 후 바로 진행합니다 · "
            "순정 복구는 SteamVR 폴더 재지정 또는 '순정 .fw 직접 지정'이 필요합니다."
        )
        tone = "info"
    elif stock_needs_manual_setup:
        summary = (
            f"{borealis_pair_label} 준비 완료 · "
            "순정 복구에는 SteamVR 폴더 재지정 또는 '순정 .fw 직접 지정'이 필요합니다."
        )
        tone = "info"
    elif (not borealis_files_ready or borealis_needs_auto_prepare) and not stock_files_ready:
        summary = "원하는 버튼을 누르면 최신 펌웨어 준비(빌드/다운로드) 후 스왑으로 자동 이어집니다."
        tone = "info"
    elif not borealis_files_ready or borealis_needs_auto_prepare:
        summary = "순정 펌웨어 준비 완료 · Borealis 적용 클릭 시 최신 빌드 후 바로 진행합니다."
        tone = "info"
    else:
        summary = f"{borealis_pair_label} 준비 완료 · 순정 복구 클릭 시 공식 덤프 검증 다운로드 후 바로 진행합니다."
        tone = "safe"

    can_manual_backup = (not is_bl) and (snap is not None) and selected_entry.is_swappable
    return ActionReadinessModel(
        selected_device_key=selected_entry.device_key,
        selected_title=_device_friendly_title(selected_entry),
        selected_serial=selected_entry.serial,
        selected_is_bootloader=is_bl,
        effective_board_type=bt,
        show_bootloader_board_picker=is_bl,
        has_lwu=has_lwu,
        borealis_files_ready=borealis_files_ready,
        borealis_needs_auto_prepare=borealis_needs_auto_prepare,
        borealis_update_available=device_borealis_outdated,
        borealis_button_text=borealis_btn_text,
        borealis_enabled=borealis_enabled,
        stock_files_ready=stock_files_ready,
        stock_can_auto_download=stock_can_auto_download,
        stock_needs_auto_prepare=stock_needs_auto_prepare,
        stock_allowed_by_bootloader_guard=stock_allowed_bl,
        stock_button_text=stock_btn_text,
        stock_enabled=stock_enabled,
        readiness_summary=summary,
        readiness_tone=tone,
        bootloader_guard_note=bl_guard_note,
        can_manual_backup=can_manual_backup,
        stock_needs_manual_setup=stock_needs_manual_setup,
    )


def compute_overall_swap_percent(
    step: int,
    total_steps: int,
    lwu_percent: int | None = None,
) -> int:
    """Map 6-step swap progress + fine-grained lwu `%` inside flashing steps 3 & 4 into 0..100."""
    if total_steps <= 0:
        return 0
    step_clamped = max(0, min(step, total_steps))
    if step_clamped == 0:
        return 0
    # Weight each of the 6 steps so the two flashing steps (3 & 4) cover the bulk of the bar
    ranges: dict[int, tuple[int, int]] = {
        1: (2, 8),
        2: (8, 16),
        3: (16, 52),
        4: (52, 88),
        5: (88, 95),
        6: (95, 99),
    }
    lo, hi = ranges.get(step_clamped, (int((step_clamped - 1) * 100 / total_steps), 99))
    if lwu_percent is not None and step_clamped in (3, 4):
        pct = max(0, min(100, lwu_percent))
        return lo + int((hi - lo) * pct / 100)
    return lo


def make_preparing_focus_state(
    *,
    headline: str,
    target_summary: str,
    radio_note: str = "",
    will_chain_swap: bool = False,
) -> FocusViewState:
    sub = (
        "GitHub에서 최신 펌웨어를 검증·준비 중입니다. 아직 기기에 기록되지 않았으며, 준비가 끝나면 자동으로 플래싱 단계로 넘어갑니다."
        if will_chain_swap
        else "GitHub에서 펌웨어를 검증·준비 중입니다. 아직 기기에 기록하지 않습니다."
    )
    return FocusViewState(
        mode="preparing",
        phase_badge="펌웨어 준비 중 · 아직 기기에 기록하지 않음",
        phase_tone="info",
        headline=headline,
        subtext=sub,
        target_summary=target_summary,
        radio_note=radio_note,
        step_current=0,
        step_total=0,
        step_title="준비 작업을 시작하는 중...",
        percent=-1,
        is_close_locked=True,
        is_sleep_inhibited=True,
        show_usb_warning=False,
        can_flash_another=False,
    )


def make_flashing_focus_state(
    *,
    headline: str,
    target_summary: str,
    radio_note: str = "",
) -> FocusViewState:
    return FocusViewState(
        mode="flashing",
        phase_badge="플래싱 진행 중 · USB 분리 금지",
        phase_tone="warn",
        headline=headline,
        subtext="기기의 펌웨어를 안전하게 교체하고 해시(CRC-32)를 검증합니다.",
        target_summary=target_summary,
        radio_note=radio_note,
        step_current=0,
        step_total=6,
        step_title="플래싱 사전 검증 준비 중...",
        percent=0,
        is_close_locked=True,
        is_sleep_inhibited=True,
        show_usb_warning=True,
        can_flash_another=False,
    )


def make_done_focus_state(
    *,
    headline: str,
    subtext: str,
    target_summary: str,
    radio_note: str = "",
    warnings: tuple[str, ...] = (),
    can_flash_another: bool = True,
) -> FocusViewState:
    return FocusViewState(
        mode="done",
        phase_badge="완료 · 사후 검증 통과",
        phase_tone="success",
        headline=headline,
        subtext=subtext,
        target_summary=target_summary,
        radio_note=radio_note,
        step_current=6,
        step_total=6,
        step_title="모든 단계가 안전하게 완료되었습니다.",
        percent=100,
        is_close_locked=False,
        is_sleep_inhibited=False,
        show_usb_warning=False,
        can_flash_another=can_flash_another,
        warnings=warnings,
    )


def make_error_focus_state(
    *,
    headline: str,
    error_detail: str,
    target_summary: str,
    was_flashing: bool,
) -> FocusViewState:
    sub = (
        "플래싱이 중단되었습니다. 기기가 빨간 LED 고속 점멸(Bootloader 모드) 상태라면 다시 연결한 채 안전 복구를 재시도할 수 있습니다."
        if was_flashing
        else "펌웨어 준비 중 오류가 발생했습니다. 기기는 변경되지 않았습니다."
    )
    return FocusViewState(
        mode="error",
        phase_badge="작업 중단 · 오류 발생",
        phase_tone="danger",
        headline=headline,
        subtext=sub,
        target_summary=target_summary,
        radio_note="",
        step_current=0,
        step_total=6,
        step_title="아래 오류 내용을 확인해 주세요.",
        percent=0,
        is_close_locked=False,
        is_sleep_inhibited=False,
        show_usb_warning=False,
        can_flash_another=False,
        error_detail=error_detail,
    )
