"""Process detection, Swapper HID-yield guard, single-instance lock, and Windows autostart."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from battery_monitor.config import APP_NAME, SWAPPER_MUTEX_NAME

_ERROR_ALREADY_EXISTS = 183
_SYNCHRONIZE = 0x00100000

STEAMVR_WINDOWS_PROCESSES: tuple[str, ...] = (
    "vrserver.exe",
    "vrmonitor.exe",
)

STEAMVR_LINUX_PROCESSES: tuple[str, ...] = (
    "vrserver",
    "vrmonitor",
)

# Processes that own or flash Watchman USB HID devices — wired polling MUST immediately yield.
HID_BLOCKING_WINDOWS_PROCESSES: tuple[str, ...] = (
    "borealisswapper.exe",
    "lighthouse_watchman_update.exe",
    "lighthouse_console.exe",
    "openhouse-installer.exe",
    "openhouse-updater.exe",
    "doorman-dongle-manager.exe",
    "viveconsole.exe",
    "eoztoolbox.exe",
    "vrcompositor.exe",
    "vrstartup.exe",
    "vrservice.exe",
    "monado-service.exe",
)

HID_BLOCKING_LINUX_PROCESSES: tuple[str, ...] = (
    "borealis-swapper",
    "lighthouse_watchman_update",
    "lighthouse_console",
    "openhouse-installer",
    "openhouse-updater",
    "doorman-dongle-manager",
    "monado-service",
    "wivrn-server",
)


@dataclass(frozen=True)
class ProcessEnvironment:
    steamvr_running: bool
    steamvr_processes: tuple[str, ...]
    hid_blocking_processes: tuple[str, ...]
    swapper_detected: bool
    process_check_failed: bool

    @property
    def wired_hid_allowed(self) -> bool:
        return (
            not self.process_check_failed
            and not self.steamvr_running
            and not self.swapper_detected
            and len(self.hid_blocking_processes) == 0
        )


def _detect_windows_processes_toolhelp() -> set[str] | None:
    try:
        import ctypes
        from ctypes import wintypes

        th32cs_snapprocess = 0x00000002
        invalid_handle = wintypes.HANDLE(-1).value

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


def is_swapper_mutex_active() -> bool:
    """Return True if Borealis Firmware Swapper's Windows single-instance mutex currently exists."""
    if not sys.platform.startswith("win"):
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenMutexW(_SYNCHRONIZE, False, SWAPPER_MUTEX_NAME)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        return False
    except Exception:
        return False


def _parse_linux_ps_comm_args(stdout: str) -> tuple[set[str], bool]:
    running: set[str] = set()
    swapper_module_running = False
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lower_line = line.lower()
        if "borealis_swapper" in lower_line:
            swapper_module_running = True
        parts = line.split(None, 1)
        comm = parts[0].strip().lower()
        if comm:
            running.add(comm)
        if len(parts) > 1:
            args_str = parts[1].strip()
            if args_str:
                argv0 = args_str.split(None, 1)[0].strip().strip("[]").lstrip("-").rstrip(":")
                base = os.path.basename(argv0).lower()
                if base:
                    running.add(base)
    return running, swapper_module_running


def detect_process_environment() -> ProcessEnvironment:
    """Inspect running SteamVR & Watchman-flashing processes. Fails closed for wired HID."""
    try:
        if sys.platform.startswith("win"):
            win_names = _detect_windows_processes_toolhelp()
            if win_names is None:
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
                    return ProcessEnvironment(False, (), (), False, True)
                lower_out = cp.stdout.lower()
                win_names = set()
                for n in STEAMVR_WINDOWS_PROCESSES + HID_BLOCKING_WINDOWS_PROCESSES:
                    if f'"{n}"' in lower_out:
                        win_names.add(n)

            steamvr = tuple(n for n in STEAMVR_WINDOWS_PROCESSES if n in win_names)
            blockers = tuple(n for n in HID_BLOCKING_WINDOWS_PROCESSES if n in win_names)
            swapper = ("borealisswapper.exe" in win_names) or is_swapper_mutex_active()
            if swapper and "borealisswapper.exe" not in blockers:
                blockers = ("BorealisSwapper",) + blockers
            return ProcessEnvironment(
                steamvr_running=len(steamvr) > 0,
                steamvr_processes=steamvr,
                hid_blocking_processes=blockers,
                swapper_detected=swapper,
                process_check_failed=False,
            )

        cp = subprocess.run(
            ["ps", "-eo", "comm=,args="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            check=False,
        )
        if cp.returncode != 0:
            return ProcessEnvironment(False, (), (), False, True)
        running, swapper_mod = _parse_linux_ps_comm_args(cp.stdout)
        steamvr = tuple(n for n in STEAMVR_LINUX_PROCESSES if n in running)
        blockers = tuple(n for n in HID_BLOCKING_LINUX_PROCESSES if n in running)
        swapper = swapper_mod or ("borealis-swapper" in running)
        if swapper and "borealis-swapper" not in blockers:
            blockers = ("borealis_swapper",) + blockers
        return ProcessEnvironment(
            steamvr_running=len(steamvr) > 0,
            steamvr_processes=steamvr,
            hid_blocking_processes=blockers,
            swapper_detected=swapper,
            process_check_failed=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ProcessEnvironment(False, (), (), False, True)


class SingleInstanceGuard:
    """Acquire an exclusive per-user process lock so only one Battery Monitor instance can run."""

    def __init__(self, app_id: str, lock_dir: Path) -> None:
        self.app_id = app_id
        self.lock_dir = lock_dir
        self._acquired = False
        self._win_handle: int | None = None
        self._posix_fd: int | None = None

    @property
    def is_acquired(self) -> bool:
        return self._acquired

    def acquire(self) -> bool:
        if self._acquired:
            return True
        if sys.platform.startswith("win"):
            return self._acquire_windows()
        return self._acquire_posix()

    def _acquire_windows(self) -> bool:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.CreateMutexW(None, False, f"Local\\{self.app_id}")
        err = ctypes.get_last_error()
        if not handle:
            return False
        if err == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        self._win_handle = int(handle)
        self._acquired = True
        return True

    def _acquire_posix(self) -> bool:
        import fcntl

        self.lock_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.lock_dir / f".{self.app_id}.lock"
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass
        self._posix_fd = fd
        self._acquired = True
        return True

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        if sys.platform.startswith("win") and self._win_handle is not None:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            try:
                kernel32.CloseHandle(wintypes.HANDLE(self._win_handle))
            finally:
                self._win_handle = None
        elif self._posix_fd is not None:
            import fcntl

            fd = self._posix_fd
            self._posix_fd = None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


_WIN_RUN_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _build_windows_autostart_cmd() -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" --minimized'
    py_exe = Path(sys.executable).resolve()
    pythonw = py_exe.with_name("pythonw.exe")
    runner = pythonw if pythonw.is_file() else py_exe
    return f'"{runner}" -m battery_monitor --minimized'


def is_windows_autostart_enabled() -> bool:
    if not sys.platform.startswith("win"):
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_SUBKEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, APP_NAME)
            return bool(str(val).strip())
    except OSError:
        return False


def set_windows_autostart(enabled: bool) -> tuple[bool, str]:
    if not sys.platform.startswith("win"):
        return False, "Windows 환경에서만 자동 실행 등록을 지원합니다."
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_RUN_SUBKEY, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, _build_windows_autostart_cmd())
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
        return True, ""
    except OSError as exc:
        return False, str(exc)


def set_windows_app_id(app_id: str) -> None:
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        from ctypes import wintypes

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def open_local_folder(path: Path) -> None:
    p = str(path)
    if sys.platform.startswith("win"):
        os.startfile(p)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", p], start_new_session=True)
