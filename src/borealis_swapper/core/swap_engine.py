"""Safety-first firmware swap orchestrator for Borealis + Aurora <-> Stock SteamVR firmware."""

from __future__ import annotations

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
from borealis_swapper.core.usb_scanner import InterlockReport, evaluate_interlock
from borealis_swapper.core.watchman_hid import DeviceSnapshot, WatchmanClient, WatchmanHidError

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
    cp = subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return cp.returncode, (cp.stdout + "\n" + cp.stderr).strip()


class SwapEngine:
    """Executes validated two-stage (`ice40` -> `application`) swaps with backup & CRC verification."""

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

    def _run_lwu(self, args: list[str], log: LogCallback) -> str:
        if self.steamvr.lwu_exe is None:
            raise SwapError("lighthouse_watchman_update 실행 파일을 찾을 수 없습니다.")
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
                raise SwapError("작업 도중 SteamVR이 실행되었습니다! 즉시 중단합니다.")
            if len(rep.devices) > 1:
                raise SwapError(
                    "작업 도중 다른 SteamVR USB 장치가 추가 연결되었습니다! 안전을 위해 중단합니다."
                )
            if rep.safe_for_flash and rep.safe_mode in expected_modes:
                return rep
            self.sleep_fn(0.35)
        detail = (
            ", ".join(last_report.block_reasons)
            if (last_report and last_report.block_reasons)
            else "시간 초과"
        )
        raise SwapError(f"{label} 대기 시간 초과 ({timeout_s:.0f}s): {detail}")

    def validate_plan_files(self, plan: SwapPlan) -> tuple[BoardProfile, FirmwareInfo, FirmwareInfo]:
        """Strictly validate target `.fw` images against the selected board profile & swap mode."""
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

        if not ice_info.is_valid:
            raise SwapError(f"iCE40 파일 무결성 오류: {', '.join(ice_info.validation_errors)}")
        if ice_info.target != TARGET_ICE40:
            raise SwapError(f"iCE40 슬롯에 잘못된 타겟 파일이 지정됨: {ice_info.target_name}")
        if ice_info.ice40_header is None or ice_info.ice40_header.part != profile.expected_fpga_part:
            got = ice_info.ice40_header.part if ice_info.ice40_header else "unknown"
            raise SwapError(
                f"FPGA 패키지 불일치! {profile.display_name}에는 {profile.expected_fpga_part}가 필요하지만 "
                f"선택된 파일은 {got}용입니다."
            )

        if plan.target_mode == "borealis":
            if ice_info.aurora_design < profile.required_sleep_design:
                raise SwapError(
                    f"Borealis 절전을 위해 Aurora design v{profile.required_sleep_design} 이상이 필요하지만 "
                    f"선택된 FPGA는 v{ice_info.aurora_design}입니다."
                )
        else:
            if ice_info.is_aurora:
                raise SwapError(
                    "순정 롤백 모드인데 Aurora 패치 FPGA 파일이 선택되었습니다! 순정 iCE40 .fw 파일을 선택해 주세요."
                )

        if not app_info.is_valid:
            raise SwapError(f"Application 파일 무결성 오류: {', '.join(app_info.validation_errors)}")
        if app_info.target != TARGET_APPLICATION:
            raise SwapError(f"Application 슬롯에 잘못된 타겟 파일이 지정됨: {app_info.target_name}")

        return profile, ice_info, app_info

    def _enter_bootloader(self, report: InterlockReport, log: LogCallback) -> None:
        if report.safe_mode == "ready_bootloader":
            log("장치가 이미 Bootloader 모드(28DE:2301)입니다.")
            return
        assert report.target_device is not None
        log("부트로더 진입 요청 중 (HID R_COMMAND=2)...")
        try:
            with self.client_factory(report.target_device.primary_path, report.target_device.serial) as cli:
                cli.restart(bootloader=True)
        except (WatchmanHidError, OSError) as exc:
            log(f"HID 부트로더 요청 실패({exc}), `lighthouse_watchman_update -bw3`로 대체 시도...")
            self._run_lwu(["-bw3"], log)

        self._wait_for_mode({"ready_bootloader"}, timeout_s=15.0, log=log, label="Bootloader 진입")
        log("Bootloader 모드(28DE:2301) 진입 확인 완료.")

    def execute_swap(
        self,
        plan: SwapPlan,
        log: LogCallback,
        step_cb: StepCallback | None = None,
    ) -> SwapResult:
        """Run the complete validated swap flow (interlock -> backup -> ice40 -> app -> verify)."""
        total_steps = 6

        def emit(step: int, title: str) -> None:
            log(f"=== [{step}/{total_steps}] {title} ===")
            if step_cb:
                step_cb(step, total_steps, title)

        # 1) Pre-flight safety & image verification
        emit(1, "사전 안전 인터락 및 펌웨어 파일 무결성 검증")
        profile, ice_info, app_info = self.validate_plan_files(plan)
        rep = self.interlock_fn()
        if not rep.safe_for_flash or rep.target_device is None:
            raise SwapError("안전 인터락 차단:\n" + "\n".join(rep.block_reasons))

        serial = rep.target_device.serial
        backup_path: Path | None = None

        if rep.safe_mode == "ready_bootloader":
            if not plan.allow_bootloader_entry:
                raise SwapError(
                    "장치가 이미 Bootloader 모드(28DE:2301)입니다. 복구 플래싱 옵션을 명시적으로 확인해 주세요."
                )
            log(f"Bootloader 복구 모드로 진행합니다 (선택 보드: {profile.display_name}).")
        else:
            with self.client_factory(rep.target_device.primary_path, serial) as cli:
                pre_snap = cli.inspect_device()
                serial = pre_snap.serial
                if pre_snap.identity.profile is None or pre_snap.identity.profile.board_type != profile.board_type:
                    raise SwapError(
                        f"보드 불일치! 연결된 기기는 '{pre_snap.identity.label}' 이지만 "
                        f"선택된 타겟은 '{profile.display_name}' 입니다."
                    )
                log(
                    f"대상 기기 확인: {pre_snap.identity.label} (S/N {serial}, "
                    f"HWID 0x{pre_snap.identity.hwid:08X})"
                )

                # 2) Automatic calibration backup before any flash write
                emit(2, "트래커 고유 캘리브레이션(stored_conf) 자동 백업")
                try:
                    comp, text = cli.read_stored_config()
                    ts_tag = time.strftime("%Y%m%d-%H%M%S")
                    self.paths.backups_dir.mkdir(parents=True, exist_ok=True)
                    z_path = self.paths.backups_dir / f"{serial}_{ts_tag}.stored_conf.zlib"
                    j_path = self.paths.backups_dir / f"{serial}_{ts_tag}.stored_conf.json"
                    z_path.write_bytes(comp)
                    j_path.write_text(text, encoding="utf-8")
                    backup_path = j_path
                    self.store.record_device_backup(serial, j_path)
                    log(f"캘리브레이션 백업 완료 ({len(comp)}B zlib) → {j_path.name}")
                except WatchmanHidError as exc:
                    log(f"경고: 캘리브레이션 백업 건너뜀 ({exc})")

        if rep.safe_mode == "ready_bootloader":
            emit(2, "Bootloader 모드 — 캘리브레이션 백업 생략")

        # 3) Flash iCE40 FPGA
        emit(3, f"iCE40 FPGA 플래싱 ({plan.ice40_fw_path.name})")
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
        )
        log("iCE40 플래싱 완료. 장치 재부팅 대기 중...")
        self.sleep_fn(1.5)
        after_ice = self._wait_for_mode(
            {"ready_app", "ready_bootloader"},
            timeout_s=20.0,
            log=log,
            label="iCE40 플래싱 후 재연결",
        )

        # 4) Flash Application firmware
        emit(4, f"Application 펌웨어 플래싱 ({plan.app_fw_path.name})")
        self._enter_bootloader(after_ice, log)
        self._run_lwu(
            [
                "-mw3",
                "--via-bootloader",
                "--force-update",
                "--target=application",
                str(plan.app_fw_path),
            ],
            log,
        )

        # 5) Wait for normal app boot
        emit(5, "장치 정상 부팅 및 USB 재연결 대기")
        self.sleep_fn(2.0)
        after_app = self._wait_for_mode(
            {"ready_app"},
            timeout_s=25.0,
            log=log,
            label="Application 플래싱 후 정상 부팅",
        )
        assert after_app.target_device is not None
        self.sleep_fn(1.0)  # Let FPGA boot & sensors settle

        # 6) Post-flash CRC-32 & mode verification
        emit(6, "플래싱 결과 해시(CRC-32) 및 절전 상태 사후 검증")
        with self.client_factory(after_app.target_device.primary_path, serial) as cli:
            post_snap = cli.inspect_device()
            serial = post_snap.serial

        warnings: list[str] = []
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
