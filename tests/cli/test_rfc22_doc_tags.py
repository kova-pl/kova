#!/usr/bin/env python3
"""End-to-end CLI tests for RFC-0022 (KOV-253): Agent-Oriented Structured Doc Comments."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


def resolve_compiler() -> str:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        return env_bin
    root = Path(__file__).resolve().parents[2]
    for candidate in (
        root / "build" / "local-dev" / "kova",
        root / "build" / "macos-arm64-release" / "kova",
        root / "build" / "stage1-bin" / "kova",
        root / "build" / "kova",
    ):
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError("KOVA_BIN is not set and no built kova binary was found")


VALID_ALL_TAGS_SRC = """\
//! @invariant(.unverified): Module maintains deterministic ordering across calls.
//! Regular module prose with a fenced code example:
//! ```kova
//! @pure
//! @derive(Debug)
//! struct Example { x: i64 }
//! ```
package rfc22_demo

/// Helper struct used as a valid ref anchor.
pub struct QueueState {
    pub len: i64,
    pub cap: i64,
}

/// Core dequeue operation.
/// @invariant(refs: [QueueState]): len never exceeds cap.
/// @hazard(.bounds, verify: [test_queue_pop]): index must remain within ring capacity.
/// @hazard(.concurrency, .unverified): caller must serialize concurrent pop calls.
/// @hazard(.perf, refs: [QueueState]): hot path must avoid heap allocation.
/// @hazard(.security, .unverified): validate untrusted lengths before indexing.
/// @hazard(.unsafe, .unverified): raw pointer access requires initialized slot.
/// @hazard(.wire_compat, refs: [QueueState]): field layout is pinned to v1 wire ABI.
/// @hazard(.legacy_workaround, .unverified): retains legacy sentinel value 0 for empty.
/// @rejected(blocked_by: [QueueState]): lock-free ring rejected due to ABA without epoch gc.
/// @verify([test_queue_pop])
@allow(
    W1210,
    reason: "multiline annotation must not drop attached doc comments"
)
pub fn pop_slot(state: QueueState) -> i64 {
    return state.len
}

/// Non-test helper function (must be rejected as @verify target).
pub fn helper_not_test() -> i64 {
    return 7
}

@test
fn test_queue_pop() {
    let q = QueueState { len: 1, cap: 4 }
    assert_eq(pop_slot(q), 1)
}

@test
fn test_queue_pop_alt() {
    let q = QueueState { len: 2, cap: 4 }
    assert_eq(pop_slot(q), 2)
}

fn main() {
    let q = QueueState { len: 0, cap: 4 }
    let _ = pop_slot(q)
}
"""


class Rfc22DocTagsTests(unittest.TestCase):
    compiler: str = ""

    @classmethod
    def setUpClass(cls) -> None:
        cls.compiler = resolve_compiler()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="kova-rfc22-")
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def run_kova(self, *args: object, check_status: int | None = 0) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            [self.compiler, *[str(a) for a in args]],
            cwd=self.dir,
            capture_output=True,
            text=True,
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

    def test_explain_cards_w1400_to_w1404(self) -> None:
        expected = {
            "W1400": "doc_tag_unresolved_ref",
            "W1401": "doc_tag_invalid_verify",
            "W1402": "doc_tag_missing_anchor",
            "W1403": "doc_tag_unknown_kind",
            "W1404": "doc_tag_malformed",
        }
        for code, slug in expected.items():
            res = self.run_kova("explain", code)
            card = json.loads(res.stdout)
            self.assertEqual(card["schema"], "kova.diag-explain.v1")
            self.assertEqual(card["code"], code)
            self.assertEqual(card["slug"], slug)
            self.assertEqual(card["status"], "active")
            size = sum(len(card[k].encode("utf-8")) for k in ("invariant", "wrong", "right"))
            self.assertLessEqual(size, 250, f"{code} card exceeds 250 bytes: {size}")

    def test_sema_json_polarity_multiline_and_provenance(self) -> None:
        src = self.write("valid.kova", VALID_ALL_TAGS_SRC)
        res = self.run_kova("check", src, "--emit-sema-json")
        data = json.loads(res.stdout)

        dt = data["doc_tags"]
        self.assertEqual(dt["schema"], "doc_tags/1")
        self.assertEqual(len(dt["contract_digest"]), 64)

        # Polarity separation: positive = @invariant only; negative = @hazard + @rejected only.
        self.assertTrue(dt["positive"])
        self.assertTrue(all(t["tag"] == "invariant" and t["polarity"] == "positive" for t in dt["positive"]))
        self.assertTrue(dt["negative"])
        self.assertTrue(all(t["tag"] in ("hazard", "rejected") and t["polarity"] == "negative" for t in dt["negative"]))
        self.assertTrue(dt["verify"])
        self.assertTrue(all(t["tag"] == "verify" and t["polarity"] == "verify" for t in dt["verify"]))

        # Verify all 7 closed hazard kinds parsed cleanly under multiline @allow(...)!
        hazard_kinds = {t["hazard_kind"] for t in dt["negative"] if t["tag"] == "hazard"}
        self.assertEqual(
            hazard_kinds,
            {"bounds", "concurrency", "perf", "security", "unsafe", "wire_compat", "legacy_workaround"},
        )

        # Verify objective compiler-derived provenance (never author-asserted):
        pop_inv = [t for t in dt["positive"] if t["symbol"] == "pop_slot"][0]
        self.assertEqual(pop_inv["provenance"], "verified_test")
        mod_inv = [t for t in dt["positive"] if t["symbol"] == "<module>"][0]
        self.assertEqual(mod_inv["provenance"], "unverified")
        self.assertTrue(mod_inv["unverified"])

        # Zero W1400-W1404 diagnostics (including zero false positives on fenced @pure/@derive!).
        w14 = [d for d in data["diagnostics"] if d["code"].startswith("W14")]
        self.assertEqual(w14, [], f"unexpected W14xx diagnostics: {w14}")

        # Verify multiline @allow(...) did NOT drop doc comments on pop_slot!
        pop_sym = [s for s in data["symbols"] if s["name"] == "pop_slot"][0]
        self.assertIn("Core dequeue operation.", pop_sym["doc"])
        self.assertEqual(pop_sym["doc_tags"]["schema"], "doc_tags/1")

    def test_contract_digest_sensitivity_and_determinism(self) -> None:
        src1 = self.write("digest1.kova", VALID_ALL_TAGS_SRC)
        d1 = json.loads(self.run_kova("check", src1, "--emit-sema-json").stdout)["doc_tags"]["contract_digest"]
        d1_again = json.loads(self.run_kova("check", src1, "--emit-sema-json").stdout)["doc_tags"]["contract_digest"]
        self.assertEqual(d1, d1_again)

        # Prose-only edit outside structured tags must preserve contract_digest.
        prose_edited = VALID_ALL_TAGS_SRC.replace("Core dequeue operation.", "Core dequeue operation (updated prose).")
        src_prose = self.write("digest_prose.kova", prose_edited)
        d_prose = json.loads(self.run_kova("check", src_prose, "--emit-sema-json").stdout)["doc_tags"]["contract_digest"]
        self.assertEqual(d1, d_prose)

        # Editing an .unverified guardrail MUST change contract_digest.
        unver_edited = VALID_ALL_TAGS_SRC.replace(
            "caller must serialize concurrent pop calls.",
            "caller must hold mutex before calling pop.",
        )
        src_unver = self.write("digest_unver.kova", unver_edited)
        d_unver = json.loads(self.run_kova("check", src_unver, "--emit-sema-json").stdout)["doc_tags"]["contract_digest"]
        self.assertNotEqual(d1, d_unver)

        # Editing a @verify target MUST change contract_digest.
        verify_edited = VALID_ALL_TAGS_SRC.replace("@verify([test_queue_pop])", "@verify([test_queue_pop_alt])")
        src_ver = self.write("digest_ver.kova", verify_edited)
        d_ver = json.loads(self.run_kova("check", src_ver, "--emit-sema-json").stdout)["doc_tags"]["contract_digest"]
        self.assertNotEqual(d1, d_ver)

    def test_anti_rot_lints_w1400_to_w1404_and_agent_deny(self) -> None:
        bad_src = """\
package lint_demo

pub fn helper_fn() -> i64 { return 1 }

/// @invariant(refs: [NoSuchSymbol]): references missing symbol.
/// @rejected(blocked_by: [MissingBlocker]): blocked by missing symbol.
/// @verify([helper_fn])
/// @verify([missing_test_fn])
/// @invariant: missing verifiable anchor and not marked unverified.
/// @todo: cut tag must be rejected.
/// @intent: cut tag must be rejected.
/// @perf: cut tag must be rejected.
/// @safety: cut tag must be rejected.
/// @verify_with([helper_fn]): cut tag must be rejected.
/// @param x: cut tag must be rejected.
/// @returns: cut tag must be rejected.
/// @canon: cut tag must be rejected.
/// @task: cut tag must be rejected.
/// @hazard(.memory, .unverified): unknown hazard kind must be rejected.
/// @hazard(.bounds):
/// @rejected:
/// @invariant(.verified): author-written .verified is forbidden.
/// @hazard(.unsafe, provenance: .verified): author provenance is forbidden.
/// @hazard: missing required hazard kind.
/// @verify([])
pub fn bad_target() -> i64 {
    return helper_fn()
}

/// @invariant: missing verifiable anchor and not marked unverified.
pub fn unanchored_target() -> i64 {
    return 2
}

fn main() {
    let _ = bad_target()
    let _ = unanchored_target()
}
"""
        src = self.write("bad_tags.kova", bad_src)
        # Normal `kova lint --format=json` emits all 5 warning codes.
        lint_res = self.run_kova("lint", src, "--format=json", "--no-baseline")
        report = json.loads(lint_res.stdout)
        codes = {w["code"] for w in report["warnings"]}
        self.assertTrue({"W1400", "W1401", "W1402", "W1403", "W1404"} <= codes, f"got codes: {codes}")
        # Verify every cut tag triggers W1403.
        w1403_msgs = [w["message"] for w in report["warnings"] if w["code"] == "W1403"]
        for cut in ("@todo", "@intent", "@perf", "@safety", "@verify_with", "@param", "@returns", "@canon", "@task"):
            self.assertTrue(any(cut in m for m in w1403_msgs), f"missing W1403 for cut tag {cut}: {w1403_msgs}")
        self.assertTrue(any(".memory" in m for m in w1403_msgs), f"missing W1403 for unknown hazard kind: {w1403_msgs}")

        # Verify empty-body negative tags were NOT emitted as valid negative guardrails in sema_json!
        sema = json.loads(self.run_kova("check", src, "--emit-sema-json").stdout)
        for neg in sema["doc_tags"]["negative"]:
            self.assertTrue(neg["body"].strip(), f"empty-body negative tag leaked: {neg}")

        # `kova lint --preset=agent` MUST deny W1400-W1404 (exit code 1, agent_deny: true).
        agent_lint = self.run_kova("lint", src, "--preset=agent", "--format=json", "--no-baseline", check_status=1)
        agent_report = json.loads(agent_lint.stdout)
        w14_warnings = [w for w in agent_report["warnings"] if w["code"].startswith("W14")]
        self.assertTrue(w14_warnings)
        self.assertTrue(all(w["denied"] for w in w14_warnings), w14_warnings)

    def test_driver_doc_and_inspect_doc_tags(self) -> None:
        src = self.write("doc_surface.kova", VALID_ALL_TAGS_SRC)

        # kova doc --json emits doc_tags/1 and contract digest.
        doc_json = json.loads(self.run_kova("doc", src, "--json").stdout)
        payload = doc_json["payload"]
        self.assertEqual(payload["doc_tags_schema"], "doc_tags/1")
        mod = payload["modules"][0]
        self.assertEqual(mod["doc_tags"]["schema"], "doc_tags/1")
        self.assertEqual(len(mod["doc_tags_contract_digest"]), 64)
        pop = [s for s in payload["symbols"] if s["name"] == "pop_slot"][0]
        self.assertEqual(pop["doc_tags"]["schema"], "doc_tags/1")
        self.assertIn("Core dequeue operation.", pop["doc"])

        # kova doc Markdown & HTML render guardrails cleanly and escape HTML.
        md = self.run_kova("doc", src).stdout
        self.assertIn("@hazard(.bounds)", md)
        self.assertIn("@rejected", md)

        html_src = self.write(
            "xss.kova",
            'package xss\n/// @hazard(.security, .unverified): avoid <script>alert("x")</script>\npub fn f() {}\n',
        )
        html_dir = self.dir / "html_out"
        self.run_kova("doc", html_src, "--html", "-o", html_dir)
        html_page = (html_dir / "xss.html").read_text(encoding="utf-8")
        self.assertNotIn("<script>alert", html_page)
        self.assertIn("&lt;script&gt;alert", html_page)

        # kova inspect ai-context --symbol pop_slot --doc-tags --format=json
        insp = json.loads(
            self.run_kova("inspect", "ai-context", src, "--symbol", "pop_slot", "--doc-tags", "--format=json").stdout
        )
        self.assertEqual(insp["doc_tags"]["schema"], "doc_tags/1")
        self.assertEqual(insp["doc_tags"]["symbol"], "pop_slot")
        self.assertTrue(all(t["symbol"] == "pop_slot" for t in insp["doc_tags"]["positive"]))
        self.assertTrue(all(t["symbol"] == "pop_slot" for t in insp["doc_tags"]["negative"]))
        self.assertTrue(all(t["symbol"] == "pop_slot" for t in insp["doc_tags"]["verify"]))

        # Without --doc-tags, inspect ai-context omits doc_tags.
        insp_plain = json.loads(
            self.run_kova("inspect", "ai-context", src, "--symbol", "pop_slot", "--format=json").stdout
        )
        self.assertNotIn("doc_tags", insp_plain)

        # Text mode with --doc-tags prints doc_tags/1 summary.
        insp_text = self.run_kova("inspect", "ai-context", src, "--symbol", "pop_slot", "--doc-tags").stdout
        self.assertIn("doc_tags/1", insp_text)
        self.assertIn("@hazard(.bounds)", insp_text)

    def test_experimental_doc_diag_budget_and_hint_isolation(self) -> None:
        sentinel_body = "UNIQUE_BODY_SENTINEL_MUST_NEVER_APPEAR_IN_PAGE_ZERO_XYZ987"
        err_src = self.write(
            "diag_case.kova",
            f"""\
package diag_case

/// @hazard(.concurrency, .unverified): {sentinel_body}
/// @invariant(.unverified): SECOND_BODY_SENTINEL_ALSO_FORBIDDEN_ABC123
pub fn broken_fn() -> i64 {{
    return nonexistent_var_xyz
}}

fn main() {{ let _ = broken_fn() }}
""",
        )
        # Reject --experimental-doc-diag without --format=agent.
        self.run_kova("check", err_src, "--experimental-doc-diag", check_status=2)

        # Baseline Page 0 without --experimental-doc-diag.
        base = self.run_kova("check", "--format=agent", err_src, check_status=1)
        self.assertLessEqual(len(base.stdout.encode("utf-8")), 1024)
        base_lines = [json.loads(line) for line in base.stdout.strip().splitlines()]
        base_rec = base_lines[0]
        self.assertNotIn("doc_ref", base_rec)
        self.assertNotIn("doc_guardrails", base_rec)

        # With --experimental-doc-diag:
        exp = self.run_kova("check", "--format=agent", "--experimental-doc-diag", err_src, check_status=1)
        self.assertLessEqual(len(exp.stdout.encode("utf-8")), 1024)
        # 0 bytes of doc comment body in Page 0!
        self.assertNotIn(sentinel_body, exp.stdout)
        self.assertNotIn("SECOND_BODY_SENTINEL_ALSO_FORBIDDEN_ABC123", exp.stdout)

        exp_lines = [json.loads(line) for line in exp.stdout.strip().splitlines()]
        exp_rec = exp_lines[0]
        # NEVER touch "hint"!
        self.assertEqual(exp_rec.get("hint"), base_rec.get("hint"))
        # Compact structured doc_ref emitted!
        self.assertIn("doc_ref", exp_rec, exp_rec)
        self.assertEqual(exp_rec["doc_ref"]["sym"], "broken_fn")
        self.assertEqual(exp_rec["doc_ref"]["n"], 2)
        self.assertIn("hazard.concurrency", exp_rec["doc_ref"]["tags"])
        self.assertIn("invariant", exp_rec["doc_ref"]["tags"])

        # Tight-budget degradation test: fill Page 0 with 4 distinct errors so full doc_ref
        # cannot fit on all lines and degrades cleanly to doc_guardrails:N within 1024 B!
        tight_parts = ["package tight_budget\n"]
        for i in range(5):
            tight_parts.append(
                f"/// @hazard(.bounds, .unverified): {sentinel_body}_{i}\n"
                f"/// @hazard(.concurrency, .unverified): extra_body_{i}\n"
                f"/// @hazard(.perf, .unverified): perf_body_{i}\n"
                f"/// @hazard(.security, .unverified): sec_body_{i}\n"
                f"/// @hazard(.unsafe, .unverified): unsafe_body_{i}\n"
                f"/// @rejected(.unverified): rej_body_{i}\n"
                f"pub fn very_long_function_name_for_budget_pressure_case_{i}() -> i64 {{\n"
                f"    return missing_symbol_budget_pressure_case_{i}\n"
                f"}}\n"
            )
        tight_src = self.write("tight_budget_pressure_file_name_for_page0.kova", "".join(tight_parts))
        tight_exp = self.run_kova("check", "--format=agent", "--experimental-doc-diag", tight_src, check_status=1)
        self.assertLessEqual(len(tight_exp.stdout.encode("utf-8")), 1024)
        self.assertNotIn(sentinel_body, tight_exp.stdout)
        tight_recs = [json.loads(line) for line in tight_exp.stdout.strip().splitlines()][:-1]
        self.assertTrue(
            any("doc_guardrails" in r or "doc_ref" in r for r in tight_recs),
            f"expected doc_ref or degraded doc_guardrails in tight budget output: {tight_recs}",
        )

    def test_bmeta_zero_invalidation_and_byte_identical_release_binary(self) -> None:
        code_body = """\
package iso_pkg

{doc_block}
pub fn compute_sum(a: i64, b: i64) -> i64 {{
    return a * 3 + b * 7
}}

fn main() {{
    let x = compute_sum(10, 20)
    assert_eq(x, 170)
}}
"""
        doc_v1 = (
            "/// @hazard(.perf, .unverified): version one comment body\n"
            "/// @invariant(.unverified): first invariant text"
        )
        doc_v2 = (
            "/// @hazard(.bounds, .unverified): completely different version two guardrail text\n"
            "/// @invariant(.unverified): edited second invariant text with extra details"
        )
        src = self.write("iso.kova", code_body.format(doc_block=doc_v1))
        bmeta1 = self.run_kova("check", src, "--emit-bmeta").stdout
        out_bin = self.dir / "iso_release_bin"
        out_obj = self.dir / "iso_release.o"
        self.run_kova("build", src, "--release", "--release-symbols=none", "--emit-obj", "-o", out_obj)
        obj_hash1 = hashlib.sha256(out_obj.read_bytes()).hexdigest()
        self.run_kova("build", src, "--release", "--release-symbols=none", "-o", out_bin)
        bin_hash1 = hashlib.sha256(out_bin.read_bytes()).hexdigest()

        # Edit ONLY the structured doc comments (same line count so line table unaffected too).
        src.write_text(code_body.format(doc_block=doc_v2), encoding="utf-8")
        bmeta2 = self.run_kova("check", src, "--emit-bmeta").stdout
        self.run_kova("build", src, "--release", "--release-symbols=none", "--emit-obj", "-o", out_obj)
        obj_hash2 = hashlib.sha256(out_obj.read_bytes()).hexdigest()
        self.run_kova("build", src, "--release", "--release-symbols=none", "-o", out_bin)
        bin_hash2 = hashlib.sha256(out_bin.read_bytes()).hexdigest()

        self.assertEqual(bmeta1, bmeta2, ".bmeta must NOT change when editing /// @hazard/@invariant comments")
        self.assertEqual(obj_hash1, obj_hash2, "release .o must be byte-identical when editing /// @hazard/@invariant comments")
        self.assertEqual(bin_hash1, bin_hash2, "release binary must be byte-identical when editing /// @hazard/@invariant comments")


if __name__ == "__main__":
    unittest.main()
