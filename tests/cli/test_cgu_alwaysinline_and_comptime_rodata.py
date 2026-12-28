"""Regressions for comptime const array .rodata materialization, multi-CGU
@inline(always) replication, and KEEL_NO_CACHE compatibility.
"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()

COMPTIME_CRC32_SRC = """\
package main

comptime fn make_crc32_t0() -> [256]u32 {
    let mut t: [256]u32 = [0; 256]
    let mut i: u32 = 0
    while i < 256 {
        let mut c: u32 = i
        let mut k: u32 = 0
        while k < 8 {
            if (c & 1) != 0 {
                c = (c >> 1) ^ 0xEDB88320
            } else {
                c = c >> 1
            }
            k += 1
        }
        t[builtin.to[usize](i)] = c
        i += 1
    }
    return t
}

comptime fn make_crc32_sb8() -> [8][256]u32 {
    let mut t: [8][256]u32 = [[0; 256]; 8]
    let t0 = make_crc32_t0()
    let mut i: usize = 0
    while i < 256 {
        t[0][i] = t0[i]
        i += 1
    }
    let mut s: usize = 1
    while s < 8 {
        let mut j: usize = 0
        while j < 256 {
            let prev = t[s - 1][j]
            t[s][j] = t[0][builtin.to[usize](prev & 0xFF)] ^ (prev >> 8)
            j += 1
        }
        s += 1
    }
    return t
}

const CRC32_T0: [256]u32 = comptime make_crc32_t0()
const CRC32_SB8: [8][256]u32 = comptime make_crc32_sb8()

@inline(never)
pub fn crc32_byte(data: []u8) -> u32 {
    let mut crc: u32 = 0xFFFFFFFF
    let n = data.len()
    let mut i: i64 = 0
    while i < n {
        let idx = builtin.to[usize]((crc ^ builtin.to[u32](data[i])) & 0xFF)
        crc = (crc >> 8) ^ CRC32_T0[idx]
        i += 1
    }
    return crc ^ 0xFFFFFFFF
}

@inline(never)
pub fn crc32_sb8(data: []u8) -> u32 {
    let mut crc: u32 = 0xFFFFFFFF
    let n = data.len()
    let mut i: i64 = 0
    while i + 8 <= n {
        let lo: u32 = builtin.to[u32](data[i])
            | (builtin.to[u32](data[i + 1]) << 8)
            | (builtin.to[u32](data[i + 2]) << 16)
            | (builtin.to[u32](data[i + 3]) << 24)
        let hi: u32 = builtin.to[u32](data[i + 4])
            | (builtin.to[u32](data[i + 5]) << 8)
            | (builtin.to[u32](data[i + 6]) << 16)
            | (builtin.to[u32](data[i + 7]) << 24)
        let c = crc ^ lo
        crc = CRC32_SB8[7][builtin.to[usize](c & 0xFF)]
            ^ CRC32_SB8[6][builtin.to[usize]((c >> 8) & 0xFF)]
            ^ CRC32_SB8[5][builtin.to[usize]((c >> 16) & 0xFF)]
            ^ CRC32_SB8[4][builtin.to[usize]((c >> 24) & 0xFF)]
            ^ CRC32_SB8[3][builtin.to[usize](hi & 0xFF)]
            ^ CRC32_SB8[2][builtin.to[usize]((hi >> 8) & 0xFF)]
            ^ CRC32_SB8[1][builtin.to[usize]((hi >> 16) & 0xFF)]
            ^ CRC32_SB8[0][builtin.to[usize]((hi >> 24) & 0xFF)]
        i += 8
    }
    while i < n {
        let idx = builtin.to[usize]((crc ^ builtin.to[u32](data[i])) & 0xFF)
        crc = (crc >> 8) ^ CRC32_T0[idx]
        i += 1
    }
    return crc ^ 0xFFFFFFFF
}

fn main() {
    let sample: [9]u8 = [49, 50, 51, 52, 53, 54, 55, 56, 57]
    print_i64(builtin.to[i64](crc32_byte(sample[0..9])))
    print_i64(builtin.to[i64](crc32_sb8(sample[0..9])))
}
"""


def _build_multi_cgu_inline_src() -> str:
    """Single-module program large enough to trigger default multi-CGU partitioning
    while calling both private and pub @inline(always) helpers from hot loops.
    """
    lines = [
        "package main",
        "",
        "@inline(always)",
        "fn rotl64_priv(x: u64, r: u64) -> u64 {",
        "    return (x << r) | (x >> (64 - r))",
        "}",
        "",
        "@inline(always)",
        "pub fn mix_round_pub(acc: u64, input: u64) -> u64 {",
        "    let a = acc ^ (input ^ 0xC2B2AE3D27D4EB4F)",
        "    return rotl64_priv(a, 31) ^ 0x9E3779B185EBCA87",
        "}",
        "",
        "@inline(never)",
        "pub fn hot_sink(v: u64) {",
        "    print_i64(builtin.lossy_to[i64](v & 0x7FFFFFFFFFFFFFFF))",
        "}",
        "",
    ]
    for idx in range(64):
        lines.extend([
            "@inline(never)",
            f"pub fn worker_{idx}(seed: u64, n: u64) -> u64 {{",
            f"    let mut acc: u64 = seed ^ {idx + 1}",
            "    let mut i: u64 = 0",
            "    while i < n {",
            f"        acc = mix_round_pub(acc, (i * {idx * 2 + 3}) ^ seed)",
            "        acc = rotl64_priv(acc ^ (i + 7), 17)",
            "        i += 1",
            "    }",
            "    return acc",
            "}",
            "",
        ])
    lines.append("fn main() {")
    lines.append("    let mut total: u64 = 0")
    for idx in range(64):
        lines.append(f"    total ^= worker_{idx}(total ^ {idx + 11}, 64)")
    lines.append("    hot_sink(total)")
    lines.append("}")
    return "\n".join(lines) + "\n"


def _find_disassembler():
    if sys.platform == "darwin":
        tool = shutil.which("otool")
        return ([tool, "-tvV"] if tool else None)
    tool = shutil.which("llvm-objdump") or shutil.which("objdump")
    return ([tool, "-d"] if tool else None)


def _extract_function_asm(full_asm: str, fn_substring: str) -> str:
    blocks = []
    current = []
    in_match = False
    header_re = re.compile(r"^[0-9a-fA-F]+\s+<([^>]+)>:|^([A-Za-z0-9_.$]+):$")
    for line in full_asm.splitlines():
        m = header_re.match(line)
        if m:
            if in_match and current:
                blocks.append("\n".join(current))
            sym = m.group(1) or m.group(2) or ""
            in_match = fn_substring in sym
            current = [line] if in_match else []
        elif in_match:
            current.append(line)
    if in_match and current:
        blocks.append("\n".join(current))
    return "\n".join(blocks)


def _parse_timings_json(text: str) -> dict:
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    raise AssertionError(f"No JSON timings object found in output:\n{text}")


class CguAlwaysInlineAndComptimeRodata(unittest.TestCase):
    def _env(self, extra=None):
        env = dict(os.environ)
        env["KEEL_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        if extra:
            env.update(extra)
        return env

    def test_comptime_const_array_rodata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src = root / "crc_const.kova"
            src.write_text(COMPTIME_CRC32_SRC, encoding="utf-8")

            # 1. Verify LLVM IR materializes both comptime const arrays as global constants.
            ir_res = subprocess.run(
                [KOVA, "check", src, "--emit-llvm", "-O0"],
                cwd=root,
                env=self._env({"KOVA_NO_CACHE": "1"}),
                text=True,
                capture_output=True,
                timeout=240,
            )
            self.assertEqual(ir_res.returncode, 0, ir_res.stdout + ir_res.stderr)
            self.assertRegex(
                ir_res.stdout,
                r"(?m)^@CRC32_T0 = .*\bconstant \[256 x i32\]",
                "CRC32_T0 must be materialized as an LLVM global constant",
            )
            self.assertRegex(
                ir_res.stdout,
                r"(?m)^@CRC32_SB8 = .*\bconstant \[8 x \[256 x i32\]\]",
                "CRC32_SB8 must be materialized as an LLVM global constant",
            )

            # 2. Build --release binary and verify bit-exact CRC32 of "123456789".
            app = root / "crc_const"
            build = subprocess.run(
                [
                    KOVA,
                    "build",
                    src,
                    "--backend=llvm",
                    "--release",
                    "--obs=off",
                    f"--global-cache-dir={root / 'cache'}",
                    "-o",
                    app,
                ],
                cwd=root,
                env=self._env({"KOVA_NO_CACHE": "1"}),
                text=True,
                capture_output=True,
                timeout=240,
            )
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            out = subprocess.check_output([app], text=True, timeout=60)
            self.assertEqual(out.split(), ["3421780262", "3421780262"])

            # 3. Verify zero runtime initializer or stack memcpy calls in hot CRC32 loops.
            disasm = _find_disassembler()
            if disasm:
                asm = subprocess.check_output([*disasm, app], text=True, timeout=120)
                call_re = re.compile(r"\s(?:bl|b|callq?|jmpq?|jal)\s+([^\n]+)")
                forbidden = re.compile(r"make_crc32_t0|make_crc32_sb8|memcpy|memset")
                for fn_name in ("crc32_byte", "crc32_sb8"):
                    fn_asm = _extract_function_asm(asm, fn_name)
                    self.assertTrue(fn_asm, f"missing disassembly for {fn_name}")
                    calls = call_re.findall(fn_asm)
                    bad = [c for c in calls if forbidden.search(c)]
                    self.assertEqual(
                        bad,
                        [],
                        f"{fn_name} should not call comptime initializer or memcpy/memset: {bad}",
                    )

    def test_default_multi_cgu_replicates_same_module_alwaysinline(self):
        disasm = _find_disassembler()
        if not disasm:
            self.skipTest("llvm-objdump/objdump/otool required for disassembly")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src = root / "multi_cgu_inline.kova"
            src.write_text(_build_multi_cgu_inline_src(), encoding="utf-8")
            app = root / "multi_cgu_inline"

            # Explicitly ensure KOVA_CGU_COUNT / KEEL_CGU_COUNT are not forced to 1.
            env = self._env({"KOVA_NO_CACHE": "1"})
            env.pop("KOVA_CGU_COUNT", None)
            env.pop("KEEL_CGU_COUNT", None)

            build = subprocess.run(
                [
                    KOVA,
                    "build",
                    src,
                    "--backend=llvm",
                    "--release",
                    "--obs=off",
                    "--timings",
                    "--format=json",
                    f"--global-cache-dir={root / 'cache'}",
                    "-o",
                    app,
                ],
                cwd=root,
                env=env,
                text=True,
                capture_output=True,
                timeout=240,
            )
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)

            timings = _parse_timings_json(build.stdout + "\n" + build.stderr)
            cgu_total = timings.get("cgu_total", 0)
            self.assertGreater(
                cgu_total,
                1,
                f"expected default multi-CGU build (cgu_total > 1), got timings={timings}",
            )

            out = subprocess.check_output([app], text=True, timeout=60).strip()
            self.assertTrue(out.isdigit(), f"unexpected program output: {out!r}")

            asm = subprocess.check_output([*disasm, app], text=True, timeout=120)
            call_re = re.compile(r"\s(?:bl|b|callq?|jmpq?|jal)\s+([^\n]+)")
            calls = call_re.findall(asm)
            self.assertTrue(
                any("hot_sink" in target for target in calls),
                "missing call to @inline(never) control hot_sink",
            )
            forbidden = re.compile(r"rotl64_priv|mix_round_pub")
            bad = [target for target in calls if forbidden.search(target)]
            self.assertEqual(
                bad,
                [],
                f"@inline(always) helpers must be replicated & inlined across CGUs, found calls: {bad}",
            )

    def test_keel_no_cache_env(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src_file = root / "cache_check.kova"
            src_file.write_text(
                "package main\nfn main() -> i64 { return 42 }\n",
                encoding="utf-8",
            )

            base_env = {
                k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))
            }
            base_env.update(
                KEEL_SOURCE_ROOT=str(ROOT),
                KOVA_STD_DIR=str(ROOT / "std"),
            )

            def run_build(out_name: str, cache_dir: Path, extra_env=None) -> dict:
                env = dict(base_env)
                if extra_env:
                    env.update(extra_env)
                out_path = root / out_name
                out_path.unlink(missing_ok=True)
                res = subprocess.run(
                    [
                        KOVA,
                        "build",
                        src_file,
                        "--backend=llvm",
                        "--release",
                        "--obs=off",
                        "--timings",
                        "--format=json",
                        f"--global-cache-dir={cache_dir}",
                        "-o",
                        out_path,
                    ],
                    cwd=root,
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=240,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                return _parse_timings_json(res.stdout + "\n" + res.stderr)

            # 1. Default build populates the global CAS cache directory.
            cache_default = root / "cache_default"
            _ = run_build("app_default", cache_default)
            default_entries = list(cache_default.rglob("*")) if cache_default.exists() else []
            self.assertGreater(
                len(default_entries),
                0,
                "expected default build to populate global cache directory",
            )

            # 2. KEEL_NO_CACHE=1 (with KOVA_NO_CACHE unset) must bypass cache completely.
            cache_keel = root / "cache_keel"
            keel_timings = run_build("app_keel", cache_keel, {"KEEL_NO_CACHE": "1"})
            keel_entries = list(cache_keel.rglob("*")) if cache_keel.exists() else []
            self.assertEqual(
                keel_entries,
                [],
                f"KEEL_NO_CACHE=1 must not populate global cache directory: {keel_entries}",
            )
            self.assertEqual(keel_timings.get("cgu_hits", -1), 0)
            self.assertEqual(keel_timings.get("frontend_whole_hits", -1), 0)

            # 3. KOVA_NO_CACHE=1 parity check.
            cache_kova = root / "cache_kova"
            kova_timings = run_build("app_kova", cache_kova, {"KOVA_NO_CACHE": "1"})
            kova_entries = list(cache_kova.rglob("*")) if cache_kova.exists() else []
            self.assertEqual(
                kova_entries,
                [],
                f"KOVA_NO_CACHE=1 must not populate global cache directory: {kova_entries}",
            )
            self.assertEqual(kova_timings.get("cgu_hits", -1), 0)
            self.assertEqual(kova_timings.get("frontend_whole_hits", -1), 0)

if __name__ == "__main__":
    unittest.main()
