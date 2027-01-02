"""Transitive governance and proof replay gates."""
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from kov1691_fixtures import API, CHAIN, CHECKED, CONFIG, PURE, Project


class ClosureCase(unittest.TestCase):
    def project(self, *args, **kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Project(tmp.name, *args, **kwargs)


class TestE5Neg(ClosureCase):

    def test_unchanged_contract(self):
        helpers = "package predicates\n" + CHAIN.replace("fn ", "pub fn ")
        api = "package api\nimport predicates.{valid as ok}\n" + CHECKED.replace("valid", "ok")
        for edit in (helpers.replace("x >= 0", "true"), helpers.replace("@pure", "", 1),
                     helpers.replace("leaf", "renamed"), ""):
            with self.subTest(edit=edit):
                p = self.project(api, **{"predicates.kova": helpers})
                p.write("predicates.kova", edit)
                findings = p.governance("E1905")
                self.assertIn("predicates.kova", [f["scope"] for f in findings])

    def test_move_and_rebind(self):
        src = ("package api\nimport strict.{valid}\n@ensures(valid(result))\n"
               "pub fn checked(x: i64) -> i64 { return x }\n")
        helper = PURE + "pub fn valid(x: i64) -> bool { return x >= 0 }\n"
        p = self.project(src, **{"strict.kova": "package strict\n" + helper,
                                 "weak.kova": "package weak\n" + helper.replace("x >= 0", "true")})
        p.run("git", "mv", "api.kova", "moved.kova")
        p.governance()
        p.write("moved.kova", src.replace("strict", "weak"))
        self.assertIn("moved.kova", [f["scope"] for f in p.governance("E1905")])

    def test_const_and_ghost_predicates(self):
        for modifier in ("const ", "@ghost\n"):
            with self.subTest(modifier=modifier):
                dep = "package api\n" + modifier + "fn valid(x: i64) -> bool { return x >= 0 }\n"
                p = self.project("package api\n" + CHECKED, **{"predicate.kova": dep})
                p.write("predicate.kova", dep.replace("x >= 0", "true"))
                self.assertIn("predicate.kova", [f["scope"] for f in p.governance("E1905")])

    def test_unchanged_ghost_bridge(self):
        bridge = "package api\n@ghost\nfn valid(x: i64) -> bool { return leaf(x) }\n"
        leaf = "package api\n" + PURE + "fn leaf(x: i64) -> bool { return x >= 0 }\n"
        p = self.project("package api\n" + CHECKED, **{"bridge.kova": bridge, "leaf.kova": leaf})
        p.write("leaf.kova", leaf.replace("x >= 0", "true"))
        self.assertIn("leaf.kova", [f["scope"] for f in p.governance("E1905")])

    def test_generic_method_owner(self):
        src = "package api\n@requires(x.valid())\nfn checked(x: Box[i64]) {}\n"
        dep = ("package api\nstruct Box[T] { value: T }\n"
               "impl[T] Box[T] { @pure fn valid(self) -> bool { return true } }\n")
        p = self.project(src, **{"box.kova": dep})
        p.write("box.kova", dep.replace("return true", "return false"))
        self.assertIn("box.kova", [f["scope"] for f in p.governance("E1905")])

    def test_distinct_method_owners(self):
        src = ("package api\nstruct A {}\nstruct B {}\n"
               "impl A { @pure fn valid(self) -> bool { return true } }\n"
               "impl B { @pure fn valid(self) -> bool { return false } }\n"
               "@requires(x.valid())\nfn checked(x: A) {}\n")
        p = self.project(src)
        p.write("api.kova", src.replace("return false", "return true"))
        p.governance()
        p.write("api.kova", src.replace("return true", "return false"))
        p.governance("E1905")

    def test_unrelated_package(self):
        other = "package other\n" + CHAIN
        p = self.project(API, **{"other.kova": other})
        p.write("other.kova", other.replace("x >= 0", "true"))
        p.governance()

    def test_untracked_inputs(self):
        for name, body in (("sub/contract.lock", ""), ("sub/other.verify.json", "{}")):
            with self.subTest(name=name):
                p = self.project()
                p.write(name, body)
                self.assertEqual(p.governance("E1905")[0]["scope"], name)

    def test_staged_lock_replacement(self):
        p = self.project()
        p.run("git", "rm", "contract.lock")
        p.write("contract.lock", "unreviewed")
        p.write("acks.json", p.approval("contract.lock"))
        p.env["KOVA_CI_GOVERNANCE_ACKS"] = str(p.root / "acks.json")
        p.governance("E1905")

    def test_n1_direct_and_n4_transitive(self):
        for expr in ("middle(x)", "x >= 0"):
            with self.subTest(expr=expr):
                p = self.project()
                p.baseline()
                p.write("api.kova", API.replace(expr, "true"))
                p.governance("E1905")
                p.replay()

    def test_n2_bounds_and_bindings(self):
        for patch in (dict(domain=[0, 1]), dict(fault_bound=1), dict(invariants=[])):
            with self.subTest(patch=patch):
                p = self.project()
                p.baseline()
                p.write("api.verify.json", json.dumps(CONFIG | patch))
                p.governance("E1905")
                p.replay()

    def test_n3_tool_lock(self):
        p = self.project()
        p.baseline()
        p.write("contract.lock", "tool = 2\n")
        p.governance("E1905")
        self.assertIn("config_digest changed", p.replay()["stale_reasons"])

    def test_n5_copied_receipt(self):
        p = self.project()
        p.baseline()
        p.write("api.verify.json", json.dumps(CONFIG | {"new_policy": True}))
        shutil.copyfile(p.root / "proof.json", p.root / "copy.json")
        p.governance("E1905")
        p.replay(path="copy.json")

    def test_n6_self_approval_and_legacy(self):
        p = self.project()
        p.baseline()
        p.write("api.kova", "// @governance-ack: approved\n" + API.replace("x >= 0", "true"))
        p.write("evidence.json", p.approval("api.kova"))
        p.governance("E1905")
        p.replay()
        p.write("api.kova", API.replace("valid(x))", 'expr: "valid(x)")'))
        p.governance("E0891")
        error = p.verify("--check-receipt", "proof.json", code=2)
        self.assertFalse(error["receipt_fresh"])
        self.assertIn("E0891", error["error"])

    def test_p1_implementation_only(self):
        for annotation in ("", PURE):
            with self.subTest(annotation=annotation):
                src = ("package api\n" + annotation + "fn work(x: i64) -> i64 { return x }\n"
                       "@ensures(result == x)\npub fn checked(x: i64) -> i64 { return work(x) }\n")
                p = self.project(src)
                p.baseline()
                p.write("api.kova", src.replace("return x }", "return x + 0 }"))
                p.governance()
                p.replay()


class TestConsumerMatrix(ClosureCase):

    def test_presentation(self):
        p = self.project()
        first = p.baseline()
        p.write("api.kova", "\n// moved\n" + API.replace("valid(x))", "valid( x ))"))
        p.write("api.verify.json", json.dumps(CONFIG, sort_keys=True, indent=4))
        p.governance()
        p.replay(True)
        after = p.verify()
        self.assertEqual(first["invalidation"], after["invalidation"])
        self.assertEqual(first["targets"][0]["line"] + 2, after["targets"][0]["line"])

    def test_unused_and_consumed_upstream(self):
        dep = "package helper_dep\npub const STEP: i64 = 1\npub fn unused() -> i64 { return 9 }\n"
        src = ("package api\nimport helper_dep.{STEP}\n@requires(x >= 0 && x <= 100)\n"
               "@ensures(result == x + STEP)\npub fn checked(x: i64) -> i64 { return x + STEP }\n")
        p = self.project(src, **{"helper_dep.kova": dep})
        p.baseline()
        p.write("helper_dep.kova", dep.replace("return 9", "return 8"))
        p.governance()
        p.replay(True)
        p.write("helper_dep.kova", dep.replace("= 1", "= 2"))
        p.governance("E1905")
        r = p.replay()
        self.assertFalse(any("receipt_digest" in s for s in r["stale_reasons"]))

    def test_upstream_type_error_refuses_reuse(self):
        src = API.replace("package api", "package api\nimport predicates.{LIMIT}").replace(
            "x >= 0", "x >= LIMIT")
        dep = "package predicates\npub const LIMIT: i64 = 0\n"
        p = self.project(src, **{"predicates.kova": dep})
        p.baseline()
        p.write("predicates.kova", dep + "fn broken() -> bool { return 42 }\n")
        r = p.verify("--check-receipt", "proof.json", code=2)
        self.assertFalse(r["receipt_fresh"])
        self.assertIn("cannot compile proof dependencies", r["error"])

    def test_transitive_constant_same_folded_value(self):
        src = "package api\nimport predicates.{valid}\n" + CHECKED.replace("valid(x)", "valid[i64](x)")
        helper = ("package predicates\nimport constants.{STEP}\n" + PURE
                  + "pub fn valid[T](x: T) -> bool { return STEP > 0 }\n")
        dep = "package constants\npub const STEP: i64 = 1\n"
        p = self.project(src, **{"predicates.kova": helper, "constants.kova": dep})
        first = p.baseline()
        p.write("constants.kova", dep.replace("= 1", "= 2 - 1"))
        self.assertNotEqual(first["invalidation"]["dependency_digest"],
                            p.replay()["invalidation"]["dependency_digest"])

    def test_wrapped_invariant_dependency(self):
        for ty in ("Option[Pos]", "Result[i64, Pos]", "(i64, Pos)", "ref Pos", "Box[Pos]", "Choice"):
            with self.subTest(ty=ty):
                src = ("package api\n@invariant(self.x >= 0)\nstruct Pos { x: i64 }\n"
                       "struct Box[T] { value: T }\nenum Choice { Empty, Value(Pos) }\n"
                       f"@ensures(result)\nfn checked(p: {ty}) -> bool {{ return true }}\n")
                p = self.project(src)
                # Unsupported SMT shapes still need a dependency digest.
                # UNKNOWN alone would cause stale replay even without this edit.
                if ty in ("Box[Pos]", "Choice"):
                    first = p.verify("--emit-receipt", "proof.json", code=(0, 10))
                    self.assertIn(first["verdict"], ("PROVED", "UNKNOWN"))
                else:
                    first = p.baseline()
                p.write("api.kova", src.replace("self.x >= 0", "self.x >= (0)"))
                self.assertNotEqual(first["invalidation"]["dependency_digest"],
                                    p.replay()["invalidation"]["dependency_digest"])

    def test_missing_dependency(self):
        p = self.project(API.replace("package api", "package api\nimport predicates.{LIMIT}")
                         .replace("x >= 0", "x >= LIMIT"),
                         **{"predicates.kova": "package predicates\npub const LIMIT: i64 = 0\n"})
        p.baseline()
        (p.root / "predicates.kova").unlink()
        r = p.verify("--check-receipt", "proof.json", code=2)
        self.assertFalse(r["receipt_fresh"])
        self.assertIn("predicates", r["error"])

    def test_selected_target_and_diagnostic(self):
        unused = 'fn unused() { assert_msg(true, "diagnostic") }\n'
        p = self.project(API + unused)
        p.baseline()
        p.write("api.kova", API + unused.replace("diagnostic", "other"))
        p.replay(True)
        p.write("api.kova", API.replace("result == x", "result >= x") + unused)
        p.replay()

    def test_selected_assertion_message_and_condition(self):
        for name in ("assert_msg", "builtin.assert_msg"):
            with self.subTest(name=name):
                src = API.replace("return x }", f'{name}(true, "A"); return x }}')
                p = self.project(src)
                p.baseline()
                p.write("api.kova", src.replace('"A"', '"B"'))
                p.replay(True)
                p.write("api.kova", src.replace('(true, "A")', '(x == x, "A")'))
                p.replay()

    def test_loop_contract_statement_owner(self):
        # The loop follows one let, so its statement ID can alias
        # the third function. Only the enclosing function depends on it.
        loop = ("@requires(n >= 0 && n <= 10)\n@ensures(result == n)\n"
                "fn counter(n: i64) -> i64 {\n    let mut i: i64 = 0\n"
                "    @loop_invariant(i >= 0 && i <= n)\n"
                "    while i < n { i += 1 }\n    return i\n}\n")
        for selected in (False, True):
            with self.subTest(selected=selected):
                src = ("package api\n" + loop + "fn spare() {}\n"
                       "@ensures(result)\nfn identity() -> bool { return true }\n")
                src = src.replace("counter" if selected else "identity", "checked")
                p = self.project(src)
                p.baseline()
                p.write("api.kova", src.replace("i >= 0", "0 <= i"))
                p.replay(not selected)

    def test_runtime_profile(self):
        p = self.project()
        p.baseline()
        r = p.replay(False, "--assertion-profile", "strict")
        self.assertIn("config_digest changed (assertion_profile: default -> strict)", r["stale_reasons"])

    def test_deletion_and_invalid_input(self):
        for name in ("api.verify.json", "contract.lock"):
            with self.subTest(name=name):
                p = self.project()
                p.baseline()
                (p.root / name).unlink()
                p.governance("E1905")
                p.replay()
                (p.root / name).mkdir()
                r = p.verify("--check-receipt", "proof.json", code=2)
                self.assertFalse(r["receipt_fresh"])

    def test_review_does_not_refresh_proof(self):
        p = self.project()
        p.baseline()
        p.write("api.kova", API.replace("x >= 0", "true"))
        p.env["KOVA_CI_GOVERNANCE_ACKS"] = str(p.root / "review.json")
        p.write("review.json", p.approval("contract.lock"))
        p.governance("E1905")
        p.write("review.json", p.approval("api.kova"))
        p.governance()
        p.replay()

    def test_diamond_and_wide(self):
        wide = "".join(PURE + f"fn h{i}(x: i64) -> bool {{ return x >= {i} }}\n"
                       for i in range(20))
        calls = " && ".join(f"h{i}(x)" for i in range(20))
        for src, old in ((API.replace("return middle(x)", "return middle(x) && leaf(x)"), "x >= 0"),
                         ("package api\n" + wide + CHECKED.replace("valid(x)", calls), "x >= 19")):
            with self.subTest(old=old):
                p = self.project(src)
                p.baseline()
                p.write("api.kova", src.replace(old, "true"))
                p.governance("E1905")
                p.replay()

    def test_deep_and_recursive_dependency_digests(self):
        # SMT inlining currently stops at depth six. UNKNOWN cannot establish
        # freshness. Check the graph independently of that solver limit.
        for depth, tail in ((21, "x >= 0"), (1, "h0(x)"), (2, "h0(x)")):
            with self.subTest(depth=depth):
                helpers = "".join(PURE + f"fn h{i}(x: i64) -> bool {{ return h{i+1}(x) }}\n"
                                  for i in range(depth - 1))
                helpers += PURE + f"fn h{depth-1}(x: i64) -> bool {{ return {tail} }}\n"
                src = "package api\n" + helpers + CHECKED.replace("valid", "h0")
                p = self.project(src)
                first = p.verify("--emit-receipt", "proof.json", code=10)
                self.assertEqual(first["verdict"], "UNKNOWN")
                self.assertEqual(first["invalidation"], p.verify(code=10)["invalidation"])
                p.write("api.kova", src.replace("return " + tail, "return true"))
                p.governance("E1905")
                stale = p.replay()
                self.assertNotEqual(stale["invalidation"]["dependency_digest"],
                                    first["invalidation"]["dependency_digest"])

    def test_warm_cold_parity(self):
        src = ("package api\nconst STEP: i64 = 1\n" + CHAIN +
               "@requires(valid(x) && x <= 10)\n@ensures(result == x + STEP)\n"
               "pub fn checked(x: i64) -> i64 { return x + STEP }\n"
               "fn unused() -> bool { return false }\n"
               "pub fn main() -> i32 { return builtin.lossy_to[i32](checked(7)) }\n")
        target = "src/main.kova"
        manifest = "src/main.verify.json"
        cases = [
            (target, "// presentation\n" + src, True, 8),
            (target, src.replace("return false", "return true"), True, 8),
            (target, src.replace("x >= 0", "x >= -1"), False, 8),
            (target, src.replace("STEP: i64 = 1", "STEP: i64 = 2"), False, 9),
            (manifest, json.dumps(CONFIG, sort_keys=True, indent=2), True, 8),
            (manifest, json.dumps(CONFIG | {"domain": [1, 10]}), False, 8),
            ("contract.lock", "tool = 2", False, 8),
            ("profile", "strict", False, 8),
        ]
        for name, text, fresh, status in cases:
            with self.subTest(name=name, change=text[:60]):
                p = self.project(src, target=target, **{
                    "mod.kova": 'Mod { name: "api", paths: ["src"] }\n'})
                base, _ = p.build_and_prove("warm")
                self.assertEqual(base[0], 8)
                p.replay(True, path="warm.json")
                profile = "default"
                if name == "profile":
                    profile = text
                else:
                    p.write(name, text)
                p.replay(fresh, "--assertion-profile", profile, path="warm.json")
                warm, _ = p.build_and_prove("warm", profile)
                self.assertFalse((p.root / "cold").exists())
                cold, compiled = p.build_and_prove("cold", profile)
                self.assertGreater(compiled, 0)
                self.assertEqual(warm, cold)
                self.assertEqual(cold[0], status)

    def test_local_binding_rename(self):
        src = API.replace("return x }", "let copied = x; return copied }")
        p = self.project(src)
        p.baseline()
        p.write("api.kova", src.replace("copied", "renamed"))
        p.replay(True)

    def test_filtered_cross_package_template_chain(self):
        # Exported templates have upstream bodies available for actual Z3
        # inlining. The contract file stays untouched during the leaf edit.
        src = ("package api\nimport predicates.{valid}\n"
               + CHECKED.replace("valid(x)", "valid[i64](x)")
               + "@ensures(result)\nfn unrelated() -> bool { return true }\n")
        dep = ("package predicates\n"
               + PURE + "pub fn leaf[T](x: T) -> bool { return true }\n"
               + PURE + "pub fn middle[T](x: T) -> bool { return leaf[T](x) }\n"
               + PURE + "pub fn valid[T](x: T) -> bool { return middle[T](x) }\n")
        p = self.project(src, **{"predicates.kova": dep})

        def verify(flag, code=0):
            return json.loads(p.run(p.compiler, "verify", "--solver", p.solver, "--json",
                                    "--filter", "check*", flag, "proof.json", "api.kova", code=code))

        self.assertEqual(verify("--emit-receipt")["verdict"], "PROVED")
        self.assertTrue(verify("--check-receipt")["receipt_fresh"])
        p.write("api.kova", src.replace("return true", "return false"))
        self.assertTrue(verify("--check-receipt")["receipt_fresh"])
        p.write("api.kova", src)
        p.write("predicates.kova", dep.replace("return true", "return false"))
        p.env["KOVA_CI_GOVERNANCE_ACKS"] = str(p.root / "review.json")
        p.write("review.json", p.approval("api.kova"))
        self.assertEqual(p.governance("E1905")[0]["scope"], "predicates.kova")
        p.write("review.json", p.approval("predicates.kova"))
        p.governance()
        stale = verify("--check-receipt", 11)
        self.assertEqual(stale["verdict"], "STALE")
        self.assertTrue(any("dependency_digest" in reason for reason in stale["stale_reasons"]))
