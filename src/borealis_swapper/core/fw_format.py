"""Watchman v3 `.fw` firmware container parser, validator, and deterministic packer.

Matches Valve's Watchman v3 footer format and Borealis `scripts/pack_firmware.py` /
`src/lighthouse/fpga/fpga_load.c` / `src/system/update.c` / `src/system/startup.c`.
"""

from __future__ import annotations

import hashlib
import re
import struct
import time
import zlib
from dataclasses import dataclass
from pathlib import Path

FW_MAGIC = 0xC0DEA1DE
FW_MAGIC_BYTES = struct.pack("<I", FW_MAGIC)  # b"\xde\xa1\xde\xc0"
FOOTER_SIZE = 56
FOOTER_STRUCT = struct.Struct("<5I20s12sI")
assert FOOTER_STRUCT.size == FOOTER_SIZE

TARGET_BOOTLOADER = 1
TARGET_APPLICATION = 2
TARGET_ICE40 = 3
TARGET_RADIO = 6

TARGET_NAMES = {
    TARGET_BOOTLOADER: "bootloader",
    TARGET_APPLICATION: "application",
    TARGET_ICE40: "ice40",
    TARGET_RADIO: "radio",
}

# ATSAMG55G19 Watchman v3 memory map (verified against Borealis linker.ld & flash_regions.c)
SAMG55_FLASH_APP_START = 0x00412000
SAMG55_FLASH_APP_END = 0x00444000
SAMG55_SRAM_START = 0x20000000
SAMG55_SRAM_END = 0x20028000
MIN_APP_RAW_SIZE = 264  # 66 Cortex-M4 vector table entries (startup.c)
MAX_APP_RAW_SIZE = 0x32000  # 200 KB (linker.ld FLASH LENGTH)
MAX_ICE40_STORED_SIZE = 0x14000  # 80 KB (flash_regions.c R_ICE40)
MAX_DECOMPRESSED_BYTES = 512 * 1024  # Anti zip-bomb cap
MAX_FW_FILE_SIZE = 1024 * 1024  # 1 MB hard cap against accidental huge file selection
BRLS_TAG = b"BRLS"


class FirmwareFormatError(ValueError):
    """Raised when a `.fw` image fails structural, architectural, or CRC integrity checks."""


@dataclass(frozen=True)
class FwFooter:
    magic: int
    target: int
    payload_length: int
    payload_crc32: int
    flags: int
    timestamp_str: str
    builder_tag: str
    own_crc32: int
    own_crc_valid: bool
    payload_crc_valid: bool

    @property
    def target_name(self) -> str:
        return TARGET_NAMES.get(self.target, f"unknown({self.target})")


@dataclass(frozen=True)
class Ice40HeaderInfo:
    tool: str
    part: str  # e.g. "iCE40HX8K-CB132" or "iCE40HX8K-BG121"
    date: str


@dataclass(frozen=True)
class FirmwareInfo:
    path: Path | None
    file_size: int
    file_sha256: str
    file_crc32: int
    footers: tuple[FwFooter, ...]
    target: int
    target_name: str
    payload_size: int
    payload_crc32: int
    raw_size: int | None
    raw_crc32: int | None
    raw_sha256: str | None
    aurora_design: int  # 0 if stock/untagged, >=1 if BRLS tagged
    ice40_header: Ice40HeaderInfo | None
    is_valid: bool
    validation_errors: tuple[str, ...]
    vector_table_valid: bool = False
    is_borealis_app: bool = False

    @property
    def is_aurora(self) -> bool:
        return self.target == TARGET_ICE40 and self.aurora_design > 0

    @property
    def primary_footer(self) -> FwFooter | None:
        return self.footers[0] if self.footers else None


def crc32_u32(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def _decode_cstr(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()


def _decompress_bounded(payload: bytes, max_bytes: int = MAX_DECOMPRESSED_BYTES) -> bytes:
    dobj = zlib.decompressobj()
    raw = dobj.decompress(payload, max_bytes + 1)
    if len(raw) > max_bytes or dobj.unconsumed_tail:
        raise zlib.error(f"Decompressed payload exceeds safety limit ({max_bytes} bytes)")
    tail = dobj.flush()
    if len(raw) + len(tail) > max_bytes:
        raise zlib.error(f"Decompressed payload exceeds safety limit ({max_bytes} bytes)")
    return raw + tail


def validate_samg55_app_binary(raw_bin: bytes) -> tuple[str, ...]:
    """Validate that a raw application binary has a valid ATSAMG55 Watchman v3 Cortex-M4 vector table."""
    errors: list[str] = []
    if len(raw_bin) < MIN_APP_RAW_SIZE:
        return (
            f"Application binary too small ({len(raw_bin)}B < {MIN_APP_RAW_SIZE}B vector table minimum)",
        )
    if len(raw_bin) > MAX_APP_RAW_SIZE:
        errors.append(
            f"Application raw size {len(raw_bin)} exceeds 200 KB limit (0x{MAX_APP_RAW_SIZE:X})"
        )
    if raw_bin.startswith(b"\xff\x00Lattice\x00"):
        return ("Application slot contains a Lattice iCE40 bitstream instead of ARM firmware",)

    sp, reset, nmi, hardfault, memmanage, busfault, usagefault = struct.unpack_from("<7I", raw_bin, 0)

    # Word 0: Initial Main Stack Pointer must be 4-byte aligned inside SAMG55 SRAM (0x20000000..0x20028000)
    if (sp & 3) != 0 or not (SAMG55_SRAM_START < sp <= SAMG55_SRAM_END):
        errors.append(
            f"Invalid SAMG55 initial SP in vector table: 0x{sp:08X} "
            f"(expected 4-byte aligned in 0x{SAMG55_SRAM_START:08X}..0x{SAMG55_SRAM_END:08X})"
        )

    # Word 1: Reset_Handler must be a Thumb address inside application flash (0x00412000..0x00443FFF)
    reset_addr = reset & ~1
    if (reset & 1) != 1 or not (SAMG55_FLASH_APP_START <= reset_addr < SAMG55_FLASH_APP_END):
        errors.append(
            f"Invalid SAMG55 Reset_Handler in vector table: 0x{reset:08X} "
            f"(expected Thumb addr in 0x{SAMG55_FLASH_APP_START:08X}..0x{SAMG55_FLASH_APP_END - 1:08X})"
        )
    elif (reset_addr - SAMG55_FLASH_APP_START) >= len(raw_bin):
        errors.append(
            f"Reset_Handler 0x{reset:08X} points past end of binary ({len(raw_bin)} bytes)"
        )

    # Words 2..6: Core fault handlers must be 0 or valid Thumb addresses inside application flash
    for name, vec in (
        ("NMI", nmi),
        ("HardFault", hardfault),
        ("MemManage", memmanage),
        ("BusFault", busfault),
        ("UsageFault", usagefault),
    ):
        if vec == 0:
            continue
        addr = vec & ~1
        if (vec & 1) != 1 or not (SAMG55_FLASH_APP_START <= addr < SAMG55_FLASH_APP_END):
            errors.append(f"Invalid {name} handler vector: 0x{vec:08X}")
        elif (addr - SAMG55_FLASH_APP_START) >= len(raw_bin):
            errors.append(f"{name} handler 0x{vec:08X} points past end of binary")

    return tuple(errors)


def _parse_single_footer(footer_bytes: bytes, payload_view: bytes) -> FwFooter:
    if len(footer_bytes) != FOOTER_SIZE:
        raise FirmwareFormatError("Footer must be exactly 56 bytes.")
    magic, target, length, payload_crc, flags, ts_raw, tag_raw, own_crc = (
        FOOTER_STRUCT.unpack(footer_bytes)
    )
    if magic != FW_MAGIC:
        raise FirmwareFormatError(f"Bad footer magic: 0x{magic:08X}")
    zeroed = footer_bytes[:52] + b"\x00\x00\x00\x00"
    own_ok = crc32_u32(zeroed) == own_crc
    # `length` covers payload (and for Aurora, includes the 8-byte BRLS trailer if present)
    payload_ok = (len(payload_view) == length) and (crc32_u32(payload_view) == payload_crc)
    return FwFooter(
        magic=magic,
        target=target,
        payload_length=length,
        payload_crc32=payload_crc,
        flags=flags,
        timestamp_str=_decode_cstr(ts_raw),
        builder_tag=_decode_cstr(tag_raw),
        own_crc32=own_crc,
        own_crc_valid=own_ok,
        payload_crc_valid=payload_ok,
    )


def _parse_ice40_header(raw: bytes) -> Ice40HeaderInfo | None:
    if not raw.startswith(b"\xff\x00Lattice\x00"):
        return None
    preamble = raw.find(b"\x7e\xaa\x99\x7e", 0, 256)
    header_bytes = raw[2 : preamble if preamble != -1 else 160]
    parts = [p.decode("ascii", errors="replace") for p in header_bytes.split(b"\x00") if p]
    tool = parts[1] if len(parts) > 1 else ""
    part = ""
    date = ""
    for p in parts:
        if p.startswith("Part:"):
            part = p.split(":", 1)[1].strip()
        elif p.startswith("Date:"):
            date = p.split(":", 1)[1].strip()
    return Ice40HeaderInfo(tool=tool, part=part, date=date)


def inspect_fw_bytes(data: bytes, path: Path | None = None) -> FirmwareInfo:
    """Parse and validate a Watchman `.fw` byte stream (application or ice40)."""
    errors: list[str] = []
    file_size = len(data)
    file_sha256 = hashlib.sha256(data).hexdigest()
    file_crc32 = crc32_u32(data)

    # Strip one or more trailing 56-byte footers (installed flash images can hold an extra footer)
    footers: list[FwFooter] = []
    end = len(data)
    while end >= FOOTER_SIZE and data[end - FOOTER_SIZE : end - FOOTER_SIZE + 4] == FW_MAGIC_BYTES:
        f_bytes = data[end - FOOTER_SIZE : end]
        payload_view = data[: end - FOOTER_SIZE]
        f = _parse_single_footer(f_bytes, payload_view)
        if not f.own_crc_valid:
            errors.append("Footer own CRC-32 mismatch")
        if not f.payload_crc_valid:
            errors.append(
                f"Payload CRC/length mismatch (expected {f.payload_length}B / 0x{f.payload_crc32:08X}, "
                f"actual {len(payload_view)}B / 0x{crc32_u32(payload_view):08X})"
            )
        footers.append(f)
        end -= FOOTER_SIZE

    if not footers:
        errors.append("Missing Watchman 56-byte footer (magic 0xC0DEA1DE)")
        return FirmwareInfo(
            path=path,
            file_size=file_size,
            file_sha256=file_sha256,
            file_crc32=file_crc32,
            footers=(),
            target=0,
            target_name="unknown",
            payload_size=file_size,
            payload_crc32=file_crc32,
            raw_size=None,
            raw_crc32=None,
            raw_sha256=None,
            aurora_design=0,
            ice40_header=None,
            is_valid=False,
            validation_errors=tuple(errors),
            vector_table_valid=False,
            is_borealis_app=False,
        )

    # Detect target mismatch across stacked footers (parser differential defense)
    if len({f.target for f in footers}) > 1:
        errors.append("Stacked footers disagree on firmware target")

    # Innermost footer describes the firmware image itself
    inner = footers[-1]
    target = inner.target

    # Check optional 8-byte Borealis/Aurora tag ("BRLS" + uint16 design + uint16 reserved)
    aurora_design = 0
    payload_end = end
    if payload_end >= 8 and data[payload_end - 8 : payload_end - 4] == BRLS_TAG:
        aurora_design = struct.unpack_from("<H", data, payload_end - 4)[0]
        if aurora_design == 0:
            errors.append("Invalid zero-version BRLS trailer tag")
        payload_end -= 8

    payload = data[:payload_end]
    raw: bytes | None = None
    if payload.startswith(b"\xff\x00Lattice\x00"):
        raw = payload
    else:
        try:
            raw = _decompress_bounded(payload)
        except zlib.error as exc:
            errors.append(f"zlib decompression failed: {exc}")

    ice40_header = _parse_ice40_header(raw) if raw is not None else None
    raw_size = len(raw) if raw is not None else None
    raw_crc32 = crc32_u32(raw) if raw is not None else None
    raw_sha256 = hashlib.sha256(raw).hexdigest() if raw is not None else None

    vector_ok = False
    is_borealis_app = False

    if target == TARGET_APPLICATION and raw is not None:
        vec_errors = validate_samg55_app_binary(raw)
        if vec_errors:
            errors.extend(vec_errors)
        else:
            vector_ok = True
        is_borealis_app = extract_borealis_version_from_bin(raw) is not None
    elif target == TARGET_ICE40:
        if file_size > MAX_ICE40_STORED_SIZE:
            errors.append(
                f"iCE40 image size {file_size} exceeds 80 KB region (0x{MAX_ICE40_STORED_SIZE:X})"
            )
        if ice40_header is None:
            errors.append("Decompressed iCE40 payload does not start with Lattice bitstream header")

    return FirmwareInfo(
        path=path,
        file_size=file_size,
        file_sha256=file_sha256,
        file_crc32=file_crc32,
        footers=tuple(footers),
        target=target,
        target_name=inner.target_name,
        payload_size=len(payload),
        payload_crc32=crc32_u32(payload),
        raw_size=raw_size,
        raw_crc32=raw_crc32,
        raw_sha256=raw_sha256,
        aurora_design=aurora_design,
        ice40_header=ice40_header,
        is_valid=len(errors) == 0,
        validation_errors=tuple(errors),
        vector_table_valid=vector_ok,
        is_borealis_app=is_borealis_app,
    )


def inspect_fw_file(path: Path) -> FirmwareInfo:
    file_size = path.stat().st_size
    if file_size > MAX_FW_FILE_SIZE:
        return FirmwareInfo(
            path=path,
            file_size=file_size,
            file_sha256="",
            file_crc32=0,
            footers=(),
            target=0,
            target_name="unknown",
            payload_size=0,
            payload_crc32=0,
            raw_size=None,
            raw_crc32=None,
            raw_sha256=None,
            aurora_design=0,
            ice40_header=None,
            is_valid=False,
            validation_errors=(
                f"파일 크기({file_size:,}B)가 Watchman 펌웨어 허용 한도({MAX_FW_FILE_SIZE:,}B)를 초과합니다.",
            ),
            vector_table_valid=False,
            is_borealis_app=False,
        )
    return inspect_fw_bytes(path.read_bytes(), path=path)


def pack_application_fw(
    raw_bin: bytes,
    timestamp_epoch: int | None = None,
    builder_tag: bytes = b"recovery",
) -> bytes:
    """Pack a raw Cortex-M4 application `.bin` into Valve's Watchman `.fw` format.

    Bit-for-bit compatible with Borealis `scripts/pack_firmware.py`, with strict
    ATSAMG55 Cortex-M4 vector table verification before packing.
    """
    vec_errors = validate_samg55_app_binary(raw_bin)
    if vec_errors:
        raise FirmwareFormatError(
            "Refusing to pack invalid SAMG55 application binary: " + "; ".join(vec_errors)
        )
    epoch = int(time.time()) if timestamp_epoch is None else int(timestamp_epoch)
    ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(epoch)).encode("ascii")
    compressed = zlib.compress(raw_bin, 9)
    footer_no_crc = FOOTER_STRUCT.pack(
        FW_MAGIC,
        TARGET_APPLICATION,
        len(compressed),
        crc32_u32(compressed),
        1,
        ts_str,
        builder_tag[:12],
        0,
    )
    footer = footer_no_crc[:52] + struct.pack("<I", crc32_u32(footer_no_crc))
    return compressed + footer


def extract_borealis_version_from_bin(raw_bin: bytes) -> int | None:
    """Check Borealis firmware markers inside raw application binary."""
    if b"borealis" in raw_bin and re.search(rb"Watchman v3 ", raw_bin):
        return 1
    return None
