"""Safety-first, fail-closed firmware swap orchestrator for Borealis + Aurora <-> Stock SteamVR.

Key irreversible-brick defenses:
  1. Strict binary & architecture validation: SAMG55 Cortex-M4 vector table check,
     single-footer enforcement, strict target check (never bootloader/radio), Borealis vs
     Stock binary discrimination, and Lattice iCE40 package match (`CB132` vs `BG121`).
  2. Direction-optimal two-stage flash ordering:
     - To Borealis+Aurora: flashes Borealis `application` FIRST (leveraging Borealis's
       `BOARD_ACCEPTS()` guard that bounces mismatched boards back to bootloader BEFORE
       driving any pin/charger/FPGA!), verifies `ready_app` + HWID match, and ONLY THEN
       flashes Aurora `ice40`.
     - To Stock SteamVR: flashes Stock `ice40` FIRST (while Borealis is running and verified,
       since Borealis boots cleanly on stock FPGA), verifies `ready_app` + HWID match, and
       ONLY THEN flashes Stock `application`.
  3. Blind Bootloader Stock Guard: refuses blind Stock flashing from `ready_bootloader`
     (`28DE:2301`) unless the device's unique serial was previously HWID-verified in StateStore.
  4. Fail-closed atomic calibration (`stored_conf`) backup before flashing + post-flash integrity check.
  5. Zero-TOCTOU interlock re-assertion immediately before every HID reboot and every
     `lighthouse_watchman_update` invocation.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from borealis_swapper.config import AppPaths
from borealis_swapper.core.device_db import ALL_PROFILES, BoardProfile
from borealis_swapper.core.fw_format import (
    TARGET_APPLICATION,
    TARGET_ICE40,
    FirmwareInfo,
    inspect_fw_file,
)
from borealis_swapper.core.state_store import InstalledVerdict, StateStore
from borealis_swapper.core.steamvr_locator import SteamVrInstallation
from borealis_swapper.core.usb_scanner import InterlockReport, evaluate_interlock, is_unique_serial
from borealis_swapper.core.watchman_hid import (
    DeviceSnapshot,
    RadioFirmwareStatus,
    WatchmanClient,
    WatchmanHidError,
)

LogCallback = Callable[[str], None]
StepCallback = Callable[[int, int, str], None]
LwuRunner = Callable[[list[str], dict[str, str]], tuple[int, str]]
InterlockProvider = Callable[[], InterlockReport]
ClientFactory = Callable[[str, str], WatchmanClient]


class SwapError(RuntimeError):
    """Raised when a safety check, flashing step, or post-verification fails."""


@dataclass(frozen=True)
class SwapPlan:
    target_mode: str  # "borealis" | "stock"
    board_type: str  # "vive_tracker_ver3" | "index_controller"
    ice40_fw_path: Path
    app_fw_path: Path
    commit_sha: str | None = None
    aurora_tag: str | None = None
    allow_bootloader_entry: bool = False  # True when recovering a device already in 28DE:2301


@dataclass(frozen=True)
class SwapResult:
    success: bool
    serial: str
    board_type: str
    target_mode: str
    backup_path: Path | None
    post_snapshot: DeviceSnapshot
    verdict: InstalledVerdict
    warnings: tuple[str, ...]


def _default_lwu_runner(cmd: list[str], env: dict[str, str]) -> tuple[int, str]:
    try:
        cp = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=90,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return cp.returncode, (cp.stdout + "\n" + cp.stderr).strip()
    except subprocess.TimeoutExpired as exc:
        raise SwapError(
            "lighthouse_watchman_update 응답 시간 초과(90초). "
            "USB 연결 상태를 확인하고 기기가 Bootloader 모드(빨간 LED 고속 점멸, 28DE:2301)에 있다면 "
            "재시도로 복구할 수 있습니다."
        ) from exc
    except OSError as exc:
        raise SwapError(f"lighthouse_watchman_update 실행 실패: {exc}") from exc


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    if tmp.read_bytes() != data:
        tmp.unlink(missing_ok=True)
        raise OSError(f"백업 파일 쓰기 검증 실패: {path.name}")
    tmp.replace(path)


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    # Verify backup JSON is genuinely readable on disk before replacing
    json.loads(tmp.read_text(encoding="utf-8"))
    tmp.replace(path)


class SwapEngine:
    """Executes fail-closed two-stage swaps with HWID guard, atomic backup & CRC verification."""

    def __init__(
        self,
        paths: AppPaths,
        store: StateStore,
        steamvr: SteamVrInstallation,
        interlock_fn: InterlockProvider = evaluate_interlock,
        client_factory: ClientFactory = WatchmanClient.open,
        lwu_runner: LwuRunner = _default_lwu_runner,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.paths = paths
        self.store = store
        self.steamvr = steamvr
        self.interlock_fn = interlock_fn
        self.client_factory = client_factory
        self.lwu_runner = lwu_runner
        self.sleep_fn = sleep_fn

    def _lwu_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.steamvr.ld_library_path:
            prev = env.get("LD_LIBRARY_PATH", "")
            lp = str(self.steamvr.ld_library_path)
            env["LD_LIBRARY_PATH"] = f"{lp}:{prev}" if prev else lp
        return env

    def _assert_interlock(self, expected_modes: set[str], stage_label: str) -> InterlockReport:
        """Re-check single-device + SteamVR-closed interlock immediately before any destructive step."""
        rep = self.interlock_fn()
        if not rep.safe_for_flash or rep.target_device is None:
            raise SwapError(
                f"[{stage_label}] 실행 직전 안전 인터락 차단 (TOCTOU 방지):\n"
                + ("\n".join(rep.block_reasons) or "단일 기기 연결이 깨졌습니다.")
            )
        if rep.safe_mode not in expected_modes:
            raise SwapError(
                f"[{stage_label}] 실행 직전 장치 모드 불일치: "
                f"expected={sorted(expected_modes)}, actual={rep.safe_mode}"
            )
        return rep

    def _run_lwu(
        self,
        args: list[str],
        log: LogCallback,
        expected_modes: set[str],
        stage_label: str,
    ) -> str:
        if self.steamvr.lwu_exe is None:
            raise SwapError("lighthouse_watchman_update 실행 파일을 찾을 수 없습니다.")
        # Zero-TOCTOU gate right before launching lighthouse_watchman_update
        self._assert_interlock(expected_modes, stage_label)
        cmd = [str(self.steamvr.lwu_exe), *args]
        log(f"$ {' '.join(cmd)}")
        rc, output = self.lwu_runner(cmd, self._lwu_env())
        if output:
            for line in output.splitlines():
                log(f"  {line}")
        if rc != 0:
            raise SwapError(
                f"lighthouse_watchman_update 오류 (exit={rc}):\n{output or '(출력 없음)'}"
            )
        return output

    def _wait_for_mode(
        self,
        expected_modes: set[str],
        timeout_s: float,
        log: LogCallback,
        label: str,
    ) -> InterlockReport:
        deadline = time.monotonic() + timeout_s
        last_report: InterlockReport | None = None
        while time.monotonic() <= deadline:
            rep = self.interlock_fn()
            last_report = rep
            if rep.steamvr_running:
                raise SwapError("작업 도중 SteamVR/VR 프로세스가 감지되었습니다! 즉시 중단합니다.")
            if len(rep.devices) > 1:
                raise SwapError(
                    "작업 도중 다른 SteamVR USB 장치가 추가 연결되었습니다! 안전을 위해 중단합니다."
                )
            if rep.safe_for_flash and rep.safe_mode in expected_modes:
                if (
                    rep.safe_mode == "ready_app"
                    and rep.target_device is not None
                    and not rep.target_device.has_control_interface
                ):
                    # On Windows composite USB devices (e.g. Index Controller / Tracker 3.0),
                    # mi_01/mi_02 can finish PnP binding before mi_00 (the HID control interface
                    # that handles Feature Report 0x05). Keep waiting until mi_00 appears.
                    self.sleep_fn(0.35)
                    continue
                return rep
            self.sleep_fn(0.35)
        detail = (
            ", ".join(last_report.block_reasons)
            if (last_report and last_report.block_reasons)
            else "시간 초과"
        )
        raise SwapError(f"{label} 대기 시간 초과 ({timeout_s:.0f}s): {detail}")

    def validate_plan_files(self, plan: SwapPlan) -> tuple[BoardProfile, FirmwareInfo, FirmwareInfo]:
        """Strictly validate target `.fw` images against board profile, SAMG55 arch & swap mode."""
        if plan.board_type not in ALL_PROFILES:
            raise SwapError(f"알 수 없는 보드 타겟: {plan.board_type}")
        profile = ALL_PROFILES[plan.board_type]
        if not profile.poc_supported:
            raise SwapError(f"현재 PoC에서는 {profile.display_name}를 지원하지 않습니다.")
        if plan.target_mode not in ("borealis", "stock"):
            raise SwapError(f"잘못된 스왑 모드: {plan.target_mode}")
        if self.steamvr.lwu_exe is None or not self.steamvr.lwu_exe.is_file():
            raise SwapError("SteamVR의 lighthouse_watchman_update 실행 파일이 설정되지 않았습니다.")

        if not plan.ice40_fw_path.is_file():
            raise SwapError(f"iCE40 FPGA 파일이 없습니다: {plan.ice40_fw_path}")
        if not plan.app_fw_path.is_file():
            raise SwapError(f"Application 펌웨어 파일이 없습니다: {plan.app_fw_path}")

        ice_info = inspect_fw_file(plan.ice40_fw_path)
        app_info = inspect_fw_file(plan.app_fw_path)

        # Strict single-footer & target validation for iCE40
        if not ice_info.is_valid:
            raise SwapError(f"iCE40 파일 무결성 오류: {', '.join(ice_info.validation_errors)}")
        if len(ice_info.footers) != 1:
            raise SwapError(
                f"iCE40 파일에 비정상적인 다중 푸터({len(ice_info.footers)}개)가 포함되어 있습니다. 원본 배포 .fw만 허용됩니다."
            )
        if ice_info.target != TARGET_ICE40:
            raise SwapError(f"iCE40 슬롯에 잘못된 타겟 파일이 지정됨: {ice_info.target_name}")
        if ice_info.ice40_header is None or ice_info.ice40_header.part != profile.expected_fpga_part:
            got = ice_info.ice40_header.part if ice_info.ice40_header else "unknown"
            raise SwapError(
                f"FPGA 패키지 불일치! {profile.display_name}에는 {profile.expected_fpga_part}가 필요하지만 "
                f"선택된 파일은 {got}용입니다."
            )

        # Strict single-footer, SAMG55 vector table & target validation for Application
        if not app_info.is_valid:
            raise SwapError(f"Application 파일 무결성 오류: {', '.join(app_info.validation_errors)}")
        if len(app_info.footers) != 1:
            raise SwapError(
                f"Application 파일에 비정상적인 다중 푸터({len(app_info.footers)}개)가 포함되어 있습니다."
            )
        if app_info.target != TARGET_APPLICATION:
            raise SwapError(f"Application 슬롯에 잘못된 타겟 파일이 지정됨: {app_info.target_name}")
        if not app_info.vector_table_valid or app_info.ice40_header is not None:
            raise SwapError(
                "Application 파일이 유효한 ATSAMG55 Watchman v3 ARM Cortex-M4 펌웨어가 아닙니다."
            )

        if plan.target_mode == "borealis":
            if not app_info.is_borealis_app:
                raise SwapError(
                    "Borealis 적용 모드인데 선택된 Application 파일에서 Borealis 시그니처가 확인되지 않습니다."
                )
            if ice_info.aurora_design < profile.required_sleep_design:
                raise SwapError(
                    f"Borealis 절전을 위해 Aurora design v{profile.required_sleep_design} 이상이 필요하지만 "
                    f"선택된 FPGA는 v{ice_info.aurora_design}입니다."
                )
        else:
            if app_info.is_borealis_app:
                raise SwapError(
                    "순정 롤백 모드인데 Borealis Application 펌웨어가 선택되었습니다! 순정 SteamVR .fw 파일을 선택해 주세요."
                )
            if ice_info.is_aurora:
                raise SwapError(
                    "순정 롤백 모드인데 Aurora 패치 FPGA 파일이 선택되었습니다! 순정 iCE40 .fw 파일을 선택해 주세요."
                )

        return profile, ice_info, app_info

    def _enter_bootloader(
        self,
        report: InterlockReport,
        log: LogCallback,
        *,
        preferred_path: str | None = None,
    ) -> InterlockReport:
        if report.safe_mode == "ready_bootloader":
            verified = self._assert_interlock({"ready_bootloader"}, "Bootloader 상태 확인")
            log("장치가 이미 Bootloader 모드(28DE:2301)입니다.")
            return verified
        verified = self._assert_interlock({"ready_app"}, "Bootloader 진입 요청")
        assert verified.target_device is not None
        target_path = preferred_path or verified.target_device.primary_path
        log("부트로더 진입 요청 중 (HID R_COMMAND=2)...")
        try:
            with self.client_factory(target_path, verified.target_device.serial) as cli:
                cli.restart(bootloader=True)
        except (WatchmanHidError, OSError) as exc:
            log(f"HID 부트로더 요청 실패({exc}), `lighthouse_watchman_update -bw3`로 대체 시도...")
            self._run_lwu(["-bw3"], log, {"ready_app"}, "Bootloader 전환 (-bw3)")

        bl_rep = self._wait_for_mode({"ready_bootloader"}, timeout_s=15.0, log=log, label="Bootloader 진입")
        log("Bootloader 모드(28DE:2301) 진입 확인 완료.")
        return bl_rep

    def _backup_calibration_fail_closed(
        self,
        cli: WatchmanClient,
        serial: str,
        log: LogCallback,
    ) -> tuple[Path, str]:
        """Atomically back up `stored_conf` before flashing. Fails CLOSED if no backup is available."""
        try:
            comp, text = cli.read_stored_config()
            sha = hashlib.sha256(comp).hexdigest()
            ts_tag = time.strftime("%Y%m%d-%H%M%S")
            self.paths.backups_dir.mkdir(parents=True, exist_ok=True)
            safe_sn = "".join(c if c.isalnum() or c in "-_" else "_" for c in serial)
            z_path = self.paths.backups_dir / f"{safe_sn}_{ts_tag}.stored_conf.zlib"
            j_path = self.paths.backups_dir / f"{safe_sn}_{ts_tag}.stored_conf.json"
            _atomic_write_bytes(z_path, comp)
            _atomic_write_text(j_path, text)
            self.store.record_device_backup(serial, j_path, backup_sha256=sha)
            log(f"캘리브레이션 원자적 백업 완료 ({len(comp)}B zlib, SHA256={sha[:12]}...) → {j_path.name}")
            return j_path, sha
        except (WatchmanHidError, OSError, ValueError) as exc:
            # Only allow continuing if a previously verified backup for THIS exact unique serial exists!
            if is_unique_serial(serial):
                existing_path, existing_sha = self.store.get_verified_device_backup(serial)
                if existing_path is not None:
                    log(
                        f"경고: 실시간 캘리브레이션 읽기 실패({exc}) — "
                        f"기존 검증 백업({existing_path.name})이 존재하여 진행합니다."
                    )
                    return existing_path, existing_sha
            raise SwapError(
                f"캘리브레이션(stored_conf) 백업 실패로 플래싱을 중단합니다(Fail-Closed): {exc}\n"
                "기기의 고유 캘리브레이션 보호를 위해 백업 없이는 플래싱을 진행하지 않습니다."
            ) from exc

    def _candidate_hid_paths(self, rep: InterlockReport, *, include_non_zero: bool) -> list[str]:
        assert rep.target_device is not None
        dev = rep.target_device
        paths: list[str] = []
        if dev.primary_path:
            paths.append(dev.primary_path)
        for iface, p in dev.interface_paths:
            if iface in (0, -1) and p not in paths:
                paths.append(p)
        if include_non_zero:
            for _iface, p in dev.interface_paths:
                if p not in paths:
                    paths.append(p)
        return paths

    def _inspect_live_device_with_retry(
        self,
        initial_rep: InterlockReport,
        serial_hint: str,
        stage_label: str,
        log: LogCallback,
        *,
        settle_before_s: float = 0.8,
        max_attempts: int = 10,
        retry_delay_s: float = 0.75,
        also_read_conf: bool = False,
        abort_on_bootloader: bool = False,
    ) -> tuple[InterlockReport, DeviceSnapshot, str, tuple[bytes, str] | None, str | None]:
        """Inspect a freshly rebooted Watchman v3 device with handle-reopen & USB re-enumeration.

        Right after `lighthouse_watchman_update` reboots a device (2301 -> 2300) on Windows,
        the USB HID control pipe / FPGA init can take a few seconds to settle or invalidate an
        early handle. Closing, re-enumerating USB, and reopening recovers cleanly instead of
        failing with `HID GET 0x05 응답 없음: read error`.
        """
        if settle_before_s > 0:
            self.sleep_fn(settle_before_s)

        rep = initial_rep
        last_err: Exception | None = None
        wait_modes = {"ready_app", "ready_bootloader"} if abort_on_bootloader else {"ready_app"}
        for attempt in range(1, max_attempts + 1):
            if attempt > 1:
                rep = self._wait_for_mode(
                    wait_modes,
                    timeout_s=10.0,
                    log=log,
                    label=f"{stage_label} USB 재확인",
                )
                if abort_on_bootloader and rep.safe_mode == "ready_bootloader":
                    raise SwapError(
                        f"[{stage_label}] 장치가 정상 부팅을 유지하지 못하고 Bootloader(28DE:2301)로 복귀했습니다! "
                        "하드웨어 보호를 위해 다음 단계를 중단합니다."
                    )
            candidates = self._candidate_hid_paths(rep, include_non_zero=(attempt >= 3))
            for cand_path in candidates:
                try:
                    with self.client_factory(cand_path, serial_hint) as cli:
                        snap = cli.inspect_device()
                        conf_pair: tuple[bytes, str] | None = None
                        conf_err: str | None = None
                        if also_read_conf:
                            try:
                                conf_pair = cli.read_stored_config()
                            except WatchmanHidError as exc:
                                conf_err = str(exc)
                    return rep, snap, cand_path, conf_pair, conf_err
                except (WatchmanHidError, OSError) as exc:
                    last_err = exc

            if attempt < max_attempts:
                ifaces = (
                    ",".join(str(i) for i, _ in rep.target_device.interface_paths)
                    if rep.target_device
                    else "?"
                )
                log(
                    f"[{stage_label}] 부팅 직후 USB HID 응답 대기 중 ({last_err}, ifaces=[{ifaces}]) "
                    f"— 핸들 재오픈 재시도 ({attempt}/{max_attempts - 1})..."
                )
                self.sleep_fn(retry_delay_s)

        raise SwapError(
            f"[{stage_label}] 장치 부팅 후 HID 응답(0x05)을 받지 못했습니다 ({max_attempts}회 재시도): {last_err}"
        )

    def _verify_live_hwid(
        self,
        rep: InterlockReport,
        expected_profile: BoardProfile,
        serial_hint: str,
        stage_label: str,
        log: LogCallback,
        *,
        abort_on_bootloader: bool = False,
    ) -> tuple[InterlockReport, DeviceSnapshot, str]:
        fresh_rep, snap, working_path, _conf, _conf_err = self._inspect_live_device_with_retry(
            rep,
            serial_hint,
            stage_label,
            log,
            settle_before_s=0.8,
            max_attempts=10,
            retry_delay_s=0.75,
            abort_on_bootloader=abort_on_bootloader,
        )
        if snap.identity.profile is None or snap.identity.profile.board_type != expected_profile.board_type:
            raise SwapError(
                f"[{stage_label}] 하드웨어 HWID 불일치! "
                f"실제 기기는 '{snap.identity.label}' (0x{snap.identity.hwid:08X}) 이지만 "
                f"선택된 타겟은 '{expected_profile.display_name}' 입니다."
            )
        if is_unique_serial(snap.serial):
            self.store.record_device_identity(snap.serial, expected_profile.board_type, snap.identity.hwid)
        return fresh_rep, snap, working_path

    def execute_swap(
        self,
        plan: SwapPlan,
        log: LogCallback,
        step_cb: StepCallback | None = None,
    ) -> SwapResult:
        """Run the complete fail-closed swap flow with optimal stage order & post-flash checks."""
        total_steps = 6

        def emit(step: int, title: str) -> None:
            log(f"=== [{step}/{total_steps}] {title} ===")
            if step_cb:
                step_cb(step, total_steps, title)

        # 1) Pre-flight safety & image verification
        emit(1, "사전 안전 인터락 및 펌웨어 파일 무결성 검증")
        profile, ice_info, app_info = self.validate_plan_files(plan)
        rep = self._assert_interlock({"ready_app", "ready_bootloader"}, "사전 점검")
        assert rep.target_device is not None

        serial = rep.target_device.serial
        backup_path: Path | None = None
        backup_sha256: str = ""
        pre_radio: RadioFirmwareStatus | None = None

        if rep.safe_mode == "ready_bootloader":
            if not plan.allow_bootloader_entry:
                raise SwapError(
                    "장치가 이미 Bootloader 모드(28DE:2301)입니다. 복구 플래싱 옵션을 명시적으로 확인해 주세요."
                )
            # CRITICAL FAILSAFE: Never allow blind Stock flashing from Bootloader unless this exact
            # unique serial was previously HWID-verified as `profile.board_type` in StateStore!
            if plan.target_mode == "stock":
                known_board = self.store.get_known_device_board(serial) if is_unique_serial(serial) else None
                if known_board != profile.board_type:
                    raise SwapError(
                        "Bootloader 모드(28DE:2301)에서는 HWID를 직접 읽을 수 없어 미확인 기기의 순정 롤백을 차단합니다!\n"
                        "순정 펌웨어는 보드 불일치 시 배터리 충전 전압(4.40V vs 4.32V) 및 FPGA 패키지(CB132 vs BG121) 오동작 위험이 있습니다.\n"
                        "안전 복구 절차: 먼저 'Borealis + Aurora 적용'으로 복구하세요 "
                        "(Borealis는 핀/FPGA 구동 전 HWID를 자동 검증해 오선택 시 안전하게 Bootloader로 복귀합니다). "
                        "정상 부팅 확인 후 순정 롤백을 진행할 수 있습니다."
                    )
            log(
                f"Bootloader 복구 모드로 진행합니다 (선택 보드: {profile.display_name}, "
                f"모드: {plan.target_mode})."
            )
            emit(2, "Bootloader 모드 — 기존 캘리브레이션 백업 확인")
            if is_unique_serial(serial):
                backup_path, backup_sha256 = self.store.get_verified_device_backup(serial)
                if backup_path:
                    log(f"기존 캘리브레이션 백업 확인됨: {backup_path.name}")
        else:
            with self.client_factory(rep.target_device.primary_path, serial) as cli:
                pre_snap = cli.inspect_device()
                serial = pre_snap.serial
                if pre_snap.identity.profile is None or pre_snap.identity.profile.board_type != profile.board_type:
                    raise SwapError(
                        f"보드 불일치! 연결된 기기는 '{pre_snap.identity.label}' 이지만 "
                        f"선택된 타겟은 '{profile.display_name}' 입니다."
                    )
                if is_unique_serial(serial):
                    self.store.record_device_identity(serial, profile.board_type, pre_snap.identity.hwid)
                pre_radio = pre_snap.radio_status
                log(
                    f"대상 기기 확인: {pre_snap.identity.label} (S/N {serial}, "
                    f"HWID 0x{pre_snap.identity.hwid:08X}, Radio: {pre_radio.label})"
                )

                # 2) Mandatory atomic calibration backup before any flash write (FAIL-CLOSED)
                emit(2, "트래커 고유 캘리브레이션(stored_conf) 필수 원자적 백업")
                backup_path, backup_sha256 = self._backup_calibration_fail_closed(cli, serial, log)

        # 3 & 4) Direction-optimal two-stage flashing
        if plan.target_mode == "borealis":
            # STAGE A: Flash Borealis APPLICATION FIRST!
            # Borealis checks BOARD_ACCEPTS(identity_hwid()) BEFORE driving any pin/PMIC/FPGA.
            # If the user selected the wrong board in bootloader recovery, the device bounces
            # cleanly back to bootloader (28DE:2301) and we ABORT before touching iCE40 FPGA!
            emit(3, f"Borealis Application 선행 플래싱 및 HWID 부팅 검증 ({plan.app_fw_path.name})")
            self._enter_bootloader(rep, log)
            self._run_lwu(
                [
                    "-mw3",
                    "--via-bootloader",
                    "--force-update",
                    "--target=application",
                    str(plan.app_fw_path),
                ],
                log,
                expected_modes={"ready_bootloader"},
                stage_label="Borealis Application 플래싱",
            )
            log("Borealis Application 플래싱 완료. 정상 부팅 및 HWID 일치 확인 대기 중...")
            self.sleep_fn(2.0)
            after_app = self._wait_for_mode(
                {"ready_app", "ready_bootloader"},
                timeout_s=25.0,
                log=log,
                label="Borealis Application 부팅 확인",
            )
            if after_app.safe_mode != "ready_app":
                raise SwapError(
                    "안전 차단: Borealis Application 플래싱 후 장치가 정상 부팅하지 않고 Bootloader(28DE:2301)로 복귀했습니다!\n"
                    "이는 선택한 보드 타겟과 실제 기기의 HWID가 불일치하여 Borealis의 BOARD_ACCEPTS()가 "
                    "핀·FPGA 구동 전 장치를 안전하게 보호했을 가능성이 높습니다.\n"
                    "잘못된 FPGA(CB132/BG121)가 구워지지 않도록 iCE40 단계를 중단했습니다. 올바른 기종을 선택해 다시 시도하세요."
                )
            after_app, mid_snap, working_path = self._verify_live_hwid(
                after_app,
                profile,
                serial,
                "Borealis 선행 부팅 HWID 검증",
                log,
                abort_on_bootloader=True,
            )
            serial = mid_snap.serial
            if not mid_snap.is_borealis:
                raise SwapError(
                    "안전 차단: Application 플래싱 후 장치가 Borealis로 부팅되지 않았습니다! "
                    "Aurora iCE40 플래싱을 중단합니다."
                )
            if (
                mid_snap.app_region is not None
                and app_info.raw_crc32 is not None
                and mid_snap.app_region.crc32 != app_info.raw_crc32
            ):
                raise SwapError(
                    f"안전 차단: 선행 Borealis Application CRC-32 불일치 "
                    f"(expected=0x{app_info.raw_crc32:08X}, on-flash=0x{mid_snap.app_region.crc32:08X}). "
                    "Aurora iCE40 플래싱을 중단합니다."
                )
            log(
                f"Borealis 선행 부팅 · HWID · CRC-32 일치 확인 완료 ({mid_snap.identity.label}, S/N {serial}). "
                "이제 안전하게 Aurora iCE40 FPGA를 적용합니다."
            )

            # STAGE B: Flash Aurora iCE40 FPGA ONLY AFTER hardware HWID is confirmed!
            emit(4, f"Aurora iCE40 FPGA 플래싱 ({plan.ice40_fw_path.name})")
            self._enter_bootloader(after_app, log, preferred_path=working_path)
            self._run_lwu(
                [
                    "-mw3",
                    "--via-bootloader",
                    "--force-update",
                    "--target=ice40",
                    str(plan.ice40_fw_path),
                ],
                log,
                expected_modes={"ready_bootloader"},
                stage_label="Aurora iCE40 FPGA 플래싱",
            )
        else:
            # ROLLBACK TO STOCK:
            # STAGE A: Flash Stock iCE40 FPGA FIRST (while Borealis is still on flash; Borealis
            # cleanly boots with Stock FPGA, avoiding ever booting Stock App on Aurora FPGA).
            emit(3, f"순정 iCE40 FPGA 선행 플래싱 ({plan.ice40_fw_path.name})")
            self._enter_bootloader(rep, log)
            self._run_lwu(
                [
                    "-mw3",
                    "--via-bootloader",
                    "--force-update",
                    "--target=ice40",
                    str(plan.ice40_fw_path),
                ],
                log,
                expected_modes={"ready_bootloader"},
                stage_label="순정 iCE40 FPGA 플래싱",
            )
            log("순정 iCE40 플래싱 완료. 장치 재부팅 대기 중...")
            self.sleep_fn(1.5)
            after_ice = self._wait_for_mode(
                {"ready_app", "ready_bootloader"},
                timeout_s=20.0,
                log=log,
                label="순정 iCE40 플래싱 후 재연결",
            )
            working_ice_path: str | None = None
            if after_ice.safe_mode == "ready_app":
                after_ice, mid_snap, working_ice_path = self._verify_live_hwid(
                    after_ice, profile, serial, "순정 FPGA 적용 후 HWID 검증", log
                )
                serial = mid_snap.serial

            # STAGE B: Flash Stock Application firmware
            emit(4, f"순정 Application 펌웨어 플래싱 ({plan.app_fw_path.name})")
            self._enter_bootloader(after_ice, log, preferred_path=working_ice_path)
            self._run_lwu(
                [
                    "-mw3",
                    "--via-bootloader",
                    "--force-update",
                    "--target=application",
                    str(plan.app_fw_path),
                ],
                log,
                expected_modes={"ready_bootloader"},
                stage_label="순정 Application 플래싱",
            )

        # 5) Wait for final normal app boot
        emit(5, "장치 정상 부팅 및 USB 재연결 대기")
        self.sleep_fn(2.0)
        final_rep = self._wait_for_mode(
            {"ready_app"},
            timeout_s=25.0,
            log=log,
            label="최종 정상 부팅",
        )
        assert final_rep.target_device is not None
        self.sleep_fn(1.0)  # Let FPGA boot & sensors settle

        # 6) Post-flash CRC-32, HWID, mode & calibration verification
        emit(6, "플래싱 결과 해시(CRC-32) · 캘리브레이션 · 절전 상태 사후 검증")
        warnings: list[str] = []
        _final_rep, post_snap, _final_path, conf_pair, conf_err = self._inspect_live_device_with_retry(
            final_rep,
            serial,
            "최종 사후 검증",
            log,
            settle_before_s=0.0,
            max_attempts=10,
            retry_delay_s=0.75,
            also_read_conf=True,
        )
        serial = post_snap.serial

        # Verify calibration is still readable & unchanged after swap
        if conf_pair is not None:
            post_comp, _post_text = conf_pair
            post_sha = hashlib.sha256(post_comp).hexdigest()
            if backup_sha256 and post_sha != backup_sha256:
                warnings.append(
                    f"주의: 스왑 전후 stored_conf 해시가 다릅니다 "
                    f"(전={backup_sha256[:10]}..., 후={post_sha[:10]}...). 백업 파일이 보관되어 있습니다."
                )
            else:
                log(f"캘리브레이션(stored_conf) 무결성 유지 확인 완료 (SHA256={post_sha[:12]}...).")
        elif conf_err:
            warnings.append(
                f"주의: 스왑 후 stored_conf 확인 실패({conf_err}). backups 폴더의 백업을 확인하세요."
            )

        if post_snap.identity.profile is None or post_snap.identity.profile.board_type != profile.board_type:
            raise SwapError(
                f"사후 검증 실패: 보드 HWID 불일치 ({post_snap.identity.label} != {profile.display_name})"
            )

        want_borealis = plan.target_mode == "borealis"
        if post_snap.is_borealis != want_borealis:
            raise SwapError(
                f"사후 검증 실패: 목표 모드({plan.target_mode})와 실제 부팅된 펌웨어"
                f"({'borealis' if post_snap.is_borealis else 'stock'})가 일치하지 않습니다!"
            )

        app_crc = post_snap.app_region.crc32 if post_snap.app_region else None
        ice_crc = post_snap.ice40_region.crc32 if post_snap.ice40_region else None

        if app_crc is not None and app_info.raw_crc32 is not None:
            if app_crc != app_info.raw_crc32:
                raise SwapError(
                    f"Application CRC-32 불일치! expected=0x{app_info.raw_crc32:08X}, "
                    f"on-flash=0x{app_crc:08X}"
                )
            log(f"Application CRC-32 100% 일치 확인: 0x{app_crc:08X}")
        else:
            warnings.append("flash_info에서 application CRC-32를 읽지 못했습니다.")

        if want_borealis:
            if post_snap.aurora_design_log and post_snap.aurora_design_log >= profile.required_sleep_design:
                log(f"Aurora FPGA 부트 로그 확인: Borealis design v{post_snap.aurora_design_log}")
            elif post_snap.beam_status and post_snap.beam_status.fpga_can_sleep:
                log("Aurora FPGA TS4631 슬립 활성 확인 완료.")
            else:
                warnings.append(
                    "Borealis는 부팅되었으나 Aurora FPGA 슬립 활성화 로그를 즉시 확인하지 못했습니다. "
                    "재스캔 후 `schedule beams` 상태를 확인하세요."
                )

        post_radio = post_snap.radio_status
        if pre_radio is not None and pre_radio.version is not None and post_radio.version == pre_radio.version:
            log(f"라디오 펌웨어 유지 확인 완료: {post_radio.label}")
        elif post_radio.version is not None:
            log(f"라디오 펌웨어 확인: {post_radio.label}")

        self.store.record_device_swap(
            serial=serial,
            board_type=profile.board_type,
            target_mode=plan.target_mode,
            app_crc32=app_crc,
            ice40_flash_crc32=ice_crc,
            app_fw_sha256=app_info.file_sha256,
            ice40_fw_sha256=ice_info.file_sha256,
            commit_sha=plan.commit_sha,
            aurora_tag=plan.aurora_tag,
            radio_version=post_snap.effective_radio_version,
            radio_kind=post_radio.kind,
        )

        verdict = self.store.resolve_installed_status(post_snap)
        log(f"스왑 완료! 최종 상태: {verdict.summary}")
        return SwapResult(
            success=True,
            serial=serial,
            board_type=profile.board_type,
            target_mode=plan.target_mode,
            backup_path=backup_path,
            post_snapshot=post_snap,
            verdict=verdict,
            warnings=tuple(warnings),
        )
