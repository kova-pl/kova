#!/usr/bin/env python3
"""End-to-end CLI tests for KOV-1588 (RFC 0057 / RFC 0043 R5):
Unified Read-Side ImplementationTask Protocol on `kova inspect ai-context`
and RTS/Lease-aligned `kova holes --json`.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_DIR = ROOT / "tests" / "fixtures" / "impl_task"


def resolve_compiler() -> str:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        return env_bin
    for candidate in (
        ROOT / "build" / "mega-proto-replay" / "kova.exe",
        ROOT / "build" / "mega-proto-replay" / "kova",
        ROOT / "build" / "kova.exe",
        ROOT / "build" / "kova",
    ):
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError("KOVA_BIN is not set and no built kova binary was found")


BASE_TASK_SRC = """\
package impl_task_demo

pub struct WindowConfig {
    pub limit: i64,
    pub burst: i64,
}

/// Pure helper computing effective quota.
@pure
@no_alloc
pub fn effective_quota(cfg: WindowConfig) -> i64 {
    return cfg.limit + cfg.burst
}

/// Select the primary borrowed payload slice based on routing flag.
/// @intent: Route payload without copying caller memory.
/// @perf: O(1) branch with zero heap allocation.
/// @safety: Returned slice borrows strictly from caller inputs.
/// @verify([check_router_smoke])
@pure
@no_alloc
pub fn pick_payload(primary: []u8, backup: []u8, use_primary: bool) -> []u8 {
    if use_primary {
        return primary
    }
    return primary
}

/// Compute allowed tokens using 1-hop dependency `effective_quota`.
/// @intent: Enforce bounded window quota.
/// @verify([check_quota_smoke])
@pure
@no_alloc
pub fn compute_allowed(cfg: WindowConfig, used: i64) -> i64 {
    let cap = effective_quota(cfg)
    if used >= cap {
        return 0
    }
    return cap - used
}

@test
fn check_router_smoke() {
    let a: [u8; 2] = [1, 2]
    let b: [u8; 2] = [3, 4]
    let out = pick_payload(a[0..2], b[0..2], true)
    assert_eq(out.len(), 2)
}

@test
fn check_quota_smoke() {
    let cfg = WindowConfig { limit: 10, burst: 5 }
    assert_eq(compute_allowed(cfg, 4), 11)
}

fn main() {
    let cfg = WindowConfig { limit: 10, burst: 5 }
    let _ = compute_allowed(cfg, 1)
}
"""

HOLE_TASK_SRC = """\
package impl_task_holes

pub struct RateBudget {
    pub cap: i64,
}

@pure
pub fn read_cap(b: RateBudget) -> i64 {
    return b.cap
}

/// Complete remaining budget computation.
/// @intent: Return remaining capacity clamped at zero.
/// @verify([verify_remaining_hole])
pub fn remaining_budget(b: RateBudget, used: i64) -> i64 {
    let total = read_cap(b)
    return todo("implement clamped remaining budget")
}

/// Hole returning borrowed slice (tests conservative incomplete_hole borrow mask).
pub fn choose_slice_hole(first: []u8, second: []u8) -> []u8 {
    return todo("choose slice based on header")
}

@test
fn verify_remaining_hole() {
    let b = RateBudget { cap: 8 }
    let _ = remaining_budget(b, 2)
}

fn main() {}
"""


class Kov1588ImplementationTaskTests(unittest.TestCase):
    compiler: str = ""

    @classmethod
    def setUpClass(cls) -> None:
        cls.compiler = resolve_compiler()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="kova-kov1588-")
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, name: str, text: str) -> Path:
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
        return p

    def run_kova(self, *args: object, check_status: int | None = 0) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            [self.compiler, *[str(a) for a in args]],
            cwd=self.dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
        if check_status is not None:
            self.assertEqual(
                res.returncode,
                check_status,
                f"args={args}\nstdout={res.stdout}\nstderr={res.stderr}",
            )
        return res

    def inspect_json(self, path: Path, *extra: str) -> dict:
        res = self.run_kova("inspect", "ai-context", str(path), "--format=json", *extra)
        return json.loads(res.stdout)

    def test_unified_implementation_task_payload_and_legacy_compat(self) -> None:
        src = self.write("demo.kova", BASE_TASK_SRC)
        data = self.inspect_json(
            src,
            "--symbol", "compute_allowed",
            "--goal", "Optimize quota check",
            "--baseline", "rev-abc123",
            "--budget-tokens", "2048",
            "--allow-write", "demo.kova#impl_task_demo.compute_allowed:body",
            "--protect", "demo.kova#impl_task_demo.compute_allowed:contract,std/**",
            "--acceptance", "kova check demo.kova,kova test demo.kova",
            "--api-contracts", str(FIXTURE_DIR / "api_contracts_fresh.json"),
        )

        # Legacy consumer compatibility: all existing top-level keys stay intact,
        # and top-level `doc_tags` MUST stay absent unless `--doc-tags` is explicitly requested.
        for key in ("package", "file", "symbols", "call_graph", "inferred_effects", "imports", "body_facts_available"):
            self.assertIn(key, data)
        self.assertIs(data["body_facts_available"], True)
        self.assertNotIn("doc_tags", data)

        task = data["implementation_task"]
        self.assertEqual(task["schema"], "kova.implementation-task.v1")
        self.assertFalse(task["read_only"])
        self.assertEqual(task["goal"], "Optimize quota check")
        self.assertEqual(task["baseline"]["revision"], "rev-abc123")
        self.assertEqual(task["baseline"]["package"], "impl_task_demo")
        self.assertEqual(len(task["baseline"]["source_digest"]), 64)

        tgt = task["target"]
        self.assertTrue(tgt["found"])
        self.assertEqual(tgt["symbol"], "compute_allowed")
        self.assertEqual(tgt["qualified_name"], "impl_task_demo.compute_allowed")
        self.assertEqual(len(tgt["expected_body_hash"]), 64)
        self.assertEqual(len(tgt["expected_contract_hash"]), 64)
        self.assertIn("@pure", tgt["contract_hash_inputs"]["attributes"])
        self.assertIn("@no_alloc", tgt["contract_hash_inputs"]["attributes"])
        self.assertTrue(any("@intent:" in d for d in tgt["contract_hash_inputs"]["doc_contracts"]))

        # 1-hop declaration slice contains both called fn `effective_quota` and referenced struct `WindowConfig` with fields & effects.
        sl = task["declaration_slice"]
        self.assertEqual(sl["hops"], 1)
        deps_by_sym = {d["symbol"]: d for d in sl["dependencies"]}
        self.assertIn("effective_quota", deps_by_sym)
        self.assertIn("pure", deps_by_sym["effective_quota"]["effect_closure"]["declared_effects"])
        self.assertEqual(deps_by_sym["effective_quota"]["effect_closure"]["l3_entry_abi"], "direct")
        self.assertIn("WindowConfig", deps_by_sym)
        self.assertIn("limit: i64", deps_by_sym["WindowConfig"]["fields"])
        self.assertIn("burst: i64", deps_by_sym["WindowConfig"]["fields"])

        # Allowed vs protected write scope, budget, acceptance commands, RTS covering_tests, 4D suggested_lease.
        self.assertEqual(task["scope"]["allowed_write"], ["demo.kova#impl_task_demo.compute_allowed:body"])
        self.assertIn("std/**", task["scope"]["protected"])
        self.assertEqual(task["budget"]["max_tokens"], 2048)
        self.assertFalse(task["budget"]["truncated"])
        self.assertEqual(task["acceptance_commands"], ["kova check demo.kova", "kova test demo.kova"])
        self.assertIn("check_quota_smoke", task["covering_tests"])
        lease = task["suggested_lease"]
        self.assertEqual(lease["package"], "impl_task_demo")
        self.assertEqual(lease["symbol"], "impl_task_demo.compute_allowed")
        self.assertEqual(lease["scope"], "body_only")
        self.assertEqual(lease["expected_body_hash"], tgt["expected_body_hash"])
        self.assertEqual(lease["expected_contract_hash"], tgt["expected_contract_hash"])

        # Fresh offline RFC 0043 R5 API contract fixture.
        ac = task["api_contracts"]
        self.assertEqual(ac["schema"], "kova.api-contract-ref.v1")
        self.assertEqual(ac["freshness"], "fresh")
        self.assertIn("std.sync.Mutex.with_lock", ac["recommended_symbol_ids"])
        self.assertEqual(task["missing_context"], [])

        # `--slim` stays compact and omits `implementation_task` for legacy slim consumers.
        slim = json.loads(self.run_kova("inspect", "ai-context", str(src), "--slim", "--format=json").stdout)
        self.assertNotIn("implementation_task", slim)

    def test_stateless_dual_hash_cas_and_return_borrow_mask_sensitivity(self) -> None:
        src1 = self.write("cas1.kova", BASE_TASK_SRC)
        t1 = self.inspect_json(src1, "--symbol", "pick_payload")["implementation_task"]["target"]
        t1_repeat = self.inspect_json(src1, "--symbol", "pick_payload")["implementation_task"]["target"]

        # Deterministic across identical invocations.
        self.assertEqual(t1["expected_body_hash"], t1_repeat["expected_body_hash"])
        self.assertEqual(t1["expected_contract_hash"], t1_repeat["expected_contract_hash"])
        # Initially returns `primary` (param 0 => bit 0 == 1) on both branches.
        self.assertEqual(t1["borrow_summary"]["return_borrow_mask"], 1)
        self.assertEqual(t1["borrow_summary"]["borrowed_params"], ["primary"])

        # 1. Non-borrow body edit on `compute_allowed` changes ONLY `expected_body_hash`, preserving `expected_contract_hash`.
        c_orig = self.inspect_json(src1, "--symbol", "compute_allowed")["implementation_task"]["target"]
        src_body_edit = self.write(
            "cas_body.kova",
            BASE_TASK_SRC.replace("return cap - used", "let rem = cap - used\n    return rem"),
        )
        c_body = self.inspect_json(src_body_edit, "--symbol", "compute_allowed")["implementation_task"]["target"]
        self.assertNotEqual(c_orig["expected_body_hash"], c_body["expected_body_hash"])
        self.assertEqual(c_orig["expected_contract_hash"], c_body["expected_contract_hash"])

        # 2. Prose-only `///` edit preserves `expected_contract_hash`.
        src_prose = self.write(
            "cas_prose.kova",
            BASE_TASK_SRC.replace(
                "Select the primary borrowed payload slice based on routing flag.",
                "Select the primary borrowed payload slice (updated human prose).",
            ),
        )
        t_prose = self.inspect_json(src_prose, "--symbol", "pick_payload")["implementation_task"]["target"]
        self.assertEqual(t1["expected_contract_hash"], t_prose["expected_contract_hash"])

        # 3. NAIL-1 `return_borrow_mask` edit with IDENTICAL signature (`return primary` -> `return backup` in else branch)!
        #    Must change `return_borrow_mask` from 1 (`{primary}`) to 3 (`{primary, backup}`) AND change `expected_contract_hash`!
        src_borrow = self.write(
            "cas_borrow.kova",
            BASE_TASK_SRC.replace("    }\n    return primary\n}", "    }\n    return backup\n}"),
        )
        t_borrow = self.inspect_json(src_borrow, "--symbol", "pick_payload")["implementation_task"]["target"]
        self.assertEqual(t_borrow["signature"], t1["signature"])
        self.assertEqual(t_borrow["borrow_summary"]["return_borrow_mask"], 3)
        self.assertEqual(t_borrow["borrow_summary"]["borrowed_params"], ["primary", "backup"])
        self.assertNotEqual(t1["expected_contract_hash"], t_borrow["expected_contract_hash"])
        self.assertNotEqual(t1["expected_body_hash"], t_borrow["expected_body_hash"])

        # 4. Signature edit changes `expected_contract_hash`.
        src_sig = self.write(
            "cas_sig.kova",
            BASE_TASK_SRC.replace("use_primary: bool", "prefer_primary: bool").replace("if use_primary", "if prefer_primary"),
        )
        t_sig = self.inspect_json(src_sig, "--symbol", "pick_payload")["implementation_task"]["target"]
        self.assertNotEqual(t1["expected_contract_hash"], t_sig["expected_contract_hash"])

        # 5. Contract attribute edit (`@no_alloc` -> `@no_alloc\n@no_suspend`) changes `expected_contract_hash`.
        src_attr = self.write(
            "cas_attr.kova",
            BASE_TASK_SRC.replace("@pure\n@no_alloc\npub fn pick_payload", "@pure\n@no_alloc\n@no_suspend\npub fn pick_payload"),
        )
        t_attr = self.inspect_json(src_attr, "--symbol", "pick_payload")["implementation_task"]["target"]
        self.assertNotEqual(t1["expected_contract_hash"], t_attr["expected_contract_hash"])

        # 6. Structured `/// @intent|@perf|@safety|@verify` doc contract edits each change `expected_contract_hash`.
        for old, new in [
            ("@intent: Route payload without copying caller memory.", "@intent: Route payload with fallback selection."),
            ("@perf: O(1) branch with zero heap allocation.", "@perf: Branchless O(1) selection."),
            ("@safety: Returned slice borrows strictly from caller inputs.", "@safety: Caller must keep both slices alive."),
            ("@verify([check_router_smoke])", "@verify([check_router_smoke, check_quota_smoke])"),
        ]:
            src_doc = self.write("cas_doc.kova", BASE_TASK_SRC.replace(old, new))
            t_doc = self.inspect_json(src_doc, "--symbol", "pick_payload")["implementation_task"]["target"]
            self.assertNotEqual(t1["expected_contract_hash"], t_doc["expected_contract_hash"], f"failed for {old}")

    def test_offline_api_contract_fixtures_stale_and_unknown(self) -> None:
        src = self.write("api_ref.kova", BASE_TASK_SRC)

        stale = self.inspect_json(
            src, "--symbol", "compute_allowed",
            "--api-contracts", str(FIXTURE_DIR / "api_contracts_stale.json"),
        )["implementation_task"]
        self.assertEqual(stale["api_contracts"]["freshness"], "stale")
        self.assertIn("std.sync.Mutex.with_lock", stale["api_contracts"]["recommended_symbol_ids"])
        self.assertNotIn("std.sync.Mutex.lock_raw", stale["api_contracts"]["recommended_symbol_ids"])
        self.assertTrue(any("stale" in m["kind"] for m in stale["missing_context"]))

        unk = self.inspect_json(
            src, "--symbol", "compute_allowed",
            "--api-contracts", str(FIXTURE_DIR / "api_contracts_unknown.json"),
        )["implementation_task"]
        self.assertEqual(unk["api_contracts"]["freshness"], "unknown")
        self.assertTrue(any("unknown" in m["kind"] for m in unk["missing_context"]))

        missing_fix = self.inspect_json(
            src, "--symbol", "compute_allowed",
            "--api-contracts", str(self.dir / "does_not_exist.json"),
        )["implementation_task"]
        self.assertEqual(missing_fix["api_contracts"]["freshness"], "unknown")
        self.assertTrue(any(m["kind"] == "api_contract_fixture_unavailable" for m in missing_fix["missing_context"]))

        corrupt_path = self.write("corrupt_contracts.json", "{not valid json")
        corrupt = self.inspect_json(
            src, "--symbol", "compute_allowed",
            "--api-contracts", str(corrupt_path),
        )["implementation_task"]
        self.assertEqual(corrupt["api_contracts"]["freshness"], "unknown")
        self.assertTrue(any(m["kind"] == "api_contract_fixture_malformed" for m in corrupt["missing_context"]))

    def test_typed_holes_and_kova_holes_json_alignment(self) -> None:
        src = self.write("holes_demo.kova", HOLE_TASK_SRC)

        insp = self.inspect_json(src, "--symbol", "remaining_budget")
        task = insp["implementation_task"]
        self.assertEqual(len(task["holes"]), 1)
        h_insp = task["holes"][0]
        self.assertEqual(h_insp["symbol"], "remaining_budget")
        self.assertEqual(h_insp["message"], "implement clamped remaining budget")
        self.assertEqual(h_insp["expected_type"], "i64")
        self.assertTrue(any("total: i64" in b for b in h_insp["local_bindings"]))
        self.assertIn("verify_remaining_hole", h_insp["covering_tests"])
        self.assertEqual(h_insp["suggested_lease"]["symbol"], "impl_task_holes.remaining_budget")
        self.assertEqual(h_insp["suggested_lease"]["scope"], "body_only")

        # `kova holes --json` MUST stay aligned on hole_id, expected_type, covering_tests, suggested_lease.
        holes_out = json.loads(self.run_kova("holes", str(src), "--symbol", "remaining_budget", "--json").stdout)
        self.assertEqual(holes_out["command"], "holes")
        self.assertEqual(len(holes_out["holes"]), 1)
        h_cli = holes_out["holes"][0]
        self.assertEqual(h_cli["hole_id"], h_insp["hole_id"])
        self.assertEqual(h_cli["expected_type"], h_insp["expected_type"])
        self.assertEqual(h_cli["covering_tests"], h_insp["covering_tests"])
        self.assertEqual(h_cli["suggested_lease"], h_insp["suggested_lease"])

        # Borrowed-slice hole surfaces conservative `return_borrow_mask` (both params bits 0|1 == 3) + provenance `incomplete_hole`.
        insp_slice = self.inspect_json(src, "--symbol", "choose_slice_hole")["implementation_task"]
        self.assertEqual(insp_slice["target"]["borrow_summary"]["return_borrow_mask"], 3)
        self.assertEqual(insp_slice["target"]["borrow_summary"]["provenance"], "incomplete_hole")

    def test_read_only_missing_context_and_budget_truncation(self) -> None:
        src = self.write("ro.kova", BASE_TASK_SRC)

        # Read-only request disables write scope and switches suggested_lease to `read_only`.
        ro = self.inspect_json(src, "--symbol", "compute_allowed", "--read-only", "--budget-tokens", "32")["implementation_task"]
        self.assertTrue(ro["read_only"])
        self.assertEqual(ro["scope"]["allowed_write"], [])
        self.assertEqual(ro["suggested_lease"]["scope"], "read_only")
        self.assertEqual(ro["suggested_lease"]["write_set"], [])
        self.assertTrue(ro["budget"]["truncated"])

        # Unknown `--symbol` reports explicit missing_context rather than silently succeeding as found.
        unknown_sym = self.inspect_json(src, "--symbol", "nonexistent_symbol")["implementation_task"]
        self.assertFalse(unknown_sym["target"]["found"])
        self.assertTrue(any(m["kind"] == "target_symbol_not_found" for m in unknown_sym["missing_context"]))

        # Broken program reports `body_facts_available: false`, `["UNKNOWN"]`, and explicit `missing_context`.
        broken = self.write(
            "broken.kova",
            "package broken_task\npub fn f(x: i64) -> i64 { return missing_fn(x) }\n",
        )
        broken_data = self.inspect_json(broken, "--symbol", "f")
        self.assertIs(broken_data["body_facts_available"], False)
        self.assertEqual(broken_data["inferred_effects"], ["UNKNOWN"])
        self.assertEqual(broken_data["call_graph"], ["UNKNOWN"])
        self.assertEqual(broken_data["imports"], ["UNKNOWN"])
        self.assertTrue(
            any(m["kind"] == "semantic_analysis_incomplete" for m in broken_data["implementation_task"]["missing_context"])
        )


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-") and Path(sys.argv[1]).is_file():
        os.environ.setdefault("KOVA_BIN", sys.argv.pop(1))
    unittest.main()
