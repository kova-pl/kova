"""Check real manager transitions and the permissions of their targets."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from tests.cli.test_kov2112_closure_transfer import BIN, ROOT, invoke


FIXTURES = ROOT / "tests/fixtures/kov2114"


class Permissions(unittest.TestCase):
    def reject(self, body, code, message=""):
        program = "import std.task.{TaskMgr}\n" + body + "\nfn main() {}"
        result = invoke(program, "check", "--format=json")
        self.assertEqual(result.returncode, 1, (program, result.stdout, result.stderr))
        errors = json.loads(result.stdout)["targets"][0]["diagnostics"]
        self.assertTrue(any(d["severity"] == "error" and d["code"] == code
                            and message in d["message"] for d in errors), errors)

    def test_consumed_even_on_failure(self):
        self.reject("""fn submit(m: TaskMgr) {
    let p = m.try_spawn_permit[i64]() catch { return }
    let result = m.spawn(move || { p.drop() })
    if result.is_err() { p.drop() }
}""", "E0208")

    def test_reclaimer_cannot_keep_frame(self):
        self.reject("""fn rejected(frame: []u8) -> fn() -> i64 {
    let reclaim: fn() -> i64 = move || frame.len()
    return reclaim
}""", "E0712", "frame")
        self.reject("""fn submit(m: TaskMgr, frame: []mut i64) {
    let mut reclaim = move mut || { frame[0] = 1 }
    let _ = m.spawn(move reclaim)
}""", "E0712")

    def test_permit_is_only_admission(self):
        for op, code in [
            ("let _ = p.handle", "E0961"),
            ("p.bind()", "E0201"),
            ("p.spawn_with_permit(move || { yield() })", "E0971"),
            ("unsafe { p.spawn_with_permit(move || { let _ = ptr_load[i64](0, 0) }) }",
             "E0224"),
        ]:
            with self.subTest(op=op):
                self.reject("""fn submit(m: TaskMgr) {
    let p = m.try_spawn_permit[i64]() catch { return }
    """ + op + "\n}", code)

    def test_relay_requires_owned_capture(self):
        self.reject("""fn relay(m: TaskMgr, move job: send @no_suspend once fn() -> void) {
    let p = m.try_spawn_permit[i64]() catch { return }
    p.spawn_with_permit(move job)
}
fn submit(m: TaskMgr) {
    let local: i64 = 7
    relay(m, || { println(local) })
}""", "E0713", "local")

    def test_forwarding_target(self):
        self.reject("""struct Relay { address: i64 }
impl Relay {
    fn forward(self) { ptr_store[i64](self.address, 0, 1) }
}
fn submit(m: TaskMgr, r: Relay) {
    let _ = m.spawn(move || { r.forward() })
}""", "E0224", "ptr_store")
        self.reject("""type Target = send fn() -> i64
fn forge[T](v: T) -> Target { return v as Target }
fn submit() {
    let n: i64 = 7
    let cb: fn() -> i64 = move || n
    let _ = forge(cb)
}""", "E0202", "permissions")


def instrument(std):
    """Observe actual limiter mutations. Cancel only the marked queue at commit."""
    path = std / "task/task.kova"
    source = path.read_text(encoding="utf-8")
    commit = "unsafe { keel_vthread_spawn_permit_commit(permit, invoke, discard) }"
    for needle, replacement in [
        ("state.inflight += 1", 'state.inflight += 1\n    println("slot-debit")'),
        ("state.inflight -= 1", 'state.inflight -= 1\n    println("slot-release")'),
        ("limit_release_slot(address)", 'println("notify")\n        limit_release_slot(address)'),
        (commit, 'if self.max_concurrent() == 2 { cancel_current(); println("cancel 3") }\n        ' + commit),
    ]:
        if source.count(needle) != 1:
            raise AssertionError(f"missing or ambiguous limiter hook {needle}")
        source = source.replace(needle, replacement)
    path.write_text(source, encoding="utf-8")


class Protocol(unittest.TestCase):
    def run_trace(self, name, level="-O0"):
        with tempfile.TemporaryDirectory(prefix="kov2114-") as directory:
            root = Path(directory)
            src = shutil.copytree(FIXTURES, root / "src")
            std = ROOT / "std"
            if name == "limit":
                std = shutil.copytree(std, root / "std")
                instrument(std)
            result = subprocess.run(
                [BIN, "run", level, "--verify-llvm", "--sanitize=mem", src / (name + ".kova")],
                cwd=root, capture_output=True, text=True, timeout=180,
                env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(std)))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout.splitlines()

    def verify(self, lines, limit=False):
        # Each fixture serializes submissions. Only a rejected wake may refer
        # to a retired epoch. Never sort the trace or coalesce duplicate drops.
        epochs = []
        stale_during_reuse = False
        for line in lines:
            event, *args = line.split()
            if event == "submit":
                self.assertTrue(not epochs or "drain" in epochs[-1], lines)
                epochs.append([])
            self.assertTrue(epochs, lines)
            events = epochs[-1]
            if event == "late-wake":
                old, = map(int, args)
                self.assertTrue(0 < old <= len(epochs))
                self.assertIn("env-destroy", epochs[old - 1])
                stale_during_reuse |= old < len(epochs) and "slot-release" not in events
                continue
            if limit and event in {"slot-debit", "slot-release", "notify"}:
                self.assertFalse(args)
            else:
                self.assertEqual(args, [str(len(epochs))], line)
            self.assertNotIn("drain", events)
            self.assertNotIn(event, events, line)
            events.append(event)

        coverage = set()
        for events in epochs:
            required = set()

            def before(*names):
                required.update(names)
                for name in names:
                    self.assertIn(name, events)
                positions = [events.index(name) for name in names]
                self.assertEqual(positions, sorted(positions), events)

            accepted = "admit" in events
            canceled = "cancel" in events
            before("submit", "slot-debit", "slot-release", "drain")
            before("slot-debit", "env-destroy", "drain")
            if accepted:
                before("slot-debit", "admit", "env-destroy")
                if canceled:
                    before("slot-debit", "cancel", "env-destroy")
                else:
                    before("admit", "start", "env-destroy")
            else:
                before("slot-debit", "reject", "drain")
            if limit:
                if accepted:
                    before("env-destroy", "notify", "slot-release")
                    if canceled:
                        before("cancel", "admit")
                else:
                    before("slot-release", "env-destroy", "reject")
                coverage.add((accepted, canceled))
            else:
                routes = {"direct", "reserve", "scope-reserve"}.intersection(events)
                self.assertEqual(len(routes), 1, events)
                route = routes.pop()
                coverage.add((route, accepted, canceled))
                before("submit", "permit-acquire", "slot-debit", "lease-acquire",
                       "env-create", route, "env-destroy", "lease-release", "slot-release")
                before("admit" if accepted else "reject", "permit-release", "drain")
                if canceled or not accepted:
                    before("slot-release", "permit-release")
                if accepted:
                    if route != "direct":
                        before(route, "reserved", "admit")
                    if canceled:
                        before("admit", "cancel", "env-destroy", "permit-release")
                    else:
                        before("permit-release", "wake", "start", "in-flight",
                               "access", "exit", "env-destroy")
                        if route == "direct":
                            before("in-flight", "reentrant-close", "reclaim-blocked", "access")
                elif route == "direct":
                    before("slot-release", "reject")
                else:
                    before(route, "reject", "caller-retained", "env-destroy")
            self.assertEqual(set(events), required, events)
        if limit:
            self.assertEqual(coverage, {(False, False), (True, False), (True, True)})
        else:
            self.assertTrue(stale_during_reuse)
            self.assertEqual(coverage, {("reserve", True, False), ("reserve", False, False),
                                        ("direct", True, False), ("direct", False, False),
                                        ("scope-reserve", True, True)})

    def test_manager(self):
        for level in ("-O0", "-O2"):
            with self.subTest(level=level):
                lines = self.run_trace("main", level)
                self.verify(lines)
                for epoch, boundaries in [
                    (2, ["env-destroy", "lease-release", "slot-release"]),
                    (4, ["caller-retained", "env-destroy", "lease-release", "slot-release"]),
                ]:
                    for boundary in boundaries:
                        mutated = lines.copy()
                        release = f"permit-release {epoch}"
                        mutated.remove(release)
                        mutated.insert(mutated.index(f"{boundary} {epoch}"), release)
                        with self.subTest(epoch=epoch, boundary=boundary), self.assertRaises(AssertionError):
                            self.verify(mutated)
                for original, replacement in [
                    ("slot-debit 1", ["slot-debit 1"] * 2),
                    ("lease-release 1", []),
                    ("env-destroy 1", ["env-destroy 1", "access 1"]),
                    ("wake 3", ["access 1"]),
                    ("cancel 2", ["cancel 2", "start 2"]),
                    ("reclaim-blocked 3", ["slot-release 3"]),
                ]:
                    i = lines.index(original)
                    with self.subTest(mutation=original), self.assertRaises(AssertionError):
                        self.verify(lines[:i] + replacement + lines[i+1:])

    def test_early_return(self):
        self.assertEqual(self.run_trace("early"), [
            "submit 1", "permit-acquire 1", "slot-debit 1", "lease-acquire 1",
            "env-create 1", "reserve 1", "reserved 1", "admit 1", "permit-release 1",
            "start 1", "in-flight 1", "access 1", "exit 1", "env-destroy 1",
            "lease-release 1", "slot-release 1", "returned",
        ])

    def test_limit_notifications(self):
        lines = self.run_trace("limit")
        self.verify(lines, limit=True)
        i = lines.index("notify")
        with self.assertRaises(AssertionError):
            self.verify(lines[:i] + lines[i+1:], limit=True)

    def test_running_cancel(self):
        # The ready channel orders cancellation after entry, and the gate
        # cannot complete normally. Join must observe the owner's destruction.
        source = (FIXTURES.parent / "kov2112/cancel.kova").read_text(encoding="utf-8")
        source = source.replace("let mut job = move f", 'println("start"); let mut job = move f')
        source = source.replace("let _ = ready.send", 'println("in-flight"); let _ = ready.send')
        result = invoke(source, "run", "--verify-llvm", "--sanitize=mem")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["start", "in-flight", "cancel", "drop 42", "joined"])
