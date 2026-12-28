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
