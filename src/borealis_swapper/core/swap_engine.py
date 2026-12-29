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

import codecs
import hashlib
import inspect
import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from borealis_swapper.config import (
    VIVE_TRACKER_2_SLEEP_FPGA_SHA256,
    VIVE_TRACKER_2_STOCK_V219_FPGA_SHA256,
    AppPaths,
)
from borealis_swapper.core.device_db import ALL_PROFILES, BoardProfile, format_fpga_version
from borealis_swapper.core.fw_format import (
    TARGET_APPLICATION,
    TARGET_ICE40,
    FirmwareInfo,
    inspect_fw_file,
)
from borealis_swapper.core.state_store import InstalledVerdict, StateStore
from borealis_swapper.core.steamvr_locator import SteamVrInstallation
from borealis_swapper.core.usb_scanner import (
    InterlockReport,
    UsbSteamVrDevice,
    evaluate_interlock,
    find_app_serial_collisions,
    is_unique_serial,
)
from borealis_swapper.core.watchman_hid import (
    DeviceSnapshot,
    RadioFirmwareStatus,
    WatchmanClient,
    WatchmanHidError,
    parse_stored_config_metadata,
)

LogCallback = Callable[[str], None]
StepCallback = Callable[[int, int, str], None]
LwuProgressCallback = Callable[[int, str], None]
LwuRunner = Callable[[list[str], dict[str, str]], tuple[int, str]]
InterlockProvider = Callable[[], InterlockReport]
ClientFactory = Callable[[str, str], WatchmanClient]

BOOTLOADER_REBOOT_PROBE_S = 2.5
BOOTLOADER_REBOOT_POLL_S = 0.25
BOOTLOADER_PNP_SETTLE_S = 1.0
BOOTLOADER_BOUNCE_CONFIRM_S = 5.0
BOOTLOADER_BOUNCE_MIN_POLLS = 14
LWU_TIMEOUT_S = 90.0

_HMD_FORBIDDEN_ICE40_TOKENS: tuple[str, ...] = ("corelv", "indexhmd")

_LWU_PERCENT_RE = re.compile(r"(\d{1,3})(?:\.\d+)?\s*%")


def parse_lwu_progress_percent(line: str) -> int | None:
    """Extract a clamped 0..100 completion percentage from `lighthouse_watchman_update` output."""
    matches = _LWU_PERCENT_RE.findall(line)
    if not matches:
        return None
    val = int(matches[-1])
    return max(0, min(100, val))


class SwapError(RuntimeError):
    """Raised when a safety check, flashing step, or post-verification fails."""


@dataclass(frozen=True)
class SwapPlan:
    target_mode: str  # "borealis" | "stock"
    board_type: str  # "vive_tracker_ver3" | "vive_tracker" | "index_controller"
    ice40_fw_path: Path
    app_fw_path: Path
    commit_sha: str | None = None
    aurora_tag: str | None = None
    allow_bootloader_entry: bool = False  # True when recovering a device already in 28DE:2301
    target_device_key: str | None = None
    target_serial: str | None = None
    target_hid_path: str | None = None


@dataclass(frozen=True)
class RebootTopologyBaseline:
    """Topology snapshot captured immediately before entering or flashing a Bootloader."""

    target_device_key: str | None
    target_serial: str
    other_app_keys: frozenset[str]
    started_from_bootloader: bool = False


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


def _default_lwu_runner_streaming(
    cmd: list[str],
    env: dict[str, str],
    *,
    cwd: Path | None = None,
    on_line: Callable[[str], None] | None = None,
    timeout_s: float = LWU_TIMEOUT_S,
) -> tuple[int, str]:
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        raise SwapError(f"lighthouse_watchman_update 실행 실패: {exc}") from exc

    lines: list[str] = []
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def _emit_line(raw_line: str) -> None:
        cleaned = raw_line.strip()
        if not cleaned:
            return
        lines.append(cleaned)
        if on_line is not None:
            on_line(cleaned)

    def _reader() -> None:
        assert proc.stdout is not None
        buf = ""
        try:
            while True:
                chunk = proc.stdout.read(256)
                if not chunk:
                    break
                buf += decoder.decode(chunk, final=False)
                while True:
                    nl = buf.find("\n")
                    cr = buf.find("\r")
                    idxs = [i for i in (nl, cr) if i >= 0]
                    if not idxs:
                        break
                    cut = min(idxs)
                    _emit_line(buf[:cut])
                    buf = buf[cut + 1 :]
            buf += decoder.decode(b"", final=True)
            if buf:
                _emit_line(buf)
        except OSError:
            pass

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()
    try:
        rc = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
        reader_thread.join(timeout=2)
        raise SwapError(
            "lighthouse_watchman_update 응답 시간 초과(90초). "
            "USB 연결 상태를 확인하고 기기가 Bootloader 모드(빨간 LED 고속 점멸, 28DE:2301)에 있다면 "
            "재시도로 복구할 수 있습니다."
        ) from exc
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
    reader_thread.join(timeout=2)
    return rc, "\n".join(lines)


def _default_lwu_runner(cmd: list[str], env: dict[str, str]) -> tuple[int, str]:
    cwd = Path(cmd[0]).parent if cmd else None
    return _default_lwu_runner_streaming(cmd, env, cwd=cwd)


def _replace_with_retry(src: Path, dst: Path) -> None:
    for attempt in range(4):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 3:
                raise
            time.sleep(0.05)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    if tmp.read_bytes() != data:
        tmp.unlink(missing_ok=True)
        raise OSError(f"백업 파일 쓰기 검증 실패: {path.name}")
    _replace_with_retry(tmp, path)


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    # Verify backup JSON is genuinely readable on disk before replacing
    json.loads(tmp.read_text(encoding="utf-8"))
    _replace_with_retry(tmp, path)


class SwapEngine:
    """Executes fail-closed two-stage swaps with HWID guard, atomic backup & CRC verification."""

    def __init__(
        self,
        paths: AppPaths,
        store: StateStore,
        steamvr: SteamVrInstallation,
        interlock_fn: InterlockProvider = evaluate_interlock,
        client_factory: ClientFactory = WatchmanClient.open,
        lwu_runner: LwuRunner | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        platform_name: str | None = None,
    ) -> None:
        self.paths = paths
        self.store = store
        self.steamvr = steamvr
        self.interlock_fn = interlock_fn
        self.client_factory = client_factory
        self.lwu_runner = lwu_runner
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn
        self._platform_name = os.name if platform_name is None else platform_name

    @property
    def _is_windows(self) -> bool:
        return self._platform_name == "nt"

    def _lwu_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.steamvr.ld_library_path:
            prev = env.get("LD_LIBRARY_PATH", "")
            lp = str(self.steamvr.ld_library_path)
            env["LD_LIBRARY_PATH"] = f"{lp}:{prev}" if prev else lp
        return env

    def _assert_processes_safe(self, rep: InterlockReport, stage_label: str) -> None:
        if rep.process_check_failed or rep.steamvr_running:
            raise SwapError(
                f"[{stage_label}] 실행 직전 안전 인터락 차단 (TOCTOU 방지):\n"
                + ("\n".join(rep.block_reasons) or "경합 VR 프로세스가 감지되었습니다.")
            )

    def _resolve_initial_target(
        self,
        plan: SwapPlan,
        stage_label: str,
    ) -> tuple[InterlockReport, UsbSteamVrDevice]:
        """Resolve and validate the exact selected Watchman v3 target before flashing."""
        rep = self.interlock_fn()
        self._assert_processes_safe(rep, stage_label)

        if len(rep.bootloader_devices) >= 2:
            raise SwapError(
                f"[{stage_label}] 실행 직전 안전 인터락 차단 (TOCTOU 방지): "
                f"Bootloader(28DE:2301) 기기가 {len(rep.bootloader_devices)}대 동시에 연결되어 있습니다."
            )
        if find_app_serial_collisions(rep.app_devices):
            raise SwapError(
                f"[{stage_label}] 실행 직전 안전 인터락 차단 (TOCTOU 방지): "
                "동일 시리얼을 보고하는 Watchman v3 기기가 2대 이상 감지되었습니다."
            )
        if not rep.safe_for_flash:
            raise SwapError(
                f"[{stage_label}] 실행 직전 안전 인터락 차단 (TOCTOU 방지):\n"
                + ("\n".join(rep.block_reasons) or "플래싱 안전 조건을 충족하지 못했습니다.")
            )

        target: UsbSteamVrDevice | None = None
        if plan.target_device_key:
            target = next(
                (d for d in rep.watchman_v3_devices if d.device_key == plan.target_device_key),
                None,
            )
        elif plan.target_serial:
            matches = [d for d in rep.watchman_v3_devices if d.serial == plan.target_serial]
            if len(matches) == 1:
                target = matches[0]
            elif len(matches) > 1:
                raise SwapError(
                    f"[{stage_label}] 안전 인터락 차단: 시리얼 '{plan.target_serial}'과 일치하는 기기가 여러 대입니다."
                )
        elif len(rep.watchman_v3_devices) == 1:
            target = rep.watchman_v3_devices[0]
        else:
            raise SwapError(
                f"[{stage_label}] 안전 인터락 차단: 다중 Watchman v3 기기({len(rep.watchman_v3_devices)}대)가 "
                "연결되어 있습니다. 스왑할 대상 기기를 명시적으로 선택해 주세요."
            )

        if target is None:
            raise SwapError(
                f"[{stage_label}] 실행 직전 안전 인터락 차단 (TOCTOU 방지): "
                "선택한 대상 기기가 연결 해제되었거나 찾을 수 없습니다."
            )

        if target.kind == "watchman_v3_app":
            # Invariant 1: Block normal-device swap whenever ANY 28DE:2301 Bootloader already exists
            if len(rep.bootloader_devices) > 0:
                raise SwapError(
                    f"[{stage_label}] 안전 인터락 차단: 이미 Bootloader(28DE:2301) 상태인 기기가 연결되어 있어 "
                    "정상 기기 스왑을 차단합니다. 먼저 Bootloader 기기를 분리하거나 복구해 주세요."
                )
            if len(rep.app_devices) >= 2 and not is_unique_serial(target.serial):
                raise SwapError(
                    f"[{stage_label}] 안전 인터락 차단: 다중 기기 공존 상태에서는 고유 시리얼이 없는 "
                    "기기를 선별 스왑할 수 없습니다."
                )
        elif target.kind == "watchman_v3_bootloader":
            if len(rep.bootloader_devices) != 1:
                raise SwapError(
                    f"[{stage_label}] 안전 인터락 차단: Bootloader(28DE:2301) 기기가 정확히 1대가 아닙니다."
                )
        else:
            raise SwapError(
                f"[{stage_label}] 안전 인터락 차단: 선택된 기기는 Watchman v3 기기가 아닙니다."
            )
        return rep, target

    def _assert_app_target(
        self,
        target_device_key: str | None,
        target_serial: str,
        stage_label: str,
    ) -> tuple[InterlockReport, UsbSteamVrDevice]:
        """Verify target 28DE:2300 is still present with ZERO coexisting 28DE:2301 bootloaders."""
        rep = self.interlock_fn()
        self._assert_processes_safe(rep, stage_label)
        if not rep.safe_for_flash:
            raise SwapError(
                f"[{stage_label}] 실행 직전 안전 인터락 차단 (TOCTOU 방지):\n"
                + ("\n".join(rep.block_reasons) or "안전 인터락이 깨졌습니다.")
            )
        if len(rep.bootloader_devices) > 0:
            raise SwapError(
                f"[{stage_label}] 실행 직전 안전 인터락 차단 (TOCTOU 방지): "
                "이미 Bootloader(28DE:2301) 상태인 기기가 감지되어 정상 기기 작업을 차단합니다."
            )
        if find_app_serial_collisions(rep.app_devices):
            raise SwapError(
                f"[{stage_label}] 실행 직전 안전 인터락 차단 (TOCTOU 방지): "
                "Watchman v3 기기 시리얼 충돌이 감지되었습니다."
            )

        target: UsbSteamVrDevice | None = None
        if target_device_key:
            target = next((d for d in rep.app_devices if d.device_key == target_device_key), None)
        if target is None and is_unique_serial(target_serial):
            matches = [d for d in rep.app_devices if d.serial == target_serial]
            if len(matches) == 1:
                target = matches[0]
        if target is None:
            raise SwapError(
                f"[{stage_label}] 실행 직전 안전 인터락 차단 (TOCTOU 방지): "
                f"대상 기기(S/N {target_serial})가 정상 앱 모드(28DE:2300)에서 사라졌습니다."
            )
        return rep, target

    def _check_bootloader_topology(
        self,
        rep: InterlockReport,
        baseline: RebootTopologyBaseline,
        stage_label: str,
    ) -> tuple[bool, UsbSteamVrDevice | None, str]:
        """Check Invariants 3 & 4 (single 2301 + unique serial match OR differential topology proof)."""
        if len(rep.bootloader_devices) == 0:
            return False, None, f"[{stage_label}] Bootloader(28DE:2301) 기기가 감지되지 않았습니다."
        if len(rep.bootloader_devices) >= 2:
            return (
                False,
                None,
                f"[{stage_label}] 실행 직전 안전 인터락 차단 (TOCTOU 방지): "
                f"Bootloader(28DE:2301) 기기가 {len(rep.bootloader_devices)}대 동시에 감지되었습니다!",
            )

        bl = rep.bootloader_devices[0]
        current_app_keys = frozenset(d.device_key for d in rep.app_devices)

        if baseline.started_from_bootloader:
            if is_unique_serial(baseline.target_serial) and is_unique_serial(bl.serial):
                if bl.serial != baseline.target_serial:
                    return (
                        False,
                        None,
                        f"[{stage_label}] TOCTOU 차단: Bootloader 시리얼 불일치 "
                        f"(expected={baseline.target_serial}, actual={bl.serial})",
                    )
            if current_app_keys != baseline.other_app_keys:
                return (
                    False,
                    None,
                    f"[{stage_label}] TOCTOU 차단: Bootloader 복구 직전 공존 28DE:2300 토폴로지가 변경되었습니다.",
                )
            return True, bl, ""

        # Transitioned from normal 28DE:2300 -> 28DE:2301
        if is_unique_serial(bl.serial):
            if bl.serial != baseline.target_serial:
                return (
                    False,
                    None,
                    f"[{stage_label}] 안전 차단 (TOCTOU 방지): Bootloader(28DE:2301) 시리얼이 "
                    f"대상 기기와 불일치합니다 (expected={baseline.target_serial}, actual={bl.serial})!",
                )
            if not baseline.other_app_keys.issubset(current_app_keys):
                return (
                    False,
                    None,
                    f"[{stage_label}] 안전 차단 (TOCTOU 방지): 비대상 Watchman v3 기기가 "
                    "사라져 토폴로지 무결성이 깨졌습니다.",
                )
            return True, bl, ""

        # Non-unique placeholder bootloader serial (e.g. "LHR BL"):
        # Require strict Differential Topology Proof:
        #   (a) after_2301 == 1 (verified above)
        #   (b) target 28DE:2300 disappeared
        #   (c) every non-target 28DE:2300 in Others_before remained intact (and no unexpected 2300 appeared)
        if baseline.target_device_key and baseline.target_device_key in current_app_keys:
            return (
                False,
                None,
                f"[{stage_label}] 차분 토폴로지 증명 실패 (TOCTOU 차단): "
                "대상 기기(28DE:2300)가 아직 남아 있어 28DE:2301이 대상 기기임을 증명할 수 없습니다.",
            )
        if current_app_keys != baseline.other_app_keys:
            return (
                False,
                None,
                f"[{stage_label}] 차분 토폴로지 증명 실패 (TOCTOU 차단): "
                "비대상 Watchman v3(28DE:2300) 연결 상태가 변경되어 28DE:2301 대상을 확신할 수 없습니다.",
            )
        return True, bl, ""

    def _assert_bootloader_topology(
        self,
        baseline: RebootTopologyBaseline,
        stage_label: str,
    ) -> tuple[InterlockReport, UsbSteamVrDevice]:
        rep = self.interlock_fn()
        self._assert_processes_safe(rep, stage_label)
        if not rep.safe_for_flash:
            raise SwapError(
                f"[{stage_label}] 실행 직전 안전 인터락 차단 (TOCTOU 방지):\n"
                + ("\n".join(rep.block_reasons) or "안전 인터락이 깨졌습니다.")
            )
        ok, bl, reason = self._check_bootloader_topology(rep, baseline, stage_label)
        if not ok or bl is None:
            raise SwapError(reason)
        return rep, bl

    def _run_lwu_exec(
        self,
        args: list[str],
        log: LogCallback,
        *,
        lwu_progress_cb: LwuProgressCallback | None = None,
    ) -> str:
        assert self.steamvr.lwu_exe is not None
        cmd = [str(self.steamvr.lwu_exe), *args]
        log(f"$ {' '.join(cmd)}")

        def _handle_line(line: str) -> None:
            log(f"  {line}")
            if lwu_progress_cb is not None:
                pct = parse_lwu_progress_percent(line)
                if pct is not None:
                    lwu_progress_cb(pct, line)

        if self.lwu_runner is None:
            rc, output = _default_lwu_runner_streaming(
                cmd,
                self._lwu_env(),
                cwd=self.steamvr.lwu_exe.parent,
                on_line=_handle_line,
            )
        else:
            rc, output = self.lwu_runner(cmd, self._lwu_env())
            if output:
                for line in output.splitlines():
                    cleaned = line.strip()
                    if cleaned:
                        _handle_line(cleaned)
        if rc != 0:
            raise SwapError(
                f"lighthouse_watchman_update 오류 (exit={rc}):\n{output or '(출력 없음)'}"
            )
        return output

    def _run_lwu_bootloader(
        self,
        args: list[str],
        log: LogCallback,
        baseline: RebootTopologyBaseline,
        stage_label: str,
        *,
        lwu_progress_cb: LwuProgressCallback | None = None,
    ) -> str:
        if self.steamvr.lwu_exe is None:
            raise SwapError("lighthouse_watchman_update 실행 파일을 찾을 수 없습니다.")
        # Zero-TOCTOU gate enforcing Invariants 3 & 4 immediately before `-mw3 --via-bootloader`
        self._assert_bootloader_topology(baseline, stage_label)
        return self._run_lwu_exec(args, log, lwu_progress_cb=lwu_progress_cb)

    def _run_lwu_solo_bw3(
        self,
        target_device_key: str,
        target_serial: str,
        log: LogCallback,
        *,
        lwu_progress_cb: LwuProgressCallback | None = None,
    ) -> str:
        if self.steamvr.lwu_exe is None:
            raise SwapError("lighthouse_watchman_update 실행 파일을 찾을 수 없습니다.")
        rep, _target = self._assert_app_target(
            target_device_key,
            target_serial,
            "Bootloader 전환 (-bw3)",
        )
        # Invariant 2: NEVER execute serial-less `-bw3` when any other 28DE:2300 is attached!
        if len(rep.app_devices) != 1 or len(rep.bootloader_devices) != 0:
            raise SwapError(
                "[Bootloader 전환 (-bw3)] 안전 차단 (TOCTOU 방지): "
                "다른 Watchman v3 기기가 연결되어 있어 시리얼 없는 `-bw3` 실행을 차단합니다."
            )
        return self._run_lwu_exec(["-bw3"], log, lwu_progress_cb=lwu_progress_cb)

    def _wait_for_bootloader_topology(
        self,
        baseline: RebootTopologyBaseline,
        timeout_s: float,
        label: str,
    ) -> tuple[InterlockReport, UsbSteamVrDevice]:
        deadline = self.clock_fn() + timeout_s
        last_reason = "시간 초과"
        while self.clock_fn() <= deadline:
            rep = self.interlock_fn()
            self._assert_processes_safe(rep, label)
            if len(rep.bootloader_devices) >= 2:
                raise SwapError(
                    f"[{label}] 작업 도중 Bootloader(28DE:2301) 기기가 2대 이상 감지되었습니다! 즉시 중단합니다."
                )
            ok, bl, reason = self._check_bootloader_topology(rep, baseline, label)
            if ok and bl is not None:
                return rep, bl
            if reason:
                last_reason = reason
            # Fail fast if a non-target 2300 vanished while 2301 appeared (diff topology broken)
            if len(rep.bootloader_devices) == 1 and "불일치" in reason:
                raise SwapError(reason)
            if len(rep.bootloader_devices) == 1 and "비대상 Watchman v3" in reason:
                raise SwapError(reason)
            self.sleep_fn(0.35)
        raise SwapError(f"{label} 대기 시간 초과 ({timeout_s:.0f}s): {last_reason}")

    def _wait_for_target_after_flash(
        self,
        baseline: RebootTopologyBaseline,
        *,
        expect_app_only: bool,
        timeout_s: float,
        label: str,
        bootloader_confirm_s: float = BOOTLOADER_BOUNCE_CONFIRM_S,
        bootloader_min_polls: int = BOOTLOADER_BOUNCE_MIN_POLLS,
    ) -> tuple[str, InterlockReport, UsbSteamVrDevice]:
        """Wait for the exact target device to reboot into 28DE:2300 (or detect sustained 2301 bounce).

        Invariant 5: Never mistakes a coexisting non-target 28DE:2300 for the freshly rebooted target.
        Debounces lingering `28DE:2301` immediately after `lwu` exits so normal PnP teardown never
        causes a false BOARD_ACCEPTS abort or mid-reboot Stage B collision.
        """
        deadline = self.clock_fn() + timeout_s
        last_detail = "대상 기기 재연결 대기 중"
        use_unique_serial = is_unique_serial(baseline.target_serial)
        bl_first_seen_at: float | None = None
        bl_consecutive_polls = 0
        saw_bl_absent = False

        while self.clock_fn() <= deadline:
            rep = self.interlock_fn()
            self._assert_processes_safe(rep, label)
            if len(rep.bootloader_devices) >= 2:
                raise SwapError(
                    f"[{label}] 작업 도중 Bootloader(28DE:2301) 기기가 2대 이상 감지되었습니다! 즉시 중단합니다."
                )
            if find_app_serial_collisions(rep.app_devices):
                raise SwapError(
                    f"[{label}] 작업 도중 Watchman v3 기기 시리얼 충돌이 감지되었습니다! 즉시 중단합니다."
                )

            matched_app: UsbSteamVrDevice | None = None
            if use_unique_serial:
                matches = [d for d in rep.app_devices if d.serial == baseline.target_serial]
                if len(matches) > 1:
                    raise SwapError(
                        f"[{label}] 시리얼 '{baseline.target_serial}' 중복 감지로 안전 중단합니다."
                    )
                if len(matches) == 1:
                    matched_app = matches[0]
            else:
                # Bootloader recovery from placeholder serial ("LHR BL"):
                # Target MUST be the sole newly-appeared 28DE:2300 while all Others_before stay intact!
                current_app_keys = frozenset(d.device_key for d in rep.app_devices)
                if not baseline.other_app_keys.issubset(current_app_keys):
                    raise SwapError(
                        f"[{label}] 복구 도중 기존 공존 28DE:2300 기기가 분리되어 "
                        "복구 대상을 확정할 수 없습니다 (Fail-Closed 중단)."
                    )
                new_apps = [d for d in rep.app_devices if d.device_key not in baseline.other_app_keys]
                if len(new_apps) > 1:
                    raise SwapError(
                        f"[{label}] 복구 도중 새 28DE:2300 기기가 {len(new_apps)}대 동시에 나타나 "
                        "대상을 확정할 수 없습니다 (Fail-Closed 중단)."
                    )
                if len(new_apps) == 1 and len(rep.bootloader_devices) == 0:
                    matched_app = new_apps[0]

            if matched_app is not None:
                if len(rep.bootloader_devices) > 0:
                    # Wait for Windows PnP to finish tearing down previous 28DE:2301 ghost handle
                    last_detail = "이전 Bootloader(28DE:2301) 핸들 정리 대기 중"
                    self.sleep_fn(0.35)
                    continue
                if not matched_app.has_control_interface:
                    # Wait for Windows composite HID mi_00 control interface to bind
                    last_detail = "Windows HID 제어 인터페이스(mi_00) 바인딩 대기 중"
                    self.sleep_fn(0.35)
                    continue
                return "ready_app", rep, matched_app

            if not expect_app_only and len(rep.bootloader_devices) == 1:
                ok_bl, bl, bl_reason = self._check_bootloader_topology(rep, baseline, label)
                if ok_bl and bl is not None:
                    now = self.clock_fn()
                    if bl_first_seen_at is None:
                        bl_first_seen_at = now
                    bl_consecutive_polls += 1
                    # Confirm bootloader bounce only after 2301 disappears & reappears (genuine reboot
                    # bounce) OR stays continuously present across the grace window/poll threshold.
                    reappeared = saw_bl_absent and bl_consecutive_polls >= 2
                    sustained = (
                        (now - bl_first_seen_at) >= bootloader_confirm_s
                        or bl_consecutive_polls >= bootloader_min_polls
                    )
                    if reappeared or sustained:
                        return "ready_bootloader", rep, bl
                    last_detail = "Bootloader(28DE:2301) 재부팅 전환 완료 여부 확인 중"
                elif bl_reason:
                    bl_first_seen_at = None
                    bl_consecutive_polls = 0
                    last_detail = bl_reason
            else:
                if bl_consecutive_polls > 0 or len(rep.bootloader_devices) == 0:
                    saw_bl_absent = True
                bl_first_seen_at = None
                bl_consecutive_polls = 0

            self.sleep_fn(0.35)
        raise SwapError(f"{label} 대기 시간 초과 ({timeout_s:.0f}s): {last_detail}")

    def validate_plan_files(self, plan: SwapPlan) -> tuple[BoardProfile, FirmwareInfo, FirmwareInfo]:
        """Strictly validate target `.fw` images against board profile, SAMG55 arch & swap mode."""
        if plan.board_type not in ALL_PROFILES:
            raise SwapError(f"알 수 없는 보드 타겟: {plan.board_type}")
        profile = ALL_PROFILES[plan.board_type]
        if not profile.poc_supported:
            raise SwapError(f"현재 버전에서는 {profile.display_name}를 지원하지 않습니다.")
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

        ice_name_lower = plan.ice40_fw_path.name.lower()
        if any(tok in ice_name_lower for tok in _HMD_FORBIDDEN_ICE40_TOKENS):
            raise SwapError(
                f"안전 차단: 선택된 FPGA 파일({plan.ice40_fw_path.name})은 유선 HMD 전용(corelv/indexhmd) "
                "비트스트림으로 보입니다. 핀맵 불일치 방지를 위해 플래싱을 차단합니다."
            )

        if plan.target_mode == "borealis":
            if not app_info.is_borealis_app:
                raise SwapError(
                    "Borealis 적용 모드인데 선택된 Application 파일에서 Borealis 시그니처가 확인되지 않습니다."
                )
            if profile.required_sleep_design > 0:
                if ice_info.aurora_design < profile.required_sleep_design:
                    raise SwapError(
                        f"Borealis 절전을 위해 Aurora design v{profile.required_sleep_design} 이상이 필요하지만 "
                        f"선택된 FPGA는 v{ice_info.aurora_design}입니다."
                    )
            else:
                if ice_info.aurora_design != 0 or ice_info.is_aurora:
                    raise SwapError(
                        f"{profile.display_name}(TS4231)은 미패치 순정 Valve CB132 v2.26 FPGA가 필요합니다. "
                        f"BRLS 패치된 Aurora FPGA(design v{ice_info.aurora_design})를 적용하면 절전이 꺼지므로 차단했습니다."
                    )
                if ice_info.file_sha256.lower() == VIVE_TRACKER_2_STOCK_V219_FPGA_SHA256:
                    raise SwapError(
                        f"선택된 FPGA({plan.ice40_fw_path.name})는 구버전 v2.19(0x0213)로 TS4231 절전을 지원하지 않습니다. "
                        "Borealis 절전 적용에는 Valve CB132 v2.26(ice40cm_hdk_20181219v2_26.fw)이 필요합니다."
                    )
                if (
                    profile.board_type == "vive_tracker"
                    and ice_info.file_sha256.lower() != VIVE_TRACKER_2_SLEEP_FPGA_SHA256
                ):
                    raise SwapError(
                        f"선택된 FPGA({plan.ice40_fw_path.name}, SHA256={ice_info.file_sha256[:12]}...)가 "
                        f"{profile.display_name}용으로 검증된 Valve CB132 v2.26 화이트리스트"
                        f"({VIVE_TRACKER_2_SLEEP_FPGA_SHA256[:12]}...)와 일치하지 않습니다. "
                        "HMD용(corelv) 또는 미검증 FPGA 오플래싱 방지를 위해 차단했습니다."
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

    def _control_hid_paths(
        self,
        dev: UsbSteamVrDevice,
        *,
        preferred_path: str | None = None,
    ) -> list[str]:
        paths: list[str] = []
        if preferred_path:
            paths.append(preferred_path)
        if dev.primary_path and dev.primary_path not in paths:
            paths.append(dev.primary_path)
        for iface, p in dev.interface_paths:
            if iface in (0, -1) and p not in paths:
                paths.append(p)
        return paths

    def _call_client_restart(self, cli: WatchmanClient, report_size: int | None) -> bool:
        """Invoke `cli.restart(bootloader=True)` passing `report_size` only if supported."""
        if report_size is None:
            cli.restart(bootloader=True)
            return True
        try:
            sig = inspect.signature(cli.restart)
        except (TypeError, ValueError):
            return False
        if "report_size" not in sig.parameters:
            return False
        cli.restart(bootloader=True, report_size=report_size)
        return True

    def _probe_early_bootloader_after_0x16_error(
        self,
        baseline: RebootTopologyBaseline,
    ) -> tuple[str, InterlockReport | None]:
        """Briefly poll after a SET 0x16 error to see if the target already rebooted into 2301."""
        max_polls = max(1, int(round(BOOTLOADER_REBOOT_PROBE_S / BOOTLOADER_REBOOT_POLL_S)))
        deadline = self.clock_fn() + BOOTLOADER_REBOOT_PROBE_S
        last_rep: InterlockReport | None = None
        for idx in range(max_polls):
            rep = self.interlock_fn()
            last_rep = rep
            self._assert_processes_safe(rep, "Bootloader 조기 감지")
            if len(rep.bootloader_devices) >= 2:
                raise SwapError(
                    "[Bootloader 조기 감지] Bootloader(28DE:2301) 기기가 2대 이상 감지되어 중단합니다."
                )
            ok_bl, _bl, _reason = self._check_bootloader_topology(rep, baseline, "Bootloader 조기 감지")
            if ok_bl:
                return "bootloader", rep
            current_app_keys = frozenset(d.device_key for d in rep.app_devices)
            if baseline.target_device_key and baseline.target_device_key not in current_app_keys:
                return "rebooting", rep
            if idx + 1 >= max_polls or self.clock_fn() >= deadline:
                break
            self.sleep_fn(BOOTLOADER_REBOOT_POLL_S)
        return "still_app", last_rep

    def _enter_bootloader(
        self,
        target_dev: UsbSteamVrDevice,
        current_rep: InterlockReport,
        log: LogCallback,
        *,
        preferred_path: str | None = None,
        lwu_progress_cb: LwuProgressCallback | None = None,
    ) -> tuple[InterlockReport, RebootTopologyBaseline]:
        if target_dev.kind == "watchman_v3_bootloader":
            baseline = RebootTopologyBaseline(
                target_device_key=None,
                target_serial=target_dev.serial,
                other_app_keys=frozenset(d.device_key for d in current_rep.app_devices),
                started_from_bootloader=True,
            )
            verified_rep, _bl = self._assert_bootloader_topology(baseline, "Bootloader 상태 확인")
            log("장치가 이미 Bootloader 모드(28DE:2301)입니다.")
            return verified_rep, baseline

        verified_rep, verified_target = self._assert_app_target(
            target_dev.device_key,
            target_dev.serial,
            "Bootloader 진입 요청",
        )
        baseline = RebootTopologyBaseline(
            target_device_key=verified_target.device_key,
            target_serial=verified_target.serial,
            other_app_keys=frozenset(
                d.device_key for d in verified_rep.app_devices if d.device_key != verified_target.device_key
            ),
            started_from_bootloader=False,
        )
        candidates = self._control_hid_paths(verified_target, preferred_path=preferred_path)
        sizes: tuple[int | None, ...] = (None, 64) if self._is_windows else (None,)

        log(f"부트로더 진입 요청 중 (대상 S/N {verified_target.serial}, HID R_COMMAND=2)...")
        early_bl_rep: InterlockReport | None = None
        reboot_triggered = False
        last_exc: Exception | None = None

        for cand_path in candidates:
            for sz in sizes:
                try:
                    with self.client_factory(cand_path, verified_target.serial) as cli:
                        invoked = self._call_client_restart(cli, sz)
                    if not invoked:
                        continue
                    reboot_triggered = True
                    break
                except (WatchmanHidError, OSError) as exc:
                    last_exc = exc
                    sz_label = f"{sz}B" if sz is not None else ("65B" if self._is_windows else "64B")
                    log(
                        f"HID SET 0x16 ({sz_label}) 오류 반환({exc}) — "
                        "장치 리부트 및 Bootloader(28DE:2301) 조기 진입 여부 확인 중..."
                    )
                    probe_state, probe_rep = self._probe_early_bootloader_after_0x16_error(baseline)
                    if probe_state == "bootloader" and probe_rep is not None:
                        log(
                            "SET 0x16 직후 Bootloader(28DE:2301) 진입이 확인되었습니다 "
                            "(정상 리부트 중 USB 단절). `-bw3` 대체를 생략합니다."
                        )
                        early_bl_rep = probe_rep
                        reboot_triggered = True
                        break
                    if probe_state == "rebooting":
                        log(
                            "SET 0x16 직후 대상 기기가 리부트 중입니다 — "
                            "Bootloader(28DE:2301) 출현 대기로 진행합니다."
                        )
                        reboot_triggered = True
                        break
            if reboot_triggered:
                break

        if not reboot_triggered:
            # Invariant 2: NEVER run serial-less `-bw3` while other 28DE:2300 devices are connected!
            if baseline.other_app_keys:
                raise SwapError(
                    f"HID 부트로더 진입(0x16)에 실패했습니다 ({last_exc}).\n"
                    f"다른 Watchman v3 기기({len(baseline.other_app_keys)}대)가 함께 연결되어 있어 "
                    "오플래싱 방지를 위해 시리얼 없는 `-bw3` 대체를 차단했습니다.\n"
                    "다른 VR 트래커/컨트롤러/유선 HMD를 잠시 분리한 뒤 다시 시도해 주세요."
                )
            log(f"HID 부트로더 요청 실패({last_exc}), `lighthouse_watchman_update -bw3`로 대체 시도...")
            self._run_lwu_solo_bw3(
                verified_target.device_key,
                verified_target.serial,
                log,
                lwu_progress_cb=lwu_progress_cb,
            )

        if early_bl_rep is not None:
            bl_rep = early_bl_rep
        else:
            bl_rep, _bl = self._wait_for_bootloader_topology(
                baseline,
                timeout_s=15.0,
                label="Bootloader 진입",
            )
        log(
            f"Bootloader 모드(28DE:2301) 진입 확인 완료 — "
            f"Windows PnP 드라이버 안정화 대기 ({BOOTLOADER_PNP_SETTLE_S:.1f}s)..."
        )
        self.sleep_fn(BOOTLOADER_PNP_SETTLE_S)
        return bl_rep, baseline

    def _backup_calibration_fail_closed(
        self,
        cli: WatchmanClient,
        serial: str,
        log: LogCallback,
    ) -> tuple[Path, str]:
        """Atomically back up `stored_conf` before flashing. Fails CLOSED if no backup is available."""
        try:
            consume_cached = getattr(cli, "consume_cached_stored_config", None)
            cached_pair = consume_cached() if callable(consume_cached) else None
            if cached_pair is not None:
                comp, text = cached_pair
            else:
                comp, text = cli.read_stored_config()
            meta = parse_stored_config_metadata(text)
            if (meta.device_class or "").strip().lower() == "hmd":
                raise SwapError(
                    "안전 차단: 캘리브레이션(stored_conf)의 device_class가 'hmd'로 확인되었습니다! "
                    "유선 HMD 오플래싱 방지를 위해 작업을 즉시 중단합니다."
                )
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
        except SwapError:
            raise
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

    def _candidate_hid_paths(self, dev: UsbSteamVrDevice, *, include_non_zero: bool) -> list[str]:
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
        initial_dev: UsbSteamVrDevice,
        baseline: RebootTopologyBaseline,
        serial_hint: str,
        stage_label: str,
        log: LogCallback,
        *,
        settle_before_s: float = 0.8,
        max_attempts: int = 10,
        retry_delay_s: float = 0.75,
        also_read_conf: bool = False,
        abort_on_bootloader: bool = False,
        require_console_response: bool = False,
    ) -> tuple[InterlockReport, UsbSteamVrDevice, DeviceSnapshot, str, tuple[bytes, str] | None, str | None]:
        """Inspect a freshly rebooted Watchman v3 device with handle-reopen & USB re-enumeration."""
        if settle_before_s > 0:
            self.sleep_fn(settle_before_s)

        rep = initial_rep
        dev = initial_dev
        last_err: Exception | None = None
        last_unresponsive_result: (
            tuple[InterlockReport, UsbSteamVrDevice, DeviceSnapshot, str, tuple[bytes, str] | None, str | None]
            | None
        ) = None
        for attempt in range(1, max_attempts + 1):
            if attempt > 1:
                mode, rep, dev = self._wait_for_target_after_flash(
                    baseline,
                    expect_app_only=(not abort_on_bootloader),
                    timeout_s=10.0,
                    label=f"{stage_label} USB 재확인",
                )
                if abort_on_bootloader and mode == "ready_bootloader":
                    raise SwapError(
                        f"[{stage_label}] 장치가 정상 부팅을 유지하지 못하고 Bootloader(28DE:2301)로 복귀했습니다! "
                        "하드웨어 보호를 위해 다음 단계를 중단합니다."
                    )
            candidates = self._candidate_hid_paths(dev, include_non_zero=(attempt >= 3))
            for cand_path in candidates:
                try:
                    with self.client_factory(cand_path, serial_hint) as cli:
                        snap = cli.inspect_device()
                        conf_pair: tuple[bytes, str] | None = None
                        conf_err: str | None = None
                        if also_read_conf:
                            try:
                                consume_cached = getattr(cli, "consume_cached_stored_config", None)
                                cached_pair = consume_cached() if callable(consume_cached) else None
                                conf_pair = cached_pair if cached_pair is not None else cli.read_stored_config()
                            except WatchmanHidError as exc:
                                conf_err = str(exc)
                    if (
                        require_console_response
                        and (not snap.console_skipped)
                        and snap.console_info.git_tag is None
                        and snap.app_region is None
                    ):
                        last_unresponsive_result = (rep, dev, snap, cand_path, conf_pair, conf_err)
                        last_err = WatchmanHidError("콘솔 info/flash_info 응답 없음")
                        continue
                    return rep, dev, snap, cand_path, conf_pair, conf_err
                except (WatchmanHidError, OSError) as exc:
                    last_err = exc

            if attempt < max_attempts:
                ifaces = ",".join(str(i) for i, _ in dev.interface_paths)
                log(
                    f"[{stage_label}] 부팅 직후 USB HID 응답 대기 중 ({last_err}, ifaces=[{ifaces}]) "
                    f"— 핸들 재오픈 재시도 ({attempt}/{max_attempts - 1})..."
                )
                self.sleep_fn(retry_delay_s)

        if last_unresponsive_result is not None:
            return last_unresponsive_result
        raise SwapError(
            f"[{stage_label}] 장치 부팅 후 HID 응답(0x05)을 받지 못했습니다 ({max_attempts}회 재시도): {last_err}"
        )

    def _verify_live_hwid(
        self,
        rep: InterlockReport,
        dev: UsbSteamVrDevice,
        baseline: RebootTopologyBaseline,
        expected_profile: BoardProfile,
        serial_hint: str,
        stage_label: str,
        log: LogCallback,
        *,
        abort_on_bootloader: bool = False,
    ) -> tuple[InterlockReport, UsbSteamVrDevice, DeviceSnapshot, str]:
        fresh_rep, fresh_dev, snap, working_path, _conf, _conf_err = self._inspect_live_device_with_retry(
            rep,
            dev,
            baseline,
            serial_hint,
            stage_label,
            log,
            settle_before_s=0.8,
            max_attempts=10,
            retry_delay_s=0.75,
            abort_on_bootloader=abort_on_bootloader,
        )
        if snap.is_hmd:
            raise SwapError(
                f"[{stage_label}] 안전 차단: 기기가 HMD(device_class=hmd)로 확인되어 즉시 중단합니다!"
            )
        if snap.identity.profile is None or snap.identity.profile.board_type != expected_profile.board_type:
            raise SwapError(
                f"[{stage_label}] 하드웨어 HWID 불일치! "
                f"실제 기기는 '{snap.identity.label}' (0x{snap.identity.hwid:08X}) 이지만 "
                f"선택된 타겟은 '{expected_profile.display_name}' 입니다."
            )
        if is_unique_serial(snap.serial):
            self.store.record_device_identity(snap.serial, expected_profile.board_type, snap.identity.hwid)
        return fresh_rep, fresh_dev, snap, working_path

    def execute_swap(
        self,
        plan: SwapPlan,
        log: LogCallback,
        step_cb: StepCallback | None = None,
        lwu_progress_cb: LwuProgressCallback | None = None,
    ) -> SwapResult:
        """Run the complete fail-closed selective swap flow with optimal stage order & verification."""
        total_steps = 6

        def emit(step: int, title: str) -> None:
            log(f"=== [{step}/{total_steps}] {title} ===")
            if step_cb:
                step_cb(step, total_steps, title)

        # 1) Pre-flight safety & image verification
        emit(1, "사전 안전 인터락 및 펌웨어 파일 무결성 검증")
        profile, ice_info, app_info = self.validate_plan_files(plan)
        rep, target_dev = self._resolve_initial_target(plan, "사전 점검")

        serial = target_dev.serial
        backup_path: Path | None = None
        backup_sha256: str = ""
        pre_radio: RadioFirmwareStatus | None = None
        # Only honor `plan.target_hid_path` if it still belongs to the freshly enumerated target!
        fresh_iface_paths = {p for _, p in target_dev.interface_paths}
        if target_dev.primary_path:
            fresh_iface_paths.add(target_dev.primary_path)
        initial_preferred_path = (
            plan.target_hid_path
            if (plan.target_hid_path and plan.target_hid_path in fresh_iface_paths)
            else target_dev.primary_path
        )

        if target_dev.kind == "watchman_v3_bootloader":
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
            pre_candidates = self._control_hid_paths(target_dev, preferred_path=initial_preferred_path)
            pre_snap: DeviceSnapshot | None = None
            pre_last_err: Exception | None = None
            working_pre_path = initial_preferred_path
            for cand_path in pre_candidates:
                try:
                    with self.client_factory(cand_path, serial) as cli:
                        pre_snap = cli.inspect_device()
                        working_pre_path = cand_path
                        serial = pre_snap.serial
                        if pre_snap.is_hmd:
                            raise SwapError(
                                f"안전 차단: 선택한 기기('{pre_snap.friendly_name}')는 유선 VR 헤드셋(HMD)으로 "
                                "보호 잠금 대상입니다. HMD에는 펌웨어 스왑을 실행할 수 없습니다."
                            )
                        if (
                            pre_snap.identity.profile is None
                            or pre_snap.identity.profile.board_type != profile.board_type
                        ):
                            raise SwapError(
                                f"보드 불일치! 연결된 기기는 '{pre_snap.identity.label}' 이지만 "
                                f"선택된 타겟은 '{profile.display_name}' 입니다."
                            )
                        if is_unique_serial(serial):
                            self.store.record_device_identity(
                                serial, profile.board_type, pre_snap.identity.hwid
                            )
                        pre_radio = pre_snap.radio_status
                        log(
                            f"대상 기기 확인: {pre_snap.identity.label} (S/N {serial}, "
                            f"HWID 0x{pre_snap.identity.hwid:08X}, Radio: {pre_radio.label})"
                        )

                        # 2) Mandatory atomic calibration backup before any flash write (FAIL-CLOSED)
                        emit(2, "트래커 고유 캘리브레이션(stored_conf) 필수 원자적 백업")
                        backup_path, backup_sha256 = self._backup_calibration_fail_closed(
                            cli, serial, log
                        )
                    break
                except SwapError:
                    raise
                except (WatchmanHidError, OSError) as exc:
                    pre_last_err = exc
            if pre_snap is None:
                raise SwapError(
                    f"사전 기기 조회(HID)에 실패했습니다: {pre_last_err or '사용 가능한 제어 HID 경로 없음'}"
                )
            initial_preferred_path = working_pre_path

        # 3 & 4) Direction-optimal two-stage flashing
        final_baseline: RebootTopologyBaseline
        if plan.target_mode == "borealis":
            # STAGE A: Flash Borealis APPLICATION FIRST!
            emit(3, f"Borealis Application 선행 플래싱 및 HWID 부팅 검증 ({plan.app_fw_path.name})")
            _bl_rep_a, baseline_a = self._enter_bootloader(
                target_dev,
                rep,
                log,
                preferred_path=initial_preferred_path,
                lwu_progress_cb=lwu_progress_cb,
            )
            self._run_lwu_bootloader(
                [
                    "-mw3",
                    "--via-bootloader",
                    "--force-update",
                    "--target=application",
                    str(plan.app_fw_path),
                ],
                log,
                baseline_a,
                "Borealis Application 플래싱",
                lwu_progress_cb=lwu_progress_cb,
            )
            log("Borealis Application 플래싱 완료. 정상 부팅 및 HWID 일치 확인 대기 중...")
            self.sleep_fn(2.0)
            after_mode, after_app_rep, after_app_dev = self._wait_for_target_after_flash(
                baseline_a,
                expect_app_only=False,
                timeout_s=25.0,
                label="Borealis Application 부팅 확인",
            )
            if after_mode != "ready_app":
                raise SwapError(
                    "안전 차단: Borealis Application 플래싱 후 장치가 정상 부팅하지 않고 Bootloader(28DE:2301)로 복귀했습니다!\n"
                    "가능한 원인: (1) 선택한 보드 타겟과 실제 기기의 HWID가 불일치하여 Borealis의 BOARD_ACCEPTS()가 "
                    "핀·FPGA 구동 전 장치를 안전하게 보호함, 또는 (2) 기기에 이미 손상되거나 보드에 맞지 않는 FPGA가 "
                    "저장되어 있어 Borealis가 파란 LED 3초 점멸 후 Bootloader로 복귀함.\n"
                    "잘못된 FPGA(CB132/BG121)가 구워지지 않도록 iCE40 단계를 중단했습니다. 올바른 기종 선택 여부를 먼저 확인해 주세요."
                )
            after_app_rep, after_app_dev, mid_snap, working_path = self._verify_live_hwid(
                after_app_rep,
                after_app_dev,
                baseline_a,
                profile,
                after_app_dev.serial if is_unique_serial(after_app_dev.serial) else serial,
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
            fpga_stage_label = (
                "Valve CB132 v2.26 iCE40 FPGA"
                if profile.requires_unpatched_fpga_for_sleep
                else "Aurora iCE40 FPGA"
            )
            log(
                f"Borealis 선행 부팅 · HWID · CRC-32 일치 확인 완료 ({mid_snap.identity.label}, S/N {serial}). "
                f"이제 안전하게 {fpga_stage_label}를 적용합니다."
            )

            # STAGE B: Flash sleep-capable iCE40 FPGA ONLY AFTER hardware HWID is confirmed!
            emit(4, f"{fpga_stage_label} 플래싱 ({plan.ice40_fw_path.name})")
            _bl_rep_b, final_baseline = self._enter_bootloader(
                after_app_dev,
                after_app_rep,
                log,
                preferred_path=working_path,
                lwu_progress_cb=lwu_progress_cb,
            )
            self._run_lwu_bootloader(
                [
                    "-mw3",
                    "--via-bootloader",
                    "--force-update",
                    "--target=ice40",
                    str(plan.ice40_fw_path),
                ],
                log,
                final_baseline,
                f"{fpga_stage_label} 플래싱",
                lwu_progress_cb=lwu_progress_cb,
            )
        else:
            # ROLLBACK TO STOCK:
            # STAGE A: Flash Stock iCE40 FPGA FIRST
            emit(3, f"순정 iCE40 FPGA 선행 플래싱 ({plan.ice40_fw_path.name})")
            _bl_rep_a, baseline_a = self._enter_bootloader(
                target_dev,
                rep,
                log,
                preferred_path=initial_preferred_path,
                lwu_progress_cb=lwu_progress_cb,
            )
            self._run_lwu_bootloader(
                [
                    "-mw3",
                    "--via-bootloader",
                    "--force-update",
                    "--target=ice40",
                    str(plan.ice40_fw_path),
                ],
                log,
                baseline_a,
                "순정 iCE40 FPGA 플래싱",
                lwu_progress_cb=lwu_progress_cb,
            )
            log("순정 iCE40 플래싱 완료. 장치 재부팅 대기 중...")
            self.sleep_fn(1.5)
            after_ice_mode, after_ice_rep, after_ice_dev = self._wait_for_target_after_flash(
                baseline_a,
                expect_app_only=False,
                timeout_s=20.0,
                label="순정 iCE40 플래싱 후 재연결",
            )
            working_ice_path: str | None = None
            if after_ice_mode == "ready_app":
                after_ice_rep, after_ice_dev, mid_snap, working_ice_path = self._verify_live_hwid(
                    after_ice_rep,
                    after_ice_dev,
                    baseline_a,
                    profile,
                    after_ice_dev.serial if is_unique_serial(after_ice_dev.serial) else serial,
                    "순정 FPGA 적용 후 HWID 검증",
                    log,
                )
                serial = mid_snap.serial

            # STAGE B: Flash Stock Application firmware
            emit(4, f"순정 Application 펌웨어 플래싱 ({plan.app_fw_path.name})")
            _bl_rep_b, final_baseline = self._enter_bootloader(
                after_ice_dev,
                after_ice_rep,
                log,
                preferred_path=working_ice_path,
                lwu_progress_cb=lwu_progress_cb,
            )
            self._run_lwu_bootloader(
                [
                    "-mw3",
                    "--via-bootloader",
                    "--force-update",
                    "--target=application",
                    str(plan.app_fw_path),
                ],
                log,
                final_baseline,
                "순정 Application 플래싱",
                lwu_progress_cb=lwu_progress_cb,
            )

        # 5) Wait for final normal app boot (matched strictly to our target serial / topology)
        emit(5, "장치 정상 부팅 및 USB 재연결 대기")
        self.sleep_fn(2.0)
        _final_mode, final_rep, final_dev = self._wait_for_target_after_flash(
            final_baseline,
            expect_app_only=True,
            timeout_s=25.0,
            label="최종 정상 부팅",
        )
        self.sleep_fn(1.0)  # Let FPGA boot & sensors settle

        # 6) Post-flash CRC-32, HWID, mode & calibration verification
        emit(6, "플래싱 결과 해시(CRC-32) · 캘리브레이션 · 절전 상태 사후 검증")
        warnings: list[str] = []
        _final_rep, _final_dev, post_snap, _final_path, conf_pair, conf_err = self._inspect_live_device_with_retry(
            final_rep,
            final_dev,
            final_baseline,
            final_dev.serial if is_unique_serial(final_dev.serial) else serial,
            "최종 사후 검증",
            log,
            settle_before_s=0.0,
            max_attempts=10,
            retry_delay_s=0.75,
            also_read_conf=True,
            require_console_response=True,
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

        app_crc = post_snap.app_region.crc32 if post_snap.app_region else None
        ice_crc = post_snap.ice40_region.crc32 if post_snap.ice40_region else None

        # Fail-Closed: Never claim Stock (or Borealis) swap succeeded if BOTH `info` and `flash_info` failed!
        if post_snap.console_info.git_tag is None and app_crc is None:
            raise SwapError(
                "사후 검증 실패 (Fail-Closed): 플래싱 후 장치 콘솔(info / flash_info) 응답을 받지 못해 "
                "실제 적용된 펌웨어 모드와 CRC-32를 확인할 수 없습니다. 홈 화면에서 새로고침 후 상태를 확인해 주세요."
            )

        want_borealis = plan.target_mode == "borealis"
        if post_snap.is_borealis != want_borealis:
            raise SwapError(
                f"사후 검증 실패: 목표 모드({plan.target_mode})와 실제 부팅된 펌웨어"
                f"({'borealis' if post_snap.is_borealis else 'stock'})가 일치하지 않습니다!"
            )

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
            if profile.required_sleep_design > 0:
                if post_snap.aurora_design_log and post_snap.aurora_design_log >= profile.required_sleep_design:
                    log(f"Aurora FPGA 부트 로그 확인: Borealis design v{post_snap.aurora_design_log}")
                elif post_snap.beam_status and post_snap.beam_status.fpga_can_sleep:
                    log("Aurora FPGA TS4631 슬립 활성 확인 완료.")
                else:
                    warnings.append(
                        "Borealis는 부팅되었으나 Aurora FPGA 슬립 활성화 로그를 즉시 확인하지 못했습니다. "
                        "재스캔 후 `schedule beams` 상태를 확인하세요."
                    )
            else:
                live_fpga_ver = post_snap.console_info.fpga_version or post_snap.version_report.fpga_version
                ver_txt = format_fpga_version(live_fpga_ver)
                has_brls_patch = bool(post_snap.aurora_design_log and post_snap.aurora_design_log > 0)
                if has_brls_patch:
                    warnings.append(
                        f"주의: {profile.display_name}에 BRLS 패치 FPGA(design v{post_snap.aurora_design_log})가 감지되었습니다. "
                        "TS4231 절전을 위해서는 미패치 순정 Valve CB132 v2.26(ice40cm_hdk_20181219v2_26.fw)이 필요합니다."
                    )
                elif (
                    live_fpga_ver >= profile.min_sleep_fpga_version
                    and (post_snap.beam_status is None or post_snap.beam_status.fpga_can_sleep)
                ):
                    log(
                        f"순정 Valve CB132 FPGA {ver_txt} (0x{live_fpga_ver:04X}) · TS4231 절전 활성 확인 완료."
                    )
                elif post_snap.beam_status and post_snap.beam_status.fpga_can_sleep:
                    log("순정 Valve CB132 FPGA TS4231 절전 활성 확인 완료.")
                else:
                    warnings.append(
                        f"Borealis는 부팅되었으나 TS4231 절전 FPGA 조건(미패치 >= {format_fpga_version(profile.min_sleep_fpga_version)}, "
                        f"현재 {ver_txt})을 확인하지 못했습니다. 재스캔 후 `schedule beams` 상태를 확인하세요."
                    )

        post_radio = post_snap.radio_status
        if pre_radio is not None and pre_radio.version is not None and post_radio.version == pre_radio.version:
            log(f"라디오 펌웨어 유지 확인 완료: {post_radio.label}")
        elif post_radio.version is not None:
            log(f"라디오 펌웨어 확인: {post_radio.label}")

        ice40_kind = (
            "valve_sleep"
            if (plan.target_mode == "borealis" and profile.required_sleep_design == 0)
            else ("aurora" if plan.target_mode == "borealis" else "stock")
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
            radio_version=post_snap.effective_radio_version,
            radio_kind=post_radio.kind,
            ice40_kind=ice40_kind,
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
