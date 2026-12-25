"""Global paths, toolchain constants, and upstream metadata for Borealis Swapper."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

APP_NAME = "BorealisSwapper"
APP_DISPLAY_NAME = "Borealis Firmware Swapper"
SINGLE_INSTANCE_ID = "BorealisFirmwareSwapper_SingleInstance_v1"
SINGLE_INSTANCE_IPC_NAME = "BorealisFirmwareSwapper_IPC_v1"

# Upstream GitHub repositories & releases
BOREALIS_OWNER = "Nyabsi"
BOREALIS_REPO = "Borealis"
BOREALIS_BRANCH = "master"
BOREALIS_GIT_URL = f"https://github.com/{BOREALIS_OWNER}/{BOREALIS_REPO}.git"
BOREALIS_API_BASE = f"https://api.github.com/repos/{BOREALIS_OWNER}/{BOREALIS_REPO}"

# Official Arm Toolchain for Embedded (ATfE) 23.1.0 — matches Borealis Dockerfile
ATFE_VERSION = "23.1.0"


@dataclass(frozen=True)
class ToolchainSpec:
    version: str
    filename: str
    urls: tuple[str, ...]
    sha256: str
    archive_type: str  # "zip" | "tar.xz"


ATFE_WINDOWS_X64 = ToolchainSpec(
    version=ATFE_VERSION,
    filename=f"ATfE-{ATFE_VERSION}-Windows-x86_64.zip",
    urls=(
        f"https://github.com/arm/arm-toolchain/releases/download/release-{ATFE_VERSION}-ATfE/ATfE-{ATFE_VERSION}-Windows-x86_64.zip",
        f"https://artifacts.tools.arm.com/llvm-embedded/{ATFE_VERSION}/ATfE-{ATFE_VERSION}-Windows-x86_64.zip",
    ),
    sha256="f1aec4fd8ae5c74186c00f620a8c1eea9d03d4d51db2eba5bcd4e707b4c19fe7",
    archive_type="zip",
)

ATFE_LINUX_X64 = ToolchainSpec(
    version=ATFE_VERSION,
    filename=f"ATfE-{ATFE_VERSION}-Linux-x86_64.tar.xz",
    urls=(
        f"https://artifacts.tools.arm.com/llvm-embedded/{ATFE_VERSION}/ATfE-{ATFE_VERSION}-Linux-x86_64.tar.xz",
        f"https://github.com/arm/arm-toolchain/releases/download/release-{ATFE_VERSION}-ATfE/ATfE-{ATFE_VERSION}-Linux-x86_64.tar.xz",
    ),
    sha256="a7be511613af15151c93961ad39c8cf9ae6889a453c8b547f42f4051a416dc8e",
    archive_type="tar.xz",
)


def current_toolchain_spec() -> ToolchainSpec:
    if sys.platform.startswith("win"):
        return ATFE_WINDOWS_X64
    return ATFE_LINUX_X64


@dataclass(frozen=True)
class AppPaths:
    root: Path

    @property
    def repo_dir(self) -> Path:
        return self.root / "borealis-src"

    @property
    def toolchains_dir(self) -> Path:
        return self.root / "toolchains"

    @property
    def aurora_dir(self) -> Path:
        return self.root / "aurora"

    @property
    def builds_dir(self) -> Path:
        return self.root / "builds"

    @property
    def backups_dir(self) -> Path:
        return self.root / "backups"

    @property
    def stock_cache_dir(self) -> Path:
        return self.root / "stock-firmware"

    @property
    def state_db_path(self) -> Path:
        return self.root / "state.json"

    def ensure_dirs(self) -> None:
        for d in (
            self.root,
            self.toolchains_dir,
            self.aurora_dir,
            self.builds_dir,
            self.backups_dir,
            self.stock_cache_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)


def resource_path(relative: str) -> Path:
    """Resolve bundled asset paths cleanly in both PyInstaller onefile EXE and dev checkouts."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cand = Path(meipass) / relative
        if cand.exists():
            return cand
    # Editable/source checkout: <repo_root>/<relative>
    repo_root = Path(__file__).resolve().parents[2]
    return repo_root / relative


def default_app_paths() -> AppPaths:
    override = os.environ.get("BOREALIS_SWAPPER_HOME")
    if override:
        root = Path(override)
    elif sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        root = Path(base) / APP_NAME
    else:
        xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        root = Path(xdg) / APP_NAME
    paths = AppPaths(root=root)
    paths.ensure_dirs()
    return paths
