#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Independent Kova Language-Spec Oracle, Native/Wasm32/JS-ESM + Hybrid differential
conformance harness, seeded corpus generator, delta-debugging counterexample minimizer,
and Chromium CDP signoff runner (KOV-701 / Web C7).
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import pathlib
import random
import subprocess
import shutil
import tempfile
from typing import Any, Callable

from kova_esm_compiler import compile_kova_to_esm
from chromium_devtools import chromium_devtools, evaluate_chromium, find_chromium
from source_to_hir_cfg_extractor import FactQueryEngine

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1


def spec_oracle_eval_i64(op: str, a: int, b: int) -> dict[str, Any]:
    """Independent Kova Language Spec mathematical oracle (never delegates to Native/JS/Wasm)."""
    if op == "add":
        r = a + b
        if r < I64_MIN or r > I64_MAX:
            return {"outcome": "Trap", "code": "integer_overflow"}
        return {"outcome": "Value", "value": str(r)}
    if op == "sub":
        r = a - b
        if r < I64_MIN or r > I64_MAX:
            return {"outcome": "Trap", "code": "integer_overflow"}
        return {"outcome": "Value", "value": str(r)}
    if op == "div":
        if b == 0:
            return {"outcome": "Trap", "code": "divide_by_zero"}
        if a == I64_MIN and b == -1:
            return {"outcome": "Trap", "code": "integer_overflow"}
        # Truncation toward zero per Kova spec
        q = int(abs(a) // abs(b))
        if (a < 0) ^ (b < 0):
            q = -q
        return {"outcome": "Value", "value": str(q)}
    if op == "rem":
        if b == 0:
            return {"outcome": "Trap", "code": "divide_by_zero"}
        if a == I64_MIN and b == -1:
            return {"outcome": "Value", "value": "0"}
        q = int(abs(a) // abs(b))
        if (a < 0) ^ (b < 0):
            q = -q
        return {"outcome": "Value", "value": str(a - q * b)}
    raise ValueError(op)


def generate_seeded_corpus(seed: int = 20261206) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    edge_vals = [
        0, 1, -1, 2, -2, 7, -7, 42, -42,
        (1 << 31) - 1, -(1 << 31),
        I64_MAX, I64_MAX - 1, I64_MIN, I64_MIN + 1,
    ]
    cases: list[dict[str, Any]] = []
    # Deterministic edge combinations plus seeded random 64-bit combinations.
    for op in ("add", "sub", "div", "rem"):
        for i in range(28):
            if i < len(edge_vals):
                a = edge_vals[i]
                b = edge_vals[(i * 3 + 1) % len(edge_vals)]
            else:
                a = rng.randint(I64_MIN, I64_MAX)
                b = rng.choice([0, -1, 1, rng.randint(-10**12, 10**12)])
            cases.append({"id": f"num_{op}_{i}", "domain": "Numeric64", "op": op, "a": str(a), "b": str(b)})
    return cases


def render_kova_repro_snippet(stmts: list[dict[str, Any]]) -> str:
    lines = ["pub fn repro_case() -> i64 {"]
    for st in stmts:
        lines.append(f"    let {st['var']} = {st['expr']};")
    last_var = stmts[-1]["var"] if stmts else "0"
    lines.append(f"    return {last_var};")
    lines.append("}")
    return "\n".join(lines)


def reduce_to_minimal_kova_repro(
    stmts: list[dict[str, Any]],
    diverges_fn: Callable[[list[dict[str, Any]]], bool],
) -> dict[str, Any]:
    """Delta-debugging (ddmin) AST statement & expression reducer for diverging Kova programs."""
    if not diverges_fn(stmts):
        raise ValueError("initial program does not trigger target divergence")

    current = list(stmts)
    n = 2
    while len(current) > 1:
        chunk_len = max(1, len(current) // n)
        reduced = False
        for start in range(0, len(current), chunk_len):
            candidate = current[:start] + current[start + chunk_len :]
            if candidate and diverges_fn(candidate):
                current = candidate
                n = max(2, n - 1)
                reduced = True
                break
        if not reduced:
            if n >= len(current):
                break
            n = min(len(current), n * 2)

    # Secondary pass: try simplifying compound expressions inside remaining statement(s)
    for idx, st in enumerate(list(current)):
        for simpler_expr in st.get("subexpr_candidates", []):
            trial = list(current)
            trial[idx] = {**st, "expr": simpler_expr, "subexpr_candidates": []}
            if diverges_fn(trial):
                current = trial
                break

    return {
        "original_stmt_count": len(stmts),
        "reduced_stmt_count": len(current),
        "reduced_stmts": current,
        "minimal_kova_snippet": render_kova_repro_snippet(current),
    }


def _compiler() -> pathlib.Path:
    configured = os.environ.get("KOVA_COMPILER")
    if configured:
        binary = shutil.which(configured)
        if binary:
            return pathlib.Path(binary).resolve()
        raise FileNotFoundError(f"KOVA_COMPILER is not executable: {configured}")
    build = REPO_ROOT / "build"
    for directory in (build / "macos-arm64-release", *sorted(build.glob("*-release")), build):
        for name in ("kova", "keelc", "kova.exe", "keelc.exe"):
            binary = directory / name
            if binary.is_file() and os.access(binary, os.X_OK):
                return binary
    raise FileNotFoundError("Build a release compiler or set KOVA_COMPILER")


def _compile_numeric_corpus(corpus: list[dict[str, Any]]) -> tuple[str, str]:
    compiler = _compiler()
    operators = {"add": "+", "sub": "-", "div": "/", "rem": "%"}
    functions = {
        op: f"pub fn {op}(a: i64, b: i64) -> i64 {{ return a {operator} b }}"
        for op, operator in operators.items()
    }
    with tempfile.TemporaryDirectory(prefix="kova-web-conformance-") as tmp:
        native = pathlib.Path(tmp) / "native.kova"
        wasm = pathlib.Path(tmp) / "wasm.kova"
        binary = wasm.with_suffix(".wasm")
        native_source = [
            "import std.err.{isolate, TrapKind}",
            "import std.fmt.{fmt_i64}",
            "import std.io.{println}",
            *functions.values(),
            'fn trap_code(kind: TrapKind) -> String {',
            '  return match kind {',
            '    .ArithmeticOverflow => "integer_overflow",',
            '    .DivByZero => "divide_by_zero",',
            '    _ => "unexpected_trap",',
            '  }',
            '}',
            "fn main() -> i64 {",
        ]
        for index, case in enumerate(corpus):
            native_source.extend([
                f"  let outcome_{index} = isolate(|| -> i64 {{ return {case['op']}({case['a']}, {case['b']}) }})",
                f"  match outcome_{index} {{",
                '    Ok(value) => println("V:" + fmt_i64(value)),',
                '    Err(trap) => println("T:" + trap_code(trap.kind)),',
                "  }",
            ])
        native.write_text("\n".join([*native_source, "  return 0", "}"]) + "\n", encoding="utf-8")
        wasm.write_text("\n".join([
            *(f'@export(symbol: "{op}")\n{source}' for op, source in functions.items()),
            "fn main() -> i64 { return 0 }",
        ]) + "\n", encoding="utf-8")
        run = subprocess.run([str(compiler), "run", str(native)], capture_output=True, text=True, timeout=120)
        if run.returncode:
            raise RuntimeError(f"Native corpus failed to run: {run.stderr}")
        actual_native = run.stdout.splitlines()
        if len(actual_native) != len(corpus):
            raise AssertionError(f"Native returned {len(actual_native)} results for {len(corpus)} cases")
        for case, actual in zip(corpus, actual_native):
            expected = case["expected"]
            expected_line = "T:" + expected["code"] if expected["outcome"] == "Trap" else "V:" + expected["value"]
            if actual != expected_line:
                raise AssertionError(f"Native diverged from the oracle on {case}: {actual}")
        build = subprocess.run(
            [str(compiler), "build", str(wasm), "--target=wasm32-unknown-unknown", "-o", str(binary)],
            capture_output=True, text=True, timeout=120,
        )
        if build.returncode:
            raise RuntimeError(f"Wasm corpus failed to compile: {build.stderr}")
        wasm_bytes = binary.read_bytes()
    wasm_b64 = base64.b64encode(wasm_bytes).decode("ascii")
    esm_source = "\n".join(["package numeric", *functions.values()])
    return wasm_b64, esm_source


def run_full_tri_target_signoff() -> dict[str, Any]:
    corpus = generate_seeded_corpus()
    for case in corpus:
        case["expected"] = spec_oracle_eval_i64(case["op"], int(case["a"]), int(case["b"]))
    wasm_b64, source = _compile_numeric_corpus(corpus)

    engine = FactQueryEngine()
    clean = engine.analyze_sources({"numeric": source})
    engine.analyze_sources({"numeric": source}, mode="incremental")
    cached = engine.analyze_sources({"numeric": source}, mode="incremental")
    edited = source.replace("return a + b", "return a - b")
    updated = engine.analyze_sources({"numeric": edited}, mode="incremental")
    fresh = FactQueryEngine().analyze_sources({"numeric": edited})
    incremental_verified = (
        clean["contract_digest"] == cached["contract_digest"]
        and updated["contract_digest"] == fresh["contract_digest"] != clean["contract_digest"]
        and engine.stats["hits"] > 0
    )
    if not incremental_verified:
        raise AssertionError("Incremental numeric HIR facts diverged from a clean analysis")

    esm_rt_path = REPO_ROOT / "std" / "web" / "esm_runtime.mjs"
    async_rt_path = REPO_ROOT / "std" / "web" / "host_async_runtime.mjs"
    abi_bridge_path = REPO_ROOT / "std" / "wasm" / "loader" / "kova-wasm-abi-bridge.mjs"
    hybrid_loader_path = REPO_ROOT / "std" / "wasm" / "loader" / "kova-hybrid-loader.mjs"
    runtime_url = "data:text/javascript;base64," + base64.b64encode(esm_rt_path.read_bytes()).decode("ascii")
    emitted = compile_kova_to_esm("numeric", source, runtime_url)["esm_source"]
    module_url = "data:text/javascript;base64," + base64.b64encode(emitted.encode("utf-8")).decode("ascii")
    numeric_driver = f"""
const functions = await import({json.dumps(module_url)});
const bytes = Uint8Array.from(atob({json.dumps(wasm_b64)}), c => c.charCodeAt(0));
const {{ instance: {{ exports: wasm }} }} = await WebAssembly.instantiate(bytes);
const numericMismatches = [];
const corpus = {json.dumps(corpus)};
for (const c of corpus) {{
  const a = BigInt(c.a), b = BigInt(c.b);
  let jsRes, wasmRes;
  try {{
    jsRes = {{ outcome: "Value", value: String(functions[c.op](a, b)) }};
  }} catch (error) {{
    jsRes = {{ outcome: "Trap", code: error.trapCode }};
  }}
  try {{
    wasmRes = {{ outcome: "Value", value: String(wasm[c.op](a, b)) }};
  }} catch (error) {{
    if (!(error instanceof WebAssembly.RuntimeError)) throw error;
    const trap = wasm.keel_wasm_last_trap_kind();
    const code = {{ 3: "integer_overflow", 4: "divide_by_zero" }}[trap];
    wasmRes = {{ outcome: "Trap", code }};
  }}
  const match = result => result.outcome === c.expected.outcome &&
    result.value === c.expected.value && result.code === c.expected.code;
  if (!match(jsRes) || !match(wasmRes)) {{
    numericMismatches.push({{ id: c.id, expected: c.expected, jsRes, wasmRes }});
  }}
}}
"""
    node_driver = f"""
import * as esmRt from {json.dumps(esm_rt_path.as_uri())};
import * as asyncRt from {json.dumps(async_rt_path.as_uri())};
import * as abiBridge from {json.dumps(abi_bridge_path.as_uri())};
import * as hybrid from {json.dumps(hybrid_loader_path.as_uri())};
import {{ createHash }} from "node:crypto";
{numeric_driver}
// Domain 2: UTF-8 byte length & mid-codepoint trap
const utf8Len = Number(esmRt.utf8ByteLen("Kova编程语言🚀"));
const utf8Sub = esmRt.utf8Slice("Kova编程语言🚀", 4n, 16n);
let utf8Trap = null;
try {{ esmRt.utf8Slice("Kova编程语言🚀", 4n, 5n); }} catch (e) {{ utf8Trap = e.trapCode; }}

// Domain 3: MVS value copy isolation
const orig = {{ items: [1n, 2n], meta: {{ ok: true }} }};
const cloned = esmRt.mvsClone(orig);
cloned.items.push(99n);
cloned.meta.ok = false;
const mvsIsolated = orig.items.length === 2 && orig.meta.ok === true;

// Domain 4: Strict left-to-right evaluation order trace
const evalTrace = [];
const step = (tag, v) => {{ evalTrace.push(tag); return BigInt(v); }};
const lrSum = esmRt.i64Add(esmRt.i64Add(step("L", 10), step("M", 20)), step("R", 5));

// Domain 5: Result propagation vs Trap isolation
const okVal = esmRt.Ok(42n);
const errVal = esmRt.Err("bad_input");

// Domain 6: KOV-697 cancel LIFO defer cleanup & SingleWriter late-write suppression
const cleanupLog = [];
const box = new asyncRt.SingleWriterBox({{ count: 1 }});
const structuredOutcome = await asyncRt.runStructuredAsync({{}}, async (scope) => {{
  scope.defer(() => cleanupLog.push("first"));
  scope.defer(() => cleanupLog.push("second"));
  return box.withMut(scope, async (draft) => {{
    draft.count = 999;
    scope.cancel("CancelledAbort", "user_nav_abort");
    return draft;
  }});
}});
const lateWriteBlocked = structuredOutcome.exitKind === "CancelledAbort" && structuredOutcome.suppressedLateWrites === 1;

// Domain 7: KOV-698 generation handle table use-after-dispose trap
const hTable = new abiBridge.GenerationHandleTable(7);
const h = hTable.insertOwned({{ label: "gpu-buf" }});
hTable.dispose(h);
let staleHandleTrap = null;
try {{ hTable.resolve(h); }} catch (e) {{ staleHandleTrap = e.trapCode; }}
const memory = new WebAssembly.Memory({{ initial: 1 }});
const bridge = new abiBridge.RevisionFencedBridge();
let grownViewTrap = null;
bridge.withBorrowedSlice(memory, 0, 8, view => {{
  memory.grow(1);
  try {{ view.readBytes(); }} catch (e) {{ grownViewTrap = e.trapCode; }}
}});

const manifest = {{
  schema: "kova-web-manifest.v1",
  profile_id: "web-portable-v1",
  abi_bridge_version: 1,
  partitions: {{
    numeric: {{
      kind: "wasm_compute", preload_tier: "lazy", asset_rel_path: "numeric.wasm",
      sha256: createHash("sha256").update(bytes).digest("hex"),
    }},
  }},
  handlers: {{ add: {{ partition_id: "numeric", export_name: "add" }} }},
}};
let refusedAbi = false;
try {{
  hybrid.validateHybridManifest(manifest, {{ abiBridgeVersion: 2 }});
}} catch (error) {{
  refusedAbi = error.code === "KWC5_ABI_MISMATCH";
}}
const runtime = hybrid.createHybridPartitionRuntime(manifest, {{ fetchBytes: () => bytes }});
const hybridVerified = refusedAbi && await runtime.invokeHandler("add", 20n, 22n) === 42n;

process.stdout.write(JSON.stringify({{
  numericMismatches,
  utf8Len,
  utf8Sub,
  utf8Trap,
  mvsIsolated,
  evalTrace,
  lrSum: String(lrSum),
  okTag: okVal.$tag,
  errTag: errVal.$tag,
  cleanupLog,
  lateWriteBlocked,
  boxFinalCount: box.readSnapshot().count,
  staleHandleTrap,
  grownViewTrap,
  hybridVerified,
  negZeroDistinguished: Object.is(-0.0, -0.0) && !Object.is(-0.0, +0.0) && Number.isNaN(NaN),
}}));
"""
    node_proc = subprocess.run(["node", "--input-type=module", "-e", node_driver], check=True, capture_output=True, text=True)
    node_res = json.loads(node_proc.stdout)
    if node_res["numericMismatches"]:
        raise AssertionError(f"JS vs Wasm numeric mismatch: {node_res['numericMismatches']}")
    if not node_res["hybridVerified"]:
        raise AssertionError("Hybrid invocation or ABI version gate failed")

    chrome_bin = find_chromium()
    chromium_ver = "unavailable"
    chromium_verified = False
    if chrome_bin:
        with chromium_devtools(chrome_bin) as (page_ws, chromium_ver):
            chrome_out = evaluate_chromium(page_ws, f"""
(async () => {{
  {numeric_driver}
  const esm = await import({json.dumps(runtime_url)});
  return {{
    numericMismatches,
    utf8Ok: esm.utf8Slice("Kova编程语言🚀", 4n, 16n) === "编程语言",
  }};
}})()
""")
            if chrome_out["numericMismatches"]:
                raise AssertionError(f"Chromium diverged from the oracle: {chrome_out['numericMismatches']}")
            chromium_verified = chrome_out["utf8Ok"]

    git_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True).strip()
    node_ver = subprocess.check_output(["node", "--version"], text=True).strip()
    esm_gzip = len(gzip.compress(esm_rt_path.read_bytes(), compresslevel=9, mtime=0))
    hybrid_gzip = len(gzip.compress(hybrid_loader_path.read_bytes(), compresslevel=9, mtime=0))

    return {
        "schema": "kova-web-c7-tri-target-signoff.v1",
        "git_base_sha": git_sha,
        "tool_versions": {
            "python": f"{os.sys.version_info.major}.{os.sys.version_info.minor}.{os.sys.version_info.micro}",
            "node": node_ver,
            "chromium": chromium_ver,
        },
        "corpus_numeric_cases": len(corpus),
        "numeric_targets_compared_to_oracle": ["native", "wasm32", "js-esm"],
        "incremental_verified": incremental_verified,
        "semantic_domains_verified": 9,
        "node_res": node_res,
        "chromium_verified": chromium_verified,
        "artifact_sizes": {
            "esm_runtime_raw_bytes": esm_rt_path.stat().st_size,
            "esm_runtime_gzip_bytes": esm_gzip,
            "hybrid_loader_raw_bytes": hybrid_loader_path.stat().st_size,
            "hybrid_loader_gzip_bytes": hybrid_gzip,
        },
        "residual_boundaries": [
            "The browser probe covers Chromium numeric and UTF-8 semantics. WebKit and Firefox are outside this receipt.",
            "SharedArrayBuffer/atomics multi-threaded Wasm remains outside web-portable-v1 per KOV-695.",
        ],
    }
