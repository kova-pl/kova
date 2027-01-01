"""Count body entries and per-owner drops across once closure handoffs."""

from collections import Counter
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
PROBE = """
@unique
struct Probe { id: i64 }
impl Drop for Probe {
    fn drop(move self) { println(f"drop {self.id}") }
}
fn entered(id: i64) { println(f"body {id}") }
"""
CASES = """
enum Failure { Stop }
struct Pair { left: Probe, right: Probe }

fn submit(move job: once fn(), run: i64) {
    if run == 0 { return }
    job()
}

fn read(p: Probe) -> i64 { return p.id }

fn transferred(id: i64, run: i64) {
    let p = Probe { id: id }
    assert(read(p) == id)
    let job: once fn() = move || { entered(p.id); p.drop() }
    submit(move job, run)
}

fn unused() {
    let a = Probe { id: 1 }
    let b = Probe { id: 2 }
    let job = move || { entered(a.id); a.drop(); b.drop() }
}

fn fail() -> Result[i64, Failure] { return Err(Failure.Stop) }

fn abort() -> Result[i64, Failure] {
    let a = Probe { id: 5 }
    let b = Probe { id: 6 }
    submit(move || { entered(a.id); a.drop(); b.drop() }, fail()?)
    return Ok(0)
}

fn partial() {
    let pair = Pair { left: Probe { id: 7 }, right: Probe { id: 8 } }
    let job = move || -> Probe { entered(pair.left.id); return move pair.left }
    let out = job()
    println(f"received {out.id}")
}

fn error_exit() {
    let a = Probe { id: 9 }
    let b = Probe { id: 10 }
    let job = move || -> Result[i64, Failure] {
        entered(a.id)
        a.drop()
        let n = fail()?
        b.drop()
        return Ok(n)
    }
    assert(job().is_err())
}

fn returned() -> once fn() {
    let p = Probe { id: 11 }
    return move || { entered(p.id); p.drop() }
}

fn main() {
    unused()
    transferred(3, 0)
    transferred(4, 1)
    assert(abort().is_err())
    partial()
    error_exit()
    let unused_return = returned()
}
"""
TASK_IMPORTS = """
import std.task.{TaskMgr, TaskScope, SpawnErr}
import std.sync.{Channel}
import std.time.{Deadline}
"""
CANCEL = """
fn main() {
    let mgr = TaskMgr.isolated(2, 4)
    defer mgr.destroy()
    let scope = TaskScope.new(mgr, Deadline.none())
    defer scope.destroy()
    let ready = Channel[i64].new(1)
    defer ready.destroy()
    let gate = Channel[i64].new(1)
    defer gate.destroy()
    let p = Probe { id: 12 }
    let queued = Probe { id: 13 }
    let job: send once fn() = move || { entered(queued.id); queued.drop() }
    assert(scope.spawn(move || {
        entered(p.id)
        ready.send(1) catch { assert(false) }
        if gate.recv().is_err() { return }
        job()
        p.drop()
    }).is_ok())
    assert((ready.recv() catch { 0 }) == 1)
    scope.cancel()
    assert(match scope.join() { Err(SpawnErr.Canceled) => true, _ => false })
}
"""
BACKENDS = (("--backend=llvm", "--opt=0", "--verify-llvm"),
            ("--backend=llvm", "--opt=2", "--verify-llvm"),
            ("--backend=direct" if os.name == "nt" else "--backend=direct-strict", "--opt=0"))


def invoke(source, command, flags):
    with tempfile.TemporaryDirectory(prefix="kov2111-") as directory:
        path = Path(directory) / "main.kova"
        path.write_text(source, encoding="utf-8")
        env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                   KOVA_CLEANUP_VERIFY="1")
        return subprocess.run([BIN, command, *flags, path], cwd=directory, env=env,
                              capture_output=True, text=True, timeout=180, encoding="utf-8")


class Cleanup(unittest.TestCase):
    def trace(self, source, flags, bodies, owners, extra=()):
        result = invoke(source, "run", flags)
        if "--backend=direct-strict" in flags and result.returncode:
            if ("direct-strict requires Debug (-O0), non-shared, supported direct target" in result.stderr
                    or "direct_x86_64_fallback: direct_x86_64: CBPIR body lowering pending on target host" in result.stderr
                    or (source.startswith(TASK_IMPORTS) and
                        ("direct_aarch64_fallback: length-aware text primitive keel_buf_as_str" in result.stderr
                         or "direct_x86_64_fallback:" in result.stderr))):
                self.skipTest(result.stderr.strip())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        # Count by identity so a duplicate cannot compensate for a missing drop.
        executions = Counter("body %d" % i for i in bodies)
        drops = Counter("drop %d" % i for i in owners)
        self.assertEqual(Counter(lines), executions + drops + Counter(extra))
        return lines

    def test_indirect_abort(self):
        for flags in BACKENDS:
            with self.subTest(flags=flags):
                self.trace(PROBE + """
enum Failure { Stop }
fn fail() -> Result[i64, Failure] { return Err(Failure.Stop) }
fn abort() -> Result[i64, Failure] {
    let dispatch = |move cb: once fn(), n: i64| { cb() }
    let p = Probe { id: 20 }
    let job: once fn() = move || { entered(p.id); p.drop() }
    dispatch(move job, fail()?)
    return Ok(0)
}
fn main() { assert(abort().is_err()) }
""", flags, (), (20,))

    def test_mixed_abort(self):
        for flags in BACKENDS:
            with self.subTest(flags=flags):
                self.trace(PROBE + """
enum Failure { Stop }
fn fail() -> Result[i64, Failure] { return Err(Failure.Stop) }
fn take(move cb: once fn(), move p: Probe, other: Probe, n: i64) { cb() }
fn abort() -> Result[i64, Failure] {
    let a = Probe { id: 21 }
    let b = Probe { id: 22 }
    let c = Probe { id: 23 }
    let job: once fn() = move || { entered(a.id); a.drop() }
    take(move job, move b, c, fail()?)
    return Ok(0)
}
fn main() { assert(abort().is_err()) }
""", flags, (), (21, 22, 23))

    def test_once_field(self):
        for flags in BACKENDS:
            with self.subTest(flags=flags):
                self.trace(PROBE + """
@unique
struct Holder { job: once fn() }
fn hold(id: i64, extract: bool) {
    let p = Probe { id: id }
    let h = Holder { job: move || { entered(p.id); p.drop() } }
    if extract { let job = move h.job }
}
fn main() { hold(24, false); hold(25, true) }
""", flags, (), (24, 25))

    def test_lifted_parameter(self):
        for flags in BACKENDS:
            with self.subTest(flags=flags):
                self.trace(PROBE + """
fn main() {
    let dispatch = |move cb: once fn()| { return }
    let p = Probe { id: 26 }
    let job: once fn() = move || { entered(p.id); p.drop() }
    dispatch(move job)
}
""", flags, (), (26,))

    def test_ownership(self):
        for flags in BACKENDS:
            with self.subTest(flags=flags):
                lines = self.trace(PROBE + CASES, flags, (4, 7, 9), range(1, 12), ("received 7",))
                self.assertLess(lines.index("drop 8"), lines.index("received 7"))
                self.assertLess(lines.index("received 7"), lines.index("drop 7"))

    def test_permit_discard_before_free(self):
        result = subprocess.run([BIN, "check", "--emit-llvm", "--opt=0", ROOT / "std/task/task.kova"],
                                cwd=ROOT, capture_output=True, text=True, timeout=180,
                                env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std")), encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in ("release_permit", "release_permit_canceled"):
            with self.subTest(name=name):
                target = re.search(r"(?m)^define .*void @kova_fn_std_task__" + name + r"\(", result.stdout)
                self.assertIsNotNone(target)
                body = result.stdout[target.end():].split("\n}", 1)[0]
                self.assertIn("load %struct.ReservedJob", body)
                self.assertIn("load %struct.TaskBody", body)
                blocks = dict(re.findall(r"(?ms)^([\w.]+):(.*?)(?=^[\w.]+:|\Z)", body))
                # Follow both limiter branches. Every normal return must free
                # storage once, and the indirect discard must see it live.
                pending = [("entry", False)]
                visited = set()
                discarded = returned = False
                while pending:
                    label, freed = pending.pop()
                    if (label, freed) in visited:
                        continue
                    visited.add((label, freed))
                    for line in blocks[label].splitlines():
                        if "call void %" in line:
                            self.assertFalse(freed, line)
                            discarded = True
                        if "@kova_fn_std_mem____free_state" in line:
                            self.assertFalse(freed, line)
                            freed = True
                        if "ret void" in line:
                            self.assertTrue(freed, line)
                            returned = True
                        pending.extend((dest, freed) for dest in re.findall(r"label %([\w.]+)", line))
                self.assertTrue(discarded and returned)

    def test_spawn_rejection(self):
        for flags in BACKENDS:
            with self.subTest(flags=flags):
                self.trace(TASK_IMPORTS + PROBE + """
fn main() {
    let mgr = TaskMgr.isolated(2, 4)
    defer mgr.destroy()
    let scope = TaskScope.new(mgr, Deadline.none())
    defer scope.destroy()
    scope.cancel()
    let p = Probe { id: 27 }
    assert(scope.spawn(move || { entered(p.id); p.drop() }).is_err())
}
""", flags, (), (27,))

    def test_cancel_job_needs_explicit_send(self):
        program = TASK_IMPORTS + PROBE + CANCEL.replace("job: send once", "job: once")
        result = invoke(program, "check", ())
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("E0945", result.stderr)

    def test_cancel_after_submission(self):
        for flags in BACKENDS:
            with self.subTest(flags=flags):
                self.trace(TASK_IMPORTS + PROBE + CANCEL, flags, (12,), (12, 13))


DEBT = """
@unique
@must_use("settle")
struct Debt { id: i64 }
impl Debt { fn settle(move self) { let Debt { id: id } = move self } }
fn main() {
    let d = Debt { id: 15 }
"""


class Diagnostics(unittest.TestCase):
    def reject(self, source, code, message):
        for flags in BACKENDS:
            with self.subTest(flags=flags, code=code):
                result = invoke(source, "check", (*flags, "--format=json"))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                issues = json.loads(result.stdout)["targets"][0]["diagnostics"]
                errors = [d for d in issues if d["severity"] == "error"]
                self.assertEqual([d["code"] for d in errors], [code], errors)
                self.assertIn(message, errors[0]["message"])

    def test_second_call(self):
        self.reject(PROBE + """
fn main() {
    let p = Probe { id: 14 }
    let job: once fn() = move || { entered(p.id); p.drop() }
    job()
    job()
}
""", "E0941", "once")

    def test_second_transfer(self):
        self.reject(PROBE + """
fn submit(move job: once fn()) {}
fn main() {
    let p = Probe { id: 14 }
    let job: once fn() = move || { entered(p.id); p.drop() }
    submit(move job)
    submit(move job)
}
""", "E0941", "once")

    def test_unsettled_linear_owner(self):
        debt = DEBT
        self.reject(debt + "}\n", "E0709", "resource `d`")
        self.reject(debt + "    let job: once fn() = move || { d.settle() }\n}\n",
                    "E0709", "capture `d`")

    def test_linear_transfer(self):
        self.reject("fn ignore(move job: once fn()) {}\n" + DEBT + """
    let job: once fn() = move || { d.settle() }
    ignore(move job)
}
""", "E0709", "capture `d`")

    def test_linear_closure_exits(self):
        for body in ("if d.id == 15 { return }; d.settle()", "println(d.id)"):
            self.reject(DEBT + "    let job: once fn() = move || { " + body +
                        " }\n    job()\n}\n", "E0709", "resource `d`")

    def test_linear_aggregate_storage(self):
        header = """
@unique
struct Wrapper { job: once fn() }
fn ignore(move w: Wrapper) {}
"""
        for storage in (
            "let w = Wrapper { job: move cb }",
            "let w = Wrapper { job: move cb }; ignore(move w)",
            "let w = (move cb, 1)",
            "let w = [move cb]",
            "let w = [move cb; 1]",
            "let w = Some(move cb)",
            "let mut w = Wrapper { job: move || {} }; w.job = move cb",
        ):
            with self.subTest(storage=storage):
                self.reject(header + DEBT + "    let cb: once fn() = move || { d.settle() }\n    " +
                            storage + "\n}\n", "E0709", "capture `d`")

    def test_inline_aggregate_after_callback_reassignment(self):
        source = "@unique\nstruct Wrapper { job: once fn() }\n" + DEBT + """
    let mut cb: once fn() = move || {}
    cb = move || { d.settle() }
    let alias: once fn() = move cb
"""
        for storage in (
            "let w = Wrapper { job: move || { alias() } }",
            "let w = (move || { alias() }, 1)",
            "let w = [move || { alias() }]",
            "let w = [move || { alias() }; 1]",
            "let w = Some(move || { alias() })",
            "let mut w = Wrapper { job: move || {} }; w.job = move || { alias() }",
        ):
            with self.subTest(storage=storage):
                self.reject(source + "    " + storage + "\n}\n", "E0709", "capture `d`")

    def test_nested_linear_capture(self):
        nested = "fn ignore(move job: once fn()) {}\n" + DEBT + """
    let inner: once fn() = move || { d.settle() }
    let outer: once fn() = move || { inner() }
"""
        for end in ("", "ignore(move outer)", "let top: once fn() = move || { outer() }"):
            with self.subTest(end=end):
                self.reject(nested + end + "\n}\n", "E0709", "capture `d`")

    def test_nested_linear_early_return(self):
        self.reject(DEBT + """
    let inner: once fn() = move || { d.settle() }
    let outer: once fn(bool) = move |skip: bool| { if skip { return }; inner() }
    outer(true)
}
""", "E0709", "capture `d`")

    def test_nested_linear_consumption(self):
        for flags in BACKENDS:
            with self.subTest(flags=flags):
                result = invoke(DEBT + """
    let inner: once fn() = move || { d.settle() }
    let outer: once fn() = move || { inner() }
    outer()
}
""", "check", flags)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
