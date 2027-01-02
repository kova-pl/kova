"""Run with KOVA_BIN pointing at the Stage-1 compiler under test."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
KOVA = os.environ["KOVA_BIN"]
Z3 = os.environ.get("Z3_BIN") or shutil.which("z3")

# (operation, changed field, observed field, exceptional branch, correct update,
#  faulty update). x and y denote the two pre-state fields. Every mutant
# preserves an unmodified branch and must fail on the specified branch.
MUTATIONS = {
    "arena": [
        ("reset", "live_bytes", "borrows", "y == 0", "0", "x"),
        ("reset", "access_allowed", "epoch_delta", "y != 0", "0", "1"),
        ("destroy", "owners", "teardowns", "y == 0", "x - 1", "x - 2"),
        ("destroy", "charged", "released", "y <= x", "x - y", "x"),
        ("release", "borrows", "returning", "y == 1", "x - 1", "x"),
        ("reset", "reserved", "retained", "y <= x", "y", "0"),
        ("reset", "live_objects", "pins", "y == 0", "0", "1"),
        ("acquire", "charge", "size", "y > 0", "x + y", "x"),
        ("reset", "epoch", "live_loans", "y == 0", "x + 1", "x"),
        ("destroy", "pinned_bytes", "pins", "y > 0", "x", "0"),
    ],
    "pool": [
        ("release", "generation", "leases", "x == 4294967295 && y == 0", "0", "1"),
        ("release", "next_generation", "issued_generation", "x == y", "x + 1", "x"),
        ("release", "occupied", "releases", "y == 1", "x - 1", "x - 2"),
        ("borrow_read", "readers", "writer", "x == 4294967295 && y == 0", "x", "x + 1"),
        ("detach", "write_slot", "aliases", "y > 1", "x + 1", "x"),
        ("borrow_read", "reader_count", "conflict", "y != 0", "x", "x - 1"),
        ("borrow_write", "writers", "callback_done", "y == 1", "0", "1"),
        ("acquire", "free_slots", "retired", "y > 0", "x", "x + y"),
        ("release", "live", "stale", "y != 0", "x", "x - 1"),
        ("acquire", "issued", "requested", "y == 1", "x + 1", "x + 2"),
        ("detach", "alias_payload", "new_payload", "x != y", "x", "y"),
        ("detach", "leases", "clone_failed", "y != 0", "x", "x - 1"),
    ],
    "task": [
        ("drain", "permits", "children", "y == 0", "0", "1"),
        ("cancel", "queued", "dispatched", "y == 0", "x - 1", "x"),
        ("cancel", "pins", "running", "y > 0", "x", "0"),
        ("drain", "borrowed_env", "outstanding", "y == 0", "0", "x"),
        ("spawn", "published", "accepted", "y == 1", "x + 1", "x + 2"),
        ("spawn", "pending", "closing", "y != 0", "x", "x + 1"),
        ("drain", "joined", "finished", "y > 0", "x + y", "x + y - 1"),
        ("complete", "active", "completed", "y == 1", "x - 1", "x - 2"),
        ("cancel", "live_children", "requested", "y > 0", "x", "0"),
        ("drain", "charged", "drained", "y <= x", "x - y", "x"),
    ],
    "debt": [
        ("settle", "balance", "cost", "y <= x", "x - y", "x - y - y"),
        ("settle", "units", "unit_mismatch", "y != 0", "x", "x - 1"),
        ("settle", "pending", "generation_delta", "y != 0", "x", "0"),
        ("reserve", "reserved", "failed_request", "y > 0", "x", "x + y"),
        ("settle", "queued", "retiring", "y <= x", "x - y", "x"),
        ("reserve", "available", "request", "y > x", "x", "x - y"),
        ("reserve", "serial", "issued", "y == 1", "x + 1", "x"),
        ("settle", "debt", "wrong_origin", "y != 0", "x", "x - 1"),
        ("settle", "retired", "tickets", "y == 1", "x + 1", "x + 2"),
        ("drain", "unreconciled", "outstanding", "y == 0", "0", "1"),
    ],
    "dma": [
        ("complete", "active_id", "completion_id", "x != y", "x", "0"),
        ("cancel", "pins", "in_flight", "y > 0", "x", "0"),
        ("complete", "outstanding", "events", "y == 1", "x - 1", "x - 2"),
        ("drain", "orphans", "pending", "y == 0", "0", "x"),
        ("submit", "pins", "submitted", "y > 0", "x + y", "x"),
        ("cancel", "retained", "terminal", "y == 0", "x", "x - 1"),
        ("cancel", "orphan_count", "abandoned", "y > 0", "x + y", "x"),
        ("complete", "pinned_bytes", "nonterminal", "y != 0", "x", "0"),
    ],
}


def transition(family, case, broken):
    op, field, observed, branch, post, mutation = case
    name = f"{family}_{op}_{field}"

    def expr(formula, old=False):
        value = f"s.{field}"
        if old:
            value = f"old({value})"
        return " ".join(
            {"x": value, "y": f"s.{observed}"}.get(word, word) for word in formula.split())

    changed = expr(mutation if broken else post)
    return name, f"""
pub struct State_{name} {{ {field}: i64, {observed}: i64 }}

@manager_exit_lemma(kind: "{op}", owner: "s", writes: "s.{field}")
@requires(s.{field} > 0 && s.{field} <= 4294967295)
@requires(s.{observed} >= 0 && s.{observed} <= 4294967295)
@ensures(s.{field} == (if {expr(branch, True)} {{ {expr(post, True)} }} else {{ old(s.{field}) }}))
pub fn {name}(mut s: State_{name}) {{
    if {expr(branch)} {{ s.{field} = {changed}; return }}
}}
"""


def invoke(*args, expected=0):
    env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"))
    if "--emit-obj" in args:
        env["KOVA_CLEANUP_VERIFY"] = "1"
    result = subprocess.run(
        [KOVA, *map(str, args)], cwd=ROOT, capture_output=True, text=True, timeout=300,
        env=env,
    )
    if result.returncode != expected:
        raise AssertionError((args, result.returncode, result.stderr[-1500:], result.stdout[-1500:]))
    return result.stdout


def verify(path, *args, expected=0):
    data = json.loads(invoke("verify", "--json", "--solver", Z3, *args, path, expected=expected))
    assert data["summary"]["goals_unknown"] == 0, data
    assert data["status"] == ("proved" if expected == 0 else "failed"), data
    assert data["results"], data
    return data["results"]


class ManagerTests(unittest.TestCase):
    def test_exits(self):
        results = verify(HERE / "exits.kova")
        for edge in ("normal", "early_return", "error", "break", "continue", "cancel"):
            self.assertTrue(any(r["goal"].startswith(f"manager_exit_{edge}_") for r in results), edge)

        for edge in ("break", "continue", "cancel"):
            self.assertTrue(any(r["goal"] == f"manager_ensures_{edge}" for r in results), edge)

    def assert_exit_failure(self, function, edge):
        results = verify(HERE / "invalid_provider.kova", "--fn", function, expected=10)
        self.assertTrue(any(r["goal"] == f"manager_ensures_{edge}" and r["status"] == "failed"
                            and r["counterexample"] for r in results), results)

    def test_callback_boundary(self):
        path = HERE / "invalid_provider.kova"
        results = verify(path, "--fn", "valid_callback")
        self.assertTrue(any(r["goal"].startswith("invoke_body_manager_exit_") for r in results), results)
        results = verify(path, "--fn", "invalid_callback", expected=10)
        self.assertTrue(any(r["goal"] == "invoke_body_ensures_1" and r["status"] == "failed"
                            and r["counterexample"] for r in results), results)

    def test_from_conversion(self):
        results = verify(HERE / "exits.kova", "--fn", "converted_code")
        for prefix in ("manager_exit_error_", "call_requires_", "ensures_"):
            self.assertTrue(any(r["goal"].startswith(prefix) for r in results), results)

    def test_recursive_error_is_consistent(self):
        results = verify(HERE / "invalid_provider.kova", "--fn", "recursive_client", expected=10)
        self.assertTrue(any(r["goal"] == "ensures_1" and r["status"] == "failed"
                            and r["counterexample"] for r in results), results)
        self.assertFalse(any(r["function"] == "recursive_error" and r["status"] == "failed"
                             for r in results), results)

    def test_inlined_cancel(self):
        self.assert_exit_failure("helper_cancel", "cancel")

    def test_boolean_exit_clause(self):
        self.assert_exit_failure("normal_only", "cancel")

    def test_loop_counterexamples(self):
        results = verify(HERE / "invalid_provider.kova", "--fn", "unprotected_loop", expected=10)
        failures = {r["goal"] for r in results if r["status"] == "failed" and r["counterexample"]}
        self.assertEqual(failures, {"manager_ensures_break", "manager_ensures_continue"})

    def test_function_unwind(self):
        self.assert_exit_failure("bare_unwind", "unwind")

    def test_unwind_counterexample(self):
        results = verify(HERE / "invalid_provider.kova", "--fn", "unprotected_unwind", expected=10)
        # An unreachable_trap failure alone does not demonstrate cleanup or contract checking.
        self.assertTrue(any(r["goal"].startswith("manager_exit_unwind_") and r["status"] == "proved"
                            for r in results), results)
        self.assertTrue(any(r["goal"] == "manager_ensures_unwind" and r["status"] == "failed"
                            and r["counterexample"] for r in results), results)

    def test_provider(self):
        verify(HERE / "provider.kova")
        for fn, goal in (("skipped_reset", "ensures"), ("client", "skipped_reset_ensures"),
                         ("violates_entry", "call_requires_skipped_reset"),
                         ("unprotected_cancel", "manager_ensures_cancel"),
                         ("unprotected_return", "ensures"), ("unprotected_error", "ensures")):
            with self.subTest(fn=fn):
                results = verify(HERE / "invalid_provider.kova", "--fn", fn, expected=10)
                self.assertTrue(any(r["goal"].startswith(goal) and r["status"] == "failed"
                                    and r["counterexample"] for r in results), results)

    def test_erasure_and_lowering(self):
        invoke("test", HERE / "provider.kova", "--opt=0")
        invoke("test", HERE / "cleanup_test.kova", "--opt=0")
        with tempfile.TemporaryDirectory() as directory:
            obj = Path(directory) / "exits.o"
            invoke("build", HERE / "exits.kova", "--emit-obj", "--opt=0", "-o", obj)
            symbols = subprocess.check_output(["nm", "-g", obj], text=True, timeout=300)
            self.assertNotIn("boundary_exit", symbols)
            self.assertNotIn("manager_exit_lemma", symbols)
            # Exercise the actual split functions too, including the cancellation arm.
            tool = os.environ.get("LLVM_OBJDUMP") or shutil.which("llvm-objdump")
            if not tool and Path("/opt/homebrew/opt/llvm/bin/llvm-objdump").is_file():
                tool = "/opt/homebrew/opt/llvm/bin/llvm-objdump"
            if tool:
                asm = subprocess.check_output([tool, "-dr", obj], text=True, timeout=300)
                bodies = re.split(r"(?m)^[0-9a-f]+ <", asm)
                for role in ("resume", "destroy"):
                    matches = [body for body in bodies if body and f"__interrupt$sl_{role}>:" in body.splitlines()[0]]
                    self.assertEqual(len(matches), 1, role)
                    self.assertIn("keel_mem_pop", matches[0], role)
                    if role == "resume":
                        self.assertIn("keel_mem_push", matches[0])


    def test_reflected_frame(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reflected.kova"
            path.write_text("""package reflected
import std.meta
pub struct State { live: i64, other: i64 }

@manager_exit_lemma(kind: "reset", owner: "s", writes: "s.live")
@ensures(s.live == 0)
fn reset[T](mut s: State) {
    let _ = meta.type_name[T]()
    s.live = 0
    s.other = 0
}
pub fn run(mut s: State) { reset[i64](mut s) }
""")
            self.check_code(path, "E1822")
            path.write_text(path.read_text().replace("s.other = 0", ""))
            invoke("check", path)

    def test_diagnostics(self):
        bad = {
            'kind: "bogus", owner: "s"': "E1820",
            'kind: "reset", owner: "other"': "E1820",
            'kind: "reset", owner: "s", owner: "s"': "E1820",
            'kind: "reset", owner: "s", body: "s"': "E1820",
            'kind: "reset", owner: "s", writes: "s.bad"': "E1820",
            'kind: "reset", owner: "s", writes: "s.b"': "E1822",
            'kind: "reset", owner: "$fresh"': "E1820",
            'kind: "transfer", owner: "s", transfers: "s->s"': "E1820",
            'kind: "transfer", owner: "s", transfers: "s->missing"': "E1820",
            'kind: "reset", owner: s': "E1820",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.kova"
            for args, code in bad.items():
                with self.subTest(args=args):
                    path.write_text('package bad\nstruct S { a: i64, b: i64 }\n'
                                    f'@manager_exit_lemma({args})\n@ensures(s.a == 0)\n'
                                    'pub fn reset(mut s: S) { s.a = 0 }\n')
                    self.check_code(path, code)
            for source, code in (
                ("pub fn leak() -> i64 { return boundary_exit() }", "E0988"),
                ('@no_pgo("yes")\npub fn f() {}', "E0801"),
                ('pub struct ArenaMgr { handle: i64 }\npub fn f(a: ArenaMgr) { with (mem: a) {} }', "E0223"),
            ):
                path.write_text("package bad\n" + source + "\n")
                self.check_code(path, code)

    def check_code(self, path, code):
        result = subprocess.run([KOVA, "check", path], cwd=ROOT, capture_output=True, text=True, timeout=300)
        self.assertNotEqual(result.returncode, 0, path.read_text())
        self.assertIn(code, result.stderr + result.stdout)

    def test_transition_mutations(self):
        with tempfile.TemporaryDirectory() as directory:
            for family, cases in MUTATIONS.items():
                path = Path(directory) / f"{family}.kova"
                for broken in (False, True):
                    functions = dict(transition(family, case, broken) for case in cases)
                    self.assertEqual(len(functions), len(cases))
                    path.write_text("package mutations\nimport std.contracts.{old}\n" + "".join(functions.values()))
                    if not broken:
                        results = verify(path)
                        self.assertEqual({r["function"] for r in results}, set(functions))
                        continue
                    for fn in functions:
                        with self.subTest(fn=fn):
                            results = verify(path, "--fn", fn, expected=10)
                            self.assertTrue(any(r["goal"] == "premise_consistency" and r["status"] == "proved"
                                                for r in results))
                            failures = [r for r in results if r["status"] == "failed"]
                            self.assertEqual(len(failures), 1)
                            self.assertEqual(failures[0]["goal"], "ensures_1")
                            self.assertTrue(failures[0]["counterexample"])


if __name__ == "__main__":
    unittest.main()
