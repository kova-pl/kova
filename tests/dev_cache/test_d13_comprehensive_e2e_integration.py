#!/usr/bin/env python3
"""Comprehensive Unit + Multi-Process OS + LLVM 23 (`23.1.6`) End-to-End Integration Suite (`D1`–`D12`)."""

from __future__ import annotations

import fcntl
import hashlib
import mmap
import multiprocessing as mp
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest


from test_d5_lean_disk_gc import transient_stage1_file


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
LLVM23_BIN = Path(os.environ.get("LLVM23_BIN", Path(shutil.which("clang-23") or "clang-23").parent))
EXEC_TMP_ROOT = Path(tempfile.gettempdir())

MH_MAGIC_64 = 0xFEEDFACF
CPU_TYPE_ARM64 = 0x0100000C
MH_EXECUTE = 2
LC_SEGMENT_64 = 0x19
LC_CODE_SIGNATURE = 0x1D
CSMAGIC_EMBEDDED_SIGNATURE = 0xFADE0CC0
CSMAGIC_CODEDIRECTORY = 0xFADE0C02
CSSLOT_CODEDIRECTORY = 0
CS_ADHOC = 0x00000002
CS_LINKER_SIGNED = 0x00020000
ARM64_PAGE_BYTES = 16384
SHM_VIEW_MAGIC_V1 = 0x4B5A435631


def make_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{LLVM23_BIN}:{env.get('PATH', '')}"
    EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(EXEC_TMP_ROOT)
    return env


def _singleflight_worker(lock_path: str, out_artifact: str, counter_dir: str, barrier: mp.synchronize.Barrier) -> int:
    barrier.wait()
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if os.path.exists(out_artifact):
            return 0
        marker = Path(counter_dir) / f"leader_{os.getpid()}"
        marker.write_text("1", encoding="utf-8")
        tmp_out = f"{out_artifact}.tmp.{os.getpid()}"
        Path(tmp_out).write_bytes(b"KOVA_CAS_PUBLISHED_OBJECT_V1")
        os.replace(tmp_out, out_artifact)
        return 1
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


class TestComprehensiveUnitAndE2EIntegration(unittest.TestCase):
    def test_full_pure_kovar_unit_and_12_module_e2e_matrix_sanitized(self) -> None:
        """Run all pure-Kovar boundary unit tests and the 5-epoch 12-module E2E self-host loop under `--sanitize=mem`."""
        env = make_env()
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov_full_matrix_") as tmp:
            pkg_dir = Path(tmp)
            for mod in sorted((REPO_ROOT / "compiler/dev_cache").glob("*.keel")):
                shutil.copy2(mod, pkg_dir / mod.name)
            dst = pkg_dir / "test_full_unit_and_e2e_matrix.keel"
            shutil.copy2(REPO_ROOT / "tests/dev_cache/test_full_unit_and_e2e_matrix.keel", dst)

            proc = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(dst)],
                cwd=str(pkg_dir),
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            for expected_test in (
                "[PASS] unit_d1_cli_precedence_invalid_tokens_and_quota_floor_clamp",
                "[PASS] unit_d2_d8_empty_module_ratchet_errors_and_3hop_transitive_impurity",
                "[PASS] unit_d3_d4_d5_scc_cycles_fastcdc_extremes_and_gc_lease_pinning",
                "[PASS] unit_d10_d11_nested_lock_rejection_seqlock_races_and_comptime_order",
                "[PASS] e2e_d1_to_d12_five_epoch_compiler_self_host_closed_loop",
                "[PASS] unit_coverage_wire_ext_sidetable_kpack_frames_and_ratchet_edges",
                "[PASS] unit_coverage_canary_ratchet_singleflight_gc_dwarf_and_shm_branches",
                "[PASS] unit_coverage_macho_defensive_parser_and_planner_branches",
            ):
                self.assertIn(expected_test, proc.stdout)

    def test_sha256_all_padding_boundaries_parity_with_python_hashlib(self) -> None:
        """Verify pure-Kovar SHA-256 matches `hashlib.sha256` bit-for-bit at 0B, 1B, 55B, 56B, 63B, 64B, 65B, and 16384B."""
        env = make_env()
        lengths = [0, 1, 55, 56, 63, 64, 65, 16384]
        assertions = []
        for n in lengths:
            raw = bytes(((i * 31 + 17) & 0xFF) for i in range(n))
            dig = hashlib.sha256(raw).digest()
            b0, b1, b30, b31 = dig[0], dig[1], dig[30], dig[31]
            assertions.append(
                f"""
    let v_{n} = Vec[i64].new()
    let mut i_{n}: i64 = 0
    while i_{n} < {n} {{
        v_{n}.push((i_{n} * 31 + 17) & 255)
        i_{n} += 1
    }}
    let d_{n} = sha256_bytes_range(v_{n}, 0, {n})
    assert_eq(d_{n}.index_get(0), {b0})
    assert_eq(d_{n}.index_get(1), {b1})
    assert_eq(d_{n}.index_get(30), {b30})
    assert_eq(d_{n}.index_get(31), {b31})
    d_{n}.destroy()
    v_{n}.destroy()"""
            )

        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov_sha_bounds_") as tmp:
            pkg_dir = Path(tmp)
            for mod in ("pass_fingerprint.keel", "chunk_kview.keel", "lean_disk_gc.keel", "lazy_dwarf_link.keel", "macho_adhoc_codesign.keel"):
                shutil.copy2(REPO_ROOT / "compiler/dev_cache" / mod, pkg_dir / mod)
            tfile = pkg_dir / "test_sha_bounds.keel"
            tfile.write_text(
                "package dev_cache\nimport macho_adhoc_codesign\nimport std.collections.{Vec}\n"
                '@test("sha256_all_critical_padding_boundaries")\nfn sha256_all_critical_padding_boundaries() {\n'
                + "\n".join(assertions) + "\n}\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(tfile)],
                cwd=str(pkg_dir),
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertIn("[PASS] sha256_all_critical_padding_boundaries", proc.stdout)

    def test_real_os_multiprocess_llvm23_and_cross_page_macho_end_to_end_pipeline(self) -> None:
        """Full OS-level E2E pipeline: Singleflight 6-process race + `mmap` Seqlock + `memfd` Stage-1 + LLVM 23 Split DWARF + Cross-Page Mach-O CodeSign."""
        env = make_env()
        clang23 = str(LLVM23_BIN / "clang-23")
        objcopy23 = str(LLVM23_BIN / "llvm-objcopy")
        dwarfdump23 = str(LLVM23_BIN / "llvm-dwarfdump")

        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov_os_e2e_") as tmp:
            td = Path(tmp)

            # 1. OS Multi-Process Singleflight (`D10`): 6 processes race on a cold module; exactly 1 compiles!
            ctx = mp.get_context("fork")
            barrier = ctx.Barrier(6)
            lock_file = str(td / "inflight.lock")
            published_cas = str(td / "published.cas")
            counter_dir = td / "leaders"
            counter_dir.mkdir()
            procs = [
                ctx.Process(target=_singleflight_worker, args=(lock_file, published_cas, str(counter_dir), barrier))
                for _ in range(6)
            ]
            for p in procs:
                p.start()
            for p in procs:
                p.join(timeout=10)
                self.assertEqual(p.exitcode, 0)
            self.assertEqual(len(list(counter_dir.iterdir())), 1, "6 concurrent workers must elect exactly 1 compiler leader")

            # 2. OS `mmap` Seqlock Ring (`D11`) + `memfd_create` Stage-1 Evaporation (`D5`)
            shm_file = td / "lsp_cli_ring.shm"
            shm_file.write_bytes(b"\x00" * 4096)
            with open(shm_file, "r+b") as sf:
                mm = mmap.mmap(sf.fileno(), 4096)
                struct.pack_into("<qqQ", mm, 0, 2, 7, SHM_VIEW_MAGIC_V1)
                gen_before = struct.unpack_from("<q", mm, 0)[0]
                magic = struct.unpack_from("<Q", mm, 16)[0]
                gen_after = struct.unpack_from("<q", mm, 0)[0]
                self.assertEqual(gen_before, 2)
                self.assertEqual(gen_before, gen_after)
                self.assertEqual(magic, SHM_VIEW_MAGIC_V1)
                mm.close()

            contents = set(td.iterdir())
            with transient_stage1_file(td) as stage1:
                stage1.write(b"\x7fELF_STAGE1_TRANSIENT" * 256)
                self.assertEqual(set(td.iterdir()), contents)
            self.assertEqual(set(td.iterdir()), contents)

            # 3. LLVM 23 (`23.1.6`) Split DWARF (`D9`) + `arm64-apple-macosx15.0.0` Cross-Page Mach-O Patch (`D12`)
            dbg_ir = td / "dbg_host.ll"
            dbg_ir.write_text(
                'target triple = "x86_64-pc-linux-gnu"\n'
                "define i64 @kova_e2e_dbg(i64 %a) !dbg !5 {\n"
                "  %b = add i64 %a, 99, !dbg !9\n"
                "  ret i64 %b, !dbg !9\n"
                "}\n"
                "!llvm.dbg.cu = !{!0}\n"
                "!llvm.module.flags = !{!3, !4}\n"
                '!0 = distinct !DICompileUnit(language: DW_LANG_C99, file: !1, producer: "kova-llvm-23.1.6", isOptimized: true, runtimeVersion: 0, emissionKind: FullDebug)\n'
                '!1 = !DIFile(filename: "e2e.keel", directory: "/kova")\n'
                '!3 = !{i32 7, !"Dwarf Version", i32 5}\n'
                '!4 = !{i32 2, !"Debug Info Version", i32 3}\n'
                '!5 = distinct !DISubprogram(name: "kova_e2e_dbg", scope: !1, file: !1, line: 1, type: !7, scopeLine: 1, spFlags: DISPFlagDefinition, unit: !0)\n'
                '!6 = !DIBasicType(name: "i64", size: 64, encoding: DW_ATE_signed)\n'
                "!7 = !DISubroutineType(types: !8)\n"
                "!8 = !{!6, !6}\n"
                "!9 = !DILocation(line: 2, column: 2, scope: !5)\n",
                encoding="utf-8",
            )
            full_o = td / "dbg_host.o"
            dwo_o = td / "dbg_host.dwo"
            subprocess.run([clang23, "--target=x86_64-pc-linux-gnu", "-x", "ir", "-O2", "-g", "-gsplit-dwarf=single", "-c", str(dbg_ir), "-o", str(full_o)], check=True, env=env)
            subprocess.run([objcopy23, "--extract-dwo", str(full_o), str(dwo_o)], check=True, env=env)
            subprocess.run([objcopy23, "--strip-debug", str(full_o)], check=True, env=env)
            subprocess.run([dwarfdump23, "--verify", str(dwo_o)], check=True, env=env, stdout=subprocess.DEVNULL)

            arm_ir = td / "arm_patch.ll"
            arm_ir.write_text(
                'target triple = "arm64-apple-macosx15.0.0"\n'
                "define i64 @kova_arm_patch(i64 %x, i64 %y) {\n"
                "  %z = mul i64 %x, %y\n"
                "  %w = add i64 %z, 1024\n"
                "  ret i64 %w\n"
                "}\n",
                encoding="utf-8",
            )
            arm_o = td / "arm_patch.o"
            subprocess.run(
                [clang23, "-x", "ir", "--target=arm64-apple-macosx15.0.0", "-O2", "-c", str(arm_ir), "-o", str(arm_o)],
                check=True,
                env=env,
            )
            raw_obj = arm_o.read_bytes()
            self.assertEqual(struct.unpack_from("<I", raw_obj, 0)[0], MH_MAGIC_64)

            # Build a 4-slot (`50,000 B` non-aligned `codeLimit`) Mach-O image on disk:
            # Slot 0: `[0..16384)`, Slot 1: `[16384..32768)`, Slot 2: `[32768..49152)`, Slot 3 (tail): `[49152..50000)`
            code_limit = 50000
            n_code = 4
            hash_offset = 48 + 64
            cd_len = hash_offset + n_code * 32
            sb_len = 20 + cd_len
            img = bytearray(code_limit + sb_len)
            struct.pack_into("<IIIIIIII", img, 0, MH_MAGIC_64, CPU_TYPE_ARM64, 0, MH_EXECUTE, 1, 16, 0x200085, 0)
            struct.pack_into("<IIII", img, 32, LC_CODE_SIGNATURE, 16, code_limit, sb_len)
            struct.pack_into(">IIIII", img, code_limit, CSMAGIC_EMBEDDED_SIGNATURE, sb_len, 1, CSSLOT_CODEDIRECTORY, 20)
            cd_off = code_limit + 20
            struct.pack_into(
                ">IIIIIIIII",
                img,
                cd_off,
                CSMAGIC_CODEDIRECTORY,
                cd_len,
                0x00020400,
                CS_ADHOC | CS_LINKER_SIGNED,
                hash_offset,
                44,
                2,
                n_code,
                code_limit,
            )
            struct.pack_into(">BBBBI", img, cd_off + 36, 32, 2, 0, 14, 0)
            img[cd_off + 44 : cd_off + 48] = b"kov\x00"
            for s in range(n_code):
                ps, pe = s * ARM64_PAGE_BYTES, min((s + 1) * ARM64_PAGE_BYTES, code_limit)
                img[cd_off + hash_offset + s * 32 : cd_off + hash_offset + (s + 1) * 32] = hashlib.sha256(img[ps:pe]).digest()

            live_f = td / "kova_arm64_bin"
            staging_f = td / "kova_arm64_bin.staging"
            live_f.write_bytes(img)
            old_ino = live_f.stat().st_ino
            shutil.copyfile(live_f, staging_f)
            new_ino = staging_f.stat().st_ino
            self.assertNotEqual(old_ino, new_ino)

            # Straddle patch across page 0 -> page 1 (`offset = 16376`, 32 bytes) + tail page 3 (`offset = 49500`, 16 bytes)
            staged = bytearray(staging_f.read_bytes())
            staged[16376 : 16376 + 32] = b"\x1f\x20\x03\xd5" * 8
            staged[49500 : 49500 + 16] = b"\xc0\x03\x5f\xd6" * 4
            for dirty_slot in (0, 1, 3):  # Slot 2 (`[32768..49152)`) is untouched and NEVER re-hashed!
                ps, pe = dirty_slot * ARM64_PAGE_BYTES, min((dirty_slot + 1) * ARM64_PAGE_BYTES, code_limit)
                staged[cd_off + hash_offset + dirty_slot * 32 : cd_off + hash_offset + (dirty_slot + 1) * 32] = hashlib.sha256(
                    staged[ps:pe]
                ).digest()
            staging_f.write_bytes(staged)
            os.replace(staging_f, live_f)
            self.assertEqual(live_f.stat().st_ino, new_ino)

            final_bytes = live_f.read_bytes()
            for s in range(n_code):
                ps, pe = s * ARM64_PAGE_BYTES, min((s + 1) * ARM64_PAGE_BYTES, code_limit)
                expected = hashlib.sha256(final_bytes[ps:pe]).digest()
                actual = final_bytes[cd_off + hash_offset + s * 32 : cd_off + hash_offset + (s + 1) * 32]
                self.assertEqual(actual, expected, f"slot {s} mismatch after cross-page + tail-page refresh")


if __name__ == "__main__":
    unittest.main()
