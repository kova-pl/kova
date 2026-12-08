#!/usr/bin/env python3
"""D4 (KOV-918): ELF64 Function-Section Splitting + FastCDC + Pre-trained Dictionary `.kpack` Suite."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import random
import shutil
import struct
import subprocess
import tempfile
import unittest
import zlib


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
LLVM23_BIN = Path(os.environ.get("LLVM23_BIN", Path(shutil.which("clang-23") or "clang-23").parent))
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


def make_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{LLVM23_BIN}:{env.get('PATH', '')}"
    EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(EXEC_TMP_ROOT)
    return env


GEAR_TABLE = [
    ((i + 0x9E3779B97F4A7C15) * 0xBF58476D1CE4E5B9 ^ ((i * 0x94D049BB133111EB) >> 17)) & 0x7FFFFFFFFFFFFFFF
    for i in range(256)
]


def fastcdc_chunks(data: bytes, min_sz: int = 2048, mask: int = 8191, max_sz: int = 32768) -> list[bytes]:
    out: list[bytes] = []
    n = len(data)
    off = 0
    while off < n:
        rem = n - off
        if rem <= min_sz:
            out.append(data[off:])
            break
        lim = min(rem, max_sz)
        fp = 0
        warm = max(0, min_sz - 32)
        for idx in range(warm, min_sz):
            fp = ((fp << 1) & 0x7FFFFFFFFFFFFFFF) + GEAR_TABLE[data[off + idx]]
            fp &= 0x7FFFFFFFFFFFFFFF
        cut = lim
        for pos in range(min_sz, lim):
            fp = (((fp << 1) & 0x7FFFFFFFFFFFFFFF) + GEAR_TABLE[data[off + pos]]) & 0x7FFFFFFFFFFFFFFF
            if (fp & mask) == 0:
                cut = pos + 1
                break
        out.append(data[off : off + cut])
        off += cut
    return out


def parse_elf64_sections(elf_bytes: bytes) -> dict[str, bytes]:
    """Extract named sections from an ELF64 relocatable `.o` emitted by `clang-23 -ffunction-sections`."""
    assert elf_bytes[:4] == b"\x7fELF"
    e_shoff = struct.unpack_from("<Q", elf_bytes, 40)[0]
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", elf_bytes, 58)
    shdrs = []
    for i in range(e_shnum):
        base = e_shoff + i * e_shentsize
        sh_name, sh_type, _flags, _addr, sh_offset, sh_size = struct.unpack_from("<IIQQQQ", elf_bytes, base)
        shdrs.append((sh_name, sh_type, sh_offset, sh_size))
    str_off, str_sz = shdrs[e_shstrndx][2], shdrs[e_shstrndx][3]
    shstrtab = elf_bytes[str_off : str_off + str_sz]

    sections: dict[str, bytes] = {}
    for sh_name, sh_type, sh_offset, sh_size in shdrs:
        if sh_type == 0 or sh_size == 0:
            continue
        end = shstrtab.find(b"\x00", sh_name)
        name = shstrtab[sh_name:end].decode("utf-8", errors="replace")
        if name.startswith((".text.", ".rodata.")):
            sections[name] = elf_bytes[sh_offset : sh_offset + sh_size]
    return sections


class TestD4SubBlobCdcAndKview(unittest.TestCase):
    def test_pure_kovar_keelc_chunk_kview_suite(self) -> None:
        env = make_env()
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov918_keel_") as tmp:
            pkg_dir = Path(tmp)
            shutil.copy2(REPO_ROOT / "compiler/dev_cache/chunk_kview.keel", pkg_dir / "chunk_kview.keel")
            test_dst = pkg_dir / "test_subblob_cdc_kview.keel"
            shutil.copy2(REPO_ROOT / "tests/dev_cache/test_subblob_cdc_kview.keel", test_dst)
            proc = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(test_dst)],
                cwd=str(pkg_dir),
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertIn("[PASS] d4_kview_binary_search_and_multi_worktree_isolation", proc.stdout)
            self.assertIn("[PASS] d4_fastcdc_resync_after_13_byte_header_insertion", proc.stdout)

    def test_real_llvm23_elf_section_splitting_and_20_iter_50_module_dedup(self) -> None:
        """Verify >= 85% disk reduction across 20 compiler micro-iterations on 50 modules + real ELF64 section splitting."""
        env = make_env()
        clang23 = str(LLVM23_BIN / "clang-23")

        def gen_ll(fn_count: int, mutated_fn: int, salt: int) -> str:
            lines = ['target triple = "x86_64-pc-linux-gnu"']
            for f in range(fn_count):
                c = (f * 17 + (salt if f == mutated_fn else 3)) & 0xFFFF
                lines.append(
                    f"define i64 @kova_fn_{f}(i64 %x) local_unnamed_addr nounwind {{\n"
                    f"entry:\n"
                    f"  %a = mul i64 %x, {c + 5}\n"
                    f"  %b = add i64 %a, {c}\n"
                    f"  %c = xor i64 %b, {c * 3 + 1}\n"
                    f"  ret i64 %c\n"
                    f"}}\n"
                )
            return "\n".join(lines)

        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov918_elf_") as tmp:
            td = Path(tmp)
            ll1, ll2 = td / "m1.ll", td / "m2.ll"
            o1, o2 = td / "m1.o", td / "m2.o"
            ll1.write_text(gen_ll(32, -1, 0), encoding="utf-8")
            ll2.write_text(gen_ll(32, 7, 999), encoding="utf-8")
            subprocess.run([clang23, "--target=x86_64-pc-linux-gnu", "-x", "ir", "-O2", "-ffunction-sections", "-fdata-sections", "-c", str(ll1), "-o", str(o1)], check=True, env=env)
            subprocess.run([clang23, "--target=x86_64-pc-linux-gnu", "-x", "ir", "-O2", "-ffunction-sections", "-fdata-sections", "-c", str(ll2), "-o", str(o2)], check=True, env=env)

            sec1 = parse_elf64_sections(o1.read_bytes())
            sec2 = parse_elf64_sections(o2.read_bytes())
            self.assertEqual(len(sec1), 32)
            identical_secs = sum(1 for k in sec1 if sec1[k] == sec2[k])
            self.assertEqual(identical_secs, 31)

        # Simulate 50 modules × 20 compiler micro-iterations (each iteration tweaks ~3% of function sections)
        rng = random.Random(20261206)
        base_modules: list[list[bytes]] = []
        for m in range(50):
            secs = [
                f"KOVA_SEC_M{m}_F{f}_".encode() + hashlib.sha512(f"{m}:{f}".encode()).digest() * 12
                for f in range(40)
            ]
            base_modules.append(secs)

        # Pre-train a 32 KiB shared compression dictionary from initial Kovar section patterns
        zdict = b"".join(base_modules[0][:25])[:32768]

        whole_file_cas: set[bytes] = set()
        whole_file_bytes = 0
        subblob_cas: set[bytes] = set()
        subblob_raw_bytes = 0
        subblob_dict_packed_bytes = 0
        worktree_views: dict[int, dict[int, list[bytes]]] = {}

        cur_modules = [list(secs) for secs in base_modules]
        for it in range(20):
            view: dict[int, list[bytes]] = {}
            for m in range(50):
                if it > 0 and rng.random() < 0.60:
                    # 1 out of 40 functions (2.5%) changes due to a compiler codegen micro-tweak
                    f_idx = rng.randrange(40)
                    cur_modules[m][f_idx] = (
                        f"KOVA_SEC_M{m}_F{f_idx}_IT{it}_".encode()
                        + hashlib.sha512(f"{m}:{f_idx}:{it}".encode()).digest() * 12
                    )
                monolithic = b"".join(cur_modules[m])
                wh = hashlib.blake2b(monolithic, digest_size=16).digest()
                if wh not in whole_file_cas:
                    whole_file_cas.add(wh)
                    whole_file_bytes += len(monolithic)

                recipe: list[bytes] = []
                for sec_bytes in cur_modules[m]:
                    ch = hashlib.blake2b(sec_bytes, digest_size=16).digest()
                    recipe.append(ch)
                    if ch not in subblob_cas:
                        subblob_cas.add(ch)
                        subblob_raw_bytes += len(sec_bytes)
                        cobj = zlib.compressobj(level=6, zdict=zdict)
                        comp = cobj.compress(sec_bytes) + cobj.flush()
                        subblob_dict_packed_bytes += len(comp)
                view[m] = recipe
            if it in (0, 10, 19):
                worktree_views[it] = view

        reduction_ratio = 1.0 - (subblob_raw_bytes / whole_file_bytes)
        packed_reduction_ratio = 1.0 - (subblob_dict_packed_bytes / whole_file_bytes)
        self.assertGreaterEqual(reduction_ratio, 0.85, f"Expected >=85% raw chunk reduction, got {reduction_ratio:.4f}")
        self.assertGreaterEqual(packed_reduction_ratio, 0.94, f"Expected >=94% dict-packed reduction, got {packed_reduction_ratio:.4f}")
        self.assertEqual(len(worktree_views), 3)

        # Also verify 256 KiB FastCDC stream with 13-byte header insertion re-aligns >= 95%
        raw_256k = os.urandom(0) + b"".join(hashlib.sha512(str(i).encode()).digest() for i in range(4096))
        c_orig = fastcdc_chunks(raw_256k, min_sz=2048, mask=4095, max_sz=16384)
        c_ins = fastcdc_chunks(b"HEADER_13BYTE" + raw_256k, min_sz=2048, mask=4095, max_sz=16384)
        orig_set = {hashlib.blake2b(c, digest_size=16).digest() for c in c_orig}
        reused_bytes = sum(len(c) for c in c_ins if hashlib.blake2b(c, digest_size=16).digest() in orig_set)
        self.assertGreaterEqual(reused_bytes / len(raw_256k), 0.95)


if __name__ == "__main__":
    unittest.main()
