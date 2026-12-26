"""Wireless OpenVR background battery poller (SteamVR VRApplication_Background)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Protocol

from battery_monitor.config import infer_board_type_from_model

_TRACKER_ROLE_LABELS: dict[str, str] = {
    "vive_tracker_waist": "허리 (Waist)",
    "vive_tracker_chest": "가슴 (Chest)",
    "vive_tracker_left_foot": "왼발 (Left Foot)",
    "vive_tracker_right_foot": "오른발 (Right Foot)",
    "vive_tracker_left_knee": "왼쪽 무릎 (Left Knee)",
    "vive_tracker_right_knee": "오른쪽 무릎 (Right Knee)",
    "vive_tracker_left_elbow": "왼쪽 팔꿈치 (Left Elbow)",
    "vive_tracker_right_elbow": "오른쪽 팔꿈치 (Right Elbow)",
    "vive_tracker_left_shoulder": "왼쪽 어깨 (Left Shoulder)",
    "vive_tracker_right_shoulder": "오른쪽 어깨 (Right Shoulder)",
    "vive_tracker_handed": "손 (Handed)",
    "vive_tracker_camera": "카메라 (Camera)",
    "vive_tracker_keyboard": "키보드 (Keyboard)",
}


@dataclass(frozen=True)
class WirelessDeviceReading:
    serial: str
    model_name: str
    board_type: str
    device_class: str  # "controller" | "tracker" | "hmd" | "other"
    role: str
    battery_pct: float
    is_charging: bool
    is_wireless: bool
    tracking_valid: bool | None
    ts: float


class WirelessBackend(Protocol):
    @property
    def is_available(self) -> bool: ...

    @property
    def is_connected(self) -> bool: ...

    @property
    def last_error(self) -> str: ...

    def connect(self) -> bool: ...

    def disconnect(self) -> None: ...

    def poll(self, now_ts: float | None = None) -> tuple[list[WirelessDeviceReading], bool]:
        """Return `(readings, quit_requested)`."""
        ...


def _friendly_role_from_controller_type(ctrl_type: str) -> str:
    ct = (ctrl_type or "").strip().lower()
    if ct in _TRACKER_ROLE_LABELS:
        return _TRACKER_ROLE_LABELS[ct]
    if ct.startswith("vive_tracker_"):
        tail = ct.removeprefix("vive_tracker_").replace("_", " ").strip()
        return tail.title()
    return ""


class OpenVrWirelessBackend:
    """Connects to an already-running SteamVR server in VRApplication_Background mode."""

    def __init__(self) -> None:
        self._vr_system: object | None = None
        self._last_error: str = ""
        try:
            import openvr  # type: ignore[import-not-found]

            self._openvr = openvr
        except Exception as exc:
            self._openvr = None
            self._last_error = f"openvr 모듈을 불러오지 못했습니다: {exc}"

    @property
    def is_available(self) -> bool:
        return self._openvr is not None

    @property
    def is_connected(self) -> bool:
        return self._vr_system is not None

    @property
    def last_error(self) -> str:
        return self._last_error

    def connect(self) -> bool:
        if self._vr_system is not None:
            return True
        if self._openvr is None:
            return False
        try:
            self._vr_system = self._openvr.init(self._openvr.VRApplication_Background)
            self._last_error = ""
            return True
        except Exception as exc:
            self._vr_system = None
            self._last_error = str(exc)
            return False

    def disconnect(self) -> None:
        if self._vr_system is None:
            return
        self._vr_system = None
        if self._openvr is not None:
            try:
                self._openvr.shutdown()
            except Exception:
                pass

    def _get_str_prop(self, idx: int, prop: int) -> str:
        assert self._vr_system is not None
        try:
            val = self._vr_system.getStringTrackedDeviceProperty(idx, prop)  # type: ignore[attr-defined]
            if isinstance(val, bytes):
                return val.decode("utf-8", errors="replace").strip()
            return str(val or "").strip()
        except Exception:
            return ""

    def _get_bool_prop(self, idx: int, prop: int, default: bool = False) -> bool:
        assert self._vr_system is not None
        try:
            return bool(self._vr_system.getBoolTrackedDeviceProperty(idx, prop))  # type: ignore[attr-defined]
        except Exception:
            return default

    def _get_int_prop(self, idx: int, prop: int, default: int = 0) -> int:
        assert self._vr_system is not None
        try:
            return int(self._vr_system.getInt32TrackedDeviceProperty(idx, prop))  # type: ignore[attr-defined]
        except Exception:
            return default

    def _get_float_prop(self, idx: int, prop: int) -> float | None:
        assert self._vr_system is not None
        try:
            return float(self._vr_system.getFloatTrackedDeviceProperty(idx, prop))  # type: ignore[attr-defined]
        except Exception:
            return None

    def poll(self, now_ts: float | None = None) -> tuple[list[WirelessDeviceReading], bool]:
        ts = time.time() if now_ts is None else now_ts
        if self._openvr is None or self._vr_system is None:
            return [], False

        ov = self._openvr
        vr = self._vr_system
        quit_requested = False

        # Drain SteamVR event queue so VREvent_Quit lets SteamVR exit cleanly without delay
        try:
            ev = ov.VREvent_t()
            for _ in range(32):
                if not vr.pollNextEvent(ev):  # type: ignore[attr-defined]
                    break
                if ev.eventType in (
                    getattr(ov, "VREvent_Quit", 700),
                    getattr(ov, "VREvent_ProcessQuit", 701),
                    getattr(ov, "VREvent_DriverRequestedQuit", 704),
                ):
                    quit_requested = True
                    break
        except Exception as exc:
            self._last_error = f"OpenVR 이벤트 폴링 오류: {exc}"
            self.disconnect()
            return [], True

        if quit_requested:
            self.disconnect()
            return [], True

        poses = None
        try:
            poses = vr.getDeviceToAbsoluteTrackingPose(  # type: ignore[attr-defined]
                ov.TrackingUniverseStanding,
                0.0,
                ov.k_unMaxTrackedDeviceCount,
            )
        except Exception:
            poses = None

        readings: list[WirelessDeviceReading] = []
        max_count = int(getattr(ov, "k_unMaxTrackedDeviceCount", 64))
        for idx in range(max_count):
            try:
                if not vr.isTrackedDeviceConnected(idx):  # type: ignore[attr-defined]
                    continue
                dclass_int = vr.getTrackedDeviceClass(idx)  # type: ignore[attr-defined]
            except Exception as exc:
                self._last_error = f"OpenVR 장치 조회 오류: {exc}"
                self.disconnect()
                return [], True

            if dclass_int in (
                ov.TrackedDeviceClass_Invalid,
                ov.TrackedDeviceClass_TrackingReference,
            ):
                continue

            provides_batt = self._get_bool_prop(
                idx, getattr(ov, "Prop_DeviceProvidesBatteryStatus_Bool", 1026), False
            )
            raw_pct = self._get_float_prop(
                idx, getattr(ov, "Prop_DeviceBatteryPercentage_Float", 1012)
            )
            if not provides_batt and raw_pct is None:
                continue
            if raw_pct is None or raw_pct < 0.0:
                continue

            pct = round(max(0.0, min(100.0, raw_pct * 100.0)), 1)
            is_charging = self._get_bool_prop(
                idx, getattr(ov, "Prop_DeviceIsCharging_Bool", 1011), False
            )
            is_wireless = self._get_bool_prop(
                idx, getattr(ov, "Prop_DeviceIsWireless_Bool", 1010), True
            )
            serial = self._get_str_prop(idx, getattr(ov, "Prop_SerialNumber_String", 1002))
            if not serial:
                serial = f"OPENVR-IDX-{idx}"
            model = self._get_str_prop(idx, getattr(ov, "Prop_ModelNumber_String", 1001))
            ctrl_type = self._get_str_prop(idx, getattr(ov, "Prop_ControllerType_String", 7003))

            if dclass_int == ov.TrackedDeviceClass_HMD:
                dev_class = "hmd"
            elif dclass_int == ov.TrackedDeviceClass_Controller:
                dev_class = "controller"
            elif dclass_int == ov.TrackedDeviceClass_GenericTracker:
                dev_class = "tracker"
            else:
                dev_class = "other"

            role = ""
            if dev_class == "controller":
                hint = self._get_int_prop(idx, getattr(ov, "Prop_ControllerRoleHint_Int32", 3007), 0)
                if hint == getattr(ov, "TrackedControllerRole_LeftHand", 1):
                    role = "Left"
                elif hint == getattr(ov, "TrackedControllerRole_RightHand", 2):
                    role = "Right"
                elif "left" in model.lower():
                    role = "Left"
                elif "right" in model.lower():
                    role = "Right"
            elif dev_class == "tracker":
                role = _friendly_role_from_controller_type(ctrl_type)

            tracking_valid: bool | None = None
            if poses is not None:
                try:
                    tracking_valid = bool(poses[idx].bPoseIsValid)
                except Exception:
                    tracking_valid = None

            readings.append(
                WirelessDeviceReading(
                    serial=serial,
                    model_name=model,
                    board_type=infer_board_type_from_model(model),
                    device_class=dev_class,
                    role=role,
                    battery_pct=pct,
                    is_charging=is_charging,
                    is_wireless=is_wireless,
                    tracking_valid=tracking_valid,
                    ts=ts,
                )
            )

        return readings, False
