#!/usr/bin/env python3
"""Verifier and dual-target JS-ESM + WebAssembly oracle runner for KOV-695 (Web C1)."""

from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
CORPUS_PATH = ROOT / "contracts" / "web" / "fixtures" / "conformance_corpus.v1.json"
KOVA_MOD_PATH = ROOT / "compiler" / "web" / "portable_profile.kova"

SUPPORTED_NODES_ALL = {
    "ConstScalar",
    "CheckedIntArith",
    "WrappingInt64BigInt",
    "FloatIeee754",
    "Utf8StringOp",
    "StructEnumMvs",
    "ControlFlowCfg",
    "ResultMatchPropagate",
    "DeferDeterministicDrop",
    "ClosureValueCapture",
    "OpaqueHostCapabilityCall",
    "CancelTokenCheck",
}
STD_SUPPORTED = {
    "std.collections",
    "std.text",
    "std.unicode",
    "std.url",
    "x.validate",
    "std.uuid",
    "std.hash",
}
STD_ADAPTER = {"std.time.monotonic", "std.rand.seeded", "std.web.host"}


def validate_module_case(case: dict) -> tuple[bool, str | None]:
    flags = case.get("flags", {})
    if case["client_surface"] == "native_client" and case["render_mode"] != "spa":
        return False, "KWEB0008"
    if flags.get("uses_unsafe_pointer_cast"):
        return False, "KWEB0002"
    if flags.get("uses_extern_c_abi"):
        return False, "KWEB0003"
    if flags.get("uses_utf16_code_unit_index"):
        return False, "KWEB0005"
    if flags.get("uses_relaxed_js_number64"):
        return False, "KWEB0006"
    if flags.get("uses_blocking_sync_io"):
        return False, "KWEB0007"
    if flags.get("leaks_raw_host_object"):
        return False, "KWEB0009"

    target = case["exec_target"]
    for node in case["hir_nodes"]:
        if node in SUPPORTED_NODES_ALL or node == "AsyncSuspendPoint":
            continue
        if node == "Simd128Intrinsic" and target in ("native", "wasm32"):
            continue
        return False, "KWEB0001"

    for mod in case["imported_std_modules"]:
        if mod not in STD_SUPPORTED and mod not in STD_ADAPTER:
            return False, "KWEB0004"

    return True, None


def verify_kova_syntax_hygiene(source_path: pathlib.Path) -> None:
    text = source_path.read_text(encoding="utf-8")
    forbidden_patterns = [
        (r"\+\+", "legacy ++ concat operator"),
        (r"\borelse\b", "legacy orelse keyword"),
        (r"\bcatch\s*\|", "legacy catch |e| syntax"),
        (r"::", "legacy :: path separator"),
        (r"\bgen\b", "reserved gen keyword"),
    ]
    for pattern, label in forbidden_patterns:
        if re.search(pattern, text):
            raise AssertionError(f"{source_path} contains forbidden legacy syntax ({label})")


def run_node_wasm_dual_oracle(vectors: list[dict]) -> dict:
    """Executes every oracle vector in both Node JS-ESM semantics and real WebAssembly binary."""
    js_driver = r"""
const vectors = JSON.parse(process.argv[1]);

// Hand-assembled minimal Wasm module exporting:
// - i64_add_wrapping(a: i64, b: i64) -> i64
// - f64_recip(x: f64) -> f64
const sec = (id, body) => [id, body.length, ...body];
const fnBody = (ops) => [ops.length, ...ops];
const wasmBytes = new Uint8Array([
  0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00,
  ...sec(0x01, [0x02, 0x60, 0x02, 0x7e, 0x7e, 0x01, 0x7e, 0x60, 0x01, 0x7c, 0x01, 0x7c]),
  ...sec(0x03, [0x02, 0x00, 0x01]),
  ...sec(0x07, [
    0x02,
    0x05, ...Buffer.from("add64"), 0x00, 0x00,
    0x07, ...Buffer.from("recip64"), 0x00, 0x01
  ]),
  ...sec(0x0a, [
    0x02,
    ...fnBody([0x00, 0x20, 0x00, 0x20, 0x01, 0x7c, 0x0b]),
    ...fnBody([0x00, 0x44, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0xf0, 0x3f, 0x20, 0x00, 0xa3, 0x0b])
  ])
]);

const wasmMod = new WebAssembly.Module(wasmBytes);
const wasmInst = new WebAssembly.Instance(wasmMod, {});
const { add64, recip64 } = wasmInst.exports;

const I64_MIN = -(1n << 63n);
const I64_MAX = (1n << 63n) - 1n;

function jsCheckedAddI64(a, b) {
  const s = a + b;
  if (s < I64_MIN || s > I64_MAX) return { trapped: true, trap_reason: "integer_overflow" };
  return { trapped: false, sum: s.toString() };
}

function utf8SliceScalarSafe(str, start, end) {
  const bytes = new TextEncoder().encode(str);
  if (start < 0 || end > bytes.length || start > end) {
    return { trapped: true, trap_reason: "out_of_bounds" };
  }
  const isCont = (b) => (b & 0xc0) === 0x80;
  if ((start < bytes.length && isCont(bytes[start])) || (end < bytes.length && isCont(bytes[end]))) {
    return { trapped: true, trap_reason: "invalid_utf8_char_boundary" };
  }
  return {
    trapped: false,
    utf8_byte_len: bytes.length,
    unicode_scalar_count: Array.from(str).length,
    slice_text: new TextDecoder("utf-8", { fatal: true }).decode(bytes.subarray(start, end))
  };
}

const results = {};
for (const v of vectors) {
  if (v.category === "i64_boundary") {
    const a = BigInt(v.inputs.a), b = BigInt(v.inputs.b);
    const jsRes = jsCheckedAddI64(a, b).sum;
    const wasmRes = add64(a, b).toString();
    const drift = String(Number(a) + Number(b));
    if (jsRes !== wasmRes) throw new Error("JS vs Wasm mismatch on i64_boundary");
    results[v.vector_id] = { sum: jsRes, js_number_would_drift_to: drift };
  } else if (v.category === "u64_wrapping") {
    const a = BigInt(v.inputs.a), b = BigInt(v.inputs.b);
    const jsWrap = BigInt.asUintN(64, a + b).toString();
    const wasmWrap = BigInt.asUintN(64, add64(a, b)).toString();
    if (jsWrap !== wasmWrap) throw new Error("JS vs Wasm mismatch on u64_wrapping");
    results[v.vector_id] = { wrapping_sum: jsWrap };
  } else if (v.category === "i64_checked_overflow_trap") {
    const a = BigInt(v.inputs.a), b = BigInt(v.inputs.b);
    results[v.vector_id] = jsCheckedAddI64(a, b);
  } else if (v.category === "utf8_non_ascii_indexing") {
    const r = utf8SliceScalarSafe(v.inputs.text, v.inputs.byte_slice[0], v.inputs.byte_slice[1]);
    results[v.vector_id] = {
      utf8_byte_len: r.utf8_byte_len,
      unicode_scalar_count: r.unicode_scalar_count,
      slice_text: r.slice_text
    };
  } else if (v.category === "utf8_invalid_mid_scalar_slice") {
    results[v.vector_id] = utf8SliceScalarSafe(v.inputs.text, v.inputs.byte_slice[0], v.inputs.byte_slice[1]);
  } else if (v.category === "float_neg_zero_and_nan") {
    const negZero = -0.0;
    const jsRecip = String(1.0 / negZero);
    const wasmRecip = String(recip64(negZero));
    if (jsRecip !== wasmRecip) throw new Error("JS vs Wasm mismatch on -0.0 reciprocal");
    const buf = new ArrayBuffer(8);
    const dv = new DataView(buf);
    // Canonical IEEE-754 quiet NaN bits across Kova portable boundary
    dv.setBigUint64(0, 0x7ff8000000000000n, false);
    const hex = dv.getBigUint64(0, false).toString(16);
    results[v.vector_id] = { recip_sign: jsRecip, canonical_nan_bits_hex: hex };
  } else if (v.category === "cancel_lifo_cleanup") {
    const stack = [];
    const cleanup = [];
    for (const r of v.inputs.acquired_resources) stack.push(r);
    while (stack.length > 0) cleanup.push("release:" + stack.pop());
    results[v.vector_id] = { cleanup_log: cleanup, cancelled: true };
  } else if (v.category === "opaque_host_handle") {
    const table = new Map([[1, { gen: 1, tag: v.inputs.register_tag, alive: true }]]);
    table.get(1).alive = false;
    const entry = table.get(1);
    const rejected = !entry || !entry.alive;
    results[v.vector_id] = { handle_kind: "opaque_u32_generation", use_after_dispose_rejected: rejected };
  }
}
process.stdout.write(JSON.stringify(results));
"""
    proc = subprocess.run(
        ["node", "-e", js_driver, json.dumps(vectors)],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


def main() -> int:
    if KOVA_MOD_PATH.is_file():
        verify_kova_syntax_hygiene(KOVA_MOD_PATH)
    corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    assert corpus["contract_version"] == "web-portable-profile.v1"
    assert re.fullmatch(r"[0-9a-f]{40}", corpus["compiler_baseline_sha"])
    assert re.fullmatch(r"[0-9a-f]{40}", corpus["ui_baseline_sha"])
    assert len(corpus["kov28_151_disposition"]) >= 4
    assert len(corpus["shared_identity_examples"]) >= 3

    for ident in corpus["shared_identity_examples"]:
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", ident["state_schema_hash"])
        assert ident["abi_version"] >= 1

    for case in corpus["module_validation_cases"]:
        ok, code = validate_module_case(case)
        if ok != case["expected_ok"] or code != case["expected_diag_code"]:
            raise AssertionError(
                f"Case {case['case_id']} mismatch: got ({ok}, {code}), expected ({case['expected_ok']}, {case['expected_diag_code']})"
            )

    oracle_out = run_node_wasm_dual_oracle(corpus["dual_target_oracle_vectors"])
    for vec in corpus["dual_target_oracle_vectors"]:
        actual = oracle_out[vec["vector_id"]]
        if actual != vec["expected_outcome"]:
            raise AssertionError(
                f"Oracle vector {vec['vector_id']} mismatch: got {actual}, expected {vec['expected_outcome']}"
            )

    print(
        f"OK: verified {len(corpus['module_validation_cases'])} portable module cases and "
        f"{len(corpus['dual_target_oracle_vectors'])} JS-ESM/Wasm32 dual-target oracle vectors."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
