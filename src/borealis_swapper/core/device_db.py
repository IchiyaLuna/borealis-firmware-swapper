"""Hardware ID (HWID) classification for Watchman v3 devices.

Supported swap targets:
  - HTC VIVE Tracker 3.0 (`vive_tracker_ver3`, HWID 0x840201xx, TS4631 + Aurora BRLS design >= 2)
  - HTC VIVE Tracker (2018 / 2.0) (`vive_tracker`, HWID 0x840200xx, TS4231 + unpatched Valve CB132 >= v2.24)
  - Valve Index Controller (`index_controller`, HWID 0x1108xxxx - 0x110Fxxxx, TS4631 + Aurora BRLS design >= 2)

Other Watchman v3 boards are still recognized for clear identification and safe rejection.
"""

from __future__ import annotations

from dataclasses import dataclass

SENSOR_NAMES: dict[int, str] = {
    6: "TS4231 (BWD)",
    9: "TS4631 (ANT)",
    7: "NFR Kilo",
    8: "NFR Kilo 2 LP",
    10: "OSRAM SFH5750",
}


def format_fpga_version(fpga_version: int | None) -> str:
    """Format Valve Watchman v3 16-bit FPGA version ((major << 8) | minor), e.g. 0x021A -> 'v2.26'."""
    if not fpga_version or fpga_version <= 0:
        return "미확인"
    return f"v{(fpga_version >> 8) & 0xFF}.{fpga_version & 0xFF}"


@dataclass(frozen=True)
class BoardProfile:
    board_type: str  # Borealis Makefile BOARD_TYPE
    display_name: str
    aurora_filename: str  # Expected file inside Aurora release zip (e.g. aurora-1.0.0.zip)
    expected_fpga_part: str  # Lattice iCE40 package (CB132 vs BG121)
    required_sleep_design: int  # BOARD_SLEEP_DESIGN (0 if unpatched stock FPGA sleeps)
    poc_supported: bool
    sensor_count: int
    stock_manifest_hints: tuple[str, ...]  # Substrings/models to match in SteamVR
    min_sleep_fpga_version: int = 0  # Minimum unpatched FPGA version for sleep (0x0218 = v2.24 for TS4231)
    aurora_archive_aliases: tuple[str, ...] = ()  # Alternate names accepted inside Aurora zip
    has_remote_stock_dump: bool = False  # True when pinned remote stock dump exists in STOCK_DUMP_SPECS

    @property
    def requires_unpatched_fpga_for_sleep(self) -> bool:
        return self.required_sleep_design == 0 and self.min_sleep_fpga_version > 0

    @property
    def aurora_cache_filename(self) -> str:
        """Normalized `.fw` filename stored in local cache."""
        if not self.aurora_filename:
            return ""
        if self.aurora_filename.lower().endswith(".fw"):
            return self.aurora_filename
        return f"{self.aurora_filename}.fw"

    @property
    def aurora_archive_candidates(self) -> tuple[str, ...]:
        """Ordered candidate filenames when extracting from the Aurora release zip."""
        cands: list[str] = []
        for name in (self.aurora_cache_filename, self.aurora_filename, *self.aurora_archive_aliases):
            if name and name not in cands:
                cands.append(name)
        return tuple(cands)


VIVE_TRACKER_3 = BoardProfile(
    board_type="vive_tracker_ver3",
    display_name="HTC VIVE Tracker 3.0",
    aurora_filename="aurora-vive3.fw",
    expected_fpga_part="iCE40HX8K-CB132",
    required_sleep_design=2,
    poc_supported=True,
    sensor_count=20,
    stock_manifest_hints=("vive_tracker_3", "tracker_3", "tracker3", "vive_tracker_ver3", "0x840201"),
    has_remote_stock_dump=True,
)

INDEX_CONTROLLER = BoardProfile(
    board_type="index_controller",
    display_name="Valve Index Controller",
    aurora_filename="aurora-index.fw",
    expected_fpga_part="iCE40HX8K-BG121",
    required_sleep_design=2,
    poc_supported=True,
    sensor_count=23,
    stock_manifest_hints=(
        "knuckles",
        "indexcontroller",
        "index_controller",
        "0x110f",
        "0x110e",
        "0x110d",
        "0x110c",
        "0x110b",
        "0x110a",
        "0x1109",
        "0x1108",
    ),
    has_remote_stock_dump=True,
)

VIVE_TRACKER_2 = BoardProfile(
    board_type="vive_tracker",
    display_name="HTC VIVE Tracker (2018 / 2.0)",
    aurora_filename="ice40cm_hdk_20181219v2_26.fw",
    expected_fpga_part="iCE40HX8K-CB132",
    required_sleep_design=0,
    poc_supported=True,
    sensor_count=22,
    stock_manifest_hints=("vive_tracker_pro", "vive_tracker_2", "tracker_2", "0x840200"),
    min_sleep_fpga_version=0x0218,
    aurora_archive_aliases=("aurora-vive2.fw", "aurora-vive2"),
    has_remote_stock_dump=False,
)

TUNDRA_TRACKER = BoardProfile(
    board_type="tl448k6d",
    display_name="Tundra Tracker / TL448K6D",
    aurora_filename="aurora-tundra.fw",
    expected_fpga_part="iCE40HX8K-CB132",
    required_sleep_design=1,
    poc_supported=False,
    sensor_count=18,
    stock_manifest_hints=("tundra", "tl448k6d"),
)

VIVE_CONTROLLER_PRO = BoardProfile(
    board_type="vive_controller_pro",
    display_name="HTC VIVE Controller (2018)",
    aurora_filename="",
    expected_fpga_part="iCE40HX8K-CB132",
    required_sleep_design=0,
    poc_supported=False,
    sensor_count=24,
    stock_manifest_hints=("vive_controller_pro", "0x810200", "0x830200"),
)

POC_PROFILES: tuple[BoardProfile, ...] = (VIVE_TRACKER_3, VIVE_TRACKER_2, INDEX_CONTROLLER)
ALL_PROFILES: dict[str, BoardProfile] = {
    p.board_type: p
    for p in (
        VIVE_TRACKER_3,
        INDEX_CONTROLLER,
        VIVE_TRACKER_2,
        TUNDRA_TRACKER,
        VIVE_CONTROLLER_PRO,
    )
}


@dataclass(frozen=True)
class HardwareIdentity:
    hwid: int
    profile: BoardProfile | None
    hand: str | None  # "Left" | "Right" | None
    revision: int | None
    sensor_type: int
    sensor_name: str
    beam_scheduling_default_on: bool

    @property
    def label(self) -> str:
        if self.profile is None:
            return f"알 수 없는 Watchman 장치 (0x{self.hwid:08X})"
        parts = [self.profile.display_name]
        if self.hand:
            parts.append(f"({self.hand})")
        if self.revision is not None:
            parts.append(f"rev 0x{self.revision:02X}")
        return " ".join(parts)

    @property
    def is_poc_supported(self) -> bool:
        return self.profile is not None and self.profile.poc_supported


def classify_hwid(hwid: int) -> HardwareIdentity:
    """Classify a 32-bit Watchman v3 HWID using Borealis BOARD_ACCEPTS rules."""
    sensor_type = hwid & 0xFF
    sensor_name = SENSOR_NAMES.get(sensor_type, f"Sensor 0x{sensor_type:02X}")

    # HTC VIVE Tracker 3.0: (hwid >> 8) == 0x840201
    if (hwid >> 8) == 0x840201:
        return HardwareIdentity(
            hwid=hwid,
            profile=VIVE_TRACKER_3,
            hand=None,
            revision=None,
            sensor_type=sensor_type,
            sensor_name=sensor_name,
            beam_scheduling_default_on=True,
        )

    # Valve Index Controller: 0x1108 <= (hwid >> 16) <= 0x110F
    top16 = (hwid >> 16) & 0xFFFF
    if 0x1108 <= top16 <= 0x110F:
        rev = top16 & 0xFF
        variant = (hwid >> 8) & 0xFF
        hand = "Left" if (variant & 1) else "Right"
        # board_index_controller.c: rev == 0x08 does not set beam_scheduling = 1
        return HardwareIdentity(
            hwid=hwid,
            profile=INDEX_CONTROLLER,
            hand=hand,
            revision=rev,
            sensor_type=sensor_type,
            sensor_name=sensor_name,
            beam_scheduling_default_on=(rev != 0x08),
        )

    # HTC VIVE Tracker 2.0 (2018)
    if (hwid >> 8) == 0x840200:
        return HardwareIdentity(
            hwid=hwid,
            profile=VIVE_TRACKER_2,
            hand=None,
            revision=None,
            sensor_type=sensor_type,
            sensor_name=sensor_name,
            beam_scheduling_default_on=True,
        )

    # HTC VIVE Controller Pro (2018)
    if (hwid >> 8) in (0x810200, 0x830200):
        return HardwareIdentity(
            hwid=hwid,
            profile=VIVE_CONTROLLER_PRO,
            hand=None,
            revision=None,
            sensor_type=sensor_type,
            sensor_name=sensor_name,
            beam_scheduling_default_on=False,
        )

    # Tundra TL448K6D family: top nibble != 0x8 (specifically 0xE0..0xE5, 0xF0, 0xF1)
    top8 = (hwid >> 24) & 0xFF
    if top8 in (0xE0, 0xE1, 0xE2, 0xE3, 0xE4, 0xE5, 0xF0, 0xF1):
        return HardwareIdentity(
            hwid=hwid,
            profile=TUNDRA_TRACKER,
            hand=None,
            revision=None,
            sensor_type=sensor_type,
            sensor_name=sensor_name,
            beam_scheduling_default_on=(top8 == 0xF1),
        )

    return HardwareIdentity(
        hwid=hwid,
        profile=None,
        hand=None,
        revision=None,
        sensor_type=sensor_type,
        sensor_name=sensor_name,
        beam_scheduling_default_on=False,
    )
