"""SteamVR installation locator, `lighthouse_watchman_update` finder, and fail-closed stock `.fw` scanner."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from borealis_swapper.config import VIVE_TRACKER_2_SLEEP_FPGA_SHA256
from borealis_swapper.core.device_db import ALL_PROFILES, BoardProfile, classify_hwid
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
    used_fallback_v226_ice40: bool = False

    @property
    def is_complete(self) -> bool:
        return (
            self.app_fw is not None
            and self.ice40_fw is not None
            and self.app_fw.is_valid
            and self.ice40_fw.is_valid
        )


@dataclass(frozen=True)
class ManifestFirmwareHits:
    app_paths: frozenset[Path] = frozenset()
    ice40_paths: frozenset[Path] = frozenset()
    exact_hwid_app_paths: frozenset[Path] = frozenset()
    exact_hwid_ice40_paths: frozenset[Path] = frozenset()
    ev_app_paths: frozenset[Path] = frozenset()

    @property
    def all_paths(self) -> frozenset[Path]:
        return self.app_paths | self.ice40_paths


_HWID_KEY_RE = re.compile(r"^0x[0-9a-fA-F]{8}$")
_DRIVER_TOKEN_RE = re.compile(r"^\{([A-Za-z0-9_-]+)\}/(.+)$")
_EV_NAME_RE = re.compile(r"\bev\b", re.IGNORECASE)


def parse_libraryfolders_vdf(vdf_text: str) -> list[Path]:
    """Parse Steam's `libraryfolders.vdf` to find all Steam library roots."""
    paths: list[Path] = []
    for m in re.finditer(r'"path"\s+"([^"]+)"', vdf_text, re.IGNORECASE):
        raw = m.group(1).replace("\\\\", "\\")
        p = Path(raw)
        if p not in paths:
            paths.append(p)
    return paths


def _windows_steam_roots() -> list[Path]:
    if not sys.platform.startswith("win"):
        return []
    roots: list[Path] = []
    try:
        import winreg  # type: ignore[import-not-found]

        reg_queries = (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", ("SteamPath", "InstallPath")),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", ("InstallPath", "SteamPath")),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", ("InstallPath", "SteamPath")),
        )
        for hive, subkey, value_names in reg_queries:
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    for vname in value_names:
                        try:
                            val, _ = winreg.QueryValueEx(key, vname)
                        except OSError:
                            continue
                        if val:
                            p = Path(str(val))
                            if p not in roots:
                                roots.append(p)
            except OSError:
                continue
    except ImportError:
        pass

    for fallback in (
        Path(r"C:\Program Files (x86)\Steam"),
        Path(r"C:\Program Files\Steam"),
    ):
        if fallback.is_dir() and fallback not in roots:
            roots.append(fallback)
    return roots


def _windows_steam_root() -> Path | None:
    roots = _windows_steam_roots()
    return roots[0] if roots else None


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


def _expand_steamvr_override_candidates(override_dir: str | Path) -> list[Path]:
    """Auto-normalize user-selected folders (Steam root, SteamLibrary root, or SteamVR subfolders)."""
    base = Path(override_dir)
    candidates: list[Path] = [
        base,
        base / "steamapps/common/SteamVR",
        base / "common/SteamVR",
        base / "SteamVR",
    ]
    # Walk up parents in case the user picked e.g. `.../SteamVR/tools/lighthouse/bin/win32`
    cur = base
    for _ in range(5):
        parent = cur.parent
        if parent == cur:
            break
        candidates.append(parent)
        cur = parent
    return candidates


def resolve_steamvr_dir_selection(chosen_dir: str | Path) -> SteamVrInstallation | None:
    """Validate and auto-normalize a user-selected SteamVR directory without falling back globally."""
    seen: set[Path] = set()
    for cand in _expand_steamvr_override_candidates(chosen_dir):
        try:
            resolved = cand.resolve()
        except OSError:
            resolved = cand
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved.is_dir():
            lwu, ld_path = find_lwu_executable(resolved)
            if lwu is not None:
                return SteamVrInstallation(
                    steamvr_dir=resolved,
                    lwu_exe=lwu,
                    ld_library_path=ld_path,
                )
    # Secondary pass: accept a directory that at least contains `tools/lighthouse` (e.g. partial layout)
    for cand in _expand_steamvr_override_candidates(chosen_dir):
        try:
            resolved = cand.resolve()
        except OSError:
            resolved = cand
        if resolved.is_dir() and (resolved / "tools/lighthouse").is_dir():
            lwu, ld_path = find_lwu_executable(resolved)
            return SteamVrInstallation(
                steamvr_dir=resolved,
                lwu_exe=lwu,
                ld_library_path=ld_path,
            )
    return None


def _steam_vdf_library_candidates(steam_root: Path) -> list[Path]:
    out: list[Path] = [steam_root / "steamapps/common/SteamVR"]
    for rel_vdf in ("steamapps/libraryfolders.vdf", "config/libraryfolders.vdf"):
        vdf = steam_root / rel_vdf
        if vdf.is_file():
            try:
                for lib in parse_libraryfolders_vdf(vdf.read_text(encoding="utf-8", errors="replace")):
                    out.append(lib / "steamapps/common/SteamVR")
            except OSError:
                pass
    return out


def detect_steamvr(override_dir: str | Path | None = None) -> SteamVrInstallation | None:
    """Auto-detect local SteamVR directory across Windows registry / VDF or Linux Steam paths."""
    candidates: list[Path] = []
    if override_dir:
        candidates.extend(_expand_steamvr_override_candidates(override_dir))

    if sys.platform.startswith("win"):
        for steam_root in _windows_steam_roots():
            candidates.extend(_steam_vdf_library_candidates(steam_root))
    else:
        home = Path.home()
        for base in (home / ".local/share/Steam", home / ".steam/steam"):
            candidates.extend(_steam_vdf_library_candidates(base))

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
    "tundra",
    "tl448k6d",
)

_WRONG_APP_HINTS_BY_BOARD: dict[str, tuple[str, ...]] = {
    "vive_tracker_ver3": (
        "vive_tracker_2",
        "tracker_2",
        "vive_tracker_pro",
        "knuckles",
        "indexcontroller",
        "index_controller",
        "index",
    ),
    "vive_tracker": (
        "vive_tracker_3",
        "tracker_3",
        "tracker3",
        "vive_tracker_ver3",
        "knuckles",
        "indexcontroller",
        "index_controller",
        "index",
    ),
    "index_controller": (
        "tracker",
        "vive_tracker",
    ),
}

_UNIVERSAL_WRONG_ICE40_HINTS: tuple[str, ...] = (
    "aurora",
    "borealis",
    "hmd",
    "indexhmd",
    "corelv",
    "dongle",
    "base_station",
)

_WRONG_ICE40_HINTS_BY_BOARD: dict[str, tuple[str, ...]] = {
    "vive_tracker_ver3": (
        "knuckles",
        "indexcontroller",
        "index_controller",
        "tundra",
        "tracker_2",
        "tracker_pro",
    ),
    "vive_tracker": (
        "knuckles",
        "indexcontroller",
        "index_controller",
        "tundra",
        "tracker_3",
        "tracker3",
        "vive_tracker_ver3",
    ),
    "index_controller": (
        "tracker",
        "tundra",
        "vive_wand",
        "vive_controller",
    ),
}


def _relative_match_path(path: Path, scan_root: Path | None) -> str:
    """Return path relative to `scan_root` (or leaf filename) so unrelated ancestor dirs never match."""
    if scan_root is not None:
        try:
            return path.resolve().relative_to(scan_root.resolve()).as_posix().lower()
        except (OSError, ValueError):
            pass
    return path.name.lower()


def _resolve_manifest_fw_path(steamvr_dir: Path, manifest_path: Path, raw_rel: str) -> Path | None:
    """Safely resolve a SteamVR manifest firmware path within `steamvr_dir` (blocks traversal)."""
    cleaned = raw_rel.strip().replace("\\", "/")
    if not cleaned or "\x00" in cleaned:
        return None
    try:
        root_resolved = steamvr_dir.resolve()
    except OSError:
        return None

    m = _DRIVER_TOKEN_RE.match(cleaned)
    raw_candidates: list[Path] = []
    if m:
        driver_name, rest = m.group(1), m.group(2)
        if rest.startswith("/") or ".." in Path(rest).parts:
            return None
        raw_candidates.append(steamvr_dir / "drivers" / driver_name / "resources" / rest)
    else:
        rel_path = Path(cleaned)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            return None
        # Real SteamVR `drivers/lighthouse/.../manifest.vrfirmware` uses paths relative to `steamvr_dir`
        # (e.g. `tools/lighthouse/firmware/watchman_v3/...`); synthetic manifests may be relative to `mf.parent`.
        raw_candidates.append(steamvr_dir / rel_path)
        raw_candidates.append(manifest_path.parent / rel_path)

    for cand in raw_candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if resolved != root_resolved and root_resolved not in resolved.parents:
            continue
        if resolved.is_file():
            return resolved
    return None


def _resolve_vrfirmware_entry(data: dict[str, object], key: str) -> dict[str, object] | None:
    """Resolve SteamVR `.vrfirmware` HWID entry following `Alias` chains with cycle protection."""
    lower_map = {k.lower(): k for k in data if isinstance(k, str)}
    cur_key = lower_map.get(key.lower(), key)
    override_name: str | None = None
    visited: set[str] = set()
    for _ in range(8):
        cur_low = cur_key.lower()
        if cur_low in visited:
            return None
        visited.add(cur_low)
        entry = data.get(cur_key)
        if not isinstance(entry, dict):
            return None
        if override_name is None and isinstance(entry.get("Name"), str) and entry.get("Name"):
            override_name = str(entry["Name"])
        alias = entry.get("Alias")
        if isinstance(alias, str) and alias.strip():
            raw_alias = alias.strip()
            cur_key = lower_map.get(raw_alias.lower(), raw_alias)
            continue
        if override_name and not entry.get("Name"):
            merged = dict(entry)
            merged["Name"] = override_name
            return merged
        return entry
    return None


def _args_match_target(args_raw: object, expected_flag: str, bin_path: str) -> bool:
    if isinstance(args_raw, str) and args_raw.strip():
        return expected_flag in args_raw.lower()
    return bin_path.lower().endswith(".fw")


def _load_steamvr_manifests(steamvr_dir: Path) -> list[tuple[Path, dict[str, object]]]:
    """Load and parse all `.vrfirmware` JSON manifests under `steamvr_dir` once."""
    loaded: list[tuple[Path, dict[str, object]]] = []
    search_roots = (
        steamvr_dir / "drivers",
        steamvr_dir / "tools/lighthouse/firmware",
    )
    for root in search_roots:
        if not root.is_dir():
            continue
        for mf in sorted(root.rglob("*.vrfirmware")):
            try:
                raw_text = mf.read_text(encoding="utf-8", errors="replace")
                data = json.loads(raw_text)
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, dict):
                loaded.append((mf, data))
    return loaded


def _inspect_fw_cached(
    fw_file: Path,
    fw_cache: dict[Path, FirmwareInfo | None] | None = None,
    *,
    max_size: int = 512 * 1024,
) -> FirmwareInfo | None:
    try:
        rp = fw_file.resolve()
    except OSError:
        rp = fw_file
    if fw_cache is not None and rp in fw_cache:
        return fw_cache[rp]
    info: FirmwareInfo | None = None
    try:
        if fw_file.stat().st_size <= max_size:
            info = inspect_fw_file(fw_file)
    except OSError:
        info = None
    if fw_cache is not None:
        fw_cache[rp] = info
    return info


def _collect_manifest_firmware_hits(
    steamvr_dir: Path,
    profile: BoardProfile,
    *,
    hwid: int | None = None,
    manifests: list[tuple[Path, dict[str, object]]] | None = None,
    fw_cache: dict[Path, FirmwareInfo | None] | None = None,
) -> ManifestFirmwareHits:
    """Parse SteamVR `.vrfirmware` JSON manifests with strict HWID-entry separation."""
    app_paths: set[Path] = set()
    ice40_paths: set[Path] = set()
    exact_app_paths: set[Path] = set()
    exact_ice40_paths: set[Path] = set()
    ev_candidate_apps: set[Path] = set()
    non_ev_apps: set[Path] = set()

    loaded_manifests = _load_steamvr_manifests(steamvr_dir) if manifests is None else manifests
    for mf, data in loaded_manifests:
        hwid_keys = [k for k in data if isinstance(k, str) and _HWID_KEY_RE.match(k)]
        is_native_vrfirmware = str(data.get("jsonid", "")).lower() == "vrfirmware" or bool(hwid_keys)

        if is_native_vrfirmware:
            for key in hwid_keys:
                entry_hwid = int(key, 16)
                ident = classify_hwid(entry_hwid)
                if ident.profile is None or ident.profile.board_type != profile.board_type:
                    continue
                entry = _resolve_vrfirmware_entry(data, key)
                if entry is None:
                    continue

                entry_name = str(entry.get("Name") or "")
                is_ev_entry = bool(_EV_NAME_RE.search(entry_name))
                is_exact = hwid is not None and entry_hwid == hwid

                for bin_key, args_key in (
                    ("VRCBin", "VRCArgs"),
                    ("WatchmanBin", "WatchmanArgs"),
                ):
                    raw_bin = entry.get(bin_key)
                    if not isinstance(raw_bin, str) or not raw_bin.strip():
                        continue
                    if not _args_match_target(entry.get(args_key), "--target=application", raw_bin):
                        continue
                    resolved = _resolve_manifest_fw_path(steamvr_dir, mf, raw_bin)
                    if resolved is None:
                        continue
                    app_paths.add(resolved)
                    if is_exact:
                        exact_app_paths.add(resolved)
                    if is_ev_entry:
                        ev_candidate_apps.add(resolved)
                    else:
                        non_ev_apps.add(resolved)

                raw_fpga = entry.get("WatchmanFPGABin")
                if isinstance(raw_fpga, str) and raw_fpga.strip():
                    if _args_match_target(entry.get("WatchmanFPGAArgs"), "--target=ice40", raw_fpga):
                        resolved = _resolve_manifest_fw_path(steamvr_dir, mf, raw_fpga)
                        if resolved is not None:
                            ice40_paths.add(resolved)
                            if is_exact:
                                exact_ice40_paths.add(resolved)
            continue

        # Legacy synthetic manifest fallback (only when file has neither `jsonid: vrfirmware` nor HWID keys)
        blob = json.dumps(data).lower()
        mf_rel = _relative_match_path(mf, steamvr_dir)
        if not any(h in blob or h in mf_rel for h in profile.stock_manifest_hints):
            continue
        stack: list[object] = [data]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
            elif isinstance(cur, str) and cur.lower().endswith(".fw"):
                resolved = _resolve_manifest_fw_path(steamvr_dir, mf, cur)
                if resolved is None:
                    continue
                info = _inspect_fw_cached(resolved, fw_cache)
                if info is None:
                    continue
                if info.target == TARGET_APPLICATION:
                    app_paths.add(resolved)
                elif info.target == TARGET_ICE40:
                    ice40_paths.add(resolved)

    ev_only_apps = ev_candidate_apps - non_ev_apps
    return ManifestFirmwareHits(
        app_paths=frozenset(app_paths),
        ice40_paths=frozenset(ice40_paths),
        exact_hwid_app_paths=frozenset(exact_app_paths),
        exact_hwid_ice40_paths=frozenset(exact_ice40_paths),
        ev_app_paths=frozenset(ev_only_apps),
    )


def _score_stock_candidate(
    info: FirmwareInfo,
    profile: BoardProfile,
    manifest_hits: ManifestFirmwareHits,
    *,
    relative_path: str | None = None,
) -> int:
    """Fail-closed scoring for stock `.fw` auto-discovery.

    Requires BOTH strict structural/architectural validity AND positive board-specific
    evidence (HWID-matched manifest hit or board-specific relative-path/filename hint).
    Evaluates hints strictly against `relative_path` (under `steamvr_dir` / `extra_dir`)
    so unrelated ancestor directories like `%LOCALAPPDATA%\\BorealisSwapper\\` or user
    profile names (`C:\\Users\\Aurora\\...`) NEVER poison discovery.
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

    try:
        resolved = info.path.resolve()
    except OSError:
        resolved = info.path
    match_lower = (
        relative_path.lower()
        if relative_path is not None
        else info.path.name.lower()
    )
    hint_matches = sum(1 for hint in profile.stock_manifest_hints if hint in match_lower)

    if info.target == TARGET_ICE40:
        if info.ice40_header is None:
            return -1000
        if info.ice40_header.part != profile.expected_fpga_part:
            return -1000
        if any(w in match_lower for w in _UNIVERSAL_WRONG_ICE40_HINTS):
            return -1000
        wrong_ice = _WRONG_ICE40_HINTS_BY_BOARD.get(profile.board_type, ())
        if any(w in match_lower for w in wrong_ice):
            return -1000
        in_manifest = resolved in manifest_hits.ice40_paths
        in_exact = resolved in manifest_hits.exact_hwid_ice40_paths
        if not in_manifest and hint_matches == 0:
            return -1000
        return (100 if in_exact else 0) + (60 if in_manifest else 0) + (30 * hint_matches) + 40

    if info.target == TARGET_APPLICATION:
        if not info.vector_table_valid or info.ice40_header is not None:
            return -1000
        if any(w in match_lower for w in _UNIVERSAL_WRONG_APP_HINTS):
            return -1000
        wrong_app = _WRONG_APP_HINTS_BY_BOARD.get(profile.board_type, ())
        if any(w in match_lower for w in wrong_app):
            return -1000
        in_manifest = resolved in manifest_hits.app_paths
        in_exact = resolved in manifest_hits.exact_hwid_app_paths
        # FAIL-CLOSED: Never auto-select an application .fw without explicit manifest or board hint!
        if not in_manifest and hint_matches == 0:
            return -1000
        score = (100 if in_exact else 0) + (60 if in_manifest else 0) + (30 * hint_matches)
        # For Valve Index Controller without an explicit EV HWID, prefer retail MP over EV prototype
        if (
            profile.board_type == "index_controller"
            and not in_exact
            and (resolved in manifest_hits.ev_app_paths or "_ev_" in info.path.name.lower())
        ):
            score -= 20
        return score

    return -1000


def _find_pinned_v226_fallback_ice40(
    extra_dirs: tuple[Path, ...],
    profile: BoardProfile,
    *,
    fw_cache: dict[Path, FirmwareInfo | None] | None = None,
) -> FirmwareInfo | None:
    """Controlled pinned-SHA256 fallback to unpatched Valve CB132 v2.26 for VIVE Tracker 2.0 only."""
    if profile.board_type != "vive_tracker":
        return None
    matches: list[FirmwareInfo] = []
    seen: set[Path] = set()
    for root in extra_dirs:
        if not root.is_dir():
            continue
        for cand in root.rglob("*"):
            if not cand.is_file():
                continue
            name_lower = cand.name.lower()
            if not (name_lower.endswith(".fw") or name_lower == "aurora-vive2"):
                continue
            try:
                rp = cand.resolve()
            except OSError:
                continue
            if rp in seen:
                continue
            seen.add(rp)
            info = _inspect_fw_cached(cand, fw_cache, max_size=256 * 1024)
            if info is None:
                continue
            if (
                info.is_valid
                and len(info.footers) == 1
                and info.target == TARGET_ICE40
                and not info.is_aurora
                and info.ice40_header is not None
                and info.ice40_header.part == profile.expected_fpga_part
                and info.file_sha256.lower() == VIVE_TRACKER_2_SLEEP_FPGA_SHA256
            ):
                matches.append(info)
    if not matches:
        return None
    matches.sort(
        key=lambda x: (
            1 if (x.path and x.path.name.lower().endswith(".fw")) else 0,
            str(x.path or ""),
        ),
        reverse=True,
    )
    return matches[0]


def _discover_stock_firmware_internal(
    board_type: str,
    steamvr_dir: Path | None = None,
    extra_dirs: tuple[Path, ...] = (),
    override_app_fw: str | Path | None = None,
    override_ice40_fw: str | Path | None = None,
    *,
    hwid: int | None = None,
    manifests: list[tuple[Path, dict[str, object]]] | None = None,
    fw_cache: dict[Path, FirmwareInfo | None] | None = None,
) -> StockFirmwareSelection:
    """Locate & strictly validate stock `application` and `ice40` `.fw` files for a board."""
    profile = ALL_PROFILES[board_type]

    # 1) Check explicit user overrides first (still enforce architecture/target/non-Borealis guards!)
    ov_app: FirmwareInfo | None = None
    ov_ice: FirmwareInfo | None = None
    if override_app_fw and Path(override_app_fw).is_file():
        info = _inspect_fw_cached(Path(override_app_fw), fw_cache)
        if (
            info is not None
            and info.is_valid
            and len(info.footers) == 1
            and info.target == TARGET_APPLICATION
            and info.vector_table_valid
            and not info.is_borealis_app
        ):
            ov_app = info
    if override_ice40_fw and Path(override_ice40_fw).is_file():
        info = _inspect_fw_cached(Path(override_ice40_fw), fw_cache)
        if (
            info is not None
            and info.is_valid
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

    # 2) Scan SteamVR manifest-referenced files + firmware directories + extra user cache folders
    scan_entries: list[tuple[Path, Path]] = [(d, d) for d in extra_dirs]
    manifest_hits = ManifestFirmwareHits()
    explicit_files: list[tuple[Path, Path]] = []
    if steamvr_dir and steamvr_dir.is_dir():
        manifest_hits = _collect_manifest_firmware_hits(
            steamvr_dir,
            profile,
            hwid=hwid,
            manifests=manifests,
            fw_cache=fw_cache,
        )
        explicit_files.extend((p, steamvr_dir) for p in sorted(manifest_hits.all_paths))
        for rel in (
            "tools/lighthouse/firmware",
            "drivers/lighthouse/resources/firmware",
            "drivers/htc/resources/firmware",
            "drivers/indexcontroller/resources/firmware",
        ):
            d = steamvr_dir / rel
            if d.is_dir():
                # Keep `steamvr_dir` as scan_root so `drivers/indexcontroller/...` & `drivers/indexhmd/...`
                # remain visible in `relative_path` while excluding ancestor dirs above `SteamVR/`.
                scan_entries.append((d, steamvr_dir))

    scored_app: list[tuple[int, str, FirmwareInfo]] = []
    scored_ice: list[tuple[int, str, FirmwareInfo]] = []
    visited: set[Path] = set()

    def _consider_fw(fw_file: Path, scan_root: Path) -> None:
        try:
            rp = fw_file.resolve()
        except OSError:
            rp = fw_file
        if rp in visited:
            return
        visited.add(rp)
        info = _inspect_fw_cached(fw_file, fw_cache)
        if info is None:
            return
        rel_path = _relative_match_path(fw_file, scan_root)
        sc = _score_stock_candidate(info, profile, manifest_hits, relative_path=rel_path)
        if sc <= 0:
            return
        ts = info.primary_footer.timestamp_str if info.primary_footer else ""
        if info.target == TARGET_APPLICATION:
            scored_app.append((sc, ts, info))
        elif info.target == TARGET_ICE40:
            scored_ice.append((sc, ts, info))

    for mf_file, scan_root in explicit_files:
        _consider_fw(mf_file, scan_root)

    for search_dir, scan_root in scan_entries:
        if not search_dir.is_dir():
            continue
        for fw_file in search_dir.rglob("*.fw"):
            _consider_fw(fw_file, scan_root)

    scored_app.sort(key=lambda x: (x[0], x[1]), reverse=True)
    scored_ice.sort(key=lambda x: (x[0], x[1]), reverse=True)

    app_cands = tuple(x[2] for x in scored_app)
    ice_cands = tuple(x[2] for x in scored_ice)

    chosen_app = ov_app or (app_cands[0] if app_cands else None)
    chosen_ice = ov_ice or (ice_cands[0] if ice_cands else None)
    used_fallback_v226 = False

    # Priority 3: Controlled pinned-SHA256 CB132 v2.26 fallback for VIVE Tracker 2.0 when v2.19 is absent
    if chosen_ice is None and board_type == "vive_tracker" and extra_dirs:
        fb_ice = _find_pinned_v226_fallback_ice40(extra_dirs, profile, fw_cache=fw_cache)
        if fb_ice is not None:
            chosen_ice = fb_ice
            ice_cands = (fb_ice,)
            used_fallback_v226 = True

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
        used_fallback_v226_ice40=used_fallback_v226,
    )


def discover_stock_firmware(
    board_type: str,
    steamvr_dir: Path | None = None,
    extra_dirs: tuple[Path, ...] = (),
    override_app_fw: str | Path | None = None,
    override_ice40_fw: str | Path | None = None,
    *,
    hwid: int | None = None,
) -> StockFirmwareSelection:
    """Locate & strictly validate stock `application` and `ice40` `.fw` files for a board."""
    return _discover_stock_firmware_internal(
        board_type=board_type,
        steamvr_dir=steamvr_dir,
        extra_dirs=extra_dirs,
        override_app_fw=override_app_fw,
        override_ice40_fw=override_ice40_fw,
        hwid=hwid,
    )


def discover_all_stock_firmware(
    board_types: tuple[str, ...],
    *,
    steamvr_dir: Path | None = None,
    extra_dirs_by_board: dict[str, tuple[Path, ...]] | None = None,
    overrides_by_board: dict[str, tuple[str | Path | None, str | Path | None]] | None = None,
    hwids_by_board: dict[str, int | None] | None = None,
) -> dict[str, StockFirmwareSelection]:
    """Batch stock discovery across multiple boards while parsing manifests and `.fw` files once."""
    manifests = _load_steamvr_manifests(steamvr_dir) if (steamvr_dir and steamvr_dir.is_dir()) else []
    fw_cache: dict[Path, FirmwareInfo | None] = {}
    results: dict[str, StockFirmwareSelection] = {}
    for bt in board_types:
        extra = (extra_dirs_by_board or {}).get(bt, ())
        ov_app, ov_ice = (overrides_by_board or {}).get(bt, (None, None))
        hwid = (hwids_by_board or {}).get(bt)
        results[bt] = _discover_stock_firmware_internal(
            board_type=bt,
            steamvr_dir=steamvr_dir,
            extra_dirs=extra,
            override_app_fw=ov_app,
            override_ice40_fw=ov_ice,
            hwid=hwid,
            manifests=manifests,
            fw_cache=fw_cache,
        )
    return results
