"""Automatic mode-switching battery monitoring engine (OpenVR wireless + Borealis wired HID)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from battery_monitor.analytics import (
    ChargeEstimate,
    ChargeIntegrator,
    ChargeSample,
    DischargeSample,
    compute_cycle_discharge_delta,
    compute_discharge_metrics,
)
from battery_monitor.config import MonitorSettings
from battery_monitor.openvr_poller import WirelessBackend, WirelessDeviceReading
from battery_monitor.process_guard import ProcessEnvironment, detect_process_environment
from battery_monitor.storage import BatteryStorage
from battery_monitor.watchman_battery_hid import WiredBackend, WiredBatteryReading

MODE_PAUSED_SWAPPER = "paused_swapper"
MODE_WIRELESS_OPENVR = "wireless_openvr"
MODE_WIRED_CHARGE = "wired_charge"
MODE_IDLE = "idle"


@dataclass(frozen=True)
class NotificationEvent:
    kind: str  # "low_warn" | "low_crit" | "early_drop" | "charge_complete"
    serial: str
    title: str
    message: str
    ts: float


@dataclass(frozen=True)
class LiveDeviceView:
    serial: str
    display_name: str
    model_name: str
    board_type: str
    device_class: str
    role: str
    source: str  # "wireless" | "wired"
    battery_pct: float
    is_charging: bool
    tracking_valid: bool | None
    rate_pct_per_hr: float | None
    estimated_remaining_min: float | None
    voltage_mv: int | None
    current_ma: int | None
    charger_state: str
    integrated_mah: float | None
    integrated_wh: float | None
    estimated_fcc_mah: float | None
    estimated_soh_pct: float | None
    charge_confidence: str
    software_cycles: float
    is_borealis: bool
    session_id: int | None
    recent_points: tuple[tuple[float, float], ...]  # (ts, pct) for live graph


@dataclass(frozen=True)
class EngineSnapshot:
    mode: str
    status_title: str
    status_detail: str
    ts: float
    devices: tuple[LiveDeviceView, ...]
    notifications: tuple[NotificationEvent, ...]
    process_env: ProcessEnvironment
    wired_bootloader_pause: bool = False


@dataclass
class _ActiveWirelessSession:
    session_id: int
    serial: str
    samples: list[DischargeSample] = field(default_factory=list)
    last_ts: float = 0.0
    last_pct: float | None = None
    last_is_charging: bool = False
    warn_notified: bool = False
    crit_notified: bool = False


@dataclass
class _PendingDisconnect:
    serial: str
    session_id: int
    disconnected_ts: float
    last_pct: float
    display_name: str


@dataclass
class _ActiveWiredCharge:
    session_id: int
    serial: str
    integrator: ChargeIntegrator
    last_ts: float = 0.0
    completion_notified: bool = False
    points: list[tuple[float, float]] = field(default_factory=list)


class BatteryMonitorEngine:
    """Deterministic single-tick monitoring engine for wireless OpenVR and wired Borealis HID."""

    def __init__(
        self,
        storage: BatteryStorage,
        settings: MonitorSettings,
        wireless_backend: WirelessBackend,
        wired_backend: WiredBackend,
        *,
        process_detector: Callable[[], ProcessEnvironment] = detect_process_environment,
    ) -> None:
        self.storage = storage
        self.settings = settings.clamped()
        self.wireless = wireless_backend
        self.wired = wired_backend
        self._detect_procs = process_detector

        self._wireless_sessions: dict[str, _ActiveWirelessSession] = {}
        self._pending_disconnects: dict[str, _PendingDisconnect] = {}
        self._wired_charges: dict[str, _ActiveWiredCharge] = {}
        self._wired_live_points: dict[str, list[tuple[float, float]]] = {}
        self._last_mode: str = MODE_IDLE

    def update_settings(self, settings: MonitorSettings) -> None:
        self.settings = settings.clamped()
        for active in self._wired_charges.values():
            active.integrator.min_delta_pct = self.settings.min_charge_delta_pct_for_wear

    def shutdown(self, now_ts: float | None = None) -> None:
        ts = time.time() if now_ts is None else now_ts
        self._close_all_wireless_sessions(ts, reason="app_shutdown")
        self._close_all_wired_sessions(ts, reason="app_shutdown")
        self.wireless.disconnect()

    def _close_wireless_session(
        self,
        serial: str,
        end_ts: float,
        *,
        reason: str = "",
    ) -> _ActiveWirelessSession | None:
        sess = self._wireless_sessions.pop(serial, None)
        if sess is None:
            return None
        metrics = compute_discharge_metrics(sess.samples)
        self.storage.update_session_metrics(
            sess.session_id,
            end_ts=end_ts,
            discharge_rate_pct_per_hr=metrics.rate_pct_per_hr,
            completed=(reason != "interrupted"),
            notes=reason,
        )
        return sess

    def _close_all_wireless_sessions(self, end_ts: float, *, reason: str = "") -> None:
        # Normal SteamVR exit cancels pending early-drop checks (not a battery fault)
        self._pending_disconnects.clear()
        for serial in list(self._wireless_sessions):
            self._close_wireless_session(serial, end_ts, reason=reason)

    def _close_wired_session(self, serial: str, end_ts: float, *, reason: str = "") -> None:
        active = self._wired_charges.pop(serial, None)
        if active is None:
            return
        if active.completion_notified:
            return
        est = active.integrator.estimate()
        self.storage.update_session_metrics(
            active.session_id,
            end_ts=end_ts,
            integrated_mah=est.integrated_mah,
            integrated_wh=est.integrated_wh,
            estimated_fcc_mah=est.estimated_fcc_mah,
            estimated_soh_pct=est.estimated_soh_pct,
            confidence=est.confidence,
            completed=est.completed,
            notes=reason,
        )

    def _close_all_wired_sessions(self, end_ts: float, *, reason: str = "") -> None:
        for serial in list(self._wired_charges):
            self._close_wired_session(serial, end_ts, reason=reason)

    def _handle_wireless_tick(
        self,
        now_ts: float,
        env: ProcessEnvironment,
    ) -> EngineSnapshot:
        # Ensure wired HID is completely idle whenever SteamVR is active
        self._close_all_wired_sessions(now_ts, reason="steamvr_started")
        notifications: list[NotificationEvent] = []

        if not self.wireless.is_available:
            return EngineSnapshot(
                mode=MODE_WIRELESS_OPENVR,
                status_title="SteamVR 감지됨 · OpenVR 모듈 미설치",
                status_detail=self.wireless.last_error or "openvr 패키지를 설치해 주세요.",
                ts=now_ts,
                devices=(),
                notifications=(),
                process_env=env,
            )

        if not self.wireless.is_connected:
            if not self.wireless.connect():
                return EngineSnapshot(
                    mode=MODE_WIRELESS_OPENVR,
                    status_title="SteamVR 연결 대기 중",
                    status_detail="SteamVR 런타임 초기화 완료를 기다리고 있습니다...",
                    ts=now_ts,
                    devices=(),
                    notifications=(),
                    process_env=env,
                )

        readings, quit_requested = self.wireless.poll(now_ts)
        if quit_requested:
            self._close_all_wireless_sessions(now_ts, reason="steamvr_quit")
            return EngineSnapshot(
                mode=MODE_IDLE,
                status_title="SteamVR 종료됨 · 대기 중",
                status_detail="SteamVR 종료를 감지해 OpenVR 연결을 안전하게 해제했습니다.",
                ts=now_ts,
                devices=(),
                notifications=(),
                process_env=env,
            )

        seen_serials: set[str] = set()
        live_views: list[LiveDeviceView] = []

        for r in readings:
            seen_serials.add(r.serial)
            # Reconnected before early-drop confirm window -> cancel pending early drop
            self._pending_disconnects.pop(r.serial, None)

            dev = self.storage.upsert_device(
                r.serial,
                model_name=r.model_name,
                board_type=r.board_type,
                device_class=r.device_class,
                role=r.role,
                last_seen_ts=r.ts,
                last_battery_pct=r.battery_pct,
                last_is_charging=r.is_charging,
                last_source="wireless",
            )

            sess = self._wireless_sessions.get(r.serial)
            if sess is None:
                sid = self.storage.start_session(
                    r.serial,
                    "wireless_discharge",
                    start_ts=r.ts,
                    start_pct=r.battery_pct,
                )
                sess = _ActiveWirelessSession(session_id=sid, serial=r.serial, last_ts=r.ts)
                self._wireless_sessions[r.serial] = sess

            dt_s = max(0.0, r.ts - sess.last_ts) if sess.samples else 0.0
            delta = compute_cycle_discharge_delta(
                sess.last_pct,
                r.battery_pct,
                is_charging=r.is_charging,
                dt_s=dt_s,
            )
            if delta > 0.0:
                self.storage.add_discharge_pct(r.serial, delta)
                dev = self.storage.get_device(r.serial) or dev

            self.storage.append_sample(
                sess.session_id,
                r.serial,
                ts=r.ts,
                battery_pct=r.battery_pct,
                is_charging=r.is_charging,
                tracking_valid=r.tracking_valid,
            )

            sess.samples.append(DischargeSample(ts=r.ts, battery_pct=r.battery_pct, is_charging=r.is_charging))
            if len(sess.samples) > 720:
                sess.samples = sess.samples[-720:]
            sess.last_ts = r.ts
            sess.last_pct = r.battery_pct
            sess.last_is_charging = r.is_charging

            metrics = compute_discharge_metrics(sess.samples)
            if metrics.rate_pct_per_hr is not None:
                self.storage.update_session_metrics(
                    sess.session_id,
                    discharge_rate_pct_per_hr=metrics.rate_pct_per_hr,
                )

            # Low-battery notifications (deduped per session)
            if r.is_charging or r.battery_pct >= self.settings.low_battery_warn_pct + 5:
                sess.warn_notified = False
                sess.crit_notified = False
            elif self.settings.enable_notifications and not r.is_charging:
                if r.battery_pct <= self.settings.low_battery_crit_pct and not sess.crit_notified:
                    sess.crit_notified = True
                    sess.warn_notified = True
                    notifications.append(
                        NotificationEvent(
                            kind="low_crit",
                            serial=r.serial,
                            title=f"배터리 매우 부족: {dev.display_name}",
                            message=f"{r.battery_pct:.0f}% 남음 — 곧 전원이 꺼질 수 있습니다.",
                            ts=r.ts,
                        )
                    )
                elif r.battery_pct <= self.settings.low_battery_warn_pct and not sess.warn_notified:
                    sess.warn_notified = True
                    rem_txt = (
                        f" (약 {int(round(metrics.estimated_remaining_min))}분 남음)"
                        if metrics.estimated_remaining_min is not None
                        else ""
                    )
                    notifications.append(
                        NotificationEvent(
                            kind="low_warn",
                            serial=r.serial,
                            title=f"배터리 부족: {dev.display_name}",
                            message=f"{r.battery_pct:.0f}% 남음{rem_txt}",
                            ts=r.ts,
                        )
                    )

            live_views.append(
                LiveDeviceView(
                    serial=r.serial,
                    display_name=dev.display_name,
                    model_name=dev.model_name,
                    board_type=dev.board_type,
                    device_class=dev.device_class,
                    role=dev.role,
                    source="wireless",
                    battery_pct=r.battery_pct,
                    is_charging=r.is_charging,
                    tracking_valid=r.tracking_valid,
                    rate_pct_per_hr=metrics.rate_pct_per_hr,
                    estimated_remaining_min=metrics.estimated_remaining_min,
                    voltage_mv=None,
                    current_ma=None,
                    charger_state="charging" if r.is_charging else "discharging",
                    integrated_mah=None,
                    integrated_wh=None,
                    estimated_fcc_mah=None,
                    estimated_soh_pct=None,
                    charge_confidence="",
                    software_cycles=dev.software_cycles,
                    is_borealis=dev.is_borealis,
                    session_id=sess.session_id,
                    recent_points=tuple((s.ts, s.battery_pct) for s in sess.samples[-180:]),
                )
            )

        # Handle wireless devices that disappeared while SteamVR stays running
        for serial in list(self._wireless_sessions):
            if serial in seen_serials:
                continue
            closed = self._close_wireless_session(serial, now_ts, reason="disconnected")
            if (
                closed is not None
                and not closed.last_is_charging
                and closed.last_pct is not None
                and closed.last_pct >= self.settings.early_drop_threshold_pct
                and len(closed.samples) >= 3
            ):
                dev = self.storage.get_device(serial)
                self._pending_disconnects[serial] = _PendingDisconnect(
                    serial=serial,
                    session_id=closed.session_id,
                    disconnected_ts=now_ts,
                    last_pct=closed.last_pct,
                    display_name=dev.display_name if dev else serial,
                )

        # Confirm pending early drops that stayed offline past the confirmation window
        for serial, pending in list(self._pending_disconnects.items()):
            if (now_ts - pending.disconnected_ts) >= self.settings.early_drop_confirm_s:
                self._pending_disconnects.pop(serial, None)
                self.storage.record_early_drop(serial, pending.session_id, pending.last_pct)
                if self.settings.enable_notifications:
                    notifications.append(
                        NotificationEvent(
                            kind="early_drop",
                            serial=serial,
                            title=f"배터리 조기 꺼짐 의심: {pending.display_name}",
                            message=(
                                f"잔량 {pending.last_pct:.0f}% 상태에서 갑자기 연결이 끊겼습니다. "
                                "배터리 열화(전압 강하) 징후일 수 있습니다."
                            ),
                            ts=now_ts,
                        )
                    )

        detail = (
            f"무선 기기 {len(live_views)}대 실시간 모니터링 및 방전 이력 기록 중"
            if live_views
            else "SteamVR 실행 중 · 배터리 지원 무선 기기 연결 대기"
        )
        return EngineSnapshot(
            mode=MODE_WIRELESS_OPENVR,
            status_title="무선 OpenVR 모니터링 중",
            status_detail=detail,
            ts=now_ts,
            devices=tuple(live_views),
            notifications=tuple(notifications),
            process_env=env,
        )

    def _handle_wired_tick(self, now_ts: float, env: ProcessEnvironment) -> EngineSnapshot:
        # SteamVR is not running -> close any wireless sessions cleanly
        if self._wireless_sessions or self.wireless.is_connected:
            self._close_all_wireless_sessions(now_ts, reason="steamvr_stopped")
            self.wireless.disconnect()

        if not self.settings.enable_wired_hid_charging:
            self._close_all_wired_sessions(now_ts, reason="wired_disabled")
            return EngineSnapshot(
                mode=MODE_IDLE,
                status_title="대기 중 (SteamVR 미실행)",
                status_detail="유선 Borealis 충전 측정이 설정에서 꺼져 있습니다.",
                ts=now_ts,
                devices=(),
                notifications=(),
                process_env=env,
            )

        if not self.wired.is_available:
            return EngineSnapshot(
                mode=MODE_IDLE,
                status_title="대기 중 (SteamVR 미실행)",
                status_detail="hidapi 모듈이 없어 유선 Borealis 충전 측정을 사용할 수 없습니다.",
                ts=now_ts,
                devices=(),
                notifications=(),
                process_env=env,
            )

        poll_res = self.wired.poll(now_ts)
        if poll_res.bootloader_present:
            self._close_all_wired_sessions(now_ts, reason="bootloader_detected")
            return EngineSnapshot(
                mode=MODE_PAUSED_SWAPPER,
                status_title="Bootloader(28DE:2301) 감지 · HID 일시정지",
                status_detail="펌웨어 복구/플래싱 간섭 방지를 위해 유선 USB 폴링을 멈췄습니다.",
                ts=now_ts,
                devices=(),
                notifications=(),
                process_env=env,
                wired_bootloader_pause=True,
            )

        seen_serials: set[str] = set()
        live_views: list[LiveDeviceView] = []
        notifications: list[NotificationEvent] = []

        for r in poll_res.readings:
            seen_serials.add(r.serial)
            dev = self.storage.upsert_device(
                r.serial,
                model_name=r.model_name,
                board_type=r.board_type,
                device_class=r.device_class,
                role=r.role,
                is_borealis=r.is_borealis,
                last_seen_ts=r.ts,
                last_battery_pct=r.battery_pct,
                last_is_charging=r.is_charging,
                last_source="wired",
            )

            pts = self._wired_live_points.setdefault(r.serial, [])
            pts.append((r.ts, r.battery_pct))
            if len(pts) > 360:
                pts[:] = pts[-360:]

            active = self._wired_charges.get(r.serial)
            # Start a wired charge integration session when actively charging
            should_track_charge = (
                active is not None
                or r.is_charging
                or r.charger_state in ("pre charging", "fast charging")
            )

            est: ChargeEstimate | None = None
            sid: int | None = None
            if should_track_charge:
                if active is None:
                    sid = self.storage.start_session(
                        r.serial,
                        "wired_charge",
                        start_ts=r.ts,
                        start_pct=r.battery_pct,
                    )
                    integrator = ChargeIntegrator(
                        design_capacity_mah=dev.effective_design_capacity_mah,
                        min_delta_pct=self.settings.min_charge_delta_pct_for_wear,
                    )
                    active = _ActiveWiredCharge(
                        session_id=sid,
                        serial=r.serial,
                        integrator=integrator,
                        last_ts=r.ts,
                    )
                    self._wired_charges[r.serial] = active
                else:
                    active.integrator.design_capacity_mah = dev.effective_design_capacity_mah

                sid = active.session_id
                active.last_ts = r.ts
                if active.completion_notified:
                    # Keep displaying the finalized charge measurement while still plugged in,
                    # without appending idle overnight samples to the completed session.
                    if r.battery_pct < 95.0 and r.charger_state in ("pre charging", "fast charging"):
                        del self._wired_charges[r.serial]
                        sid = self.storage.start_session(
                            r.serial,
                            "wired_charge",
                            start_ts=r.ts,
                            start_pct=r.battery_pct,
                        )
                        integrator = ChargeIntegrator(
                            design_capacity_mah=dev.effective_design_capacity_mah,
                            min_delta_pct=self.settings.min_charge_delta_pct_for_wear,
                        )
                        active = _ActiveWiredCharge(
                            session_id=sid,
                            serial=r.serial,
                            integrator=integrator,
                            last_ts=r.ts,
                        )
                        self._wired_charges[r.serial] = active
                    else:
                        est = active.integrator.estimate()

                if est is None:
                    active.points.append((r.ts, r.battery_pct))
                    if len(active.points) > 720:
                        active.points = active.points[-720:]

                    est = active.integrator.add_sample(
                        ChargeSample(
                            ts=r.ts,
                            battery_pct=r.battery_pct,
                            voltage_mv=r.voltage_mv,
                            current_ma=r.current_ma,
                            charger_state=r.charger_state,
                        )
                    )
                    self.storage.append_sample(
                        active.session_id,
                        r.serial,
                        ts=r.ts,
                        battery_pct=r.battery_pct,
                        is_charging=r.is_charging,
                        voltage_mv=r.voltage_mv,
                        current_ma=r.current_ma,
                        charger_state=r.charger_state,
                    )
                    self.storage.update_session_metrics(
                        active.session_id,
                        integrated_mah=est.integrated_mah,
                        integrated_wh=est.integrated_wh,
                        estimated_fcc_mah=est.estimated_fcc_mah,
                        estimated_soh_pct=est.estimated_soh_pct,
                        confidence=est.confidence,
                        completed=est.completed,
                    )

                    if est.completed and not active.completion_notified:
                        active.completion_notified = True
                        self.storage.update_session_metrics(
                            active.session_id,
                            end_ts=r.ts,
                            completed=True,
                            notes="charge_complete",
                        )
                        if self.settings.enable_notifications:
                            if est.estimated_soh_pct is not None and est.estimated_fcc_mah is not None:
                                msg = (
                                    f"완충 완료 · 투입 {est.integrated_mah:.0f} mAh "
                                    f"(추정 용량 {est.estimated_fcc_mah:.0f} mAh / 건강도 {est.estimated_soh_pct:.1f}%)"
                                )
                            else:
                                msg = f"완충 완료 · 투입 {est.integrated_mah:.0f} mAh (구간 {est.delta_pct:.0f}%)"
                            notifications.append(
                                NotificationEvent(
                                    kind="charge_complete",
                                    serial=r.serial,
                                    title=f"충전 완료: {dev.display_name}",
                                    message=msg,
                                    ts=r.ts,
                                )
                            )

            live_views.append(
                LiveDeviceView(
                    serial=r.serial,
                    display_name=dev.display_name,
                    model_name=dev.model_name,
                    board_type=dev.board_type,
                    device_class=dev.device_class,
                    role=dev.role,
                    source="wired",
                    battery_pct=r.battery_pct,
                    is_charging=r.is_charging,
                    tracking_valid=None,
                    rate_pct_per_hr=None,
                    estimated_remaining_min=None,
                    voltage_mv=r.voltage_mv,
                    current_ma=r.current_ma,
                    charger_state=r.charger_state or ("charging" if r.is_charging else "not charging"),
                    integrated_mah=est.integrated_mah if est else None,
                    integrated_wh=est.integrated_wh if est else None,
                    estimated_fcc_mah=est.estimated_fcc_mah if est else None,
                    estimated_soh_pct=est.estimated_soh_pct if est else None,
                    charge_confidence=est.confidence if est else "",
                    software_cycles=dev.software_cycles,
                    is_borealis=dev.is_borealis,
                    session_id=sid,
                    recent_points=tuple((active.points if active else pts)[-180:]),
                )
            )

        # Close wired sessions for unplugged devices
        for serial in list(self._wired_charges):
            if serial not in seen_serials:
                self._close_wired_session(serial, now_ts, reason="unplugged")
        for serial in list(self._wired_live_points):
            if serial not in seen_serials:
                self._wired_live_points.pop(serial, None)

        if live_views:
            charging_cnt = sum(1 for d in live_views if d.is_charging)
            detail = (
                f"USB 연결 Watchman 기기 {len(live_views)}대 감지 · {charging_cnt}대 충전 전류 적산 중"
                if charging_cnt
                else f"USB 연결 Watchman 기기 {len(live_views)}대 모니터링 중 (충전 완료/대기)"
            )
            return EngineSnapshot(
                mode=MODE_WIRED_CHARGE,
                status_title="유선 Borealis 충전 모니터링 중",
                status_detail=detail,
                ts=now_ts,
                devices=tuple(live_views),
                notifications=tuple(notifications),
                process_env=env,
            )

        return EngineSnapshot(
            mode=MODE_IDLE,
            status_title="대기 중",
            status_detail="SteamVR을 실행하면 무선 모니터링을, 트래커/인덱컨을 USB에 꽂으면 충전 용량 측정을 자동 시작합니다.",
            ts=now_ts,
            devices=(),
            notifications=(),
            process_env=env,
        )

    def tick(self, now_ts: float | None = None) -> EngineSnapshot:
        ts = time.time() if now_ts is None else now_ts
        env = self._detect_procs()

        # Priority 1: SteamVR running -> Wireless OpenVR mode (wired HID is never touched)
        if env.steamvr_running:
            snap = self._handle_wireless_tick(ts, env)
            self._last_mode = snap.mode
            return snap

        # Priority 2: Swapper / flashing utility / process check failure -> yield HID immediately
        if not env.wired_hid_allowed:
            if self._wireless_sessions or self.wireless.is_connected:
                self._close_all_wireless_sessions(ts, reason="steamvr_stopped")
                self.wireless.disconnect()
            self._close_all_wired_sessions(ts, reason="hid_yielded")
            if env.process_check_failed:
                title = "프로세스 확인 실패 · USB HID 일시정지"
                detail = "안전을 위해 프로세스 목록을 확인할 수 없을 때는 유선 USB 폴링을 중단합니다."
            else:
                procs = ", ".join(env.hid_blocking_processes) or "BorealisSwapper"
                title = "펌웨어 도구 실행 감지 · USB HID 일시정지"
                detail = f"충돌 방지를 위해 {procs} 종료 시까지 유선 USB 폴링을 자동 양보합니다."
            self._last_mode = MODE_PAUSED_SWAPPER
            return EngineSnapshot(
                mode=MODE_PAUSED_SWAPPER,
                status_title=title,
                status_detail=detail,
                ts=ts,
                devices=(),
                notifications=(),
                process_env=env,
            )

        # Priority 3: SteamVR off & Swapper off -> Wired Borealis HID charging monitor
        snap = self._handle_wired_tick(ts, env)
        self._last_mode = snap.mode
        return snap

    def next_poll_interval_s(self) -> float:
        if self._last_mode == MODE_WIRELESS_OPENVR:
            return self.settings.wireless_poll_interval_s
        if self._last_mode == MODE_WIRED_CHARGE:
            return self.settings.wired_poll_interval_s
        return self.settings.idle_poll_interval_s
