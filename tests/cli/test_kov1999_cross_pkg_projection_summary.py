"""KOV-1999 ([P0 · 165]) & KOV-1996 ([P0 · 164]): Cross-package parameter/return
projection summaries (fact_wire v5), separate producer/wrapper/consumer
compilation (A -> B -> C preserving defining package identity), KOV-1136
research boundaries, and drop/quiescence/reuse mapping verification.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kov2000" / "kova.exe")).resolve()


class Kov1999CrossPkgProjectionTests(unittest.TestCase):
    def setUp(self):
        self.kova = KOVA_BIN
        self.assertTrue(self.kova.is_file(), f"Missing Kova compiler binary: {self.kova}")
        self.env = {
            **os.environ,
            "KOVA_SOURCE_ROOT": str(ROOT),
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KEEL_STD_DIR": str(ROOT / "std"),
            "KOVA_NO_CACHE": "1",
            "KEEL_NO_CACHE": "1",
        }

    def run_kova(self, *args, cwd=ROOT, expected_rc=0, timeout=180):
        res = subprocess.run(
            [str(self.kova), *map(str, args)],
            cwd=cwd,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        self.assertEqual(
            res.returncode,
            expected_rc,
            f"cmd={args}\nrc={res.returncode} (expected {expected_rc})\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
        )
        return res

    def test_fact_wire_v5_conformance(self):
        fixture = ROOT / "tests" / "stage1_conformance" / "kov1999_fact_wire_v5_test.kova"
        res = self.run_kova("run", "--opt=0", fixture)
        self.assertIn("kov1999_fact_wire_v5_test PASS", res.stdout)

    def test_drop_quiescence_conformance(self):
        fixture = ROOT / "tests" / "stage1_conformance" / "kov1996_drop_quiescence_test.kova"
        res = self.run_kova("run", "--opt=0", fixture)
        self.assertIn("kov1996_drop_quiescence_test PASS", res.stdout)

    def test_existing_fact_wire_find_item_regression(self):
        fixture = ROOT / "tests" / "stage1_conformance" / "fact_wire_find_item_test.kova"
        self.run_kova("run", "--opt=0", fixture)

    def test_separate_producer_wrapper_consumer_packages(self):
        """Compile producer pkg_a, wrapper pkg_b (re-export/alias/generic), and consumer pkg_c."""
        with tempfile.TemporaryDirectory(prefix="kov1999-xpkg-") as td:
            ws = Path(td)
            (ws / "mod.kova").write_text('Mod { name: "xpkg_proj", paths: ["src"] }\n', encoding="utf-8")
            (ws / "src" / "pkg_a").mkdir(parents=True)
            (ws / "src" / "pkg_b").mkdir(parents=True)

            # Producer package A: defines nominal buffer, header projection, and handoff constructor.
            pkg_a = ws / "src" / "pkg_a" / "pkg_a.kova"
            pkg_a.write_text("""\
package pkg_a

pub struct Header {
    pub tag: i64,
    pub len: i64,
}

pub struct Buffer {
    pub header: Header,
    _raw_capacity: i64,
}

pub fn make_buffer(tag: i64, len: i64) -> Buffer {
    return Buffer { header: Header { tag: tag, len: len }, _raw_capacity: len * 2 }
}

pub fn project_header(buf: Buffer) -> Header {
    return buf.header
}

pub fn forward_tag(buf: Buffer, bias: i64) -> i64 {
    return buf.header.tag + bias
}
""", encoding="utf-8")

            # Wrapper package B: aliases + generic wrapper forwarding pkg_a identity.
            pkg_b = ws / "src" / "pkg_b" / "pkg_b.kova"
            pkg_b.write_text("""\
package pkg_b

import pkg_a.{Buffer, Header, make_buffer, project_header, forward_tag}

pub type BufAlias = Buffer

pub fn new_aliased(tag: i64, len: i64) -> BufAlias {
    return make_buffer(tag, len)
}

pub fn wrapped_header(buf: BufAlias) -> Header {
    return project_header(buf)
}

pub fn generic_forward[T](item: T, buf: BufAlias, bias: i64) -> i64 {
    let _ = item
    return forward_tag(buf, bias)
}
""", encoding="utf-8")

            # Consumer package C: consumes pkg_b without leaking pkg_a private layout `_raw_capacity`.
            pkg_c = ws / "src" / "main.kova"
            pkg_c.write_text("""\
package main

import pkg_b.{BufAlias, new_aliased, wrapped_header, generic_forward}

fn main() -> i64 {
    let b: BufAlias = new_aliased(7, 16)
    let h = wrapped_header(b)
    assert_eq(h.tag, 7)
    assert_eq(h.len, 16)
    let score = generic_forward[i64](1, b, 5)
    assert_eq(score, 12)
    println("xpkg_proj_ok")
    return 0
}
""", encoding="utf-8")

            # 1. Independently check & emit metadata for producer pkg_a.
            bmeta_a = self.run_kova("check", pkg_a, "--emit-bmeta", cwd=ws)
            doc_a = json.loads(bmeta_a.stdout)
            self.assertIn("summary", doc_a)
            self.assertNotIn("_raw_capacity", doc_a.get("declarations", ""))

            # 2. Independently check wrapper pkg_b against pkg_a.
            self.run_kova("check", pkg_b, cwd=ws)

            # 3. Independently build & run consumer pkg_c.
            run_c = self.run_kova("run", "--opt=0", pkg_c, cwd=ws)
            self.assertIn("xpkg_proj_ok", run_c.stdout)

            # 4. Negative cross-package check: consumer cannot access producer's private field `_raw_capacity`
            # or return a slice borrowing a by-value local parameter's local stack array!
            bad_priv = ws / "src" / "bad_priv.kova"
            bad_priv.write_text("""\
package bad_priv
import pkg_b.{new_aliased}
fn main() -> i64 {
    let b = new_aliased(1, 2)
    return b._raw_capacity
}
""", encoding="utf-8")
            self.run_kova("check", bad_priv, cwd=ws, expected_rc=1)
            bad_priv.unlink()

            bad_local_view = ws / "src" / "bad_local_view.kova"
            bad_local_view.write_text("""\
package bad_local_view
fn escape_local_snapshot(x: i64) -> []i64 {
    let local: [2]i64 = [x, x + 1]
    return local[..]
}
fn main() -> i64 {
    let s = escape_local_snapshot(3)
    return s[0]
}
""", encoding="utf-8")
            self.run_kova("check", bad_local_view, cwd=ws, expected_rc=1)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and not sys.argv[1].startswith("-"):
        KOVA_BIN = Path(sys.argv.pop(1)).resolve()
    unittest.main()
