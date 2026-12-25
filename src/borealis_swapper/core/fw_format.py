"""Watchman v3 `.fw` firmware container parser, validator, and deterministic packer.

Matches Valve's Watchman v3 footer format and Borealis `scripts/pack_firmware.py` /
`src/lighthouse/fpga/fpga_load.c` / `src/system/update.c`.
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

MAX_APP_RAW_SIZE = 0x32000  # 200 KB (linker.ld FLASH LENGTH)
MAX_ICE40_STORED_SIZE = 0x14000  # 80 KB (flash_regions.c R_ICE40)
BRLS_TAG = b"BRLS"


class FirmwareFormatError(ValueError):
    """Raised when a `.fw` image fails structural or CRC integrity checks."""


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

    # Strip one or more trailing 56-byte footers (e.g. installed images get an extra footer)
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
        )

    # Innermost footer describes the firmware image itself
    inner = footers[-1]
    target = inner.target

    # Check optional 8-byte Borealis/Aurora tag ("BRLS" + uint16 design + uint16 reserved)
    aurora_design = 0
    payload_end = end
    if payload_end >= 8 and data[payload_end - 8 : payload_end - 4] == BRLS_TAG:
        aurora_design = struct.unpack_from("<H", data, payload_end - 4)[0]
        payload_end -= 8

    payload = data[:payload_end]
    raw: bytes | None = None
    if payload.startswith(b"\xff\x00Lattice\x00"):
        raw = payload
    else:
        try:
            raw = zlib.decompress(payload)
        except zlib.error as exc:
            errors.append(f"zlib decompression failed: {exc}")

    ice40_header = _parse_ice40_header(raw) if raw is not None else None
    raw_size = len(raw) if raw is not None else None
    raw_crc32 = crc32_u32(raw) if raw is not None else None
    raw_sha256 = hashlib.sha256(raw).hexdigest() if raw is not None else None

    if target == TARGET_APPLICATION and raw_size is not None:
        if raw_size == 0 or raw_size > MAX_APP_RAW_SIZE:
            errors.append(
                f"Application raw size {raw_size} exceeds 200 KB limit (0x{MAX_APP_RAW_SIZE:X})"
            )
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
    )


def inspect_fw_file(path: Path) -> FirmwareInfo:
    return inspect_fw_bytes(path.read_bytes(), path=path)


def pack_application_fw(
    raw_bin: bytes,
    timestamp_epoch: int | None = None,
    builder_tag: bytes = b"recovery",
) -> bytes:
    """Pack a raw Cortex-M4 application `.bin` into Valve's Watchman `.fw` format.

    Bit-for-bit compatible with Borealis `scripts/pack_firmware.py`.
    """
    if len(raw_bin) == 0:
        raise FirmwareFormatError("Application binary is empty.")
    if len(raw_bin) > MAX_APP_RAW_SIZE:
        raise FirmwareFormatError(
            f"Application binary is too big ({len(raw_bin)} > {MAX_APP_RAW_SIZE} bytes)."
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
    """Best-effort check of a Borealis string marker inside raw application binary."""
    if b"borealis" in raw_bin and re.search(rb"Watchman v3 ", raw_bin):
        return 1
    return None
