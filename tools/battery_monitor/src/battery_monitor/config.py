"""Configuration, paths, device design specs, and persisted user settings."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

APP_NAME = "BorealisBatteryMonitor"
APP_DISPLAY_NAME = "Borealis Battery Monitor"
WINDOWS_APP_USER_MODEL_ID = "IchiyaLuna.BorealisBatteryMonitor.1"
SINGLE_INSTANCE_ID = "BorealisBatteryMonitor_SingleInstance_v1"

# Swapper's single-instance mutex (checked on Windows so wired HID polling yields
# even when Borealis Swapper is launched from source as `python.exe`).
SWAPPER_MUTEX_NAME = "Local\\BorealisFirmwareSwapper_SingleInstance_v1"


@dataclass(frozen=True)
class BatteryDesignSpec:
    board_type: str
    display_name: str
    design_capacity_mah: float
    nominal_voltage_v: float
    design_energy_wh: float


DESIGN_SPECS: dict[str, BatteryDesignSpec] = {
    "index_controller": BatteryDesignSpec(
        board_type="index_controller",
        display_name="Valve Index Controller",
        design_capacity_mah=1100.0,
        nominal_voltage_v=3.8,
        design_energy_wh=4.18,
    ),
    "vive_tracker_ver3": BatteryDesignSpec(
        board_type="vive_tracker_ver3",
        display_name="HTC VIVE Tracker 3.0",
        design_capacity_mah=740.0,
        nominal_voltage_v=3.85,
        design_energy_wh=2.85,
    ),
    "vive_tracker": BatteryDesignSpec(
        board_type="vive_tracker",
        display_name="HTC VIVE Tracker (2018 / 2.0)",
        design_capacity_mah=740.0,
        nominal_voltage_v=3.85,
        design_energy_wh=2.85,
    ),
}


def infer_board_type_from_model(model_name: str) -> str:
    """Infer a known Watchman board_type key from an OpenVR or USB model string."""
    m = (model_name or "").strip().lower()
    if not m:
        return "other"
    if "knuckles" in m or "index controller" in m or "index_controller" in m:
        return "index_controller"
    if "tracker" in m and ("3.0" in m or "ver3" in m or "tracker3" in m or "tracker_3" in m):
        return "vive_tracker_ver3"
    if "tracker" in m and ("2018" in m or "2.0" in m or "pro" in m or "tracker_2" in m):
        return "vive_tracker"
    return "other"


def get_design_spec(board_type: str, model_name: str = "") -> BatteryDesignSpec | None:
    bt = (board_type or "").strip().lower()
    if bt in DESIGN_SPECS:
        return DESIGN_SPECS[bt]
    inferred = infer_board_type_from_model(model_name)
    return DESIGN_SPECS.get(inferred)


@dataclass(frozen=True)
class AppPaths:
    root: Path
    db_path: Path
    settings_path: Path
    exports_dir: Path
    logs_dir: Path

    @classmethod
    def default(cls) -> AppPaths:
        env_home = os.environ.get("BOREALIS_BATTERY_HOME", "").strip()
        if env_home:
            root = Path(env_home).expanduser()
        elif sys.platform.startswith("win"):
            local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
            root = Path(local) / APP_NAME
        else:
            xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
            root = Path(xdg) / APP_NAME
        return cls.from_root(root)

    @classmethod
    def from_root(cls, root: Path) -> AppPaths:
        root = Path(root)
        return cls(
            root=root,
            db_path=root / "battery.db",
            settings_path=root / "settings.json",
            exports_dir=root / "exports",
            logs_dir=root / "logs",
        )

    def ensure_dirs(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)


@dataclass
class MonitorSettings:
    wireless_poll_interval_s: float = 5.0
    wired_poll_interval_s: float = 3.0
    idle_poll_interval_s: float = 3.0
    low_battery_warn_pct: int = 20
    low_battery_crit_pct: int = 10
    enable_notifications: bool = True
    enable_wired_hid_charging: bool = True
    minimize_to_tray_on_close: bool = True
    start_minimized: bool = False
    autostart_windows: bool = False
    early_drop_threshold_pct: int = 15
    early_drop_confirm_s: float = 90.0
    min_charge_delta_pct_for_wear: float = 20.0

    def clamped(self) -> MonitorSettings:
        warn = max(5, min(50, int(self.low_battery_warn_pct)))
        crit = max(3, min(warn - 1, int(self.low_battery_crit_pct)))
        return MonitorSettings(
            wireless_poll_interval_s=max(2.0, min(60.0, float(self.wireless_poll_interval_s))),
            wired_poll_interval_s=max(1.5, min(30.0, float(self.wired_poll_interval_s))),
            idle_poll_interval_s=max(2.0, min(30.0, float(self.idle_poll_interval_s))),
            low_battery_warn_pct=warn,
            low_battery_crit_pct=crit,
            enable_notifications=bool(self.enable_notifications),
            enable_wired_hid_charging=bool(self.enable_wired_hid_charging),
            minimize_to_tray_on_close=bool(self.minimize_to_tray_on_close),
            start_minimized=bool(self.start_minimized),
            autostart_windows=bool(self.autostart_windows),
            early_drop_threshold_pct=max(5, min(40, int(self.early_drop_threshold_pct))),
            early_drop_confirm_s=max(20.0, min(600.0, float(self.early_drop_confirm_s))),
            min_charge_delta_pct_for_wear=max(10.0, min(80.0, float(self.min_charge_delta_pct_for_wear))),
        )


def load_settings(path: Path) -> MonitorSettings:
    if not path.is_file():
        return MonitorSettings()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return MonitorSettings()
    except (OSError, json.JSONDecodeError):
        return MonitorSettings()

    defaults = asdict(MonitorSettings())
    merged: dict[str, object] = {}
    for key, default_val in defaults.items():
        val = raw.get(key, default_val)
        try:
            if isinstance(default_val, bool):
                merged[key] = bool(val)
            elif isinstance(default_val, int):
                merged[key] = int(val)
            elif isinstance(default_val, float):
                merged[key] = float(val)
            else:
                merged[key] = val
        except (TypeError, ValueError):
            merged[key] = default_val
    return MonitorSettings(**merged).clamped()  # type: ignore[arg-type]


def save_settings(path: Path, settings: MonitorSettings) -> None:
    clean = settings.clamped()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(clean), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
