"""Global paths, toolchain constants, and upstream metadata for Borealis Swapper."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

APP_NAME = "BorealisSwapper"
APP_DISPLAY_NAME = "Borealis Firmware Swapper"
SINGLE_INSTANCE_ID = "BorealisFirmwareSwapper_SingleInstance_v1"
SINGLE_INSTANCE_IPC_NAME = "BorealisFirmwareSwapper_IPC_v1"

# Upstream GitHub repositories & releases
BOREALIS_OWNER = "Nyabsi"
BOREALIS_REPO = "Borealis"
BOREALIS_BRANCH = "master"
BOREALIS_REPO_URL = f"https://github.com/{BOREALIS_OWNER}/{BOREALIS_REPO}"
BOREALIS_GIT_URL = f"{BOREALIS_REPO_URL}.git"
BOREALIS_API_BASE = f"https://api.github.com/repos/{BOREALIS_OWNER}/{BOREALIS_REPO}"

# Aurora iCE40 FPGA companion repository (split from Nyabsi/Borealis as of 1.0.0)
AURORA_OWNER = "Nyabsi"
AURORA_REPO = "Aurora"
AURORA_REPO_URL = f"https://github.com/{AURORA_OWNER}/{AURORA_REPO}"
AURORA_RELEASES_URL = f"{AURORA_REPO_URL}/releases"
AURORA_API_BASE = f"https://api.github.com/repos/{AURORA_OWNER}/{AURORA_REPO}"

# Last audited & verified `Nyabsi/Borealis` master commit compatible with native_builder,
# linker.ld memory map, Watchman `.fw` format, and HID/console parsers.
# Used as an automatic Fail-Closed fallback if a new unverified master commit breaks builds.
VERIFIED_BOREALIS_COMMIT = "bcee7b0abc55285e70329fcc818c3b054cdb5446"
VERIFIED_BOREALIS_COMMIT_DATE = "2026-12-26T08:10:03Z"

# This companion tool's own GitHub repository (for self-update check & install)
APP_GITHUB_OWNER = "IchiyaLuna"
APP_GITHUB_REPO = "borealis-firmware-swapper"
APP_GITHUB_URL = f"https://github.com/{APP_GITHUB_OWNER}/{APP_GITHUB_REPO}"
APP_RELEASES_URL = f"{APP_GITHUB_URL}/releases"
APP_API_BASE = f"https://api.github.com/repos/{APP_GITHUB_OWNER}/{APP_GITHUB_REPO}"
APP_RELEASE_ASSET_NAME = "BorealisSwapper.exe"
APP_CHECKSUM_ASSET_NAME = "SHA256SUMS.txt"

# Upstream stock firmware dump archive linked in Nyabsi/Borealis Wiki FAQ
# Pinned to an immutable commit SHA + per-file SHA-256 digests.
STOCK_DUMPS_OWNER = "Nyabsi"
STOCK_DUMPS_REPO = "lighthouse_flash_dumps"
STOCK_DUMPS_COMMIT = "2a6d84244fe3180b83c940f23b012f8448e40cbc"

# Verified Valve CB132 iCE40 bitstreams for HTC VIVE Tracker 2.0 (2018 / TS4231):
# - v2.26 (0x021A = 538 >= 0x0218): unpatched Valve CB132 that enables TS4231 sleep in Borealis;
#   byte-for-byte identical to `ice40cm_hdk_20181219v2_26.fw` (Nyabsi/Aurora >= 1.0.0),
#   legacy `aurora-vive2` (v0.0.1-fpga), and `vive_tracker_ver3_fpga.fw`.
# - v2.19 (0x0213 = 531 < 0x0218): factory SteamVR bundle FPGA (`watchmanv3_fpga_20180123_v2_19.fw`),
#   valid for authentic Stock rollback but cannot sleep TS4231 sensors under Borealis.
VIVE_TRACKER_2_SLEEP_FPGA_SHA256 = (
    "9f8286a83831f2a1de6de642dc25171fac2c6829754fe695ed0d357e38d0ced1"
)
VIVE_TRACKER_2_STOCK_V219_FPGA_SHA256 = (
    "ed242b35375fc5f88ddf0e25dd13c24834d3224639ba4a704c7a43cccef5cba2"
)


@dataclass(frozen=True)
class StockDumpFileSpec:
    filename: str
    repo_path: str
    sha256: str

    @property
    def urls(self) -> tuple[str, ...]:
        encoded = quote(self.repo_path, safe="/")
        return (
            f"https://raw.githubusercontent.com/{STOCK_DUMPS_OWNER}/{STOCK_DUMPS_REPO}/{STOCK_DUMPS_COMMIT}/{encoded}",
            f"https://github.com/{STOCK_DUMPS_OWNER}/{STOCK_DUMPS_REPO}/raw/{STOCK_DUMPS_COMMIT}/{encoded}",
        )


@dataclass(frozen=True)
class StockDumpBoardSpec:
    board_type: str
    source_label: str
    commit_sha: str
    app: StockDumpFileSpec
    ice40: StockDumpFileSpec


STOCK_DUMP_SPECS: dict[str, StockDumpBoardSpec] = {
    "vive_tracker_ver3": StockDumpBoardSpec(
        board_type="vive_tracker_ver3",
        source_label=f"{STOCK_DUMPS_OWNER}/{STOCK_DUMPS_REPO}@{STOCK_DUMPS_COMMIT[:7]}",
        commit_sha=STOCK_DUMPS_COMMIT,
        app=StockDumpFileSpec(
            filename="vive_tracker_ver3_application_v1592875850.fw",
            repo_path="HTC Vive Tracker MV 3.0/firmware/vive_tracker_ver3_application_v1592875850.fw",
            sha256="cbe83200cc05ad87e38fea16d36d66b64424ebad218e95d3982a110271d81b77",
        ),
        ice40=StockDumpFileSpec(
            filename="vive_tracker_ver3_fpga.fw",
            repo_path="HTC Vive Tracker MV 3.0/firmware/vive_tracker_ver3_fpga.fw",
            sha256="9f8286a83831f2a1de6de642dc25171fac2c6829754fe695ed0d357e38d0ced1",
        ),
    ),
    "index_controller": StockDumpBoardSpec(
        board_type="index_controller",
        source_label=f"{STOCK_DUMPS_OWNER}/{STOCK_DUMPS_REPO}@{STOCK_DUMPS_COMMIT[:7]}",
        commit_sha=STOCK_DUMPS_COMMIT,
        app=StockDumpFileSpec(
            filename="index_controller_application_v1693638519.fw",
            repo_path="Valve Index Controller Left/firmware/index_controller_application_v1693638519.fw",
            sha256="ed5b7a3d2763a894a995a6bfad3cbdae7eb0b7cc506c3b41b30487afce90d1f0",
        ),
        ice40=StockDumpFileSpec(
            filename="index_controller_fpga.fw",
            repo_path="Valve Index Controller Left/firmware/index_controller_fpga.fw",
            sha256="281a2a5c702fae250fdaf6adc6a2bb5bf806c02522f2e237218f41cffbe275c9",
        ),
    ),
}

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
    def updates_dir(self) -> Path:
        return self.root / "updates"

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
            self.updates_dir,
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
