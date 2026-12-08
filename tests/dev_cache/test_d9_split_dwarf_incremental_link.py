#!/usr/bin/env python3
"""D9 (KOV-923): Real LLVM 23 Split DWARF (`llvm-objcopy-23` / `llvm-dwarfdump-23`) & Hot-Patch Link Verification."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
LLVM23_BIN = Path(os.environ.get("LLVM23_BIN", Path(shutil.which("clang-23") or "clang-23").parent))
EXEC_TMP_ROOT = Path(tempfile.gettempdir())

D9_DEPS = [
    "pass_fingerprint.keel",
    "chunk_kview.keel",
    "lean_disk_gc.keel",
    "lazy_dwarf_link.keel",
]


def make_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{LLVM23_BIN}:{env.get('PATH', '')}"
    EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(EXEC_TMP_ROOT)
    return env


def make_debug_llvm23_ir(base_line: int) -> str:
    # Generates real LLVM 23 IR with rich DWARF v5 type/line metadata (matching Kovar Sema/MIR types)
    types_md = []
    vars_ir = []
    for idx in range(80):
        md_id = 10 + idx
        types_md.append(
            f'!{md_id} = !DIDerivedType(tag: DW_TAG_typedef, name: "KovaStage1CanonicalStructType_{idx:03d}", '
            f'file: !1, line: {base_line + idx}, baseType: !6)'
        )
        loc_id = 100 + idx
        types_md.append(f"!{loc_id} = !DILocation(line: {base_line + idx}, column: 4, scope: !5)")
        vars_ir.append(f"  %t{idx} = add i64 %x, {idx}, !dbg !{loc_id}")

    sum_chain = "  %acc0 = add i64 %t0, %t1, !dbg !100"
    extra_adds = [f"  %acc{k} = add i64 %acc{k - 1}, %t{k + 1}, !dbg !{100 + k}" for k in range(1, 79)]
    return "\n".join(
        [
            'target triple = "x86_64-pc-linux-gnu"',
            "",
            "define i64 @kova_debug_kernel(i64 %x) local_unnamed_addr !dbg !5 {",
            "entry:",
            *vars_ir,
            sum_chain,
            *extra_adds,
            "  ret i64 %acc78, !dbg !178",
            "}",
            "",
            "!llvm.dbg.cu = !{!0}",
            "!llvm.module.flags = !{!3, !4}",
            '!0 = distinct !DICompileUnit(language: DW_LANG_C99, file: !1, producer: "kova-llvm-23.1.6", isOptimized: true, runtimeVersion: 0, emissionKind: FullDebug, retainedTypes: !2)',
            '!1 = !DIFile(filename: "stage1_mod.keel", directory: "/kova")',
            "!2 = !{" + ", ".join(f"!{10 + i}" for i in range(80)) + "}",
            '!3 = !{i32 7, !"Dwarf Version", i32 5}',
            '!4 = !{i32 2, !"Debug Info Version", i32 3}',
            '!5 = distinct !DISubprogram(name: "kova_debug_kernel", scope: !1, file: !1, line: '
            + str(base_line)
            + ", type: !7, scopeLine: "
            + str(base_line)
            + ", spFlags: DISPFlagDefinition, unit: !0)",
            '!6 = !DIBasicType(name: "i64", size: 64, encoding: DW_ATE_signed)',
            "!7 = !DISubroutineType(types: !8)",
            "!8 = !{!6, !6}",
            *types_md,
            "",
        ]
    )


class TestD9SplitDwarfAndHotPatchLink(unittest.TestCase):
    def test_keelc_d9_suite_passes_with_mem_sanitizer(self) -> None:
        env = make_env()
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov923_keel_") as tmp:
            pkg_dir = Path(tmp)
            for mod in D9_DEPS:
                shutil.copy2(REPO_ROOT / "compiler/dev_cache" / mod, pkg_dir / mod)
            test_dst = pkg_dir / "test_d9_split_dwarf_incremental_link.keel"
            shutil.copy2(REPO_ROOT / "tests/dev_cache/test_d9_split_dwarf_incremental_link.keel", test_dst)
            proc = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(test_dst)],
                cwd=str(pkg_dir),
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertIn("[PASS] d9_split_dwarf_zero_drift_on_line_shift_and_over_70pct_savings", proc.stdout)
            self.assertIn("[PASS] d9_debug_hot_patch_link_under_128kib_and_safe_fallback", proc.stdout)
            self.assertIn("[PASS] d9_llvm23_thinlto_import_key_order_invariance_and_quota_governance", proc.stdout)

    def test_llvm23_split_dwarf_verification_and_line_shift_invariance(self) -> None:
        env = make_env()
        clang23 = str(LLVM23_BIN / "clang-23")
        objcopy23 = str(LLVM23_BIN / "llvm-objcopy")
        dwarfdump23 = str(LLVM23_BIN / "llvm-dwarfdump")

        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov923_dwarf23_") as tmp:
            td = Path(tmp)
            ll_v0 = td / "mod_v0.ll"
            ll_v1 = td / "mod_v1.ll"
            ll_v0.write_text(make_debug_llvm23_ir(10), encoding="utf-8")
            ll_v1.write_text(make_debug_llvm23_ir(55), encoding="utf-8")

            # Baseline embedded DWARF object
            emb_o = td / "embedded.o"
            subprocess.run([clang23, "--target=x86_64-pc-linux-gnu", "-x", "ir", "-O2", "-g", "-c", str(ll_v0), "-o", str(emb_o)], check=True, env=env)

            # Split-DWARF stripped code objects + on-demand extracted `.dwo`
            split_v0 = td / "split_v0.o"
            split_v1 = td / "split_v1.o"
            dwo_v0 = td / "mod_v0.dwo"
            subprocess.run([clang23, "--target=x86_64-pc-linux-gnu", "-x", "ir", "-O2", "-g", "-gsplit-dwarf=single", "-c", str(ll_v0), "-o", str(split_v0)], check=True, env=env)
            subprocess.run([clang23, "--target=x86_64-pc-linux-gnu", "-x", "ir", "-O2", "-g", "-gsplit-dwarf=single", "-c", str(ll_v1), "-o", str(split_v1)], check=True, env=env)
            subprocess.run([objcopy23, "--extract-dwo", str(split_v0), str(dwo_v0)], check=True, env=env)
            subprocess.run([objcopy23, "--strip-debug", str(split_v0)], check=True, env=env)
            subprocess.run([objcopy23, "--strip-debug", str(split_v1)], check=True, env=env)

            # 1. Line shift (10 -> 55) leaves stripped code skeleton 100% bit-for-bit identical!
            h0 = hashlib.sha256(split_v0.read_bytes()).hexdigest()
            h1 = hashlib.sha256(split_v1.read_bytes()).hexdigest()
            self.assertEqual(h0, h1)

            # 2. Disk bytes without `.dwo` materialization achieves >= 70% reduction vs embedded DWARF!
            savings_ratio = 1.0 - (split_v0.stat().st_size / emb_o.stat().st_size)
            self.assertGreaterEqual(savings_ratio, 0.70, f"Expected >= 70% savings, got {savings_ratio:.2%}")
            verify_out = subprocess.check_output([dwarfdump23, "--verify", str(emb_o)], text=True, env=env)
            self.assertIn("No errors", verify_out)
            dwo_out = subprocess.check_output([dwarfdump23, "--debug-info", str(dwo_v0)], text=True, env=env)
            self.assertIn("DW_TAG_compile_unit", dwo_out)

    def test_debug_hot_patch_sub_100ms_and_parity_with_full_relink(self) -> None:
        env = make_env()
        clang23 = str(LLVM23_BIN / "clang-23")

        base_ir = """\
target triple = "x86_64-pc-linux-gnu"

define i64 @mod_worker_v0(i64 %x) noinline nounwind section ".text.worker" {
entry:
  %r = add i64 %x, 10
  ret i64 %r
}

define i64 @mod_worker_patch_slot(i64 %x) noinline nounwind section ".kova_patch" align 64 {
entry:
  %p0 = add i64 %x, 10
  %p1 = add i64 %p0, 0
  ret i64 %p1
}

@kova_jump_slot = global ptr @mod_worker_v0, align 8

define i32 @main() nounwind {
entry:
  %fp = load ptr, ptr @kova_jump_slot, align 8
  %res = call i64 %fp(i64 32)
  %tr = trunc i64 %res to i32
  ret i32 %tr
}
"""
        patched_slot_v1_ir = """\
target triple = "x86_64-pc-linux-gnu"

define i64 @mod_worker_patch_slot(i64 %x) noinline nounwind section ".kova_patch" align 64 {
entry:
  %p0 = add i64 %x, 45
  ret i64 %p0
}
"""
        macho = sys.platform == "darwin"
        patch_section = "__TEXT,__kova_patch" if macho else ".kova_patch"
        if macho:
            base_ir = base_ir.replace(".text.worker", "__TEXT,__kova_worker").replace(".kova_patch", patch_section)
            patched_slot_v1_ir = patched_slot_v1_ir.replace(".kova_patch", patch_section)
        full_relink_v1_ir = base_ir.replace("%r = add i64 %x, 10", "%r = add i64 %x, 45")
        link_flags = ["-fuse-ld=lld"] if macho else ["-no-pie"]

        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov923_patch23_") as tmp:
            td = Path(tmp)
            base_ll = td / "base.ll"
            full_ll = td / "full_v1.ll"
            slot_ll = td / "slot_v1.ll"
            base_bin = td / "keelc_base"
            patched_bin = td / "keelc_hot_patched"
            full_bin = td / "keelc_full_relink"
            slot_o = td / "slot_v1.o"
            slot_raw = td / "slot_v1.bin"

            base_ll.write_text(base_ir, encoding="utf-8")
            full_ll.write_text(full_relink_v1_ir, encoding="utf-8")
            slot_ll.write_text(patched_slot_v1_ir, encoding="utf-8")

            subprocess.run([clang23, "-x", "ir", *link_flags, str(base_ll), "-o", str(base_bin)], check=True, env=env)
            subprocess.run([clang23, "-x", "ir", *link_flags, str(full_ll), "-o", str(full_bin)], check=True, env=env)

            rc_base = subprocess.run([str(base_bin)], env=env).returncode
            self.assertEqual(rc_base, 42)

            subprocess.run([clang23, "-x", "ir", "-c", str(slot_ll), "-o", str(slot_o)], check=True, env=env)
            subprocess.run(
                [str(LLVM23_BIN / "llvm-objcopy"), "--dump-section", f"{patch_section}={slot_raw}", str(slot_o)],
                check=True,
                env=env,
            )
            shutil.copy2(base_bin, patched_bin)

            nm_lines = subprocess.check_output([str(LLVM23_BIN / "llvm-nm"), str(patched_bin)], text=True, env=env).splitlines()
            sym_vaddr: dict[str, int] = {}
            for line in nm_lines:
                parts = line.split()
                if len(parts) == 3:
                    sym_vaddr[parts[2]] = int(parts[0], 16)

            img = bytearray(patched_bin.read_bytes())
            code_bytes = slot_raw.read_bytes()
            t0 = time.perf_counter()
            delta_bytes = len(code_bytes)
            if macho:
                # Update the worker in place, preserving the address in the dyld rebase slot.
                worker_va = sym_vaddr["_mod_worker_v0"]
                load_cmd = 32
                for _ in range(struct.unpack_from("<I", img, 16)[0]):
                    cmd, cmd_size = struct.unpack_from("<II", img, load_cmd)
                    if cmd == 0x19:  # LC_SEGMENT_64
                        vmaddr, _, fileoff, filesize = struct.unpack_from("<QQQQ", img, load_cmd + 24)
                        if vmaddr <= worker_va and worker_va + len(code_bytes) <= vmaddr + filesize:
                            patch_foff = fileoff + worker_va - vmaddr
                            break
                    load_cmd += cmd_size
                else:
                    self.fail("Mach-O worker is outside the file-backed segments")
            else:
                e_phoff = int.from_bytes(img[32:40], "little")
                e_phentsize = int.from_bytes(img[54:56], "little")
                e_phnum = int.from_bytes(img[56:58], "little")

                def vaddr_to_foff(va: int) -> int:
                    for idx in range(e_phnum):
                        off = e_phoff + idx * e_phentsize
                        p_type = int.from_bytes(img[off : off + 4], "little")
                        if p_type == 1:
                            p_offset = int.from_bytes(img[off + 8 : off + 16], "little")
                            p_vaddr = int.from_bytes(img[off + 16 : off + 24], "little")
                            p_filesz = int.from_bytes(img[off + 32 : off + 40], "little")
                            if p_vaddr <= va < p_vaddr + p_filesz:
                                return p_offset + (va - p_vaddr)
                    raise AssertionError(f"Unmapped vaddr {hex(va)}")

                patch_va = sym_vaddr["mod_worker_patch_slot"]
                patch_foff = vaddr_to_foff(patch_va)
                jump_foff = vaddr_to_foff(sym_vaddr["kova_jump_slot"])
                img[jump_foff : jump_foff + 8] = patch_va.to_bytes(8, "little")
                delta_bytes += 8
            img[patch_foff : patch_foff + len(code_bytes)] = code_bytes
            patched_bin.write_bytes(img)
            os.chmod(patched_bin, 0o755)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if macho:
                subprocess.run(["codesign", "--force", "--sign", "-", str(patched_bin)], check=True, env=env)

            self.assertLess(delta_bytes, 131072)
            self.assertLess(elapsed_ms, 100.0, f"Hot-patch took {elapsed_ms:.2f} ms")

            rc_patched = subprocess.run([str(patched_bin)], env=env).returncode
            rc_full = subprocess.run([str(full_bin)], env=env).returncode
            self.assertEqual(rc_patched, 77)
            self.assertEqual(rc_patched, rc_full)


if __name__ == "__main__":
    unittest.main()
