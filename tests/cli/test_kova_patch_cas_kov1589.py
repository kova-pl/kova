"""End-to-end CLI & concurrency tests for KOV-1589 entity-level CAS `kova patch`."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


def run_kova(args, cwd=None, temp_dir=None):
    env = os.environ.copy()
    if temp_dir is not None:
        env.update(TMPDIR=str(temp_dir), TEMP=str(temp_dir), TMP=str(temp_dir))
    return subprocess.run(
        [str(KOVA), *args],
        cwd=str(cwd) if cwd else None,
        env=env,
        text=True,
        capture_output=True,
    )


def parse_json_stdout(proc, context=""):
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"Expected JSON stdout ({context}), rc={proc.returncode}\n"
            f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        ) from exc


class KovaPatchCasTest(unittest.TestCase):
    def inspect_symbol(self, path: Path, symbol: str):
        proc = run_kova(["patch", "--inspect", str(path), "--symbol", symbol])
        self.assertEqual(proc.returncode, 0, f"inspect failed: {proc.stdout}\n{proc.stderr}")
        data = parse_json_stdout(proc, f"inspect {symbol}")
        self.assertEqual(data["status"], "ok")
        return data["entity"]

    def test_inspect_and_patch_preserves_comments_and_formatting(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "sample.kova"
            original = (
                "package main\n\n"
                "// Header comment that must stay untouched\n"
                "/* Multi-line\n"
                "   block comment */\n"
                "fn alpha(x: i64) -> i64 {\n"
                "    return x + 1\n"
                "}\n\n"
                "/// Doc comment for beta\n"
                "fn beta(x: i64) -> i64 {\n"
                "    return x * 2\n"
                "}\n\n"
                "// Trailing comment before gamma\n"
                "fn gamma(x: i64) -> i64 {\n"
                "    return alpha(x) + beta(x)\n"
                "}\n\n"
                "fn main() -> i64 {\n"
                "    return gamma(10)\n"
                "}\n"
            )
            src.write_text(original, encoding="utf-8")

            ent = self.inspect_symbol(src, "beta")
            old_body_hash = ent["body_hash"]
            old_contract_hash = ent["contract_hash"]

            proc = run_kova([
                "patch", str(src),
                "--symbol", "beta",
                "--expected-body-hash", old_body_hash,
                "--expected-contract-hash", old_contract_hash,
                "--body", "{\n    return x * 3\n}",
            ])
            self.assertEqual(proc.returncode, 0, f"patch failed: {proc.stdout}\n{proc.stderr}")
            res = parse_json_stdout(proc, "patch beta")
            self.assertEqual(res["status"], "applied")
            self.assertNotEqual(res["new_entity"]["body_hash"], old_body_hash)
            self.assertEqual(res["new_entity"]["contract_hash"], old_contract_hash)

            updated = src.read_text(encoding="utf-8")
            self.assertIn("// Header comment that must stay untouched", updated)
            self.assertIn("/* Multi-line\n   block comment */", updated)
            self.assertIn("/// Doc comment for beta", updated)
            self.assertIn("// Trailing comment before gamma", updated)
            self.assertIn("return x * 3", updated)
            self.assertNotIn("return x * 2", updated)

            chk = run_kova(["check", str(src)])
            self.assertEqual(chk.returncode, 0, f"kova check failed: {chk.stdout}\n{chk.stderr}")

    def test_span_relocator_after_preceding_sibling_shift(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "shift.kova"
            src.write_text(
                "package main\n\n"
                "fn alpha(x: i64) -> i64 {\n"
                "    return x + 1\n"
                "}\n\n"
                "fn beta(y: i64) -> i64 {\n"
                "    return y + 2\n"
                "}\n\n"
                "fn main() -> i64 {\n"
                "    return alpha(1) + beta(2)\n"
                "}\n",
                encoding="utf-8",
            )

            ent_a = self.inspect_symbol(src, "alpha")
            ent_b = self.inspect_symbol(src, "beta")
            old_b_line = ent_b["span"]["start_line"]

            # Agent A expands alpha by 6 extra lines
            proc_a = run_kova([
                "patch", str(src),
                "--symbol", "alpha",
                "--expected-body-hash", ent_a["body_hash"],
                "--body", "{\n    let a = x + 1\n    let b = a + 1\n    let c = b + 1\n    let d = c + 1\n    let e = d + 1\n    let f = e + 1\n    return f\n}",
            ])
            self.assertEqual(proc_a.returncode, 0, proc_a.stdout + proc_a.stderr)
            self.assertEqual(parse_json_stdout(proc_a)["status"], "applied")

            # Agent B patches beta using its original body_hash and old hint line
            proc_b = run_kova([
                "patch", str(src),
                "--symbol", "beta",
                "--expected-body-hash", ent_b["body_hash"],
                "--hint-line", str(old_b_line),
                "--body", "{\n    return y * 10\n}",
            ])
            self.assertEqual(proc_b.returncode, 0, proc_b.stdout + proc_b.stderr)
            res_b = parse_json_stdout(proc_b)
            self.assertEqual(res_b["status"], "applied")
            self.assertTrue(res_b["relocated"])
            self.assertEqual(res_b["line_delta"], 6)

            content = src.read_text(encoding="utf-8")
            self.assertIn("return f", content)
            self.assertIn("return y * 10", content)

    def test_same_entity_cas_conflict_returns_structured_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "conflict.kova"
            src.write_text(
                "package main\n\n"
                "fn compute(x: i64) -> i64 {\n"
                "    return x + 1\n"
                "}\n\n"
                "fn main() -> i64 {\n"
                "    return compute(5)\n"
                "}\n",
                encoding="utf-8",
            )
            ent = self.inspect_symbol(src, "compute")
            stale_hash = ent["body_hash"]

            p1 = run_kova([
                "patch", str(src),
                "--symbol", "compute",
                "--expected-body-hash", stale_hash,
                "--body", "{\n    return x + 100\n}",
            ])
            self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)
            r1 = parse_json_stdout(p1)
            self.assertEqual(r1["status"], "applied")
            new_hash = r1["new_entity"]["body_hash"]

            p2 = run_kova([
                "patch", str(src),
                "--symbol", "compute",
                "--expected-body-hash", stale_hash,
                "--body", "{\n    return x + 200\n}",
            ])
            self.assertEqual(p2.returncode, 1)
            r2 = parse_json_stdout(p2, "cas conflict")
            self.assertEqual(r2["status"], "conflict")
            self.assertEqual(r2["error_code"], "CAS_BODY_HASH_MISMATCH")
            self.assertEqual(r2["expected_body_hash"], stale_hash)
            self.assertEqual(r2["actual_body_hash"], new_hash)
            self.assertIn("current_span", r2)
            self.assertEqual(r2["current_span"]["start_line"], 3)
            self.assertIn("return x + 100", src.read_text(encoding="utf-8"))
            self.assertNotIn("return x + 200", src.read_text(encoding="utf-8"))

            # Contract hash mismatch also returns structured conflict JSON
            p3 = run_kova([
                "patch", str(src),
                "--symbol", "compute",
                "--expected-body-hash", new_hash,
                "--expected-contract-hash", "0" * 64,
                "--body", "{\n    return x + 300\n}",
            ])
            self.assertEqual(p3.returncode, 1)
            r3 = parse_json_stdout(p3, "contract conflict")
            self.assertEqual(r3["status"], "conflict")
            self.assertEqual(r3["error_code"], "CAS_CONTRACT_HASH_MISMATCH")
            self.assertEqual(r3["actual_contract_hash"], ent["contract_hash"])

    def test_cli_and_json_require_body_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "required_hash.kova"
            request = Path(tmp) / "request.json"
            original = "package main\n\nfn main() -> i64 { return 1 }\n"
            replacement = "{ return 2 }"

            for transport in ("cli", "json"):
                src.write_text(original, encoding="utf-8")
                body_hash = self.inspect_symbol(src, "main")["body_hash"]
                for expected in (None, "", body_hash):
                    with self.subTest(transport=transport, expected=expected):
                        if transport == "cli":
                            args = ["patch", str(src), "--symbol", "main", "--body", replacement]
                            if expected is not None:
                                args += ["--expected-body-hash", expected]
                        else:
                            payload = {"file": str(src), "symbol": "main", "mode": "body",
                                       "replacement": replacement}
                            if expected is not None:
                                payload["expected_body_hash"] = expected
                            request.write_text(json.dumps(payload), encoding="utf-8")
                            args = ["patch", "--request", str(request)]
                        proc = run_kova(args)
                        result = parse_json_stdout(proc)
                        if not expected:
                            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                            self.assertEqual(result["error_code"], "EXPECTED_BODY_HASH_REQUIRED")
                            self.assertEqual(src.read_text(encoding="utf-8"), original)
                        else:
                            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                            self.assertEqual(result["status"], "applied")
                            self.assertEqual(src.read_text(encoding="utf-8"),
                                             original.replace("{ return 1 }", replacement))

    def test_dual_agent_concurrent_disjoint_and_same_entity(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dirs = [Path(tmp) / name for name in ("agent-a", "agent-b")]
            for temp_dir in temp_dirs:
                temp_dir.mkdir()

            # 1. Disjoint concurrent patches (3 rounds)
            src = Path(tmp) / "concurrent_disjoint.kova"
            for round_idx in range(3):
                src.write_text(
                    "package main\n\n"
                    "fn left_fn(x: i64) -> i64 {\n"
                    "    return x + 1\n"
                    "}\n\n"
                    "fn right_fn(y: i64) -> i64 {\n"
                    "    return y + 2\n"
                    "}\n\n"
                    "fn main() -> i64 {\n"
                    "    return left_fn(1) + right_fn(2)\n"
                    "}\n",
                    encoding="utf-8",
                )
                ent_l = self.inspect_symbol(src, "left_fn")
                ent_r = self.inspect_symbol(src, "right_fn")
                barrier = threading.Barrier(2)

                def apply_one(sym, h, body, temp_dir):
                    barrier.wait()
                    return run_kova([
                        "patch", str(src),
                        "--symbol", sym,
                        "--expected-body-hash", h,
                        "--body", body,
                    ], temp_dir=temp_dir)

                with ThreadPoolExecutor(max_workers=2) as pool:
                    f1 = pool.submit(
                        apply_one, "left_fn", ent_l["body_hash"],
                        f"{{\n    let v = x + {10 + round_idx}\n    return v\n}}", temp_dirs[0],
                    )
                    f2 = pool.submit(
                        apply_one, "right_fn", ent_r["body_hash"],
                        f"{{\n    let w = y + {20 + round_idx}\n    return w\n}}", temp_dirs[1],
                    )
                    p1, p2 = f1.result(), f2.result()

                self.assertEqual(p1.returncode, 0, f"round {round_idx} left failed: {p1.stdout}\n{p1.stderr}")
                self.assertEqual(p2.returncode, 0, f"round {round_idx} right failed: {p2.stdout}\n{p2.stderr}")
                self.assertEqual(parse_json_stdout(p1)["status"], "applied")
                self.assertEqual(parse_json_stdout(p2)["status"], "applied")
                text = src.read_text(encoding="utf-8")
                self.assertIn(f"let v = x + {10 + round_idx}", text)
                self.assertIn(f"let w = y + {20 + round_idx}", text)

            # 2. Same-entity concurrent race (3 rounds): exactly 1 applied, 1 conflict
            src_race = Path(tmp) / "concurrent_same.kova"
            for round_idx in range(3):
                src_race.write_text(
                    "package main\n\n"
                    "fn shared(x: i64) -> i64 {\n"
                    "    return x\n"
                    "}\n\n"
                    "fn main() -> i64 {\n"
                    "    return shared(1)\n"
                    "}\n",
                    encoding="utf-8",
                )
                ent = self.inspect_symbol(src_race, "shared")
                barrier = threading.Barrier(2)

                def race_one(val, temp_dir):
                    barrier.wait()
                    return run_kova([
                        "patch", str(src_race),
                        "--symbol", "shared",
                        "--expected-body-hash", ent["body_hash"],
                        "--body", f"{{\n    return x + {val}\n}}",
                    ], temp_dir=temp_dir)

                with ThreadPoolExecutor(max_workers=2) as pool:
                    f1 = pool.submit(race_one, 111, temp_dirs[0])
                    f2 = pool.submit(race_one, 222, temp_dirs[1])
                    p1, p2 = f1.result(), f2.result()

                r1 = parse_json_stdout(p1, f"race round {round_idx} p1")
                r2 = parse_json_stdout(p2, f"race round {round_idx} p2")
                statuses = sorted([r1["status"], r2["status"]])
                self.assertEqual(statuses, ["applied", "conflict"], f"r1={r1}\nr2={r2}")
                conflict_res = r1 if r1["status"] == "conflict" else r2
                self.assertEqual(conflict_res["error_code"], "CAS_BODY_HASH_MISMATCH")
                self.assertEqual(conflict_res["expected_body_hash"], ent["body_hash"])
                self.assertNotEqual(conflict_res["actual_body_hash"], ent["body_hash"])

    def test_replacement_cannot_add_a_second_entity(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "extra_entity.kova"
            original = ("package main\n\nfn target() -> i64 { return 1 }\n"
                        "fn main() -> i64 { return target() }\n")
            src.write_text(original, encoding="utf-8")
            body_hash = self.inspect_symbol(src, "target")["body_hash"]
            args = ["patch", str(src), "--symbol", "target", "--expected-body-hash", body_hash]
            body = "{ return 2 }"
            extra = "\nfn smuggled() -> i64 { return 99 }"

            for option, replacement in (("--body", body + extra),
                                        ("--replacement", "fn target() -> i64 " + body + extra)):
                with self.subTest(option=option):
                    proc = run_kova(args + [option, replacement, "--allow-helpers"])
                    self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                    self.assertEqual(parse_json_stdout(proc)["error_code"], "INVALID_REPLACEMENT")
                    self.assertEqual(src.read_text(encoding="utf-8"), original)

            proc = run_kova(args + ["--body", body])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(src.read_text(encoding="utf-8"),
                             original.replace("{ return 1 }", body))

    def test_entity_replacement_rejects_new_caller_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "new_caller_error.kova"
            original = ("package main\n\nfn known_error() -> i64 { return \"already wrong\" }\n"
                        "fn target() -> i64 { return 1 }\n"
                        "fn main() -> i64 { return target() }\n")
            src.write_text(original, encoding="utf-8")
            body_hash = self.inspect_symbol(src, "target")["body_hash"]
            proc = run_kova([
                "patch", str(src), "--symbol", "target", "--expected-body-hash", body_hash,
                "--replacement", "fn target() -> String {\n    return \"new type\"\n}",
            ])
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            result = parse_json_stdout(proc)
            self.assertEqual(result["status"], "validation_failed")
            self.assertTrue(any(d["code"] == "E0202" and d["line"] == 7
                                for d in result["validation_errors"]), result)
            self.assertTrue(any(d["line"] == 3 for d in result["ignored_sibling_errors"]), result)
            self.assertEqual(src.read_text(encoding="utf-8"), original)

    def test_scoped_validation_isolates_broken_sibling_type_error_and_todo(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "broken_sibling_type.kova"
            src.write_text(
                "package main\n\n"
                "fn broken_sibling() -> i64 {\n"
                "    return \"wrong_type\"\n"
                "}\n\n"
                "fn todo_sibling() -> i64 {\n"
                "    std.todo(\"not yet\")\n"
                "}\n\n"
                "fn target(x: i64) -> i64 {\n"
                "    return x + 1\n"
                "}\n\n"
                "fn main() -> i64 {\n"
                "    return target(41)\n"
                "}\n",
                encoding="utf-8",
            )
            ent = self.inspect_symbol(src, "target")

            # Valid patch to target MUST succeed despite broken sibling & std.todo sibling
            ok_proc = run_kova([
                "patch", str(src),
                "--symbol", "target",
                "--expected-body-hash", ent["body_hash"],
                "--body", "{\n    return x + 2\n}",
            ])
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
            ok_res = parse_json_stdout(ok_proc)
            self.assertEqual(ok_res["status"], "applied")
            self.assertGreaterEqual(len(ok_res["ignored_sibling_errors"]), 1)
            self.assertIn("return \"wrong_type\"", src.read_text(encoding="utf-8"))
            self.assertIn("return x + 2", src.read_text(encoding="utf-8"))

            # Invalid patch to target MUST still be rejected!
            new_hash = ok_res["new_entity"]["body_hash"]
            bad_proc = run_kova([
                "patch", str(src),
                "--symbol", "target",
                "--expected-body-hash", new_hash,
                "--body", "{\n    return \"bad_target_type\"\n}",
            ])
            self.assertEqual(bad_proc.returncode, 1)
            bad_res = parse_json_stdout(bad_proc)
            self.assertEqual(bad_res["status"], "validation_failed")
            self.assertEqual(bad_res["error_code"], "SCOPED_VALIDATION_FAILED")
            self.assertGreaterEqual(len(bad_res["validation_errors"]), 1)
            self.assertIn("return x + 2", src.read_text(encoding="utf-8"))

    def test_scoped_validation_isolates_broken_sibling_syntax_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "broken_sibling_syntax.kova"
            src.write_text(
                "package main\n\n"
                "fn broken_syntax() -> i64 {\n"
                "    let x = +\n"
                "}\n\n"
                "fn target(x: i64) -> i64 {\n"
                "    return x + 1\n"
                "}\n\n"
                "fn main() -> i64 {\n"
                "    return target(41)\n"
                "}\n",
                encoding="utf-8",
            )
            ent = self.inspect_symbol(src, "target")

            # Valid patch succeeds via sanitized overlay stubbing the broken sibling
            ok_proc = run_kova([
                "patch", str(src),
                "--symbol", "target",
                "--expected-body-hash", ent["body_hash"],
                "--body", "{\n    return x * 5\n}",
            ])
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
            ok_res = parse_json_stdout(ok_proc)
            self.assertEqual(ok_res["status"], "applied")
            self.assertGreaterEqual(ok_res["sibling_stubs_used"], 1)
            text = src.read_text(encoding="utf-8")
            self.assertIn("let x = +", text)
            self.assertIn("return x * 5", text)

            # Broken target patch is STILL rejected even when sibling has syntax error!
            bad_proc = run_kova([
                "patch", str(src),
                "--symbol", "target",
                "--expected-body-hash", ok_res["new_entity"]["body_hash"],
                "--body", "{\n    return \"type_error_in_target\"\n}",
            ])
            self.assertEqual(bad_proc.returncode, 1)
            bad_res = parse_json_stdout(bad_proc)
            self.assertEqual(bad_res["status"], "validation_failed")
            self.assertGreaterEqual(len(bad_res["validation_errors"]), 1)

    def test_bounded_escape_hatch_policy_and_allowed_helpers_imports(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "escape.kova"
            src.write_text(
                "package main\n\n"
                "fn normalize(s: String) -> String {\n"
                "    return s\n"
                "}\n\n"
                "fn main() -> i64 {\n"
                "    let _v = normalize(\" hi \")\n"
                "    return 0\n"
                "}\n",
                encoding="utf-8",
            )
            ent = self.inspect_symbol(src, "normalize")

            # Disallowed import
            p_no_imp = run_kova([
                "patch", str(src),
                "--symbol", "normalize",
                "--expected-body-hash", ent["body_hash"],
                "--add-import", "import std.text.{trim}",
                "--body", "{\n    return trim(s)\n}",
            ])
            self.assertEqual(p_no_imp.returncode, 1)
            self.assertEqual(parse_json_stdout(p_no_imp)["status"], "policy_rejected")

            # Disallowed pub helper even when --allow-helpers is passed
            p_pub_helper = run_kova([
                "patch", str(src),
                "--symbol", "normalize",
                "--expected-body-hash", ent["body_hash"],
                "--allow-helpers",
                "--add-helper", "pub fn leak_helper(s: String) -> String {\n    return s\n}",
                "--body", "{\n    return leak_helper(s)\n}",
            ])
            self.assertEqual(p_pub_helper.returncode, 1)
            self.assertEqual(parse_json_stdout(p_pub_helper)["status"], "policy_rejected")

            # Allowed controlled import + private helper
            p_ok = run_kova([
                "patch", str(src),
                "--symbol", "normalize",
                "--expected-body-hash", ent["body_hash"],
                "--allow-imports",
                "--add-import", "import std.text.{trim}",
                "--allow-helpers",
                "--add-helper", "fn trim_wrapper(s: String) -> String {\n    return trim(s)\n}",
                "--body", "{\n    return trim_wrapper(s)\n}",
            ])
            self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
            r_ok = parse_json_stdout(p_ok)
            self.assertEqual(r_ok["status"], "applied")
            self.assertEqual(r_ok["added_imports"], 1)
            self.assertEqual(r_ok["added_helpers"], 1)

            chk = run_kova(["check", str(src)])
            self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)

    def test_const_preserves_trailing_comments_and_adjacent_declaration(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "const_comments.kova"
            declaration = 'const LABEL: String =\n    "left" +\n    "right"'
            replacement = 'const LABEL: String = "updated"'
            for comment in ("  // comment for LABEL", "  /* comment for LABEL */"):
                with self.subTest(comment=comment):
                    original = ("package main\n\n" + declaration + comment +
                                "\nfn main() -> i64 { return 0 }\n")
                    src.write_text(original, encoding="utf-8")
                    ent = self.inspect_symbol(src, "LABEL")
                    self.assertEqual(ent["span"]["end_byte"], original.index(comment))
                    proc = run_kova([
                        "patch", str(src), "--symbol", "LABEL",
                        "--expected-body-hash", ent["body_hash"],
                        "--replacement", replacement,
                    ])
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertEqual(src.read_text(encoding="utf-8"),
                                     original.replace(declaration, replacement))

    def test_zero_indent_method_and_signature_anchor_survive_recheck(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "signature.kova"
            original = ("package main\n\nstruct Counter { value: i64 }\n"
                        "impl Counter {\n"
                        "fn choose(self) -> i64 { return self.value + 1 }\n"
                        "fn adjacent(self) -> i64 { return self.value }\n"
                        "}\n"
                        "fn choose(x: i64) -> i64 { return x }\n"
                        "fn main() -> i64 { return choose(0) }\n")
            src.write_text(original, encoding="utf-8")
            ent = self.inspect_symbol(src, "Counter.choose")
            proc = run_kova([
                "patch", str(src), "--symbol", "choose", "--signature", "(self)",
                "--expected-body-hash", ent["body_hash"],
                "--body", "{ return self.value + 2 }",
            ])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            result = parse_json_stdout(proc)
            self.assertEqual(result["new_entity"]["qualified_name"], "Counter.choose")
            self.assertEqual(result["new_entity"]["contract_hash"], ent["contract_hash"])
            self.assertEqual(src.read_text(encoding="utf-8"),
                             original.replace("self.value + 1", "self.value + 2"))

    def test_impl_method_json_request_and_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "methods.kova"
            original = (
                "package main\n\n"
                "struct Counter { value: i64 }\n\n"
                "impl Counter {\n"
                "    fn bumped(self) -> i64 {\n"
                "        return self.value + 1\n"
                "    }\n"
                "}\n\n"
                "fn main() -> i64 {\n"
                "    let c = Counter { value: 41 }\n"
                "    return c.bumped()\n"
                "}\n"
            )
            src.write_text(original, encoding="utf-8")
            ent = self.inspect_symbol(src, "Counter.bumped")
            self.assertEqual(ent["kind"], "method")
            self.assertEqual(ent["qualified_name"], "Counter.bumped")

            req_file = Path(tmp) / "req.json"
            req_file.write_text(
                json.dumps({
                    "file": str(src),
                    "symbol": "Counter::bumped",
                    "expected_body_hash": ent["body_hash"],
                    "mode": "body",
                    "replacement": "{\n        return self.value + 2\n    }",
                    "dry_run": True,
                }),
                encoding="utf-8",
            )
            p_dry = run_kova(["patch", "--request", str(req_file)])
            self.assertEqual(p_dry.returncode, 0, p_dry.stdout + p_dry.stderr)
            r_dry = parse_json_stdout(p_dry)
            self.assertEqual(r_dry["status"], "dry_run")
            # Disk must be unchanged after dry_run
            self.assertEqual(src.read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()
