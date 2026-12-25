"""SteamVR installation locator, `lighthouse_watchman_update` finder, and fail-closed stock `.fw` scanner."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from borealis_swapper.core.device_db import ALL_PROFILES, BoardProfile
from borealis_swapper.core.fw_format import (
    TARGET_APPLICATION,
    TARGET_ICE40,
    FirmwareInfo,
    inspect_fw_file,
)


@dataclass(frozen=True)
class SteamVrInstallation:
    steamvr_dir: Path
    lwu_exe: Path | None
    ld_library_path: Path | None  # Linux only ($STEAMVR/bin/linux64)


@dataclass(frozen=True)
class StockFirmwareSelection:
    board_type: str
    app_fw: FirmwareInfo | None
    ice40_fw: FirmwareInfo | None
    app_candidates: tuple[FirmwareInfo, ...]
    ice40_candidates: tuple[FirmwareInfo, ...]
    source: str  # "override" | "auto_steamvr" | "auto_cache" | "incomplete"

    @property
    def is_complete(self) -> bool:
        return (
            self.app_fw is not None
            and self.ice40_fw is not None
            and self.app_fw.is_valid
            and self.ice40_fw.is_valid
        )


def parse_libraryfolders_vdf(vdf_text: str) -> list[Path]:
    """Parse Steam's `libraryfolders.vdf` to find all Steam library roots."""
    paths: list[Path] = []
    for m in re.finditer(r'"path"\s+"([^"]+)"', vdf_text, re.IGNORECASE):
        raw = m.group(1).replace("\\\\", "\\")
        p = Path(raw)
        if p not in paths:
            paths.append(p)
    return paths


def _windows_steam_root() -> Path | None:
    if not sys.platform.startswith("win"):
        return None
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            val, _ = winreg.QueryValueEx(key, "SteamPath")
            if val:
                return Path(str(val))
    except OSError:
        pass
    for fallback in (
        Path(r"C:\Program Files (x86)\Steam"),
        Path(r"C:\Program Files\Steam"),
    ):
        if fallback.is_dir():
            return fallback
    return None


def find_lwu_executable(steamvr_dir: Path) -> tuple[Path | None, Path | None]:
    """Locate `lighthouse_watchman_update` inside a SteamVR installation directory."""
    if sys.platform.startswith("win"):
        for rel in (
            Path("tools/lighthouse/bin/win64/lighthouse_watchman_update.exe"),
            Path("tools/lighthouse/bin/win32/lighthouse_watchman_update.exe"),
        ):
            cand = steamvr_dir / rel
            if cand.is_file():
                return cand, None
        return None, None

    cand = steamvr_dir / "tools/lighthouse/bin/linux64/lighthouse_watchman_update"
    lib_dir = steamvr_dir / "bin/linux64"
    if cand.is_file():
        return cand, (lib_dir if lib_dir.is_dir() else None)
    return None, None


def detect_steamvr(override_dir: str | Path | None = None) -> SteamVrInstallation | None:
    """Auto-detect local SteamVR directory across Windows registry / VDF or Linux Steam paths."""
    candidates: list[Path] = []
    if override_dir:
        candidates.append(Path(override_dir))

    if sys.platform.startswith("win"):
        steam_root = _windows_steam_root()
        if steam_root:
            candidates.append(steam_root / "steamapps/common/SteamVR")
            vdf = steam_root / "steamapps/libraryfolders.vdf"
            if vdf.is_file():
                try:
                    for lib in parse_libraryfolders_vdf(vdf.read_text(encoding="utf-8", errors="replace")):
                        candidates.append(lib / "steamapps/common/SteamVR")
                except OSError:
                    pass
    else:
        home = Path.home()
        for base in (home / ".local/share/Steam", home / ".steam/steam"):
            candidates.append(base / "steamapps/common/SteamVR")
            vdf = base / "steamapps/libraryfolders.vdf"
            if vdf.is_file():
                try:
                    for lib in parse_libraryfolders_vdf(vdf.read_text(encoding="utf-8", errors="replace")):
                        candidates.append(lib / "steamapps/common/SteamVR")
                except OSError:
                    pass

    seen: set[Path] = set()
    for c in candidates:
        try:
            resolved = c.resolve()
        except OSError:
            resolved = c
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved.is_dir():
            lwu, ld_path = find_lwu_executable(resolved)
            if lwu is not None or (resolved / "tools/lighthouse").is_dir():
                return SteamVrInstallation(
                    steamvr_dir=resolved,
                    lwu_exe=lwu,
                    ld_library_path=ld_path,
                )
    return None


_UNIVERSAL_WRONG_APP_HINTS: tuple[str, ...] = (
    "dongle",
    "base_station",
    "basestation",
    "hmd",
    "indexhmd",
    "bootloader",
    "nrf52",
    "radio",
    "gauge",
    "bq27",
    "borealis",
    "aurora",
    "vive_wand",
    "vive_controller",
    "controller_pro",
    "vive_tracker_pro",
    "vive_tracker_2",
    "tracker_2",
    "tundra",
    "tl448k6d",
)


def _score_stock_candidate(info: FirmwareInfo, profile: BoardProfile, manifest_hits: set[Path]) -> int:
    """Fail-closed scoring for stock `.fw` auto-discovery.

    Requires BOTH strict structural/architectural validity AND positive board-specific
    evidence (manifest hit or board-specific filename/path hint). Ambiguous files
    are rejected (< 0) rather than guessed.
    """
    if not info.is_valid or info.path is None:
        return -1000
    # Reject multi-footer images to avoid parser differentials with lighthouse_watchman_update
    if len(info.footers) != 1:
        return -1000
    if info.is_aurora or info.is_borealis_app:
        return -1000
    if info.primary_footer and info.primary_footer.builder_tag.lower() in ("aurora", "borealis"):
        return -1000

    full_lower = info.path.as_posix().lower()
    in_manifest = info.path.resolve() in manifest_hits
    hint_matches = sum(1 for hint in profile.stock_manifest_hints if hint in full_lower)

    if info.target == TARGET_ICE40:
        if info.ice40_header is None:
            return -1000
        if info.ice40_header.part != profile.expected_fpga_part:
            return -1000
        if any(w in full_lower for w in ("aurora", "borealis", "hmd", "indexhmd", "dongle", "base_station")):
            return -1000
        if profile.board_type == "vive_tracker_ver3" and any(
            w in full_lower for w in ("knuckles", "indexcontroller", "index_controller", "tundra", "tracker_2", "tracker_pro")
        ):
            return -1000
        if profile.board_type == "index_controller" and any(
            w in full_lower for w in ("tracker", "tundra", "vive_wand", "vive_controller")
        ):
            return -1000
        if not in_manifest and hint_matches == 0:
            return -1000
        return (50 if in_manifest else 0) + (30 * hint_matches) + 40

    if info.target == TARGET_APPLICATION:
        if not info.vector_table_valid or info.ice40_header is not None:
            return -1000
        if any(w in full_lower for w in _UNIVERSAL_WRONG_APP_HINTS):
            return -1000
        if profile.board_type == "vive_tracker_ver3" and any(
            w in full_lower for w in ("knuckles", "indexcontroller", "index_controller", "index")
        ):
            return -1000
        if profile.board_type == "index_controller" and any(
            w in full_lower for w in ("tracker", "vive_tracker")
        ):
            return -1000
        # FAIL-CLOSED: Never auto-select an application .fw without explicit manifest or board hint!
        if not in_manifest and hint_matches == 0:
            return -1000
        return (50 if in_manifest else 0) + (30 * hint_matches)

    return -1000


def _collect_manifest_firmware_paths(steamvr_dir: Path, profile: BoardProfile) -> set[Path]:
    """Parse SteamVR `.vrfirmware` JSON manifests for referenced firmware filenames."""
    matched: set[Path] = set()
    search_roots = [
        steamvr_dir / "drivers",
        steamvr_dir / "tools/lighthouse/firmware",
    ]
    for root in search_roots:
        if not root.is_dir():
            continue
        for mf in root.rglob("*.vrfirmware"):
            try:
                raw_text = mf.read_text(encoding="utf-8", errors="replace")
                data = json.loads(raw_text)
            except (OSError, json.JSONDecodeError):
                continue
            blob = json.dumps(data).lower()
            if not any(h in blob or h in mf.as_posix().lower() for h in profile.stock_manifest_hints):
                continue
            # Recursively extract any string ending in .fw or .bin
            stack: list[object] = [data]
            while stack:
                cur = stack.pop()
                if isinstance(cur, dict):
                    stack.extend(cur.values())
                elif isinstance(cur, list):
                    stack.extend(cur)
                elif isinstance(cur, str) and cur.lower().endswith((".fw", ".bin")):
                    cand = (mf.parent / cur).resolve()
                    if cand.is_file():
                        matched.add(cand)
    return matched


def discover_stock_firmware(
    board_type: str,
    steamvr_dir: Path | None = None,
    extra_dirs: tuple[Path, ...] = (),
    override_app_fw: str | Path | None = None,
    override_ice40_fw: str | Path | None = None,
) -> StockFirmwareSelection:
    """Locate & strictly validate stock `application` and `ice40` `.fw` files for a board."""
    profile = ALL_PROFILES[board_type]

    # 1) Check explicit user overrides first (still enforce architecture/target/non-Borealis guards!)
    ov_app: FirmwareInfo | None = None
    ov_ice: FirmwareInfo | None = None
    if override_app_fw and Path(override_app_fw).is_file():
        info = inspect_fw_file(Path(override_app_fw))
        if (
            info.is_valid
            and len(info.footers) == 1
            and info.target == TARGET_APPLICATION
            and info.vector_table_valid
            and not info.is_borealis_app
        ):
            ov_app = info
    if override_ice40_fw and Path(override_ice40_fw).is_file():
        info = inspect_fw_file(Path(override_ice40_fw))
        if (
            info.is_valid
            and len(info.footers) == 1
            and info.target == TARGET_ICE40
            and not info.is_aurora
            and info.ice40_header is not None
            and info.ice40_header.part == profile.expected_fpga_part
        ):
            ov_ice = info

    if ov_app and ov_ice:
        return StockFirmwareSelection(
            board_type=board_type,
            app_fw=ov_app,
            ice40_fw=ov_ice,
            app_candidates=(ov_app,),
            ice40_candidates=(ov_ice,),
            source="override",
        )

    # 2) Scan SteamVR firmware directories + extra user cache folders
    scan_dirs: list[Path] = list(extra_dirs)
    manifest_hits: set[Path] = set()
    if steamvr_dir and steamvr_dir.is_dir():
        manifest_hits = _collect_manifest_firmware_paths(steamvr_dir, profile)
        for rel in (
            "tools/lighthouse/firmware",
            "drivers/lighthouse/resources/firmware",
            "drivers/htc/resources/firmware",
            "drivers/indexcontroller/resources/firmware",
        ):
            d = steamvr_dir / rel
            if d.is_dir():
                scan_dirs.append(d)

    scored_app: list[tuple[int, str, FirmwareInfo]] = []
    scored_ice: list[tuple[int, str, FirmwareInfo]] = []
    visited: set[Path] = set()

    for root in scan_dirs:
        if not root.is_dir():
            continue
        for fw_file in root.rglob("*.fw"):
            try:
                rp = fw_file.resolve()
            except OSError:
                rp = fw_file
            if rp in visited:
                continue
            visited.add(rp)
            try:
                if fw_file.stat().st_size > 512 * 1024:
                    continue
                info = inspect_fw_file(fw_file)
            except OSError:
                continue
            sc = _score_stock_candidate(info, profile, manifest_hits)
            if sc <= 0:
                continue
            ts = info.primary_footer.timestamp_str if info.primary_footer else ""
            if info.target == TARGET_APPLICATION:
                scored_app.append((sc, ts, info))
            elif info.target == TARGET_ICE40:
                scored_ice.append((sc, ts, info))

    scored_app.sort(key=lambda x: (x[0], x[1]), reverse=True)
    scored_ice.sort(key=lambda x: (x[0], x[1]), reverse=True)

    app_cands = tuple(x[2] for x in scored_app)
    ice_cands = tuple(x[2] for x in scored_ice)

    chosen_app = ov_app or (app_cands[0] if app_cands else None)
    chosen_ice = ov_ice or (ice_cands[0] if ice_cands else None)

    def _is_under_any(path: Path | None, roots: tuple[Path, ...]) -> bool:
        if path is None:
            return False
        try:
            rp = path.resolve()
        except OSError:
            return False
        for r in roots:
            try:
                rr = r.resolve()
            except OSError:
                continue
            if rp == rr or rr in rp.parents:
                return True
        return False

    if not (chosen_app and chosen_ice):
        source = "incomplete"
    elif ov_app or ov_ice:
        source = "override"
    elif steamvr_dir and _is_under_any(chosen_app.path, (steamvr_dir,)) and _is_under_any(
        chosen_ice.path, (steamvr_dir,)
    ):
        source = "auto_steamvr"
    elif extra_dirs and (
        _is_under_any(chosen_app.path, extra_dirs) or _is_under_any(chosen_ice.path, extra_dirs)
    ):
        source = "auto_cache"
    else:
        source = "auto_steamvr"

    return StockFirmwareSelection(
        board_type=board_type,
        app_fw=chosen_app,
        ice40_fw=chosen_ice,
        app_candidates=app_cands,
        ice40_candidates=ice_cands,
        source=source,
    )
