"""Exercise the two-word callable ABI at real storage and invocation sites."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests.cli.test_kov2111_once_cleanup import BIN, PROBE, ROOT, TASK_IMPORTS, invoke


class Lifecycle(unittest.TestCase):
    def trace(self, program, expected):
        for level in ("-O0", "-O2"):
            with self.subTest(level=level):
                result = invoke(program, "run", (level, "--verify-llvm", "--sanitize=mem"))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.splitlines(), expected)

    def test_implicit_discard_after_replacement(self):
        self.trace(PROBE + """
fn main() {
    let mut slot: mut fn() -> i64 = || 0
    let p = Probe { id: 12 }
    slot = move || p.id
    let _ = slot
    println("discarded")
}
""", ["drop 12", "discarded"])

    def test_reassigned_sync_pair(self):
        self.trace("""
fn invoke(cb: fn() -> i64) -> i64 { return cb() }
fn main() {
    let first: i64 = 1
    let mut slot: @no_suspend fn() -> i64 = move || first + 100
    let x: i64 = 6
    let y: i64 = 7
    slot = move || x * y
    let adapted: fn() -> i64 = slot
    slot = || 99
    println(invoke(adapted))
    println(invoke(|| { yield(); return 8 }))
}
""", ["42", "8"])

    def test_generic_shared_owner(self):
        self.trace(PROBE + """
fn use[T](arg: T) {
    let p = Probe { id: 13 }
    let cb: fn() -> i64 = move || p.id
    assert_eq(cb(), 13)
}
fn main() {
    use[i64](1)
    println("returned")
}
""", ["drop 13", "returned"])

    def test_adapted_owner_forwards_arguments_and_drop(self):
        self.trace(PROBE + """
fn main() {
    let a = Probe { id: 2 }
    let mut slot: @no_suspend fn(i64) -> i64 = move |x: i64| a.id + x
    let b = Probe { id: 6 }
    slot = move |x: i64| b.id * x
    let adapted: fn(i64) -> i64 = move slot
    let other: fn(i64) -> i64 = |x: i64| { yield(); return x }
    println(adapted(other(7)))
}
""", ["drop 2", "42", "drop 6"])

    def test_one_slot_three_targets(self):
        self.trace(PROBE + """
fn main() {
    let plain = || 7
    let mut slot: mut fn() -> i64 = || 7
    assert_eq(slot(), plain())
    let t = Probe { id: 11 }
    let read = move || t.id
    assert_eq(read(), 11)
    slot = move read
    assert_eq(slot(), 11)
    assert_eq(slot(), 11)
    let mut direct_n: i64 = 20
    let mut direct = move mut || { direct_n += 1; return direct_n }
    let mut n: i64 = 20
    slot = move mut || { n += 1; return n }
    println("replaced")
    assert_eq(slot(), direct())
    assert_eq(slot(), direct())
}
""", ["drop 11", "replaced"])

    def test_owned_replace_discard_and_unused(self):
        self.trace(PROBE + """
fn main() {
    let a = Probe { id: 1 }
    let mut cb: fn() -> i64 = move || a.id
    assert_eq(cb(), 1)
    assert_eq(cb(), 1)
    let b = Probe { id: 2 }
    cb = move || b.id
    println("replaced")
    let alias: fn() -> i64 = move cb
    let _ = move alias
    println("discarded")
    let c = Probe { id: 3 }
    let unused: fn() -> i64 = move || c.id
}
""", ["drop 1", "replaced", "drop 2", "discarded", "drop 3"])

    def test_borrowed_object_through_dyn(self):
        self.trace(PROBE + """
trait Read { fn get(self) -> i64 }
struct Box { cb: fn() -> i64 }
impl Read for Box { fn get(self) -> i64 { return (self.cb)() } }
fn twice(r: dyn Read) { assert_eq(r.get(), 42); assert_eq(r.get(), 42) }
fn use(p: Probe) {
    let box = Box { cb: || p.id }
    twice(box)
}
fn main() {
    let a = Probe { id: 42 }
    use(a)
    println(a.id)
}
""", ["42", "drop 42"])

    def test_shared_handle(self):
        self.trace("""import std.sync.arc.{Arc}
fn use(a: Arc[i64]) {
    let other = a.clone()
    let cb: fn() -> i64 = move || other.read()
    assert_eq(cb(), 77)
    assert_eq(cb(), 77)
    assert_eq(a.strong_count(), 2)
}
fn main() {
    let a = Arc[i64].new(77)
    use(a)
    println(a.strong_count())
}
""", ["1"])

    def test_cancel_live_read_only_owner(self):
        self.trace(TASK_IMPORTS + PROBE + """
fn main() {
    let mgr = TaskMgr.isolated(2, 4)
    defer mgr.destroy()
    let scope = TaskScope.new(mgr, Deadline.none())
    defer scope.destroy()
    let ready = Channel[i64].new(1)
    defer ready.destroy()
    let gate = Channel[i64].new(1)
    defer gate.destroy()
    let t = Probe { id: 40 }
    let f: send fn() -> i64 = move || t.id
    assert(scope.spawn(move || {
        let job: send fn() -> i64 = move f
        assert_eq(job(), 40)
        assert_eq(job(), 40)
        let _ = ready.send(1)
        let _ = gate.recv()
    }).is_ok())
    assert_eq(ready.recv() catch { 0 }, 1)
    println("cancel")
    scope.cancel()
    assert(match scope.join() { Err(SpawnErr.Canceled) => true, _ => false })
    println("joined")
}
""", ["cancel", "drop 40", "joined"])


class Permissions(unittest.TestCase):
    def reject(self, program, code, message=""):
        result = invoke(program, "check", ())
        self.assertEqual(result.returncode, 1, (program, result.stderr))
        self.assertNotIn("error[E0101]", result.stderr)
        self.assertIn("error[" + code + "]" + message, result.stderr)

    def test_unproven_generic_casts(self):
        for target in ("send fn() -> i64", 'extern "C" fn() -> i64'):
            for op, cast in (("cast", "v as Target"), ("bitcast", "unsafe { builtin.bitcast[Target](v) }")):
                with self.subTest(target=target, cast=cast):
                    self.reject("type Target = " + target + "\nfn forge[T](v: T) -> Target { return " + cast + " }" + """
fn main() {
    let n: i64 = 7
    let cb: fn() -> i64 = move || n
    let _ = forge(cb)
}
""", "E0202", ": " + op + " cannot change a callable environment or its permissions")

    def test_specialized_generic_casts(self):
        for op, cast in (("cast", "v as U"), ("bitcast", "unsafe { builtin.bitcast[U](v) }")):
            forge = "fn forge[T, U](v: T) -> U { return " + cast + " }\n"
            for target in ("scoped fn() -> i64", "mut fn() -> i64", 'extern "C" fn() -> i64'):
                with self.subTest(op=op, target=target):
                    self.reject(forge + "type Target = " + target + """
type Source = fn() -> i64
fn main() {
    let n: i64 = 7
    let cb: Source = move || n
    let _ = forge[Source, Target](cb)
}
""", "E0202", ": " + op + " cannot change a callable environment or its permissions")
            with self.subTest(op=op, target="u64"):
                result = invoke(forge + "fn main() { let _ = forge[i64, u64](7) }", "check", ())
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_scoped_storage_recovery(self):
        for storage in ("let box = Box { cb: cb }", "let item = Item.Job(cb)",
                        "let opt: Option[scoped fn()] = Some(cb)",
                        "let res: Result[scoped fn(), i64] = Ok(cb)",
                        "let err: Result[i64, scoped fn()] = Err(cb)"):
            with self.subTest(storage=storage):
                self.reject("""struct Box { cb: scoped fn() }
enum Item { Job(scoped fn()) }
fn main() {
    let cb: fn() = || {}
    """ + storage + "\n}", "E0933")

    def test_scoped_uninit_write(self):
        self.reject("""fn store(mut cell: MaybeUninit[scoped fn()], cb: fn()) {
    let _ = cell.write(cb)
}
fn main() {}
""", "E0933")

    def test_scoped_call_loan(self):
        result = invoke("""fn borrow(cb: scoped fn()) { cb() }
fn main() {
    let cb: fn() = || {}
    borrow(cb)
    cb()
}
""", "check", ())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_producer_changes_recheck_unchanged_consumer(self):
        cases = [
            ("cb: fn() -> i64", "cb: send fn() -> i64", "",
             "fn main() { let cb: fn() -> i64 = || 42; println(queue(cb)) }", "E0729"),
            ("move cb: once fn() -> i64", "cb: fn() -> i64", "", PROBE + """
fn main() {
    let p = Probe { id: 7 }
    let cb: fn() -> i64 = move || p.id
    println(queue(cb))
}
""", "E0202"),
            ("move cb: send @no_suspend once fn() -> i64",
             "move cb: send @no_suspend once fn() -> i64", "yield(); ", """
@no_suspend
fn consume() -> i64 {
    let cb: send @no_suspend fn() -> i64 = || 42
    return queue(cb)
}
fn main() { println(consume()) }
""", "E0971"),
        ]
        for before, after, prefix, consumer, code in cases:
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                src = root / "project" / "src"
                src.mkdir(parents=True)
                (src.parent / "mod.kova").write_text('Mod { name: "suite", paths: ["src"] }\n', encoding="utf-8")
                (src / "main.kova").write_text("import provider.{queue}\n" + consumer, encoding="utf-8")
                producer = src / "provider.kova"
                env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                           KOVA_CACHE_DIR=str(root / "cache"), KEEL_FRONTEND_CACHE="1", KEEL_CGU_CACHE="1")
                env.pop("KEEL_NO_CACHE", None)

                def build(**options):
                    return subprocess.run(
                        [BIN, "build", src.parent, "--opt=0", "--timings", "--format=json",
                         "-o", root / ("app.exe" if os.name == "nt" else "app")],
                        cwd=root, env=dict(env, **options), capture_output=True, text=True, timeout=180, encoding="utf-8")

                template = "package provider\npub fn queue(%s) -> i64 { %sreturn cb() }\n"
                producer.write_text(template % (before, ""), encoding="utf-8")
                cold = build()
                self.assertEqual(cold.returncode, 0, cold.stdout + cold.stderr)
                warm = build()
                self.assertEqual(warm.returncode, 0, warm.stdout + warm.stderr)
                metrics = json.loads(warm.stdout.splitlines()[-1])
                self.assertTrue(metrics["noop_fastpath"] or metrics["frontend_whole_hits"] > 0, metrics)
                producer.write_text(template % (after, prefix), encoding="utf-8")
                for result in (build(), build(KEEL_NO_CACHE="1")):
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertRegex(result.stderr, r"main\.kova:\d+:\d+: error\[" + code + r"\]")

    def test_owned_copy_and_clone(self):
        for trait in ("Copy", "Clone"):
            with self.subTest(trait=trait):
                self.reject(PROBE + "fn require[T: " + trait + "](v: T) {}\n" + """
fn main() {
    let p = Probe { id: 7 }
    let cb: fn() -> i64 = move || p.id
    require(cb)
}
""", "E0210")

    def test_erased_bounds_and_effects(self):
        for marker in ("send", "sync", "@pure", "@no_io", "@no_alloc", "@no_panic", "scoped"):
            with self.subTest(marker=marker):
                self.reject("""fn main() {
    let n: i64 = 4
    let cb: fn() -> i64 = move || { println(f"allocated {n}"); return n }
    let forged: """ + marker + " fn() -> i64 = cb\n}", "E0933" if marker == "scoped" else "E0729")

    def test_thread_bound_and_exclusive(self):
        self.reject("""@thread_bound
struct Local { id: i64 }
fn main() {
    let t = Local { id: 2 }
    let cb: fn() -> i64 = move || t.id
    let bad: send fn() -> i64 = cb
}
""", "E0729")
        self.reject("""fn main() {
    let mut n: i64 = 0
    let mut cb: mut fn() -> i64 = move mut || { n += 1; return n }
    let shared: fn() -> i64 = move cb
}
""", "E0202")

    def test_suspending_target(self):
        self.reject("""fn main() {
    let cb: fn() = || { yield() }
    let bad: @no_suspend fn() = cb
    bad()
}
""", "E0971")

    def test_bare_c_pointer(self):
        self.reject("""fn main() {
    let n: i64 = 7
    let raw: extern "C" fn() -> i64 = move || n
}
""", "E0977")
        for conversion in ('let raw: extern "C" fn() -> i64 = cb',
                           'let raw = unsafe { builtin.bitcast[extern "C" fn() -> i64](cb) }'):
            with self.subTest(conversion=conversion):
                self.reject("""fn main() {
    let n: i64 = 7
    let cb: fn() -> i64 = move || n
    """ + conversion + "\n}", "E0202")

    def test_view_cannot_escape(self):
        self.reject("""fn bad(view: []u8) -> fn() -> i64 {
    let cb: fn() -> i64 = move || view.len()
    return cb
}
fn main() {}
""", "E0712")

    def test_once_alias(self):
        self.reject(PROBE + """
fn main() {
    let p = Probe { id: 8 }
    let original: once fn() = move || p.drop()
    let cb: once fn() = move original
    cb()
    cb()
}
""", "E0941")


if __name__ == "__main__":
    unittest.main()
