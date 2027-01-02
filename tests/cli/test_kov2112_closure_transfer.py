"""Exercise native task publication, exclusive invocation and cancellation."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
FIXTURES = ROOT / "tests/fixtures/kov2112"


def source(name):
    return (FIXTURES / (name + ".kova")).read_text(encoding="utf-8")


def copy_task_sdk(root):
    # The runtime atomics imported by task and sync are SDK sources too.
    (root / "runtime").mkdir()
    shutil.copyfile(ROOT / "runtime/atomic.kova", root / "runtime/atomic.kova")
    return shutil.copytree(ROOT / "std", root / "std")


def invoke(program, *args, module=None, cancel_at_dispatch=False):
    with tempfile.TemporaryDirectory(prefix="kov2112-") as directory:
        path = Path(directory) / "main.kova"
        path.write_text(program, encoding="utf-8")
        if module:
            jobs = path.parent / "jobs"
            jobs.mkdir()
            (jobs / "jobs.kova").write_text(module, encoding="utf-8")
        std = ROOT / "std"
        if cancel_at_dispatch:
            # Cancel the queued worker before its cancellation check.
            # The submitter and worker have independent cancellation state.
            std = copy_task_sdk(path.parent)
            task = std / "task/task.kova"
            code = task.read_text(encoding="utf-8")
            start = code.index("fn run_task(")
            check = code.index("    if is_cancelled()", start, code.index("fn run_task_always("))
            task.write_text(code[:check] + "    if limiter != 0 { cancel_current() }\n" + code[check:],
                            encoding="utf-8")
        return subprocess.run(
            [BIN, *args, path], cwd=directory, capture_output=True, text=True,
            timeout=120, env=dict(os.environ, KOVA_SOURCE_ROOT=str(path.parent if cancel_at_dispatch else ROOT),
                                  KOVA_STD_DIR=str(std)), encoding="utf-8")


class Worker(unittest.TestCase):
    def trace(self, program, expected, **options):
        for level in ("-O0", "-O2"):
            with self.subTest(level=level):
                result = invoke(program, "run", level, "--verify-llvm", "--sanitize=mem", **options)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), expected)

    def test_named_job(self):
        self.trace(source("worker"), ["worker 2"])

    def test_typed_parameter_handoff(self):
        program = source("worker").replace("fn main()", """fn submit(scope: TaskScope, move job: send mut fn()) {
    assert(scope.spawn(move job).is_ok())
}
fn main()""").replace("assert(scope.spawn(move f).is_ok())", "submit(scope, move f)")
        self.trace(program, ["worker 2"])

    def test_cancel_after_two_calls(self):
        for annotation in ("", ": send mut fn() -> i64"):
            with self.subTest(annotation=annotation):
                program = source("cancel").replace("let mut f =", "let mut f" + annotation + " =")
                self.trace(program, ["cancel", "drop 42", "joined"])

    def test_annotated_move_chain(self):
        program = source("cancel").split("    assert(scope.spawn")[0]
        program += "    let mut j0: send mut fn() -> i64 = move f\n"
        for i in range(1, 128):
            program += f"    let mut j{i}: send mut fn() -> i64 = move j{i-1}\n"
        self.trace(program + "    assert_eq(j127(), 41)\n}\n", ["drop 41"])

    def test_rejected_direct_capture(self):
        program = source("cancel").split("    let ready")[0].replace("isolated(2, 4)", "local(1)")
        self.trace(program + """
    let permit = mgr.try_spawn_permit[Ticket]() catch { assert(false); return }
    let t = Ticket { id: 40 }
    let result = mgr.spawn(move || { println(f"exec {t.id}") })
    assert(match result { Err(SpawnErr.Overloaded) => true, _ => false })
}
""", ["drop 40"])

    def test_admission_cleanup(self):
        for setup, target, expected in (
            ("let permit = mgr.try_spawn_permit[Ticket]() catch { assert(false); return }",
             "mgr", "Overloaded"),
            ("scope.cancel()", "scope", "Canceled"),
            ("", "scope", None),
        ):
            with self.subTest(target=target, expected=expected):
                program = source("cancel").split("    let ready")[0]
                if target == "mgr":
                    program = program.replace("isolated(2, 4)", "local(1)")
                program += setup + """
    let mut t = Ticket { id: 40 }
    let mut job = move mut || { t.id += 1; println("exec") }
    let result = """ + target + """.spawn(move job)
"""
                if expected:
                    program += f"    assert(match result {{ Err(SpawnErr.{expected}) => true, _ => false }})\n}}\n"
                    self.trace(program, ["drop 40"])
                else:
                    self.trace(program + "    assert(result.is_ok()); assert(scope.join().is_ok())\n}\n",
                               ["exec", "drop 41"])

    def test_limit_discard(self):
        program = source("cancel").split("    let ready")[0].replace("TaskMgr,", "LimitMgr, TaskMgr,")
        program += """
    assert(scope.spawn(move || {
        let lim = LimitMgr.new(TaskMgr.local(2), 1)
        let mut t = Ticket { id: 40 }
        let mut job: send mut fn() = move mut || { t.id += 1; println("exec") }
        assert(lim.spawn(move job).is_ok())
        assert_eq(lim.admitted_count(), 1)
        println("accepted")
        let inner = lim.inner()
        inner.destroy()
    }).is_ok())
    let _ = scope.join()
}
"""
        self.trace(program, ["accepted", "drop 40"], cancel_at_dispatch=True)
        self.trace(program, ["accepted", "exec", "drop 41"])

    def test_dynamic_reentry(self):
        for level in ("-O0", "-O2"):
            with self.subTest(level=level):
                result = invoke(source("reentrant"), "run", level, "--verify-llvm")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("reentrant invocation of exclusive mut closure",
                              result.stdout + result.stderr)


class Permissions(unittest.TestCase):
    def reject(self, program, code, module=None):
        result = invoke(program, "check", "--format=json", module=module)
        self.assertEqual(result.returncode, 1, (program, result.stderr))
        diagnostics = json.loads(result.stdout)["targets"][0]["diagnostics"]
        self.assertIn(code, {d["code"] for d in diagnostics if d["severity"] == "error"},
                      (program, diagnostics))
        return diagnostics

    def test_parameter_double_spawn(self):
        self.reject("""import std.task.{TaskMgr}
fn submit(m: TaskMgr, move job: send mut fn()) {
    let _ = m.spawn(move job)
    let _ = m.spawn(move job)
}
fn main() {}
""", "E0208")

    def test_opaque_suspension(self):
        for param in ("mut job: mut fn()", "job: fn()", "job: scoped fn()", "mut job: send mut fn()"):
            with self.subTest(param=param):
                self.reject("fn hold(" + param + ") { yield(); job() }\nfn main() {}", "E0912")
        self.reject("""fn make() -> mut fn() { return move mut || {} }
fn hold() { let mut job = make(); yield(); job() }
fn main() {}
""", "E0912")

    def test_local_spawn_namesake(self):
        result = invoke("""@thread_bound
struct Local { n: i64 }
struct TaskMgr { id: i64 }
impl TaskMgr {
    fn spawn(self, arg: Local) -> i64 { return arg.n + self.id }
}
fn main() {
    let m = TaskMgr { id: 1 }
    assert_eq(m.spawn(Local { n: 2 }), 3)
}
""", "check")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_drop_erasure(self):
        head = source("cancel").split("fn main")[0] + """
fn transfer(m: TaskMgr, move job: send mut fn()) { let _ = m.spawn(move job) }
fn submit(m: TaskMgr) {
    let mut t = Ticket { id: 40 }
    let mut job: send mut fn() = move mut || { t.id += 1 }
"""
        for action in ("transfer(m, move job)", "job = move mut || {}"):
            with self.subTest(action=action):
                errors = self.reject(head + action + "\n}\nfn main() {}", "E0713")
                self.assertTrue(any(d["code"] == "E0713" and "environment destructor" in d["message"]
                                    for d in errors), errors)

    def test_aggregate_drop_erasure(self):
        head = source("cancel").split("fn main")[0] + """
struct Box { job: send mut fn() }
fn main() {
    let mut t = Ticket { id: 40 }
    let mut cb: send mut fn() = move mut || { t.id += 1 }
"""
        for value in ("Box { job: move cb }", "(move cb, 1)", "Some(move cb)",
                      "[move cb]", "[move cb; 1]"):
            with self.subTest(value=value):
                errors = self.reject(head + "    let wrapped = " + value + "\n}\n", "E0713")
                self.assertTrue(any(d["code"] == "E0713" and "environment destructor" in d["message"]
                                    for d in errors), errors)

    def test_original_owner_invalidated(self):
        self.reject(source("worker").replace("assert(scope.join", "f()\n    assert(scope.join"),
                    "E0208")

    def test_thread_bound_and_unknown(self):
        self.reject("""import std.task.{TaskMgr}
@thread_bound
struct Local { n: i64 }
fn submit(m: TaskMgr) {
    let mut x = Local { n: 0 }
    let mut job = move mut || { x.n += 1 }
    let _ = m.spawn(move job)
}
fn main() {}
""", "E0945")
        self.reject("""import std.task.{TaskMgr}
fn submit(m: TaskMgr, move job: mut fn()) { let _ = m.spawn(move job) }
fn main() {}
""", "E0945")

    def test_imported_result_needs_a_send_summary(self):
        self.reject("""package main
import jobs.{make}
import std.task.{TaskMgr}
fn submit(m: TaskMgr) {
    let mut job = make()
    let _ = m.spawn(move job)
}
fn main() {}
""", "E0945", module="""package jobs
pub fn make() -> mut fn() { return move mut || {} }
""")

    def test_send_does_not_grant_sharing(self):
        self.reject("""fn share(move cb: sync mut fn()) {}
fn main() {
    let mut n: i64 = 0
    let mut job = move mut || { n += 1 }
    share(move job)
}
""", "E0729")
        self.reject("""fn share(move cb: sync fn()) {}
fn bad(cb: send fn()) { share(move || cb()) }
fn main() {}
""", "E0729")

    def test_static_exclusion(self):
        head = """fn main() {
    let mut n: i64 = 1
    let mut f = move mut |v: i64| -> i64 { n += v; return n }
"""
        self.reject(head + "f(f(1)) }", "E0943")
        self.reject(head + "let mut g = f; f(g(1)) }", "E0713")

    def test_nested_borrow_cannot_cross_worker(self):
        self.reject("""import std.task.{TaskMgr}
fn submit(m: TaskMgr, v: []mut i64) {
    let mut job = move mut || { v[0] = 1 }
    let _ = m.spawn(move job)
}
fn main() {}
""", "E0712")

    def test_suspension(self):
        for body in (
            "let mut f = move mut || { wait(); n += 1 }; f()",
            "let mut f = mut || { n += 1 }; yield(); f()",
            "let x = Local { id: 1 }; let f = move || { yield(); let _ = x.id }; f()",
            "let f = move || { yield(); let _ = v[0] }; f()",
        ):
            with self.subTest(body=body):
                self.reject("""@thread_bound
struct Local { id: i64 }
fn test(v: []i64) {
    let mut n: i64 = 1
""" + body + """
}
fn wait() { yield() }
fn main() {}
""", "E0912")
