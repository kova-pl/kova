"""KOV-2116. Run with KOVA_BIN pointing to the native stage1 compiler."""
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import sys
import subprocess
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
CALLBACK = "conv: @no_alloc @no_suspend fn(i64) -> i64"
SCOPED = CALLBACK.replace("@no_alloc", "scoped @no_alloc")
BIAS = "bias: i64"
LAMBDA = "|v: i64| v + bias"
ROUNDS = 2048


def kernel(mode):
    # Keep the dynamic callee unknown inside run_block, even with local inlining.
    direct = mode == "direct"
    dynamic = mode == "dynamic"
    source = (HERE / "fastlanes.kova.in").read_text(encoding="utf-8")
    for key, value in {
        "TYPE_PARAMS": "" if direct else "[T]",
        "TYPE_ARGS": "" if direct else "[i64]",
        "ELEMENT": "i64" if direct else "T",
        "ROUNDS": str(ROUNDS),
        "PARAM": BIAS if direct else (SCOPED if mode == "scoped" else CALLBACK).replace(
            "-> i64", "-> T"),
        "CONVERT": "v + bias" if direct else "conv(v)",
        "INPUT": CALLBACK if dynamic else BIAS,
        "CREATE": "    let cb = " + LAMBDA if mode in ("scoped", "unscoped") else "",
        "ARG": "bias" if direct else ("conv" if dynamic else "cb"),
        "VALUE": LAMBDA if dynamic else "bias",
    }.items():
        source = source.replace(key, value)
    return source


def body(ir, name):
    match = re.search(r"^define [^\n]*@" + re.escape(name) + r"\(.*?^}", ir, re.M | re.S)
    if not match:
        raise AssertionError("missing LLVM definition " + name)
    return match.group()


class CompilerCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "main.kova"

    def invoke(self, *args, rc=0):
        p = subprocess.run(args, cwd=self.path.parent, text=True, capture_output=True,
                           timeout=120, env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT),
                                                 KOVA_STD_DIR=str(ROOT / "std")))
        self.assertEqual(p.returncode, rc, p.stderr + p.stdout[:1000])
        return p.stdout


class Evidence(CompilerCase):
    def test_evidence(self):
        for param in (SCOPED, CALLBACK):
            for arg in ("cb", LAMBDA):
                with self.subTest(param=param, arg=arg):
                    local = "let cb = " + LAMBDA if arg == "cb" else ""
                    self.path.write_text(f"""package lane_probe
@no_alloc
@no_suspend
fn apply({param}) -> i64 {{ return conv(7) }}
@no_alloc
fn probe(bias: i64) -> i64 {{
    {local}
    return apply({arg})
}}
fn main() {{ assert(probe(3) == 10) }}
""", encoding="utf-8")
                    if param == SCOPED:
                        self.invoke(BIN, "run", "-O0", self.path)
                    else:
                        result = self.invoke(BIN, "check", "--format=json", self.path, rc=1)
                        self.assertIn("E0219", result)
                        self.assertIn("escaping closure capture", result)

    def test_allocating_body(self):
        self.path.write_text(f"""package lane_probe
import std.collections.{{Vec}}
@no_alloc
@no_suspend
fn apply({SCOPED}) -> i64 {{ return conv(7) }}
fn probe(bias: i64) -> i64 {{
    return apply(|v: i64| {{
        let values = Vec[i64].with_capacity(v)
        return values.capacity() + bias
    }})
}}
fn main() {{ assert(probe(3) >= 10) }}
""", encoding="utf-8")
        result = self.invoke(BIN, "check", "--format=json", self.path, rc=1)
        self.assertIn("E0219", result)
        self.assertIn("allocating closure", result)


class FastLanes(CompilerCase):
    def test_blocks(self):
        for mode in ("direct", "unscoped", "scoped", "dynamic"):
            with self.subTest(mode=mode):
                self.path.write_text(kernel(mode), encoding="utf-8")
                for level in ("-O0", "-O2"):
                    self.measure(mode, level)

    def measure(self, mode, level):
        ir = self.invoke(BIN, "build", "--emit-llvm", level, self.path)
        main = body(ir, "kova_fn_main")
        run = body(ir, "kova_fn_lane_probe__run_block")
        symbol = "kova_fn_lane_probe__convert_block"
        if mode != "direct":
            symbol = '"' + symbol + '$m$i64"'
        loop_sites = run.count("@" + symbol + "(")
        loop = body(ir, symbol) if level == "-O0" or loop_sites else ""
        create = main + run
        heap = create.count("call ptr @keel_arena_alloc(")
        stack = sum(
            1 for line in create.splitlines()
            if 'alloca %"struct.$closure_env_' in line
            and not line.lstrip().startswith("%agg.tmp")
        )
        indirect = [len(re.findall(r"call i64 %", f)) for f in (run, loop)]
        self.assertNotIn("@keel_arena_alloc(", loop)
        if level == "-O0":
            self.assertEqual(loop_sites, 1)
            self.assertEqual(heap, int(mode in ("unscoped", "dynamic")))
            self.assertEqual(stack, int(mode == "scoped"))
            self.assertEqual(indirect[1] > 0, mode != "direct")
        if mode in ("direct", "scoped"):
            self.assertEqual(heap, 0)

        exe = self.path.with_name(mode + (".exe" if os.name == "nt" else ""))
        start = time.perf_counter()
        self.invoke(BIN, "build", level, "--verify-llvm", self.path, "-o", exe)
        build_ms = round(1000 * (time.perf_counter() - start), 1)
        text_bytes = None
        if sys.platform == "darwin" and shutil.which("size"):
            sizes = self.invoke("size", "-m", exe)
            text_bytes = int(re.search(r"Section __text: (\d+)", sizes).group(1))
        times = []
        expected = sum(k + k % 1024 + 3 for k in range(ROUNDS))
        for _ in range(5):
            a, b, c, d, capacity, ns, checksum = map(int, self.invoke(exe).split())
            self.assertEqual(checksum, expected)
            deltas = [b - a, c - b, d - c]
            self.assertEqual(deltas, [heap, 0, 0])
            self.assertGreater(ns, 0)
            times.append(ns / ROUNDS)
        latency = statistics.median(times)
        print(json.dumps(dict(mode=mode, opt=level, arena_deltas=deltas,
                              new_sites=heap, alloca_sites=stack, loop_sites=loop_sites,
                              indirect_run_loop=indirect,
                              vec_capacity=capacity, ns_block=round(latency, 1),
                              million_rows_s=round(1024000 / latency, 1),
                              build_ms=build_ms, text_bytes=text_bytes,
                              binary_bytes=exe.stat().st_size)))


if __name__ == "__main__":
    unittest.main()
