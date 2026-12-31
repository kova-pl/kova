#!/usr/bin/env python3
"""Build and validate Android Bionic PIC runtime archives."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path


ELFCLASS64 = 2
ELFDATA2LSB = 1
ET_REL = 1
ET_DYN = 3
EM_X86_64 = 62
EM_AARCH64 = 183
PT_LOAD = 1
PT_DYNAMIC = 2
DT_NULL = 0
DT_TEXTREL = 22
DT_FLAGS = 30
DF_TEXTREL = 0x4
PAGE_16KB = 0x4000

ELF64_EHDR = struct.Struct("<16sHHIQQQIHHHHHH")
ELF64_PHDR = struct.Struct("<IIQQQQQQ")
ELF64_SHDR = struct.Struct("<IIQQQQIIQQ")
ELF64_DYN = struct.Struct("<qQ")

ANDROID_DEFAULT_API = 24
ANDROID_MIN_API = 21
ANDROID_RUNTIME_ARCHIVE_NAME = "libkova_rt_pic.a"

ABI_SPECS: dict[str, dict[str, object]] = {
    "arm64-v8a": {
        "triple_arch": "aarch64",
        "machine": EM_AARCH64,
    },
    "x86_64": {
        "triple_arch": "x86_64",
        "machine": EM_X86_64,
    },
}

_VERSION_NUM_RE = re.compile(r"\d+")
_LAYOUT_CONST_RE = re.compile(r"^const ([STM]_[A-Z_]+): usize = ([0-9]+)$")


class ElfValidationError(ValueError):
    """Raised when an ELF artifact violates Android ABI requirements."""


def _machine_name(machine: int) -> str:
    if machine == EM_AARCH64:
        return "EM_AARCH64(183)"
    if machine == EM_X86_64:
        return "EM_X86_64(62)"
    return str(machine)


def _host_prebuilt_tags() -> tuple[str, ...]:
    if sys.platform == "darwin":
        return ("darwin-arm64", "darwin-x86_64")
    if sys.platform.startswith("win"):
        return ("windows-x86_64",)
    return ("linux-x86_64", "linux-aarch64")


def _tool_filename(tool: str) -> str:
    return f"{tool}.exe" if sys.platform.startswith("win") else tool


def _semver_key(name: str) -> tuple[tuple[int, ...], str]:
    nums = tuple(int(part) for part in _VERSION_NUM_RE.findall(name))
    return (nums, name)


def _is_complete_prebuilt(candidate: Path) -> bool:
    bin_dir = candidate / "bin"
    sysroot_usr = candidate / "sysroot" / "usr"
    for tool in ("clang", "llvm-ar", "llvm-readelf"):
        if not (bin_dir / _tool_filename(tool)).is_file():
            return False
    return (sysroot_usr / "include").is_dir() and (sysroot_usr / "lib").is_dir()


def _find_prebuilt_dir(ndk_root: Path) -> Path | None:
    prebuilt_root = ndk_root / "toolchains" / "llvm" / "prebuilt"
    if not prebuilt_root.is_dir():
        return None
    for tag in _host_prebuilt_tags():
        candidate = prebuilt_root / tag
        if _is_complete_prebuilt(candidate):
            return candidate
    return None


def _pick_highest_ndk(ndk_parent: Path) -> Path | None:
    if not ndk_parent.is_dir():
        return None
    candidates: list[tuple[tuple[tuple[int, ...], str], Path]] = []
    try:
        entries = list(ndk_parent.iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.is_dir():
            continue
        if _find_prebuilt_dir(entry) is None:
            continue
        candidates.append((_semver_key(entry.name), entry))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _standard_sdk_ndk_dirs() -> list[Path]:
    home = Path.home()
    dirs: list[Path] = [
        home / "Library" / "Android" / "sdk" / "ndk",
        home / "Android" / "Sdk" / "ndk",
    ]
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        dirs.append(Path(local_app_data) / "Android" / "Sdk" / "ndk")
    return dirs


def discover_ndk(explicit: str | None = None) -> Path:
    """Resolve an Android NDK installation using the documented precedence.

    Precedence:
      1. ``explicit`` (``--ndk``)
      2. ``ANDROID_NDK_HOME``
      3. ``ANDROID_NDK_ROOT``
      4. ``ANDROID_SDK_ROOT/ndk/<highest semver>``
      5. ``ANDROID_HOME/ndk/<highest semver>``
      6. Standard host SDK roots (``~/Library/Android/sdk/ndk``,
         ``~/Android/Sdk/ndk``, ``%LOCALAPPDATA%/Android/Sdk/ndk``)
    """
    clang_name = _tool_filename("clang")
    ar_name = _tool_filename("llvm-ar")
    readelf_name = _tool_filename("llvm-readelf")
    expected_layout = (
        f"toolchains/llvm/prebuilt/<host>/{{bin/({clang_name},{ar_name},{readelf_name}),"
        "sysroot/usr/{include,lib}}"
    )

    if explicit is not None and explicit.strip() != "":
        candidate = Path(explicit).expanduser()
        if _find_prebuilt_dir(candidate) is not None:
            return candidate
        raise FileNotFoundError(
            f"--ndk path is not a valid Android NDK: {candidate} "
            f"(missing {expected_layout}). Install an NDK via Android Studio "
            "SDK Manager or sdkmanager 'ndk;<version>'."
        )

    for env_name in ("ANDROID_NDK_HOME", "ANDROID_NDK_ROOT"):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            candidate = Path(raw).expanduser()
            if _find_prebuilt_dir(candidate) is not None:
                return candidate
            raise FileNotFoundError(
                f"{env_name} is not a valid Android NDK: {candidate} "
                f"(missing {expected_layout}). Unset {env_name} or point it "
                "at a complete Android NDK installation."
            )

    for env_name in ("ANDROID_SDK_ROOT", "ANDROID_HOME"):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            found = _pick_highest_ndk(Path(raw).expanduser() / "ndk")
            if found is not None:
                return found

    for ndk_parent in _standard_sdk_ndk_dirs():
        found = _pick_highest_ndk(ndk_parent)
        if found is not None:
            return found

    raise FileNotFoundError(
        "Android NDK not found (expected "
        f"{expected_layout}). Pass --ndk=<path>, set ANDROID_NDK_HOME or "
        "ANDROID_NDK_ROOT, or install an NDK under ANDROID_SDK_ROOT/ndk/<version>, "
        "ANDROID_HOME/ndk/<version>, ~/Library/Android/sdk/ndk, "
        "~/Android/Sdk/ndk, or %LOCALAPPDATA%/Android/Sdk/ndk."
    )


def find_ndk_tool(ndk_root: Path, tool: str) -> Path:
    """Locate a binary inside the resolved NDK LLVM prebuilt toolchain."""
    prebuilt = _find_prebuilt_dir(ndk_root)
    if prebuilt is None:
        raise FileNotFoundError(
            f"Android NDK at {ndk_root} is missing toolchains/llvm/prebuilt/<host>/bin/"
            f"{_tool_filename('clang')}"
        )
    tool_path = prebuilt / "bin" / _tool_filename(tool)
    if not tool_path.is_file():
        raise FileNotFoundError(
            f"Android NDK tool {tool!r} not found at {tool_path}"
        )
    return tool_path


def _parse_elf64_header(
    data: bytes, path: os.PathLike[str] | str, expected_type: int, expected_machine: int
) -> tuple:
    if len(data) < ELF64_EHDR.size:
        raise ElfValidationError(
            f"{path}: truncated ELF64 header ({len(data)} < {ELF64_EHDR.size} bytes)"
        )
    header = ELF64_EHDR.unpack_from(data, 0)
    e_ident = header[0]
    e_type = header[1]
    e_machine = header[2]

    if e_ident[:4] != b"\x7fELF":
        raise ElfValidationError(f"{path}: invalid ELF magic {e_ident[:4]!r}")
    if e_ident[4] != ELFCLASS64:
        raise ElfValidationError(
            f"{path}: expected ELFCLASS64 ({ELFCLASS64}), got EI_CLASS={e_ident[4]}"
        )
    if e_ident[5] != ELFDATA2LSB:
        raise ElfValidationError(
            f"{path}: expected little-endian ELFDATA2LSB ({ELFDATA2LSB}), got EI_DATA={e_ident[5]}"
        )
    if e_type != expected_type:
        raise ElfValidationError(
            f"{path}: expected e_type={expected_type}, got {e_type}"
        )
    if e_machine != expected_machine:
        raise ElfValidationError(
            f"{path}: expected e_machine={_machine_name(expected_machine)}, "
            f"got {_machine_name(e_machine)}"
        )
    return header


def verify_elf64_object(path: str | os.PathLike[str], expected_machine: int) -> None:
    """Validate an ELF64 relocatable object for the requested Android ABI."""
    data = Path(path).read_bytes()
    _parse_elf64_header(data, path, ET_REL, expected_machine)


def verify_android_so_16kb_alignment(
    path: str | os.PathLike[str], expected_machine: int
) -> None:
    """Validate an Android ELF64 shared object for 16 KB page alignment."""
    data = Path(path).read_bytes()
    header = _parse_elf64_header(data, path, ET_DYN, expected_machine)
    e_phoff = header[5]
    e_phentsize = header[9]
    e_phnum = header[10]

    if e_phnum == 0:
        raise ElfValidationError(f"{path}: shared object has no program headers")
    if e_phentsize < ELF64_PHDR.size:
        raise ElfValidationError(
            f"{path}: invalid e_phentsize={e_phentsize} (< {ELF64_PHDR.size})"
        )
    ph_table_end = e_phoff + e_phnum * e_phentsize
    if ph_table_end > len(data):
        raise ElfValidationError(
            f"{path}: program header table out of bounds "
            f"({ph_table_end} > {len(data)} bytes)"
        )

    load_segments = 0
    dynamic_segments: list[tuple[int, int]] = []
    for idx in range(e_phnum):
        ph_off = e_phoff + idx * e_phentsize
        p_type, _p_flags, p_offset, p_vaddr, _p_paddr, p_filesz, p_memsz, p_align = (
            ELF64_PHDR.unpack_from(data, ph_off)
        )
        if p_type == PT_LOAD:
            load_segments += 1
            if p_filesz > p_memsz:
                raise ElfValidationError(
                    f"{path}: PT_LOAD[{idx}] has p_filesz=0x{p_filesz:x} > "
                    f"p_memsz=0x{p_memsz:x}"
                )
            seg_end = p_offset + p_filesz
            if seg_end > len(data):
                raise ElfValidationError(
                    f"{path}: PT_LOAD[{idx}] truncated out of bounds "
                    f"({seg_end} > {len(data)} bytes)"
                )
            if p_align < PAGE_16KB:
                raise ElfValidationError(
                    f"{path}: PT_LOAD[{idx}] has p_align=0x{p_align:x} "
                    f"(< 0x{PAGE_16KB:x} required for Android 16 KB pages)"
                )
            if (p_offset % PAGE_16KB) != (p_vaddr % PAGE_16KB):
                raise ElfValidationError(
                    f"{path}: PT_LOAD[{idx}] misaligned for 16 KB pages: "
                    f"p_offset % 16384 = {p_offset % PAGE_16KB} != "
                    f"p_vaddr % 16384 = {p_vaddr % PAGE_16KB} "
                    f"(p_offset=0x{p_offset:x}, p_vaddr=0x{p_vaddr:x})"
                )
        elif p_type == PT_DYNAMIC:
            dynamic_segments.append((p_offset, p_filesz))

    if load_segments == 0:
        raise ElfValidationError(f"{path}: shared object has no PT_LOAD segments")

    for dyn_idx, (dyn_offset, dyn_filesz) in enumerate(dynamic_segments):
        dyn_end = dyn_offset + dyn_filesz
        if dyn_end > len(data):
            raise ElfValidationError(
                f"{path}: PT_DYNAMIC[{dyn_idx}] out of bounds "
                f"({dyn_end} > {len(data)} bytes)"
            )
        if dyn_filesz % ELF64_DYN.size != 0:
            raise ElfValidationError(
                f"{path}: PT_DYNAMIC[{dyn_idx}] size {dyn_filesz} is not a multiple "
                f"of {ELF64_DYN.size}"
            )
        for off in range(dyn_offset, dyn_end, ELF64_DYN.size):
            d_tag, d_val = ELF64_DYN.unpack_from(data, off)
            if d_tag == DT_NULL:
                break
            if d_tag == DT_TEXTREL:
                raise ElfValidationError(
                    f"{path}: PT_DYNAMIC[{dyn_idx}] contains forbidden DT_TEXTREL "
                    "entry (text relocations are disallowed on Android)"
                )
            if d_tag == DT_FLAGS and (d_val & DF_TEXTREL):
                raise ElfValidationError(
                    f"{path}: PT_DYNAMIC[{dyn_idx}] sets forbidden DF_TEXTREL flag "
                    f"in DT_FLAGS (0x{d_val:x})"
                )


def resolve_android_abi(name: str) -> tuple[str, int | None]:
    """Map an ABI directory name or Android target triple to ``(abi, api)``."""
    cleaned = name.strip()
    if cleaned in ABI_SPECS:
        return cleaned, None
    match = re.fullmatch(r"(aarch64|arm64|x86_64)-linux-android(\d+)?", cleaned)
    if match:
        arch, api_str = match.group(1), match.group(2)
        abi = "arm64-v8a" if arch in ("aarch64", "arm64") else "x86_64"
        return abi, (int(api_str) if api_str else None)
    raise ValueError(
        f"unsupported Android ABI/target {name!r}; expected one of "
        "arm64-v8a, x86_64, aarch64-linux-android[API], x86_64-linux-android[API]"
    )


def _validate_api(api: int) -> None:
    if api < ANDROID_MIN_API:
        raise ValueError(
            f"unsupported Android API level {api}: expected API {ANDROID_MIN_API} or newer"
        )


def _parse_layout_defs(repo_root: Path) -> list[str]:
    defs: list[str] = []
    for rel in ("runtime/coro/stackless.kova", "runtime/sched/manager.kova"):
        layout_path = repo_root / rel
        if not layout_path.is_file():
            continue
        for line in layout_path.read_text(encoding="utf-8").splitlines():
            match = _LAYOUT_CONST_RE.match(line.strip())
            if match:
                defs.append(f"-DKOVA_{match.group(1)}={match.group(2)}")
    return defs


def _collect_runtime_sources(repo_root: Path, abi: str) -> list[tuple[Path, list[str]]]:
    """Return ``(source_path, extra_flags)`` pairs matching KovaRuntimeTargets.cmake."""
    layout_defs = _parse_layout_defs(repo_root)
    blake3_defs = [
        '-DBLAKE3_API=__attribute__((visibility("hidden")))',
        '-DBLAKE3_PRIVATE=__attribute__((visibility("hidden")))',
    ]

    core_files = [
        "runtime/core/cpu_features.c",
        "runtime/native/rt_lightlock.c",
        "runtime/native/rt_memops_simd.c",
        "runtime/native/rt_wasm_core.c",
        "runtime/native/rt_wasm_waker.c",
        "runtime/native/rt_mem_storage.c",
        "runtime/native/rt_mem_alloc_system.c",
        "runtime/native/rt_retry_counter.c",
        "runtime/native/rt_async_frame_pal.c",
        "runtime/native/rt_perf_counters.c",
        "runtime/native/rt_mem_caller.c",
        "runtime/native/rt_task_local.c",
        "runtime/native/rt_collections.c",
        "runtime/native/rt_bytes.c",
        "runtime/native/rt_cold_storage_pal.c",
        "runtime/native/rt_wasm_debug.c",
        "runtime/native/rt_types_legacy.c",
    ]
    sys_files = [
        "runtime/native/keel_rt.c",
        "runtime/native/rt_core_pal.c",
        "runtime/native/rt_stackless_pal.c",
        "runtime/native/rt_stackless_core.c",
        "runtime/native/rt_stackless_park.c",
        "runtime/native/rt_execution_facts.c",
        "runtime/native/rt_heartbeat.c",
        "runtime/native/rt_carrier.c",
        "runtime/native/rt_obs_log_pal.c",
        "runtime/native/rt_sched.c",
        "runtime/native/rt_sched_worker.c",
        "runtime/native/rt_sched_local.c",
        "runtime/native/rt_sched_obs.c",
        "runtime/native/rt_sched_dispatch.c",
        "runtime/native/rt_sched_extensions.c",
        "runtime/native/rt_io.c",
        "runtime/native/kova_pal_io.c",
        "runtime/native/kova_pal_net.c",
        "runtime/native/rt_tls_dyn.c",
        "runtime/native/rt_tls_sansio.c",
        "runtime/native/rt_http2_sansio.c",
        "runtime/native/rt_quic_sansio.c",
        "runtime/native/rt_tls_os_roots.c",
        "runtime/native/kova_pal_tls.c",
        "runtime/native/kova_pal_fs.c",
        "runtime/native/rt_fs.c",
        "runtime/native/rt_host_os.c",
        "runtime/native/rt_hotpatch.c",
        "runtime/native/rt_os_crypto.c",
        "runtime/native/kova_pal_debug_os.c",
        "runtime/native/rt_host_daemon_pal.c",
        "runtime/native/kova_pal_fswatch.c",
        "runtime/native/rt_crypto_openssl.c",
        "runtime/native/rt_crypto_provider.c",
        "runtime/native/rt_compress_native.c",
        "runtime/native/kova_compress_abi.c",
        "runtime/native/rt_blake3.c",
        "runtime/native/rt_crc_hw.c",
        "runtime/native/rt_argon2.c",
        "runtime/native/rt_memchr_simd.c",
        "runtime/native/blake3/blake3.c",
        "runtime/native/blake3/blake3_dispatch.c",
        "runtime/native/blake3/blake3_portable.c",
        "runtime/native/rt_wasm_crypto/zeroize.c",
        "runtime/native/rt_wasm_crypto/chacha20_poly1305.c",
        "runtime/native/rt_wasm_crypto/aes256_gcm.c",
        "runtime/native/rt_wasm_crypto/sha512.c",
        "runtime/native/rt_debug.c",
        "runtime/native/rt_bench_native.c",
        "runtime/native/rt_bench_profile.c",
        "runtime/native/kova_obs_ring.c",
        "runtime/native/kova_obs_safepoint.c",
        "runtime/native/rt_tpc_affinity.c",
        "runtime/native/rt_sched_compensate.c",
    ]

    # Match the optional RT053 providers in KovaRuntimeTargets.cmake.
    for provider in (
        "run_budget", "resource", "resource_ledger", "task_sidecar", "reclaim",
        "sched_credit", "sched_fair", "completion_inbox", "completion",
        "completion_pool", "sched_precise", "latency",
    ):
        rel = f"runtime/native/rt_{provider}.c"
        if (repo_root / rel).is_file():
            sys_files.append(rel)

    provider_defs: list[str] = []
    for provider in ("mail", "idle", "tpc", "policy", "sysmon"):
        rel = f"runtime/native/rt_sched_{provider}.c"
        if (repo_root / rel).is_file():
            sys_files.append(rel)
            provider_defs.append(f"-DKOVA_SCHED_{provider.upper()}=1")

    blake3_extra_files = {
        "runtime/native/rt_blake3.c",
        "runtime/native/blake3/blake3.c",
        "runtime/native/blake3/blake3_dispatch.c",
        "runtime/native/blake3/blake3_portable.c",
        "runtime/native/blake3/blake3_neon.c",
    }

    sources: list[tuple[Path, list[str]]] = []
    for rel in core_files + sys_files:
        path = repo_root / rel
        if not path.is_file():
            continue
        extra: list[str] = []
        if rel == "runtime/native/rt_stackless_pal.c":
            extra.extend(layout_defs)
        if rel == "runtime/native/rt_sched_extensions.c":
            extra.extend(provider_defs)
        if rel in blake3_extra_files:
            extra.extend(blake3_defs)
            if abi == "arm64-v8a":
                extra.append("-DBLAKE3_USE_NEON=1")
        sources.append((path, extra))

    if abi == "arm64-v8a":
        neon_src = repo_root / "runtime/native/blake3/blake3_neon.c"
        if neon_src.is_file():
            sources.append((neon_src, [*blake3_defs, "-DBLAKE3_USE_NEON=1"]))
    elif abi == "x86_64":
        for asm_name in (
            "blake3_sse2_x86-64_unix.S",
            "blake3_sse41_x86-64_unix.S",
            "blake3_avx2_x86-64_unix.S",
            "blake3_avx512_x86-64_unix.S",
        ):
            asm_path = repo_root / "runtime/native/blake3" / asm_name
            if asm_path.is_file():
                sources.append((asm_path, []))

    arch_asm = repo_root / "runtime/arch/native.S"
    if arch_asm.is_file():
        sources.append((arch_asm, []))

    return sources


def _base_compile_flags(
    repo_root: Path, abi: str, api: int, is_asm: bool
) -> list[str]:
    triple_arch = str(ABI_SPECS[abi]["triple_arch"])
    target = f"{triple_arch}-linux-android{api}"
    flags = [
        f"--target={target}",
        "-fPIC",
        "-fvisibility=hidden",
        "-ffunction-sections",
        "-fdata-sections",
        f"-D__ANDROID_API__={api}",
    ]
    if abi == "arm64-v8a":
        flags.append("-mno-outline-atomics")
    if not is_asm:
        flags.extend(
            [
                "-O2",
                "-D_GNU_SOURCE",
                "-fexceptions",
                f"-I{repo_root / 'runtime' / 'abi' / 'include'}",
                f"-I{repo_root / 'runtime' / 'native'}",
            ]
        )
    return flags


def _compile_unit(
    clang: Path,
    repo_root: Path,
    abi: str,
    api: int,
    expected_machine: int,
    source: Path,
    extra_flags: list[str],
    obj_path: Path,
) -> Path:
    is_asm = source.suffix in (".S", ".s")
    cmd = [
        str(clang),
        *_base_compile_flags(repo_root, abi, api, is_asm),
        *extra_flags,
        "-c",
        str(source),
        "-o",
        str(obj_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(
            f"failed to compile {source} for {abi} (API {api}):\n{detail}"
        )
    verify_elf64_object(obj_path, expected_machine)
    return obj_path


def build_android_runtime(
    output_dir: str | os.PathLike[str] = "lib/android",
    ndk: str | None = None,
    abis: list[str] | None = None,
    api: int = ANDROID_DEFAULT_API,
    abi_apis: dict[str, int] | None = None,
    dry_run: bool = False,
    jobs: int | None = None,
    repo_root: Path | None = None,
) -> list[Path]:
    """Build ``lib/android/<abi>/libkova_rt_pic.a`` archives with NDK Clang."""
    _validate_api(api)
    root = repo_root if repo_root is not None else Path(__file__).resolve().parent.parent
    out_root = Path(output_dir)
    selected_abis = list(abis) if abis else list(ABI_SPECS.keys())
    resolved_apis: dict[str, int] = {}
    for abi in selected_abis:
        if abi not in ABI_SPECS:
            raise ValueError(f"unsupported Android ABI: {abi}")
        abi_api = abi_apis[abi] if abi_apis and abi in abi_apis else api
        _validate_api(abi_api)
        resolved_apis[abi] = abi_api
    for extra_abi, extra_api in (abi_apis or {}).items():
        if extra_abi not in ABI_SPECS:
            raise ValueError(f"unsupported Android ABI: {extra_abi}")
        _validate_api(extra_api)

    if dry_run:
        try:
            ndk_root = discover_ndk(ndk)
            clang = find_ndk_tool(ndk_root, "clang")
            llvm_ar = find_ndk_tool(ndk_root, "llvm-ar")
        except FileNotFoundError:
            ndk_root = Path(ndk or "<ANDROID_NDK>")
            prebuilt = ndk_root / "toolchains" / "llvm" / "prebuilt" / _host_prebuilt_tags()[0]
            clang = prebuilt / "bin" / _tool_filename("clang")
            llvm_ar = prebuilt / "bin" / _tool_filename("llvm-ar")
    else:
        ndk_root = discover_ndk(ndk)
        clang = find_ndk_tool(ndk_root, "clang")
        llvm_ar = find_ndk_tool(ndk_root, "llvm-ar")

    worker_count = jobs if jobs and jobs > 0 else min(os.cpu_count() or 4, 8)
    archives: list[Path] = []

    for abi in selected_abis:
        abi_api = resolved_apis[abi]
        expected_machine = int(ABI_SPECS[abi]["machine"])
        archive_path = out_root / abi / ANDROID_RUNTIME_ARCHIVE_NAME
        sources = _collect_runtime_sources(root, abi)
        if not sources:
            raise FileNotFoundError(f"no runtime sources found under {root / 'runtime'}")

        if dry_run:
            print(f"[dry-run] ABI={abi} API={abi_api} archive={archive_path}")
            print(f"[dry-run] clang={clang} llvm-ar={llvm_ar} units={len(sources)}")
            sample_src, sample_extra = sources[0]
            sample_cmd = [
                str(clang),
                *_base_compile_flags(root, abi, abi_api, sample_src.suffix in (".S", ".s")),
                *sample_extra,
                "-c",
                str(sample_src),
                "-o",
                f"<tmp>/{sample_src.stem}.o",
            ]
            print("[dry-run] sample:", " ".join(sample_cmd))
            print(f"[dry-run] archive: {llvm_ar} rcsD {archive_path} <objects...>")
            archives.append(archive_path)
            continue

        archive_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f"kova-android-{abi}-") as tmp_dir:
            tmp_path = Path(tmp_dir)
            obj_paths: list[Path] = []
            tasks: list[tuple[Path, list[str], Path]] = []
            for idx, (source, extra_flags) in enumerate(sources):
                obj_path = tmp_path / f"{idx:03d}_{source.stem}.o"
                obj_paths.append(obj_path)
                tasks.append((source, extra_flags, obj_path))

            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                futures = [
                    pool.submit(
                        _compile_unit,
                        clang,
                        root,
                        abi,
                        abi_api,
                        expected_machine,
                        source,
                        extra_flags,
                        obj_path,
                    )
                    for source, extra_flags, obj_path in tasks
                ]
                for future in as_completed(futures):
                    future.result()

            if archive_path.exists():
                archive_path.unlink()
            ar_cmd = [str(llvm_ar), "rcsD", str(archive_path), *(str(p) for p in obj_paths)]
            proc = subprocess.run(ar_cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip()
                raise RuntimeError(f"llvm-ar failed for {abi}:\n{detail}")

        archives.append(archive_path)

    return archives


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ndk", help="Explicit path to the Android NDK root")
    parser.add_argument(
        "--output-dir",
        default="lib/android",
        help="Output root for <abi>/libkova_rt_pic.a (default: lib/android)",
    )
    parser.add_argument(
        "--api",
        type=int,
        default=ANDROID_DEFAULT_API,
        help=f"Android API level (default: {ANDROID_DEFAULT_API}, min: {ANDROID_MIN_API})",
    )
    parser.add_argument(
        "--abi",
        action="append",
        dest="abis",
        help="Target ABI (arm64-v8a or x86_64); repeat for multiple",
    )
    parser.add_argument(
        "--target",
        action="append",
        dest="targets",
        help="Target triple alias (e.g. aarch64-linux-android24 or x86_64-linux-android)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned build commands without invoking Clang or llvm-ar",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=None,
        help="Number of parallel compile jobs",
    )
    args = parser.parse_args(argv)

    selected_abis: list[str] = []
    target_apis: dict[str, int] = {}
    for raw in args.abis or []:
        for part in raw.split(","):
            abi, _ = resolve_android_abi(part)
            if abi not in selected_abis:
                selected_abis.append(abi)
    for raw in args.targets or []:
        abi, triple_api = resolve_android_abi(raw)
        if triple_api is not None:
            _validate_api(triple_api)
            if abi in target_apis and target_apis[abi] != triple_api:
                raise ValueError(
                    f"conflicting Android API levels for {abi}: "
                    f"API {target_apis[abi]} vs API {triple_api}"
                )
            target_apis[abi] = triple_api
        if abi not in selected_abis:
            selected_abis.append(abi)

    build_android_runtime(
        output_dir=args.output_dir,
        ndk=args.ndk,
        abis=selected_abis or None,
        api=args.api,
        abi_apis=target_apis or None,
        dry_run=args.dry_run,
        jobs=args.jobs,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
