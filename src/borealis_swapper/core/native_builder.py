"""Zero-Docker, Zero-WSL2, Zero-Make native Python build driver for Borealis.

1. Automatically downloads & SHA-256 verifies Arm Toolchain for Embedded (ATfE 23.1.0)
   for Windows x86_64 (or Linux x86_64 during dev/testing).
2. Dynamically parses Borealis's upstream `Makefile` (ASF/FreeRTOS/uzlib source lists
   and include paths) so upstream file additions are picked up automatically.
3. Patches `core_cmFunc.h` in Python (` : "vfpcc"` removal), compiles all C files in
   parallel with `clang`, links via response file (`@objects.rsp` — avoids Windows 32 KB
   command-line limit), extracts `.bin` via `llvm-objcopy`, and packs Watchman `.fw`
   deterministically with `SOURCE_DATE_EPOCH`.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import inspect
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from borealis_swapper.config import ToolchainSpec, current_toolchain_spec
from borealis_swapper.core.fw_format import (
    MAX_APP_RAW_SIZE,
    SAMG55_FLASH_APP_START,
    FirmwareInfo,
    crc32_u32,
    extract_borealis_version_from_bin,
    inspect_fw_file,
    pack_application_fw,
    validate_samg55_app_binary,
)
from borealis_swapper.core.github_sync import ProgressCallback, download_file_verified

LogCallback = Callable[[str], None]


class BuildError(RuntimeError):
    """Raised when toolchain setup, Makefile parsing, compilation, or linking fails."""


@dataclass(frozen=True)
class ToolchainBinaries:
    root: Path
    clang: Path
    objcopy: Path
    size: Path


@dataclass(frozen=True)
class MakefilePlan:
    asf_dir: str
    rtos_dir: str
    uzlib_dir: str
    asf_srcs: tuple[str, ...]
    rtos_srcs: tuple[str, ...]
    uzlib_srcs: tuple[str, ...]
    asf_inc: tuple[str, ...]


@dataclass(frozen=True)
class BuildArtifact:
    board_type: str
    commit_sha: str
    build_epoch: int
    elf_path: Path
    bin_path: Path
    fw_path: Path
    fw_info: FirmwareInfo
    size_summary: str


def _parse_makefile_vars(makefile_text: str) -> dict[str, str]:
    """Parse simple `VAR := val`, `VAR += val`, and backslash-continued multiline assignments."""
    lines = makefile_text.splitlines()
    joined: list[str] = []
    buf = ""
    for line in lines:
        stripped = line.rstrip()
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
        else:
            buf += stripped
            joined.append(buf)
            buf = ""
    if buf:
        joined.append(buf)

    vars_out: dict[str, str] = {}
    assign_re = re.compile(r"^([A-Za-z0-9_]+)\s*(\+=|:=|\?=|=)\s*(.*)$")
    for line in joined:
        if not line or line.lstrip().startswith("#"):
            continue
        m = assign_re.match(line)
        if m:
            name, op, val = m.group(1), m.group(2), m.group(3).strip()
            # Strip trailing inline comments outside quotes
            val = re.split(r"[ \t]+#", val, maxsplit=1)[0].strip()
            if op == "+=":
                prev = vars_out.get(name, "").strip()
                vars_out[name] = f"{prev} {val}".strip() if prev else val
            elif op == "?=":
                vars_out.setdefault(name, val)
            else:
                vars_out[name] = val
    return vars_out


def parse_borealis_makefile(repo_dir: Path) -> MakefilePlan:
    """Dynamically extract ASF/RTOS/UZLIB source and include lists from Borealis Makefile."""
    mk = repo_dir / "Makefile"
    if not mk.is_file():
        raise BuildError(f"Borealis Makefile을 찾을 수 없습니다: {mk}")

    v = _parse_makefile_vars(mk.read_text(encoding="utf-8"))
    required = ("ASF", "RTOS", "UZLIB", "ASF_SRCS", "RTOS_SRCS", "UZLIB_SRCS", "ASF_INC")
    missing = [k for k in required if not v.get(k)]
    if missing:
        raise BuildError(f"Makefile에서 필수 변수를 파싱하지 못했습니다: {', '.join(missing)}")

    return MakefilePlan(
        asf_dir=v["ASF"],
        rtos_dir=v["RTOS"],
        uzlib_dir=v["UZLIB"],
        asf_srcs=tuple(v["ASF_SRCS"].split()),
        rtos_srcs=tuple(v["RTOS_SRCS"].split()),
        uzlib_srcs=tuple(v["UZLIB_SRCS"].split()),
        asf_inc=tuple(v["ASF_INC"].split()),
    )


def resolve_board_build_inputs(
    repo_dir: Path,
    board_type: str,
    cmsis_dir: Path,
) -> tuple[list[Path], set[Path], list[Path]]:
    """Resolve all C source files, OURS subset, and include directories for a board."""
    plan = parse_borealis_makefile(repo_dir)

    board_header = repo_dir / "include" / "board" / f"board_{board_type}.h"
    board_src = repo_dir / "src" / "board" / f"board_{board_type}.c"
    if not board_header.is_file() or not board_src.is_file():
        raise BuildError(f"보드 파일 누락: {board_header.name} / {board_src.name}")

    # OURS: all src/**/*.c except src/board/* + board_<BOARD_TYPE>.c
    src_root = repo_dir / "src"
    board_dir = src_root / "board"
    ours_list: list[Path] = sorted(
        p for p in src_root.rglob("*.c") if board_dir not in p.parents
    )
    ours_list.append(board_src)
    ours_set = set(ours_list)

    thirdparty_srcs: list[Path] = []
    for base, rels in (
        (repo_dir / plan.asf_dir, plan.asf_srcs),
        (repo_dir / plan.rtos_dir, plan.rtos_srcs),
        (repo_dir / plan.uzlib_dir, plan.uzlib_srcs),
    ):
        for rel in rels:
            p = base / rel
            if not p.is_file():
                raise BuildError(f"소스 파일을 찾을 수 없습니다: {p}")
            thirdparty_srcs.append(p)

    all_srcs = ours_list + thirdparty_srcs

    # Include paths (exact order from Borealis Makefile)
    inc_root = repo_dir / "include"
    inc_subdirs = sorted([inc_root] + [p for p in inc_root.rglob("*") if p.is_dir()])
    inc_dirs: list[Path] = [
        repo_dir / "conf",
        *inc_subdirs,
        cmsis_dir,
        repo_dir / plan.uzlib_dir,
        repo_dir / "thirdparty" / "json.h",
        repo_dir / plan.rtos_dir / "include",
        repo_dir / plan.rtos_dir / "portable" / "GCC" / "ARM_CM4F",
        *[
            repo_dir / plan.asf_dir / rel
            for rel in plan.asf_inc
            if (repo_dir / plan.asf_dir / rel).is_dir()
        ],
    ]
    return all_srcs, ours_set, inc_dirs


def _find_toolchain_binaries(toolchain_root: Path) -> ToolchainBinaries | None:
    exe = ".exe" if sys.platform.startswith("win") else ""
    candidates = [toolchain_root] + [p for p in toolchain_root.iterdir() if p.is_dir()] if toolchain_root.is_dir() else []
    for base in candidates:
        bin_dir = base / "bin"
        clang = bin_dir / f"clang{exe}"
        objcopy = bin_dir / f"llvm-objcopy{exe}"
        size = bin_dir / f"llvm-size{exe}"
        if clang.is_file() and objcopy.is_file() and size.is_file():
            return ToolchainBinaries(root=base, clang=clang, objcopy=objcopy, size=size)
    return None


def ensure_toolchain(
    toolchains_dir: Path,
    spec: ToolchainSpec | None = None,
    progress: ProgressCallback | None = None,
    log: LogCallback | None = None,
) -> ToolchainBinaries:
    """Ensure Arm Toolchain for Embedded (ATfE 23.1.0) is installed and verified."""
    spec = spec or current_toolchain_spec()
    install_dir = toolchains_dir / f"atfe-{spec.version}"
    existing = _find_toolchain_binaries(install_dir)
    if existing is not None:
        return existing

    archive_path = toolchains_dir / spec.filename
    if log:
        log(f"ARM LLVM 툴체인({spec.filename}) 자동 설치를 시작합니다 (최초 1회)...")

    download_file_verified(
        spec.urls,
        archive_path,
        expected_sha256=spec.sha256,
        label=f"ARM LLVM {spec.version} 다운로드",
        progress=progress,
        timeout=300,
    )

    if progress:
        progress(f"ARM LLVM {spec.version} 압축 해제 중...", 0, 0)

    staging = toolchains_dir / f".atfe-{spec.version}.staging"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)

    skip_top = {"docs", "samples", "share"}
    staging_resolved = staging.resolve()
    try:
        if spec.archive_type == "zip":
            with zipfile.ZipFile(archive_path) as zf:
                members = zf.infolist()
                total = len(members)
                for idx, member in enumerate(members, 1):
                    unix_mode = (member.external_attr >> 16) & 0o170000
                    if unix_mode == 0o120000:
                        raise BuildError(f"툴체인 아카이브 내 심볼릭 링크 차단: {member.filename}")
                    raw_rel = Path(member.filename)
                    if raw_rel.is_absolute() or ".." in raw_rel.parts:
                        raise BuildError(f"툴체인 아카이브 경로 이탈(Zip-Slip) 차단: {member.filename}")
                    parts = raw_rel.parts
                    # Strip top-level folder (ATfE-23.1.0-...)
                    rel_parts = parts[1:] if len(parts) > 1 else parts
                    if not rel_parts or rel_parts[0] in skip_top:
                        continue
                    target = staging.joinpath(*rel_parts).resolve()
                    if target != staging_resolved and staging_resolved not in target.parents:
                        raise BuildError(f"툴체인 아카이브 경로 이탈(Zip-Slip) 차단: {member.filename}")
                    if member.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(member) as src, target.open("wb") as dst:
                            shutil.copyfileobj(src, dst, length=256 * 1024)
                    if progress and idx % 200 == 0:
                        progress(f"ARM LLVM {spec.version} 압축 해제 중...", idx, total)
        else:
            supports_filter = "filter" in inspect.signature(tarfile.TarFile.extract).parameters
            with tarfile.open(archive_path, mode="r:xz") as tf:
                members = tf.getmembers()
                total = len(members)
                for idx, member in enumerate(members, 1):
                    raw_path = Path(member.name)
                    if raw_path.is_absolute() or ".." in raw_path.parts:
                        raise BuildError(f"툴체인 아카이브 경로 이탈 차단: {member.name}")
                    parts = raw_path.parts
                    rel_parts = parts[1:] if len(parts) > 1 else parts
                    if not rel_parts or rel_parts[0] in skip_top:
                        continue
                    member.name = str(Path(*rel_parts))
                    if member.islnk() and member.linkname:
                        link_parts = Path(member.linkname).parts
                        if len(link_parts) > 1 and link_parts[0] == parts[0]:
                            member.linkname = str(Path(*link_parts[1:]))
                    target = (staging / member.name).resolve()
                    if target != staging_resolved and staging_resolved not in target.parents:
                        raise BuildError(f"툴체인 아카이브 경로 이탈 차단: {member.name}")
                    if supports_filter:
                        tf.extract(member, staging, filter="tar")
                    else:
                        tf.extract(member, staging)
                    if progress and idx % 200 == 0:
                        progress(f"ARM LLVM {spec.version} 압축 해제 중...", idx, total)
    finally:
        archive_path.unlink(missing_ok=True)

    old_install = toolchains_dir / f".atfe-{spec.version}.old"
    if old_install.exists():
        shutil.rmtree(old_install, ignore_errors=True)
    moved_old = False
    try:
        if install_dir.exists():
            install_dir.rename(old_install)
            moved_old = True
        for attempt in range(4):
            try:
                staging.rename(install_dir)
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.1)
    except OSError:
        if moved_old and old_install.exists() and not install_dir.exists():
            try:
                old_install.rename(install_dir)
            except OSError:
                pass
        raise
    finally:
        if old_install.exists() and install_dir.exists():
            shutil.rmtree(old_install, ignore_errors=True)

    bins = _find_toolchain_binaries(install_dir)
    if bins is None:
        raise BuildError(f"툴체인 압축 해제 후 clang 실행 파일을 찾을 수 없습니다: {install_dir}")
    if log:
        log(f"ARM LLVM 툴체인 준비 완료: {bins.clang}")
    return bins


def _prepare_patched_cmsis(repo_dir: Path, plan: MakefilePlan, cmsis_dir: Path) -> None:
    """Copy CMSIS headers and patch ` : "vfpcc"` out of core_cmFunc.h (no sed needed)."""
    src_cmsis = repo_dir / plan.asf_dir / "thirdparty" / "CMSIS" / "Include"
    if not src_cmsis.is_dir():
        raise BuildError(f"CMSIS 헤더 폴더를 찾을 수 없습니다: {src_cmsis}")
    cmsis_dir.mkdir(parents=True, exist_ok=True)
    for hdr in src_cmsis.glob("*.h"):
        dst = cmsis_dir / hdr.name
        text = hdr.read_text(encoding="utf-8", errors="replace")
        if hdr.name == "core_cmFunc.h":
            text = text.replace(' : "vfpcc"', "")
        dst.write_text(text, encoding="utf-8")


def validate_linker_script(repo_dir: Path) -> None:
    """Verify upstream `linker.ld` stays strictly inside SAMG55 application flash (0x00412000, <=200 KB)."""
    ld_path = repo_dir / "linker.ld"
    if not ld_path.is_file():
        raise BuildError(f"Borealis linker.ld를 찾을 수 없습니다: {ld_path}")
    text = ld_path.read_text(encoding="utf-8", errors="replace")
    m = re.search(
        r"FLASH\s*\([^)]*\)\s*:\s*ORIGIN\s*=\s*(0x[0-9a-fA-F]+|\d+)\s*,\s*LENGTH\s*=\s*(0x[0-9a-fA-F]+|\d+)",
        text,
    )
    if not m:
        raise BuildError("linker.ld에서 FLASH ORIGIN/LENGTH 정의를 파싱하지 못했습니다.")
    origin = int(m.group(1), 0)
    length = int(m.group(2), 0)
    if origin != SAMG55_FLASH_APP_START:
        raise BuildError(
            f"위험: linker.ld FLASH ORIGIN이 0x{origin:08X}입니다 "
            f"(예상: 0x{SAMG55_FLASH_APP_START:08X}). 부트로더 영역 침범 방지를 위해 빌드를 중단합니다."
        )
    if length <= 0 or length > MAX_APP_RAW_SIZE:
        raise BuildError(
            f"위험: linker.ld FLASH LENGTH(0x{length:X})가 애플리케이션 영역 한도(0x{MAX_APP_RAW_SIZE:X})를 초과합니다."
        )


def _object_path_for_source(repo_dir: Path, obj_dir: Path, src: Path) -> Path:
    """Produce a collision-free `.o` path even if two subdirectories contain identical C filenames."""
    try:
        rel = src.resolve().relative_to(repo_dir.resolve()).as_posix()
    except ValueError:
        rel = src.resolve().as_posix()
    digest = hashlib.sha1(rel.encode("utf-8")).hexdigest()[:8]
    return obj_dir / f"{digest}_{src.stem}.o"


def build_borealis_firmware(
    repo_dir: Path,
    board_type: str,
    output_dir: Path,
    toolchain: ToolchainBinaries,
    commit_sha: str,
    build_epoch: int | None = None,
    progress: ProgressCallback | None = None,
    log: LogCallback | None = None,
) -> BuildArtifact:
    """Compile and pack Borealis application firmware natively without Docker/WSL2/make."""
    epoch = int(time.time()) if build_epoch is None else int(build_epoch)
    validate_linker_script(repo_dir)

    output_dir.mkdir(parents=True, exist_ok=True)
    obj_dir = output_dir / "obj"
    cmsis_dir = output_dir / "cmsis"
    # Clean stale object files before every build to prevent cross-commit contamination
    if obj_dir.exists():
        shutil.rmtree(obj_dir)
    obj_dir.mkdir(parents=True, exist_ok=True)

    plan = parse_borealis_makefile(repo_dir)
    _prepare_patched_cmsis(repo_dir, plan, cmsis_dir)
    all_srcs, ours_set, inc_dirs = resolve_board_build_inputs(repo_dir, board_type, cmsis_dir)

    cpu_flags = [
        "--target=arm-none-eabi",
        "-mcpu=cortex-m4",
        "-mthumb",
        "-mfpu=fpv4-sp-d16",
        "-mfloat-abi=hard",
    ]
    base_cflags = [
        *cpu_flags,
        "-std=gnu11",
        "-Os",
        "-g",
        f"-ffile-prefix-map={repo_dir.resolve().as_posix()}=.",
        f"-ffile-prefix-map={toolchain.root.resolve().as_posix()}=toolchain",
        "-ffunction-sections",
        "-fdata-sections",
        "-fno-builtin",
        "-D__SAMG55G19__",
        "-DBOARD=USER_BOARD",
        f'-DBOARD_HEADER="board_{board_type}.h"',
        *[f"-I{d}" for d in inc_dirs],
    ]

    cflags_creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    total_files = len(all_srcs)
    if log:
        log(f"[{board_type}] 총 {total_files}개 C 소스 병렬 컴파일 시작 (BUILD_TIME={epoch})...")

    obj_paths: list[Path] = []
    compile_tasks: list[tuple[Path, Path, list[str]]] = []
    for src in all_srcs:
        obj = _object_path_for_source(repo_dir, obj_dir, src)
        obj_paths.append(obj)
        extra: list[str] = []
        if src in ours_set:
            extra.extend(["-Wall", "-Wextra"])
        if src.name == "sob.c":
            extra.append("-ffp-contract=off")
        elif src.name == "system_samg55.c":
            extra.append("-DSystemInit=asf_SystemInit")
        elif src.name == "identity.c":
            extra.append(f"-DBUILD_TIME={epoch}u")

        cmd = [str(toolchain.clang), *base_cflags, *extra, "-c", "-o", str(obj), str(src)]
        compile_tasks.append((src, obj, cmd))

    def _compile_one(item: tuple[Path, Path, list[str]]) -> tuple[Path, int, str]:
        src, _obj, cmd = item
        try:
            cp = subprocess.run(
                cmd,
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
                timeout=60,
                creationflags=cflags_creation,
            )
            return src, cp.returncode, (cp.stdout + cp.stderr).strip()
        except subprocess.TimeoutExpired:
            return src, -1, f"clang 컴파일 시간 초과 (60초): {src.name}"

    workers = max(1, min(os.cpu_count() or 4, 16))
    completed = 0
    errors: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_compile_one, t) for t in compile_tasks]
        for fut in concurrent.futures.as_completed(futures):
            src, rc, output = fut.result()
            completed += 1
            if progress:
                progress(f"컴파일 중 ({board_type}): {src.name}", completed, total_files)
            if rc != 0:
                errors.append(f"{src.name}:\n{output}")

    if errors:
        raise BuildError("컴파일 오류 발생:\n" + "\n\n".join(errors[:5]))

    # Link via pure-ASCII relative paths inside response file (avoids both the Windows 32 KB
    # command-line limit AND CP949/UTF-8 mojibake on Korean Windows user profile paths!)
    elf_path = output_dir / "firmware.elf"
    bin_path = output_dir / "firmware.bin"
    fw_path = output_dir / "firmware.fw"
    rsp_path = output_dir / "objects.rsp"
    out_resolved = output_dir.resolve()
    rsp_entries: list[str] = []
    for p in obj_paths:
        try:
            rel_obj = p.resolve().relative_to(out_resolved).as_posix()
        except ValueError:
            rel_obj = p.as_posix()
        rsp_entries.append(f'"{rel_obj}"')
    rsp_path.write_text("\n".join(rsp_entries) + "\n", encoding="utf-8")

    if progress:
        progress(f"링크 중 ({board_type})...", total_files, total_files)
    link_cmd = [
        str(toolchain.clang),
        *cpu_flags,
        "-nostartfiles",
        "-T",
        str((repo_dir / "linker.ld").resolve()),
        "-Wl,--gc-sections,--nmagic",
        "-o",
        "firmware.elf",
        "@objects.rsp",
    ]
    try:
        cp_link = subprocess.run(
            link_cmd,
            cwd=str(output_dir),
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=120,
            creationflags=cflags_creation,
        )
    except subprocess.TimeoutExpired as exc:
        raise BuildError("링크 시간 초과 (120초)") from exc
    if cp_link.returncode != 0:
        raise BuildError(f"링크 실패:\n{cp_link.stdout}\n{cp_link.stderr}")

    try:
        cp_objcopy = subprocess.run(
            [str(toolchain.objcopy), "-O", "binary", str(elf_path), str(bin_path)],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=60,
            creationflags=cflags_creation,
        )
    except subprocess.TimeoutExpired as exc:
        raise BuildError("llvm-objcopy 시간 초과 (60초)") from exc
    if cp_objcopy.returncode != 0:
        raise BuildError(f"llvm-objcopy 실패:\n{cp_objcopy.stderr}")

    try:
        cp_size = subprocess.run(
            [str(toolchain.size), str(elf_path)],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=30,
            creationflags=cflags_creation,
        )
        size_summary = cp_size.stdout.strip()
    except subprocess.TimeoutExpired:
        size_summary = ""

    raw_bin = bin_path.read_bytes()
    vec_errors = validate_samg55_app_binary(raw_bin)
    if vec_errors:
        raise BuildError("생성된 firmware.bin 벡터 테이블 검증 실패: " + "; ".join(vec_errors))
    if extract_borealis_version_from_bin(raw_bin) is None:
        raise BuildError("생성된 firmware.bin에서 Borealis 펌웨어 시그니처를 확인하지 못했습니다.")

    fw_bytes = pack_application_fw(raw_bin, timestamp_epoch=epoch)
    fw_path.write_bytes(fw_bytes)

    fw_info = inspect_fw_file(fw_path)
    if not fw_info.is_valid or len(fw_info.footers) != 1 or not fw_info.vector_table_valid:
        raise BuildError(f"생성된 firmware.fw 검증 실패: {', '.join(fw_info.validation_errors)}")

    if log:
        log(
            f"[{board_type}] 빌드 완료! raw={len(raw_bin):,}B "
            f"(CRC32=0x{crc32_u32(raw_bin):08X}), fw={len(fw_bytes):,}B "
            f"(SHA256={fw_info.file_sha256[:12]}...)"
        )

    return BuildArtifact(
        board_type=board_type,
        commit_sha=commit_sha,
        build_epoch=epoch,
        elf_path=elf_path,
        bin_path=bin_path,
        fw_path=fw_path,
        fw_info=fw_info,
        size_summary=size_summary,
    )
