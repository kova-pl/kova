#!/usr/bin/env python3
"""Unit and cross-emit smoke tests for Android Bionic runtime tooling."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_android_runtime as bar  # noqa: E402

PREVIEW_KOVA = Path("/private/tmp/wt-kova-052/052-preview/build-052-preview/kova")


def _host_tag_for_test() -> str:
    if sys.platform == "darwin":
        return "darwin-arm64"
    if sys.platform.startswith("win"):
        return "windows-x86_64"
    return "linux-x86_64"


def _make_fake_ndk(
    root: Path,
    host_tag: str | None = None,
    *,
    include_clang: bool = True,
    include_ar: bool = True,
    include_readelf: bool = True,
    include_sysroot: bool = True,
) -> Path:
    tag = host_tag or _host_tag_for_test()
    prebuilt = root / "toolchains" / "llvm" / "prebuilt" / tag
    bin_dir = prebuilt / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe_suffix = ".exe" if sys.platform.startswith("win") else ""
    if include_clang:
        (bin_dir / f"clang{exe_suffix}").write_text("#!/bin/sh\n", encoding="utf-8")
    if include_ar:
        (bin_dir / f"llvm-ar{exe_suffix}").write_text("#!/bin/sh\n", encoding="utf-8")
    if include_readelf:
        (bin_dir / f"llvm-readelf{exe_suffix}").write_text("#!/bin/sh\n", encoding="utf-8")
    if include_sysroot:
        (prebuilt / "sysroot" / "usr" / "include").mkdir(parents=True, exist_ok=True)
        (prebuilt / "sysroot" / "usr" / "lib").mkdir(parents=True, exist_ok=True)
    return root


def _build_elf64(
    *,
    e_type: int,
    e_machine: int,
    magic: bytes = b"\x7fELF",
    ei_class: int = bar.ELFCLASS64,
    ei_data: int = bar.ELFDATA2LSB,
    loads: list[tuple[int, int, int]] | None = None,
    load_segments: list[tuple[int, int, int, int, int]] | None = None,
    dynamic_entries: list[tuple[int, int]] | None = None,
    pad_to_segments: bool = True,
) -> bytes:
    """Construct a minimal synthetic ELF64 image for validator tests."""
    e_ident = bytearray(16)
    e_ident[: len(magic)] = magic
    e_ident[4] = ei_class
    e_ident[5] = ei_data
    e_ident[6] = 1  # EV_CURRENT

    phdrs: list[tuple[int, int, int, int, int, int, int, int]] = []
    extra = bytearray()
    max_file_end = 0

    raw_loads = load_segments if load_segments is not None else [
        (p_offset, p_vaddr, 0x100, 0x100, p_align)
        for p_offset, p_vaddr, p_align in (loads or [])
    ]
    for p_offset, p_vaddr, p_filesz, p_memsz, p_align in raw_loads:
        phdrs.append((bar.PT_LOAD, 0x5, p_offset, p_vaddr, p_vaddr, p_filesz, p_memsz, p_align))
        if pad_to_segments:
            max_file_end = max(max_file_end, p_offset + p_filesz)

    ph_count = len(phdrs) + (1 if dynamic_entries is not None else 0)
    e_phoff = bar.ELF64_EHDR.size if ph_count > 0 else 0
    dyn_offset = e_phoff + ph_count * bar.ELF64_PHDR.size

    if dynamic_entries is not None:
        dyn_bytes = bytearray()
        for d_tag, d_val in dynamic_entries:
            dyn_bytes.extend(bar.ELF64_DYN.pack(d_tag, d_val))
        phdrs.append(
            (bar.PT_DYNAMIC, 0x6, dyn_offset, dyn_offset, dyn_offset, len(dyn_bytes), len(dyn_bytes), 8)
        )
        extra.extend(dyn_bytes)

    ehdr = bar.ELF64_EHDR.pack(
        bytes(e_ident),
        e_type,
        e_machine,
        1,  # EV_CURRENT
        0,  # e_entry
        e_phoff,
        0,  # e_shoff
        0,  # e_flags
        bar.ELF64_EHDR.size,
        bar.ELF64_PHDR.size if ph_count > 0 else 0,
        ph_count,
        0,  # e_shentsize
        0,  # e_shnum
        0,  # e_shstrndx
    )
    out = bytearray(ehdr)
    for ph in phdrs:
        out.extend(bar.ELF64_PHDR.pack(*ph))
    out.extend(extra)
    if pad_to_segments and max_file_end > len(out):
        out.extend(b"\x00" * (max_file_end - len(out)))
    return bytes(out)


class TestDiscoverNdk(unittest.TestCase):
    def test_precedence_explicit_over_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            explicit = _make_fake_ndk(base / "explicit")
            env_home = _make_fake_ndk(base / "ndk_home")
            env_root = _make_fake_ndk(base / "ndk_root")
            sdk_root = base / "sdk_root"
            _make_fake_ndk(sdk_root / "ndk" / "29.0.1")
            android_home = base / "android_home"
            _make_fake_ndk(android_home / "ndk" / "30.0.1")

            with mock.patch.dict(
                os.environ,
                {
                    "ANDROID_NDK_HOME": str(env_home),
                    "ANDROID_NDK_ROOT": str(env_root),
                    "ANDROID_SDK_ROOT": str(sdk_root),
                    "ANDROID_HOME": str(android_home),
                },
                clear=True,
            ):
                self.assertEqual(bar.discover_ndk(str(explicit)), explicit)

    def test_precedence_ndk_home_over_ndk_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env_home = _make_fake_ndk(base / "ndk_home")
            env_root = _make_fake_ndk(base / "ndk_root")
            with mock.patch.dict(
                os.environ,
                {"ANDROID_NDK_HOME": str(env_home), "ANDROID_NDK_ROOT": str(env_root)},
                clear=True,
            ):
                self.assertEqual(bar.discover_ndk(), env_home)

    def test_precedence_ndk_root_over_sdk_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env_root = _make_fake_ndk(base / "ndk_root")
            sdk_root = base / "sdk_root"
            _make_fake_ndk(sdk_root / "ndk" / "28.2.13676358")
            with mock.patch.dict(
                os.environ,
                {"ANDROID_NDK_ROOT": str(env_root), "ANDROID_SDK_ROOT": str(sdk_root)},
                clear=True,
            ):
                self.assertEqual(bar.discover_ndk(), env_root)

    def test_sdk_root_picks_highest_semver_and_skips_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sdk_root = base / "sdk_root"
            _make_fake_ndk(sdk_root / "ndk" / "27.2.999")
            highest_valid = _make_fake_ndk(sdk_root / "ndk" / "27.10.1")
            # Missing clang
            _make_fake_ndk(sdk_root / "ndk" / "99.0.0", include_clang=False)
            # Has clang, missing llvm-ar
            _make_fake_ndk(sdk_root / "ndk" / "98.0.0", include_ar=False)
            # Has tools, missing sysroot
            _make_fake_ndk(sdk_root / "ndk" / "97.0.0", include_sysroot=False)
            # Has clang + llvm-ar + sysroot, missing llvm-readelf
            _make_fake_ndk(sdk_root / "ndk" / "96.0.0", include_readelf=False)
            android_home = base / "android_home"
            _make_fake_ndk(android_home / "ndk" / "40.0.0")

            with mock.patch.dict(
                os.environ,
                {"ANDROID_SDK_ROOT": str(sdk_root), "ANDROID_HOME": str(android_home)},
                clear=True,
            ):
                self.assertEqual(bar.discover_ndk(), highest_valid)

    def test_android_home_fallback_and_semver_sort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            android_home = base / "android_home"
            _make_fake_ndk(android_home / "ndk" / "27.2.12479018")
            newest = _make_fake_ndk(android_home / "ndk" / "28.2.13676358")
            with mock.patch.dict(os.environ, {"ANDROID_HOME": str(android_home)}, clear=True):
                with mock.patch.object(Path, "home", return_value=base / "empty_home"):
                    self.assertEqual(bar.discover_ndk(), newest)

    def test_standard_host_roots_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            expected_mac = _make_fake_ndk(fake_home / "Library" / "Android" / "sdk" / "ndk" / "27.2.1")
            with mock.patch.dict(os.environ, {}, clear=True):
                with mock.patch.object(Path, "home", return_value=fake_home):
                    self.assertEqual(bar.discover_ndk(), expected_mac)

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            expected_linux = _make_fake_ndk(fake_home / "Android" / "Sdk" / "ndk" / "28.0.0")
            with mock.patch.dict(os.environ, {}, clear=True):
                with mock.patch.object(Path, "home", return_value=fake_home):
                    self.assertEqual(bar.discover_ndk(), expected_linux)

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            local_app_data = Path(tmp) / "local_app_data"
            expected_win = _make_fake_ndk(local_app_data / "Android" / "Sdk" / "ndk" / "28.1.0")
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(local_app_data)}, clear=True):
                with mock.patch.object(Path, "home", return_value=fake_home):
                    self.assertEqual(bar.discover_ndk(), expected_win)

    def test_invalid_or_missing_ndk_raises_file_not_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_ndk = _make_fake_ndk(Path(tmp) / "broken", include_clang=False)
            with self.assertRaises(FileNotFoundError) as ctx:
                bar.discover_ndk(str(empty_ndk))
            self.assertIn("clang", str(ctx.exception))

            with mock.patch.dict(os.environ, {}, clear=True):
                with mock.patch.object(Path, "home", return_value=Path(tmp) / "no_sdk"):
                    with self.assertRaises(FileNotFoundError) as ctx2:
                        bar.discover_ndk()
                    self.assertIn("ANDROID_NDK_HOME", str(ctx2.exception))


class TestElfValidators(unittest.TestCase):
    def _write(self, tmp: str, name: str, data: bytes) -> Path:
        path = Path(tmp) / name
        path.write_bytes(data)
        return path

    def test_verify_elf64_object_valid_and_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            arm_obj = self._write(
                tmp, "arm.o", _build_elf64(e_type=bar.ET_REL, e_machine=bar.EM_AARCH64)
            )
            x64_obj = self._write(
                tmp, "x64.o", _build_elf64(e_type=bar.ET_REL, e_machine=bar.EM_X86_64)
            )
            bar.verify_elf64_object(arm_obj, bar.EM_AARCH64)
            bar.verify_elf64_object(x64_obj, bar.EM_X86_64)

            with self.assertRaises(bar.ElfValidationError):
                bar.verify_elf64_object(arm_obj, bar.EM_X86_64)

            bad_magic = self._write(
                tmp, "bad_magic.o", _build_elf64(e_type=bar.ET_REL, e_machine=bar.EM_AARCH64, magic=b"NOPE")
            )
            with self.assertRaises(bar.ElfValidationError):
                bar.verify_elf64_object(bad_magic, bar.EM_AARCH64)

            elf32 = self._write(
                tmp, "elf32.o", _build_elf64(e_type=bar.ET_REL, e_machine=bar.EM_AARCH64, ei_class=1)
            )
            with self.assertRaises(bar.ElfValidationError):
                bar.verify_elf64_object(elf32, bar.EM_AARCH64)

            big_endian = self._write(
                tmp, "be.o", _build_elf64(e_type=bar.ET_REL, e_machine=bar.EM_AARCH64, ei_data=2)
            )
            with self.assertRaises(bar.ElfValidationError):
                bar.verify_elf64_object(big_endian, bar.EM_AARCH64)

            shared = self._write(
                tmp, "dyn.so", _build_elf64(e_type=bar.ET_DYN, e_machine=bar.EM_AARCH64)
            )
            with self.assertRaises(bar.ElfValidationError):
                bar.verify_elf64_object(shared, bar.EM_AARCH64)

            trunc = self._write(tmp, "trunc.o", b"\x7fELF")
            with self.assertRaises(bar.ElfValidationError):
                bar.verify_elf64_object(trunc, bar.EM_AARCH64)

    def test_verify_android_so_16kb_alignment_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            so = self._write(
                tmp,
                "valid.so",
                _build_elf64(
                    e_type=bar.ET_DYN,
                    e_machine=bar.EM_AARCH64,
                    loads=[
                        (0x0, 0x0, 0x4000),
                        (0x4120, 0x8120, 0x4000),
                        (0x10000, 0x20000, 0x10000),
                    ],
                    dynamic_entries=[(bar.DT_FLAGS, 0x8), (bar.DT_NULL, 0)],
                ),
            )
            bar.verify_android_so_16kb_alignment(so, bar.EM_AARCH64)

    def test_verify_android_so_rejects_4kb_alignment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            so = self._write(
                tmp,
                "align4k.so",
                _build_elf64(
                    e_type=bar.ET_DYN,
                    e_machine=bar.EM_AARCH64,
                    loads=[(0x0, 0x0, 0x4000), (0x1000, 0x1000, 0x1000)],
                ),
            )
            with self.assertRaises(bar.ElfValidationError) as ctx:
                bar.verify_android_so_16kb_alignment(so, bar.EM_AARCH64)
            self.assertIn("p_align", str(ctx.exception))

    def test_verify_android_so_rejects_misaligned_offset_vaddr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            so = self._write(
                tmp,
                "misaligned.so",
                _build_elf64(
                    e_type=bar.ET_DYN,
                    e_machine=bar.EM_X86_64,
                    loads=[(0x1000, 0x2000, 0x4000)],
                ),
            )
            with self.assertRaises(bar.ElfValidationError) as ctx:
                bar.verify_android_so_16kb_alignment(so, bar.EM_X86_64)
            self.assertIn("16384", str(ctx.exception))

    def test_verify_android_so_rejects_truncated_and_invalid_memsz_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            truncated = self._write(
                tmp,
                "truncated.so",
                _build_elf64(
                    e_type=bar.ET_DYN,
                    e_machine=bar.EM_AARCH64,
                    load_segments=[(0x0, 0x0, 0x1000, 0x1000, 0x4000)],
                    pad_to_segments=False,
                ),
            )
            with self.assertRaises(bar.ElfValidationError) as ctx:
                bar.verify_android_so_16kb_alignment(truncated, bar.EM_AARCH64)
            self.assertIn("truncated", str(ctx.exception))

            bad_memsz = self._write(
                tmp,
                "bad_memsz.so",
                _build_elf64(
                    e_type=bar.ET_DYN,
                    e_machine=bar.EM_AARCH64,
                    load_segments=[(0x0, 0x0, 0x2000, 0x1000, 0x4000)],
                    pad_to_segments=True,
                ),
            )
            with self.assertRaises(bar.ElfValidationError) as ctx2:
                bar.verify_android_so_16kb_alignment(bad_memsz, bar.EM_AARCH64)
            self.assertIn("p_memsz", str(ctx2.exception))

    def test_verify_android_so_rejects_dt_textrel_and_df_textrel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            so_dt = self._write(
                tmp,
                "dt_textrel.so",
                _build_elf64(
                    e_type=bar.ET_DYN,
                    e_machine=bar.EM_AARCH64,
                    loads=[(0x0, 0x0, 0x4000)],
                    dynamic_entries=[(bar.DT_TEXTREL, 0), (bar.DT_NULL, 0)],
                ),
            )
            with self.assertRaises(bar.ElfValidationError) as ctx:
                bar.verify_android_so_16kb_alignment(so_dt, bar.EM_AARCH64)
            self.assertIn("DT_TEXTREL", str(ctx.exception))

            so_df = self._write(
                tmp,
                "df_textrel.so",
                _build_elf64(
                    e_type=bar.ET_DYN,
                    e_machine=bar.EM_AARCH64,
                    loads=[(0x0, 0x0, 0x4000)],
                    dynamic_entries=[(bar.DT_FLAGS, bar.DF_TEXTREL), (bar.DT_NULL, 0)],
                ),
            )
            with self.assertRaises(bar.ElfValidationError) as ctx2:
                bar.verify_android_so_16kb_alignment(so_df, bar.EM_AARCH64)
            self.assertIn("DF_TEXTREL", str(ctx2.exception))


class TestCliAndCrossEmit(unittest.TestCase):
    def test_dry_run_cli_and_validation(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = bar.main(["--dry-run", "--target=aarch64-linux-android24", "--abi=x86_64"])
        self.assertEqual(rc, 0)
        output = buf.getvalue()
        self.assertIn("arm64-v8a", output)
        self.assertIn("x86_64", output)
        self.assertIn("-fPIC", output)
        self.assertIn("-fvisibility=hidden", output)
        self.assertIn("-D__ANDROID_API__=24", output)

        with self.assertRaises(ValueError):
            bar.build_android_runtime(api=19, dry_run=True)

        with self.assertRaises(ValueError):
            bar.resolve_android_abi("mips-linux-android24")

    def test_dry_run_preserves_per_abi_api_and_rejects_conflicts(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = bar.main(
                [
                    "--dry-run",
                    "--target=aarch64-linux-android21",
                    "--target=x86_64-linux-android24",
                ]
            )
        self.assertEqual(rc, 0)
        output = buf.getvalue()
        self.assertIn("ABI=arm64-v8a API=21", output)
        self.assertIn("--target=aarch64-linux-android21", output)
        self.assertIn("-D__ANDROID_API__=21", output)
        self.assertIn("ABI=x86_64 API=24", output)
        self.assertIn("--target=x86_64-linux-android24", output)
        self.assertIn("-D__ANDROID_API__=24", output)

        with self.assertRaises(ValueError) as ctx_low:
            bar.main(
                [
                    "--dry-run",
                    "--target=aarch64-linux-android19",
                    "--target=x86_64-linux-android24",
                ]
            )
        self.assertIn("19", str(ctx_low.exception))

        with self.assertRaises(ValueError) as ctx_conflict:
            bar.main(
                [
                    "--dry-run",
                    "--target=aarch64-linux-android21",
                    "--target=aarch64-linux-android28",
                ]
            )
        self.assertIn("conflicting", str(ctx_conflict.exception))

    def test_compiler_cli_and_shared_link_wiring(self) -> None:
        driver_cli = (REPO_ROOT / "compiler" / "driver_cli.kova").read_text(encoding="utf-8")
        driver_android = (REPO_ROOT / "compiler" / "driver_android.kova").read_text(encoding="utf-8")
        qbuild = (REPO_ROOT / "compiler" / "kova_query_build.kova").read_text(encoding="utf-8")
        lower_link = (REPO_ROOT / "compiler" / "llvm_lower_link.kova").read_text(encoding="utf-8")

        self.assertIn('"--ndk"', driver_cli)
        self.assertIn('--ndk requires an Android target', driver_cli)
        self.assertIn("pub fn android_api_from_triple(", driver_android)
        self.assertIn("pub fn android_shared_link_plan_for_target(", driver_android)
        self.assertIn("qbuild_link_android_shared", qbuild)
        self.assertIn("android_shared_link_plan_for_target", qbuild)
        self.assertIn("driver_option(plan, \"--ndk\")", qbuild)
        self.assertIn('contains(target.triple, "-linux-android")', lower_link)
        self.assertIn("android_shared_link_plan", lower_link)

    def test_cross_emit_smoke_with_preview_compiler(self) -> None:
        if not PREVIEW_KOVA.is_file():
            self.skipTest(f"preview compiler not present: {PREVIEW_KOVA}")

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "smoke.kova"
            src.write_text("pub fn kova_add(a: i64, b: i64) -> i64 { return a + b }\n", encoding="utf-8")

            for triple, machine in (
                ("aarch64-linux-android24", bar.EM_AARCH64),
                ("x86_64-linux-android24", bar.EM_X86_64),
            ):
                out = Path(tmp) / f"{triple}.o"
                proc = subprocess.run(
                    [
                        str(PREVIEW_KOVA),
                        "build",
                        str(src),
                        "--emit-obj",
                        "--export-only",
                        "--shared",
                        f"--target={triple}",
                        "-o",
                        str(out),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    combined = proc.stdout + proc.stderr
                    if "No available targets" in combined or "unknown target" in combined.lower():
                        self.skipTest(f"preview compiler lacks target {triple}: {combined.strip()}")
                    self.fail(f"cross-emit failed for {triple}:\n{combined}")
                self.assertTrue(out.is_file(), f"missing emitted object: {out}")
                bar.verify_elf64_object(out, machine)


if __name__ == "__main__":
    unittest.main()
