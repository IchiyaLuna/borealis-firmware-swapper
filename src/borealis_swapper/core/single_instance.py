"""OS-level single-instance guard preventing concurrent Borealis Swapper windows.

Uses kernel-managed locks that the OS automatically releases even if the process crashes
or is forcibly terminated:
  - Windows: Named Mutex via `kernel32.CreateMutexW` (`ERROR_ALREADY_EXISTS = 183`)
  - POSIX: Non-blocking `fcntl.flock(LOCK_EX | LOCK_NB)` on a lock file in AppPaths.root
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_ERROR_ALREADY_EXISTS = 183


class SingleInstanceGuard:
    """Acquire an exclusive per-user process lock so only one GUI instance can run."""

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

        mutex_name = f"Local\\{self.app_id}"
        handle = kernel32.CreateMutexW(None, False, mutex_name)
        err = ctypes.get_last_error()
        if not handle:
            # Fail-closed if mutex creation itself fails unexpectedly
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

    def __enter__(self) -> SingleInstanceGuard:
        self.acquire()
        return self

    def __exit__(self, *args: object) -> None:
        self.release()
