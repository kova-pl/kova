"""Compile external callers and trusted internal fixtures with the same compiler."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = os.environ.get("KOVA", ROOT / "build/kova")


class D7Boundaries(unittest.TestCase):
    def reject(self, source, diagnostic, trusted=False):
        directory = ROOT / "tests/fixtures" if trusted else None
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            entry = Path(tmp) / "main.kova"
            entry.write_text(source)
            result = subprocess.run([KOVA, "check", entry], cwd=ROOT, timeout=270,
                                    capture_output=True, text=True)
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, output)
            self.assertIn(diagnostic, output)

    def test_stream_is_opaque(self):
        for statement in ("let forged = TcpStream { fd: 1 }", "let raw = stream.fd"):
            with self.subTest(statement=statement):
                self.reject("import std.net.{TcpStream}\n"
                            "fn examine(stream: TcpStream) { " + statement + " }\n"
                            "fn main() {}\n", "E0212")

    def test_internal_descriptor_bridges_are_inaccessible(self):
        for expression in ("unsafe { TcpStream.__from_fd()(1) }", "stream.__borrow_fd()"):
            with self.subTest(expression=expression):
                self.reject("import std.net.{TcpStream}\n"
                            "fn probe(stream: TcpStream) { let raw = " + expression + " }\n"
                            "fn main() {}", "E0925")

    def test_fs_error_has_one_spelling(self):
        self.reject("import std.fs.{FsError}\nfn main() { let old = FsError.Other }", "E0201")

    def test_bounded_read_requires_observing_the_result(self):
        self.reject("import std.bytes.bytesize.{ByteSize}\n"
                    "import std.net.{TcpStream}\n"
                    "fn read(stream: TcpStream) -> String { return stream.recv_bounded(ByteSize.b(1)) }\n"
                    "fn main() {}", "E0202")

    def test_frame_requires_validation_even_for_internal_importers(self):
        for field in ("alloc_id", "byte_len", "base_alignment", "schema_version"):
            with self.subTest(field=field):
                self.reject("import std.sys.verified_frame.{ValidatedFrame}\n"
                            "fn examine(frame: ValidatedFrame) { let raw = frame." + field +
                            " }\nfn main() {}\n", "E0212", trusted=True)
        self.reject("import std.sys.verified_frame.{ValidatedFrame}\n"
                    "fn main() { let forged = ValidatedFrame { alloc_id: 1, byte_len: 0, "
                    "base_alignment: 1, schema_version: 0 } }\n", "E0212", trusted=True)

    def test_cold_packet_moves_once(self):
        for use in ("root.context(\"outer\")", "root.with_field(\"k\", \"v\")"):
            self.reject('import std.err.{AnyError}\nfn main() { let root = AnyError.msg("x"); '
                        'let wrapped = ' + use + '; root.drop(); wrapped.drop() }', "E0208")
        self.reject('import std.err.{AnyError}\nfn main() { let root = AnyError.msg("x"); '
                    'let copy = root; root.drop(); copy.drop() }', "E0713")

    def test_frame_text_cannot_escape(self):
        for field in ("code", "message"):
            self.reject('import std.err.{ErrorFrame}\nfn leak(f: ErrorFrame) -> String '
                        '{ return f.' + field + ' }\nfn main() {}', "E0201")

    def test_manager_requires_typed_decision(self):
        self.reject('import std.err.{ErrorManager, TrapDecision, TrapInfo}\n'
                    'struct Policy {}\nimpl ErrorManager for Policy {\n'
                    'pub fn decide(self, info: TrapInfo, locked: bool) -> TrapDecision '
                    '{ return TrapDecision.IsolateTask }\n}\nfn main() {}', 'E0912')
        self.assertNotIn("ErrorManagerV1", (ROOT / "std/err/err.kova").read_text())

    def test_scope_rejects_raw_ticks(self):
        self.reject('import std.task.{TaskMgr, TaskScope}\n'
                    'fn bad(m: TaskMgr) { let s = TaskScope.new(m, 123); s.destroy() }\n'
                    'fn main() {}', 'Deadline')

    def test_native_contracts(self):
        for fixture in ("d7_errors", "d7_frame", "d7_scope", "d7_transport", "d7_http"):
            with self.subTest(fixture=fixture):
                result = subprocess.run(
                    [KOVA, "run", ROOT / "tests/fixtures" / (fixture + ".kova")],
                    cwd=ROOT, timeout=270, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
