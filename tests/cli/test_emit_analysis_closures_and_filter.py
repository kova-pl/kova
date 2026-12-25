#!/usr/bin/env python3
"""Regression tests for --emit-analysis lifted closure lowering and --analysis-filter worklist retention."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def find_kova() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p.resolve()
        if os.name == "nt" and p.with_suffix(".exe").is_file():
            return p.with_suffix(".exe").resolve()
        return p.resolve()
    names = ("kova.exe", "kova") if os.name == "nt" else ("kova",)
    dirs = (
        ROOT / "build",
        ROOT / "build" / "linux-x64-release",
        ROOT / "build" / "macos-arm64-release",
        ROOT / "build" / "windows-x64-release",
        ROOT / "build" / "stage1-bin",
    )
    for d in dirs:
        for name in names:
            candidate = d / name
            if candidate.is_file():
                return candidate.resolve()
    raise RuntimeError("kova compiler binary not found; set KOVA_BIN")


class TestEmitAnalysisClosuresAndFilter(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova()

    def test_capturing_closures_and_chained_filter_deterministic(self) -> None:
        src = """package app

pub enum Mode {
    Add,
    Mul,
}

pub struct Leaf {
    pub weight: i64,
}

pub struct Mid {
    pub leaf: Leaf,
    pub mode: Mode,
}

fn leaf_eval(m: Mid, x: i64) -> i64 {
    return match m.mode {
        .Add => x + m.leaf.weight,
        .Mul => x * m.leaf.weight,
    }
}

fn mid_helper(m: Mid, base: i64) -> i64 {
    let f1 = |a: i64| -> i64 { return a + base + m.leaf.weight }
    let f2 = |b: i64| -> i64 { return f1(b) + leaf_eval(m, b) }
    return f2(base)
}

@test("retained root")
pub fn root_entry(n: i64) -> i64 {
    let m = Mid { leaf: Leaf { weight: 3 }, mode: Mode.Add }
    return mid_helper(m, n)
}

pub struct UnrelatedStruct {
    pub unused: i64,
}

pub fn unrelated_fn(u: UnrelatedStruct) -> i64 {
    let g = |z: i64| -> i64 { return z + u.unused }
    return g(1)
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-emit-analysis-") as tmp:
            work = Path(tmp)
            src_path = work / "app.kova"
            src_path.write_text(src, encoding="utf-8")
            out1 = work / "a1.json"
            out2 = work / "a2.json"

            env = os.environ.copy()
            for out_path in (out1, out2):
                res = subprocess.run(
                    [
                        str(self.kova),
                        "check",
                        str(src_path),
                        f"--emit-analysis={out_path}",
                        "--analysis-filter=test",
                    ],
                    cwd=str(work),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
                self.assertTrue(out_path.is_file(), f"missing {out_path}")

            raw1 = out1.read_text(encoding="utf-8")
            raw2 = out2.read_text(encoding="utf-8")
            self.assertEqual(raw1, raw2, "emit-analysis output must be byte-for-byte deterministic")

            data = json.loads(raw1)
            struct_names = {s["name"] for s in data.get("structs", [])}
            enum_names = {e["name"] for e in data.get("enums", [])}
            self.assertEqual(struct_names, {"Leaf", "Mid"})
            self.assertEqual(enum_names, {"Mode"})

            fn_entries = data.get("functions", [])
            sym_entries = data.get("symbols", [])
            all_fn_names = {f.get("name", "") for f in fn_entries} | {f.get("name", "") for f in sym_entries}
            self.assertIn("root_entry", all_fn_names)
            self.assertIn("mid_helper", all_fn_names)
            self.assertIn("leaf_eval", all_fn_names)
            self.assertNotIn("unrelated_fn", all_fn_names)

            # Verify lifted closures in symbols carry captured variables in kir_body headers.
            closure_bodies = [
                f.get("kir_body")
                for f in (fn_entries + sym_entries)
                if str(f.get("link_name", "")).startswith("$closure.") and f.get("kir_body")
            ]
            self.assertGreaterEqual(len(closure_bodies), 2, "expected lifted closures from mid_helper")
            for body in closure_bodies:
                self.assertIsInstance(body, list)
                self.assertGreaterEqual(len(body), 1)
                self.assertEqual(body[0][0], "FN")
                # Header has at least ["FN", link_name, ret_type, capture..., param]
                self.assertGreaterEqual(len(body[0]), 5, f"expected captured vars in header: {body[0]}")


if __name__ == "__main__":
    unittest.main()
