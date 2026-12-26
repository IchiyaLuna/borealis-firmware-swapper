"""Persistent JSON state store for build hashes, Aurora metadata, stock paths, and device swap history."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from borealis_swapper.core.device_db import ALL_PROFILES, format_fpga_version
from borealis_swapper.core.watchman_hid import DeviceSnapshot


@dataclass(frozen=True)
class InstalledVerdict:
    summary: str  # Short headline (e.g. "Borealis e512bd0 + Aurora v2 [Radio: Doorman]")
    mode: str  # "borealis_aurora" | "borealis_no_aurora" | "stock" | "mixed_or_unknown"
    app_label: str
    ice40_label: str
    app_hash_match: str
    ice40_hash_match: str
    power_saving_active: bool
    radio_kind: str = "unknown"  # "doorman" | "stock" | "custom_or_unknown" | "unknown"
    radio_label: str = "미확인 (라디오 미응답)"
    radio_detail: str = ""
    installed_commit_sha: str | None = None
    installed_short_sha: str | None = None


class StateStore:
    """Thread-safe atomic JSON store for Borealis Swapper."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self.data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        if self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
            except (OSError, json.JSONDecodeError):
                pass
        return {
            "schema_version": 1,
            "steamvr_dir": "",
            "borealis_source": {},
            "aurora_release": {},
            "builds": {},  # board_type -> list[dict]
            "stock_overrides": {},  # board_type -> {app_fw, ice40_fw}
            "stock_hashes": {},  # board_type -> {app_raw_crc32, app_fw_sha256, ice40_fw_sha256}
            "devices": {},  # serial -> dict
            "upstream_check": {},
            "app_update_check": {},
            "dismissed_app_tag": "",
        }

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(self.data, indent=2, ensure_ascii=False)
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=self.path.parent,
                    prefix=f".{self.path.stem}_",
                    suffix=".tmp",
                    delete=False,
                ) as tf:
                    tmp_path = Path(tf.name)
                    tf.write(payload)
                    tf.flush()
                    os.fsync(tf.fileno())
                # Brief retry for transient Windows Defender / indexer file locks on replace
                for attempt in range(4):
                    try:
                        os.replace(tmp_path, self.path)
                        tmp_path = None
                        break
                    except PermissionError:
                        if attempt == 3:
                            raise
                        time.sleep(0.05)
            finally:
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)

    def get_source_info(self) -> dict[str, Any]:
        with self._lock:
            src = self.data.get("borealis_source", {})
            return copy.deepcopy(src) if isinstance(src, dict) else {}

    def get_aurora_info(self) -> dict[str, Any]:
        with self._lock:
            aur = self.data.get("aurora_release", {})
            return copy.deepcopy(aur) if isinstance(aur, dict) else {}

    def set_steamvr_dir(self, steamvr_dir: str) -> None:
        with self._lock:
            self.data["steamvr_dir"] = steamvr_dir
            self.save()

    def get_steamvr_dir(self) -> str:
        with self._lock:
            return str(self.data.get("steamvr_dir") or "")

    def record_source(self, commit_sha: str, commit_epoch: int, message: str, method: str) -> None:
        with self._lock:
            self.data["borealis_source"] = {
                "commit_sha": commit_sha,
                "short_sha": commit_sha[:7],
                "commit_epoch": commit_epoch,
                "message": message,
                "method": method,
                "synced_at": int(time.time()),
            }
            self.save()

    def record_aurora(
        self,
        tag_name: str,
        asset_name: str,
        asset_sha256: str,
        extracted_dir: Path,
        files_meta: dict[str, dict[str, Any]],
    ) -> None:
        with self._lock:
            self.data["aurora_release"] = {
                "tag_name": tag_name,
                "asset_name": asset_name,
                "asset_sha256": asset_sha256,
                "extracted_dir": str(extracted_dir),
                "files": copy.deepcopy(files_meta),
                "synced_at": int(time.time()),
            }
            self.save()

    def record_build(
        self,
        board_type: str,
        commit_sha: str,
        build_epoch: int,
        fw_path: Path,
        bin_path: Path,
        app_raw_size: int,
        app_raw_crc32: int,
        fw_sha256: str,
    ) -> None:
        with self._lock:
            builds = self.data.setdefault("builds", {}).setdefault(board_type, [])
            entry = {
                "board_type": board_type,
                "commit_sha": commit_sha,
                "short_sha": commit_sha[:7],
                "build_epoch": build_epoch,
                "fw_path": str(fw_path),
                "bin_path": str(bin_path),
                "app_raw_size": app_raw_size,
                "app_raw_crc32": f"0x{app_raw_crc32:08X}",
                "fw_sha256": fw_sha256,
                "built_at": int(time.time()),
            }
            # Keep newest build first; deduplicate by (commit_sha, app_raw_crc32)
            builds = [
                b
                for b in builds
                if not (b.get("commit_sha") == commit_sha and b.get("app_raw_crc32") == entry["app_raw_crc32"])
            ]
            builds.insert(0, entry)
            self.data["builds"][board_type] = builds[:20]
            self.save()

    def latest_build(self, board_type: str) -> dict[str, Any] | None:
        with self._lock:
            builds = self.data.get("builds", {}).get(board_type, [])
            return copy.deepcopy(builds[0]) if builds else None

    def find_build_by_crc32(self, board_type: str, crc32: int) -> dict[str, Any] | None:
        with self._lock:
            needle = f"0x{crc32:08x}"
            for b in self.data.get("builds", {}).get(board_type, []):
                if str(b.get("app_raw_crc32", "")).lower() == needle:
                    return copy.deepcopy(b)
            return None

    def find_build_by_commit(self, board_type: str, commit_sha: str) -> dict[str, Any] | None:
        with self._lock:
            needle = commit_sha.strip().lower()
            if not needle:
                return None
            for b in self.data.get("builds", {}).get(board_type, []):
                if str(b.get("commit_sha", "")).lower() == needle:
                    return copy.deepcopy(b)
            return None

    def record_upstream_check(self, summary: dict[str, Any]) -> None:
        with self._lock:
            self.data["upstream_check"] = copy.deepcopy(summary)
            self.save()

    def get_upstream_check(self) -> dict[str, Any]:
        with self._lock:
            val = self.data.get("upstream_check", {})
            return copy.deepcopy(val) if isinstance(val, dict) else {}

    def record_app_update_check(self, summary: dict[str, Any]) -> None:
        with self._lock:
            self.data["app_update_check"] = copy.deepcopy(summary)
            self.save()

    def get_app_update_check(self) -> dict[str, Any]:
        with self._lock:
            val = self.data.get("app_update_check", {})
            return copy.deepcopy(val) if isinstance(val, dict) else {}

    def set_dismissed_app_tag(self, tag: str) -> None:
        with self._lock:
            self.data["dismissed_app_tag"] = tag.strip()
            self.save()

    def get_dismissed_app_tag(self) -> str:
        with self._lock:
            return str(self.data.get("dismissed_app_tag") or "")

    def set_stock_override(self, board_type: str, app_fw: str, ice40_fw: str) -> None:
        with self._lock:
            self.data.setdefault("stock_overrides", {})[board_type] = {
                "app_fw": app_fw,
                "ice40_fw": ice40_fw,
            }
            self.save()

    def get_stock_override(self, board_type: str) -> tuple[str, str]:
        with self._lock:
            ov = self.data.get("stock_overrides", {}).get(board_type, {})
            return str(ov.get("app_fw") or ""), str(ov.get("ice40_fw") or "")

    def record_stock_hashes(
        self,
        board_type: str,
        app_raw_crc32: int | None,
        app_fw_sha256: str,
        ice40_fw_sha256: str,
    ) -> None:
        with self._lock:
            entry = {
                "app_raw_crc32": f"0x{app_raw_crc32:08X}" if app_raw_crc32 is not None else "",
                "app_fw_sha256": app_fw_sha256,
                "ice40_fw_sha256": ice40_fw_sha256,
            }
            stock_hashes = self.data.setdefault("stock_hashes", {})
            if stock_hashes.get(board_type) == entry:
                return
            stock_hashes[board_type] = entry
            self.save()

    def record_device_identity(self, serial: str, board_type: str, hwid: int) -> None:
        with self._lock:
            dev = self.data.setdefault("devices", {}).setdefault(serial, {})
            hwid_hex = f"0x{hwid:08X}"
            now = int(time.time())
            prev_seen = int(dev.get("last_seen_at") or 0)
            if (
                dev.get("board_type") == board_type
                and dev.get("hwid") == hwid_hex
                and (now - prev_seen) < 300
            ):
                return
            dev["board_type"] = board_type
            dev["hwid"] = hwid_hex
            dev["last_seen_at"] = now
            self.save()

    def get_known_device_board(self, serial: str) -> str | None:
        with self._lock:
            dev = self.data.get("devices", {}).get(serial)
            if not isinstance(dev, dict):
                return None
            bt = dev.get("board_type")
            return str(bt) if bt else None

    def record_device_backup(
        self,
        serial: str,
        backup_path: Path,
        backup_sha256: str = "",
    ) -> None:
        with self._lock:
            dev = self.data.setdefault("devices", {}).setdefault(serial, {})
            dev["calibration_backup_path"] = str(backup_path)
            if backup_sha256:
                dev["calibration_backup_sha256"] = backup_sha256
            dev["calibration_backed_up_at"] = int(time.time())
            self.save()

    def get_verified_device_backup(self, serial: str) -> tuple[Path | None, str]:
        with self._lock:
            dev = self.data.get("devices", {}).get(serial)
            if not isinstance(dev, dict):
                return None, ""
            raw_p = str(dev.get("calibration_backup_path") or "")
            if not raw_p:
                return None, ""
            p = Path(raw_p)
            try:
                if not p.is_file() or p.stat().st_size == 0:
                    return None, ""
                parsed = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(parsed, dict):
                    return None, ""
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                return None, ""
            return p, str(dev.get("calibration_backup_sha256") or "")

    def record_device_swap(
        self,
        serial: str,
        board_type: str,
        target_mode: str,  # "borealis" | "stock"
        app_crc32: int | None,
        ice40_flash_crc32: int | None,
        app_fw_sha256: str,
        ice40_fw_sha256: str,
        commit_sha: str | None = None,
        aurora_tag: str | None = None,
        radio_version: int | None = None,
        radio_kind: str = "",
        ice40_kind: str | None = None,
    ) -> None:
        with self._lock:
            dev = self.data.setdefault("devices", {}).setdefault(serial, {})
            dev["board_type"] = board_type
            dev["last_mode"] = target_mode
            dev["last_swap_at"] = int(time.time())
            if app_crc32 is not None:
                dev["last_app_crc32"] = f"0x{app_crc32:08X}"
            if ice40_flash_crc32 is not None:
                dev["last_ice40_flash_crc32"] = f"0x{ice40_flash_crc32:08X}"
                if ice40_kind is not None:
                    dev["last_ice40_kind"] = ice40_kind
                else:
                    prof = ALL_PROFILES.get(board_type)
                    if target_mode == "borealis" and prof is not None and prof.required_sleep_design == 0:
                        dev["last_ice40_kind"] = "valve_sleep"
                    else:
                        dev["last_ice40_kind"] = "aurora" if target_mode == "borealis" else "stock"
            if radio_version is not None:
                dev["last_radio_version"] = f"0x{radio_version:08X}"
            if radio_kind:
                dev["last_radio_kind"] = radio_kind
            history = dev.setdefault("history", [])
            history.insert(
                0,
                {
                    "at": int(time.time()),
                    "mode": target_mode,
                    "commit_sha": commit_sha or "",
                    "aurora_tag": aurora_tag or "",
                    "app_crc32": f"0x{app_crc32:08X}" if app_crc32 is not None else "",
                    "ice40_flash_crc32": f"0x{ice40_flash_crc32:08X}" if ice40_flash_crc32 is not None else "",
                    "app_fw_sha256": app_fw_sha256,
                    "ice40_fw_sha256": ice40_fw_sha256,
                    "radio_version": f"0x{radio_version:08X}" if radio_version is not None else "",
                    "radio_kind": radio_kind,
                },
            )
            dev["history"] = history[:25]
            self.save()

    def resolve_installed_status(self, snapshot: DeviceSnapshot) -> InstalledVerdict:
        """Cross-reference live HID snapshot against build/stock CRC-32 & Aurora state."""
        with self._lock:
            board_type = snapshot.identity.profile.board_type if snapshot.identity.profile else ""
            app_reg = snapshot.app_region
            ice_reg = snapshot.ice40_region
            dev_rec = copy.deepcopy(self.data.get("devices", {}).get(snapshot.serial, {}))
            matched_build = self.find_build_by_crc32(board_type, app_reg.crc32) if (board_type and app_reg) else None
            stock_crc = str(self.data.get("stock_hashes", {}).get(board_type, {}).get("app_raw_crc32", "")).lower()

            # 1) Application verdict via `info` + exact on-flash CRC-32 match
        app_crc_hex = f"0x{app_reg.crc32:08X}" if app_reg else "미확인"
        console_unresponsive = (
            (not snapshot.console_skipped)
            and snapshot.console_info.git_tag is None
            and snapshot.console_info.app_version is None
            and app_reg is None
        )

        if snapshot.is_borealis:
            if matched_build:
                app_label = f"Borealis ({matched_build['short_sha']})"
                app_hash_match = f"CRC-32 일치 ({app_crc_hex} → 커밋 {matched_build['short_sha']})"
                installed_commit_sha = str(matched_build.get("commit_sha") or "") or None
                installed_short_sha = str(matched_build.get("short_sha") or "") or None
            else:
                app_label = f"Borealis (외부/이전 빌드, {snapshot.version_report.fw_date_utc})"
                app_hash_match = f"온플래시 CRC-32: {app_crc_hex} (로컬 빌드 DB에 없음)"
                installed_commit_sha = None
                installed_short_sha = None
        elif console_unresponsive:
            installed_commit_sha = None
            installed_short_sha = None
            app_label = "펌웨어 콘솔 응답 없음 (재스캔 필요)"
            app_hash_match = "온플래시 CRC-32: 미확인 (콘솔 미응답)"
        else:
            installed_commit_sha = None
            installed_short_sha = None
            git_str = snapshot.console_info.git_tag or "stock"
            app_label = f"순정 Valve/HTC Watchman v3 ({git_str})"
            if app_reg and stock_crc and app_crc_hex.lower() == stock_crc:
                app_hash_match = f"순정 SteamVR CRC-32 일치 ({app_crc_hex})"
            else:
                app_hash_match = f"온플래시 CRC-32: {app_crc_hex}"

        # 2) iCE40 FPGA verdict: branch between TS4231 unpatched-Valve-FPGA boards (2.0) vs TS4631 BRLS-Aurora boards (3.0/Index)
        profile = snapshot.identity.profile
        ice_crc_hex = f"0x{ice_reg.crc32:08X}" if ice_reg else "미확인"
        rec_ice_crc = str(dev_rec.get("last_ice40_flash_crc32") or "").lower()
        live_fpga_ver = snapshot.console_info.fpga_version or snapshot.version_report.fpga_version
        ver_str = format_fpga_version(live_fpga_ver)

        if ice_reg and rec_ice_crc == ice_crc_hex.lower():
            ice40_hash_match = f"스왑 기록 CRC-32 일치 ({ice_crc_hex}, {ice_reg.used_bytes:,}B)"
        elif ice_reg:
            ice40_hash_match = f"온플래시 CRC-32: {ice_crc_hex} ({ice_reg.used_bytes:,}B)"
        else:
            ice40_hash_match = "파티션 CRC 미확인"

        if profile is not None and profile.requires_unpatched_fpga_for_sleep:
            # VIVE Tracker 2.0 (TS4231): requires `!fpga_design && fpga_version() >= 0x0218` (unpatched Valve CB132 >= v2.24)
            has_brls_patch = bool(snapshot.aurora_design_log and snapshot.aurora_design_log > 0)
            sleep_fpga_ready = False
            if snapshot.is_borealis:
                if has_brls_patch:
                    mode = "borealis_no_aurora"
                    ice40_label = (
                        f"패치된 Aurora FPGA (design v{snapshot.aurora_design_log} — "
                        "TS4231 절전 불가, 순정 v2.26 필요)"
                    )
                    summary = f"{app_label} (주의: TS4231은 미패치 순정 FPGA v2.26 필요 — 절전 꺼짐)"
                elif (
                    live_fpga_ver >= profile.min_sleep_fpga_version
                    and (snapshot.beam_status is None or snapshot.beam_status.fpga_can_sleep)
                ):
                    sleep_fpga_ready = True
                    mode = "borealis_aurora"
                    ice40_label = f"순정 Valve iCE40 FPGA ({ver_str}, TS4231 절전 활성)"
                    summary = f"{app_label} + {ice40_label}"
                elif snapshot.beam_status and snapshot.beam_status.fpga_can_sleep:
                    sleep_fpga_ready = True
                    mode = "borealis_aurora"
                    ice40_label = "순정 Valve iCE40 FPGA (TS4231 절전 활성)"
                    summary = f"{app_label} + {ice40_label}"
                else:
                    mode = "borealis_no_aurora"
                    min_ver_str = format_fpga_version(profile.min_sleep_fpga_version)
                    ice40_label = (
                        f"구버전 순정 Valve iCE40 FPGA ({ver_str} < {min_ver_str} — TS4231 절전 불가)"
                    )
                    summary = f"{app_label} (주의: FPGA {ver_str} 구버전 — v2.26 업데이트 필요, 절전 꺼짐)"
            else:
                if has_brls_patch:
                    mode = "mixed_or_unknown"
                    ice40_label = f"Aurora 패치 FPGA (design v{snapshot.aurora_design_log})"
                    summary = f"혼합 상태: {app_label} + {ice40_label}"
                elif console_unresponsive:
                    mode = "mixed_or_unknown"
                    ice40_label = (
                        f"순정 Valve iCE40 FPGA ({ver_str})"
                        if live_fpga_ver
                        else "iCE40 FPGA 미확인"
                    )
                    summary = "상태 미확인 (콘솔 응답 없음 — 재스캔 필요)"
                else:
                    mode = "stock"
                    ice40_label = (
                        f"순정 Valve iCE40 FPGA ({ver_str})"
                        if live_fpga_ver
                        else "순정 Valve iCE40 FPGA (추정)"
                    )
                    summary = "순정 SteamVR 펌웨어 (Stock App + Stock FPGA)"

            power_ok = bool(
                snapshot.is_borealis
                and sleep_fpga_ready
                and (snapshot.beam_status is None or snapshot.beam_status.mode == "on")
            )
        else:
            req_design = profile.required_sleep_design if profile else 0
            aurora_detected = False
            if snapshot.aurora_design_log and (req_design == 0 or snapshot.aurora_design_log >= req_design):
                aurora_detected = True
                ice40_label = f"Aurora FPGA (design v{snapshot.aurora_design_log})"
            elif snapshot.beam_status and snapshot.beam_status.fpga_can_sleep and snapshot.is_borealis:
                aurora_detected = True
                ice40_label = f"Aurora FPGA (TS4631 슬립 활성, design >= {req_design})"
            elif ice_reg and rec_ice_crc == ice_crc_hex.lower() and dev_rec.get("last_ice40_kind") == "aurora":
                aurora_detected = True
                ice40_label = "Aurora FPGA (이전 스왑 CRC-32 일치)"
            elif snapshot.is_borealis and snapshot.beam_status and not snapshot.beam_status.fpga_can_sleep:
                ice40_label = "순정 Valve iCE40 FPGA (TS4631 슬립 불가)"
            else:
                ice40_label = "순정 Valve iCE40 FPGA (추정)"

            power_ok = bool(
                snapshot.is_borealis
                and aurora_detected
                and (snapshot.beam_status is None or snapshot.beam_status.mode == "on")
            )

            if snapshot.is_borealis and aurora_detected:
                mode = "borealis_aurora"
                summary = f"{app_label} + {ice40_label}"
            elif snapshot.is_borealis and not aurora_detected:
                mode = "borealis_no_aurora"
                summary = f"{app_label} (주의: Aurora FPGA 미적용 — 절전 꺼짐)"
            elif console_unresponsive:
                mode = "mixed_or_unknown"
                summary = "상태 미확인 (콘솔 응답 없음 — 재스캔 필요)"
            elif not snapshot.is_borealis and not aurora_detected:
                mode = "stock"
                summary = "순정 SteamVR 펌웨어 (Stock App + Stock FPGA)"
            else:
                mode = "mixed_or_unknown"
                summary = f"혼합 상태: {app_label} + {ice40_label}"

        radio = snapshot.radio_status
        if radio.version is not None:
            summary = f"{summary}  [Radio: {radio.short_tag}]"

        return InstalledVerdict(
            summary=summary,
            mode=mode,
            app_label=app_label,
            ice40_label=ice40_label,
            app_hash_match=app_hash_match,
            ice40_hash_match=ice40_hash_match,
            power_saving_active=power_ok,
            radio_kind=radio.kind,
            radio_label=radio.label,
            radio_detail=radio.detail,
            installed_commit_sha=installed_commit_sha,
            installed_short_sha=installed_short_sha,
        )
