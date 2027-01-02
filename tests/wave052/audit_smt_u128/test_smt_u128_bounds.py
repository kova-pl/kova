"""Regression tests for 0.5.2 Audit Lane 5 (B-S2 wide-index SMT soundness & A9 proof identity)."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[3]
KOVA_BIN = os.environ.get("KOVA_BIN") or str(REPO_ROOT / "build" / "kova")
Z3_BIN = shutil.which(os.environ.get("Z3_BIN") or "z3")


class AuditSmtU128SourceContractTests(unittest.TestCase):
    def test_smt_safe_index_full_width_and_no_truncation(self):
        smt_emit = (REPO_ROOT / "compiler/verify/smt_emit.kova").read_text(encoding="utf-8")
        hir_to_smt = (REPO_ROOT / "compiler/verify/hir_to_smt.kova").read_text(encoding="utf-8")
        proof_session = (REPO_ROOT / "compiler/verify/proof_session.kova").read_text(encoding="utf-8")

        self.assertIn("pub fn smt_safe_index_bits(", smt_emit)
        self.assertIn("pub fn smt_safe_subslice_bits(", smt_emit)
        safe_fn = smt_emit.split("pub fn smt_safe_index_bits(", 1)[1].split("pub fn smt_safe_index(", 1)[0]
        self.assertIn("if idx_bits > 64 { idx_bits } else { 64 }", safe_fn)
        self.assertIn("smt_cast_bv(len_expr, 64, false, false, cmp_bits, false)", safe_fn)
        self.assertIn("if cmp_bits > wbits", safe_fn)
        self.assertIn("bvult", safe_fn)
        self.assertNotIn("let idx64 = smt_cast_bv(idx, idx_bits, idx_signed, false, 64, false)", safe_fn)

        self.assertNotIn("smt_safe_index(", hir_to_smt)
        self.assertGreaterEqual(hir_to_smt.count("smt_safe_index_bits("), 3)
        self.assertIn("smt_safe_subslice_bits(", hir_to_smt)

        # Encoding version bump invalidates stale v1 proofs for both fn: and vc: caches.
        self.assertIn('pub const PROOF_ENCODING_VERSION: String = "smt.v2"', proof_session)
        self.assertNotIn('"smt.v1"', proof_session)
        self.assertIn("fn_cache_key(key)", proof_session)

        # Canonical PCO proof identity matches cbpir_emit.pco_site format bit-for-bit.
        op_fn = proof_session.split("fn operation_site_for_context(", 1)[1].split("pub struct FunctionProof", 1)[0]
        self.assertIn('"expr:" + hir_fmt_u32(eid)', op_fn)
        self.assertIn("canonical_pco_op(goal.goal_name)", op_fn)
        self.assertIn("op_token_matches(goal.goal_name,", op_fn)
        self.assertIn('hir_fmt_u32(lhs) + "/" + hir_fmt_u32(rhs)', op_fn)
        self.assertIn('hir.pool.canonical_type_key(base_tid) + "/" + hir.pool.canonical_type_key(tid)', op_fn)
        self.assertIn('"body:" + hir_fmt_u32(f.body_id) + "/" + ctx_digest', op_fn)
        self.assertIn("pub fn pco_operation_site(", op_fn)
        self.assertIn("pco_function_key(", proof_session)
        self.assertIn("fn canonical_evidence_site(", proof_session)
        self.assertGreaterEqual(proof_session.count("canonical_evidence_site("), 3)
        self.assertNotIn('hir_fmt_u32(base_tid) + "/" + hir_fmt_u32(tid)', op_fn)
        self.assertNotIn('f"hir:{ordinal}"', op_fn)

        # Indexed store VC must use lhs_e.span so operation_site resolves HIR_EXPR_INDEX.
        self.assertIn(
            'ctx.add_vc("index_bounds_store", "safety", "slice/array write index bounds check", lhs_e.span,',
            hir_to_smt,
        )

    def test_pure_lf(self):
        for rel in (
            "compiler/verify/smt_emit.kova",
            "compiler/verify/hir_to_smt.kova",
            "compiler/verify/proof_session.kova",
            "compiler/backend/llvm/bridge/pir_lower_agg.cpp",
            "tests/wave052/audit_smt_u128/test_smt_u128_bounds.py",
        ):
            data = (REPO_ROOT / rel).read_bytes()
            self.assertNotIn(b"\r", data, f"CR byte found in {rel}")


@unittest.skipUnless(Z3_BIN and Path(KOVA_BIN).is_file(), "requires built kova binary and z3")
class AuditSmtU128EndToEndTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="audit-smt-u128-")
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _verify(self, name: str, src: str, emit_smt2: bool = False):
        kova_path = self.root / f"{name}.kova"
        kova_path.write_text(src, encoding="utf-8", newline="\n")
        env = dict(os.environ)
        env["KOVA_VERIFY_CACHE_DIR"] = str(self.root / f"cache-{name}")
        cmd = [KOVA_BIN, "verify", str(kova_path), "--json", "--solver", Z3_BIN]
        smt_dir = self.root / f"smt-{name}"
        if emit_smt2:
            cmd.extend(["--emit-smt2", str(smt_dir)])
        proc = subprocess.run(cmd, text=True, capture_output=True, env=env, timeout=180)
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            self.fail(f"{name}: non-JSON stdout (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}\n{exc}")
        return proc.returncode, data, smt_dir

    def _build_and_run(self, name: str, src: str):
        kova_path = self.root / f"{name}.kova"
        bin_path = self.root / f"{name}.bin"
        kova_path.write_text(src, encoding="utf-8", newline="\n")
        build = subprocess.run(
            [KOVA_BIN, "build", str(kova_path), "-o", str(bin_path)],
            text=True,
            capture_output=True,
            timeout=180,
        )
        self.assertEqual(build.returncode, 0, f"build failed:\n{build.stdout}\n{build.stderr}")
        return subprocess.run([str(bin_path)], text=True, capture_output=True, timeout=30)

    def test_u128_2pow64_array_index_refuted_by_z3(self):
        src = """package audit_u128_arr
@requires(true)
pub fn read_oob() -> i64 {
    let a: [1]i64 = [42]
    let i: u128 = 18446744073709551616u128
    return a[i]
}
"""
        rc, data, smt_dir = self._verify("u128_arr_oob", src, emit_smt2=True)
        self.assertEqual(rc, 10, f"expected FAILED (rc=10), got rc={rc}, data={data}")
        self.assertEqual(data["verdict"], "FAILED")
        self.assertGreater(data["summary"]["goals_failed"], 0)
        bounds_goals = [r for r in data["results"] if r["goal"] == "index_bounds"]
        self.assertTrue(bounds_goals, data["results"])
        self.assertEqual(bounds_goals[0]["goal_verdict"], "failed")
        smt_files = list(smt_dir.rglob("*.smt2"))
        self.assertTrue(smt_files, "expected emitted .smt2 files")
        joined = "\n".join(p.read_text(encoding="utf-8") for p in smt_files if "index_bounds" in p.name)
        self.assertTrue(joined, f"missing index_bounds smt2 in {[p.name for p in smt_files]}")
        self.assertNotIn("(_ extract 63 0)", joined)
        self.assertIn("zero_extend 64", joined)

    def test_u128_shift_2pow64_slice_index_refuted_by_z3(self):
        src = """package audit_u128_slice
@requires(a.len() == 1)
pub fn read_slice_oob(a: []i64) -> i64 {
    let i: u128 = (1u128 << 64)
    return a[i]
}
"""
        rc, data, _ = self._verify("u128_slice_oob", src)
        self.assertEqual(rc, 10, f"expected FAILED (rc=10), got rc={rc}, data={data}")
        self.assertEqual(data["verdict"], "FAILED")
        bounds_goals = [r for r in data["results"] if r["goal"] == "index_bounds"]
        self.assertTrue(bounds_goals, data["results"])
        self.assertEqual(bounds_goals[0]["goal_verdict"], "failed")

    def test_u128_symbolic_high_bit_refuted_and_zero_proved(self):
        bad_src = """package audit_u128_sym
@requires(a.len() == 1 && (i == 0u128 || i == 18446744073709551616u128))
pub fn read_sym_oob(a: []i64, i: u128) -> i64 {
    return a[i]
}
"""
        rc, data, _ = self._verify("u128_sym_oob", bad_src)
        self.assertEqual(rc, 10, f"expected FAILED (rc=10), got rc={rc}, data={data}")
        self.assertEqual(data["verdict"], "FAILED")

        ok_src = """package audit_u128_ok
@requires(a.len() == 1 && i == 0u128)
pub fn read_sym_ok(a: []i64, i: u128) -> i64 {
    return a[i]
}
"""
        rc_ok, data_ok, _ = self._verify("u128_sym_ok", ok_src)
        self.assertEqual(rc_ok, 0, f"expected PROVED (rc=0), got rc={rc_ok}, data={data_ok}")
        self.assertEqual(data_ok["verdict"], "PROVED")

    def test_i128_negative_and_2pow64_refuted_and_zero_proved(self):
        neg_src = """package audit_i128_neg
@requires(true)
pub fn read_neg() -> i64 {
    let a: [1]i64 = [42]
    let i: i128 = -1i128
    return a[i]
}
"""
        rc_neg, data_neg, _ = self._verify("i128_neg", neg_src)
        self.assertEqual(rc_neg, 10, f"expected FAILED (rc=10), got rc={rc_neg}, data={data_neg}")
        self.assertEqual(data_neg["verdict"], "FAILED")

        high_src = """package audit_i128_high
@requires(true)
pub fn read_high() -> i64 {
    let a: [1]i64 = [42]
    let i: i128 = 18446744073709551616i128
    return a[i]
}
"""
        rc_hi, data_hi, _ = self._verify("i128_high", high_src)
        self.assertEqual(rc_hi, 10, f"expected FAILED (rc=10), got rc={rc_hi}, data={data_hi}")
        self.assertEqual(data_hi["verdict"], "FAILED")

        ok_src = """package audit_i128_ok
@requires(true)
pub fn read_ok() -> i64 {
    let a: [1]i64 = [42]
    let i: i128 = 0i128
    return a[i]
}
"""
        rc_ok, data_ok, _ = self._verify("i128_ok", ok_src)
        self.assertEqual(rc_ok, 0, f"expected PROVED (rc=0), got rc={rc_ok}, data={data_ok}")
        self.assertEqual(data_ok["verdict"], "PROVED")

    def test_runtime_bounds_check_traps_for_u128_and_i128(self):
        cases = [
            (
                "rt_u128_arr",
                """package rt_u128_arr
pub fn main() -> i32 {
    let a: [1]i64 = [42]
    let i: u128 = (1u128 << 64)
    let v = a[i]
    if v == 42 { return 0 }
    return 1
}
""",
            ),
            (
                "rt_i128_neg",
                """package rt_i128_neg
pub fn main() -> i32 {
    let a: [1]i64 = [42]
    let i: i128 = -1i128
    let v = a[i]
    if v == 42 { return 0 }
    return 1
}
""",
            ),
            (
                "rt_i128_high",
                """package rt_i128_high
pub fn main() -> i32 {
    let a: [1]i64 = [42]
    let i: i128 = (1i128 << 64)
    let v = a[i]
    if v == 42 { return 0 }
    return 1
}
""",
            ),
            (
                "rt_u128_slice",
                """package rt_u128_slice
pub fn main() -> i32 {
    let a: [1]i64 = [42]
    let s: []i64 = a[0..1]
    let i: u128 = (1u128 << 64)
    let v = s[i]
    if v == 42 { return 0 }
    return 1
}
""",
            ),
        ]
        trap_markers = ("out of bounds", "trap", "panic", "abort")
        for name, src in cases:
            with self.subTest(case=name):
                res = self._build_and_run(name, src)
                output = (res.stdout + "\n" + res.stderr).lower()
                is_signal_trap = res.returncode < 0
                is_msg_trap = res.returncode not in (0, 1) and any(m in output for m in trap_markers)
                self.assertTrue(
                    is_signal_trap or is_msg_trap,
                    f"{name}: expected runtime bounds trap (signal < 0 or trap message with rc not in (0, 1)), "
                    f"got rc={res.returncode}, stdout={res.stdout!r}, stderr={res.stderr!r}",
                )

    def test_pco_site_key_exact_parity_with_cbpir_emit(self):
        parity_kova = REPO_ROOT / "tests/wave052/audit_smt_u128/test_pco_site_parity.kova"
        self.assertTrue(parity_kova.is_file(), f"missing {parity_kova}")
        env = dict(os.environ)
        env["KOVA_SOURCE_ROOT"] = str(REPO_ROOT)
        env["KOVA_STD_DIR"] = str(REPO_ROOT / "std")
        proc = subprocess.run(
            [KOVA_BIN, "test", "--release", str(parity_kova)],
            text=True, capture_output=True, env=env, timeout=180,
        )
        self.assertEqual(proc.returncode, 0, f"parity test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

    def test_pco_emit_facts_v2_and_hex_site_key(self):
        src = """package audit_pco_v2
@requires(a.len() == 1 && i == 0u64)
pub fn read_zero(a: []i64, i: u64) -> i64 {
    return a[i]
}
"""
        facts_path = self.root / "facts.json"
        kova_path = self.root / "pco_v2.kova"
        kova_path.write_text(src, encoding="utf-8", newline="\n")
        env = dict(os.environ)
        env["KOVA_VERIFY_CACHE_DIR"] = str(self.root / "cache-pco-v2")
        proc = subprocess.run(
            [KOVA_BIN, "verify", str(kova_path), "--json", "--solver", Z3_BIN, "--emit-facts", str(facts_path)],
            text=True, capture_output=True, env=env, timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        facts = json.loads(facts_path.read_text(encoding="utf-8"))
        item = facts["functions"][0]["facts"][0]
        self.assertRegex(item["site_key"], re.compile(r"^[0-9a-f]{64}$"))
        self.assertRegex(item["vc_key"], re.compile(r"^[0-9a-f]{64}$"))

    def test_indexed_store_publishes_in_bounds_fact(self):
        src = """package audit_store_fact
@requires(i == 0u64)
pub fn write_zero(i: u64) -> i64 {
    let mut a: [1]i64 = [0]
    a[i] = 7
    return a[0]
}
"""
        facts_path = self.root / "store_facts.json"
        kova_path = self.root / "store_fact.kova"
        kova_path.write_text(src, encoding="utf-8", newline="\n")
        env = dict(os.environ)
        env["KOVA_VERIFY_CACHE_DIR"] = str(self.root / "cache-store-fact")
        proc = subprocess.run(
            [KOVA_BIN, "verify", str(kova_path), "--json", "--solver", Z3_BIN, "--emit-facts", str(facts_path)],
            text=True, capture_output=True, env=env, timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        facts = json.loads(facts_path.read_text(encoding="utf-8"))
        self.assertTrue(facts["functions"], f"expected published store fact function, got {facts}")
        store_facts = [
            f for f in facts["functions"][0]["facts"]
            if f["vc_goal"] == "index_bounds_store" and f["fact"] == "proved_in_bounds"
        ]
        self.assertTrue(store_facts, f"expected index_bounds_store proved_in_bounds fact, got {facts}")
        self.assertRegex(store_facts[0]["site_key"], re.compile(r"^[0-9a-f]{64}$"))
        self.assertRegex(store_facts[0]["vc_key"], re.compile(r"^[0-9a-f]{64}$"))


if __name__ == "__main__":
    unittest.main()
