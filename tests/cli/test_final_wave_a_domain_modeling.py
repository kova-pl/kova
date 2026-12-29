#!/usr/bin/env python3
"""KOV-1915 / KOV-1985 / KOV-1986 / KOV-1987 domain modeling & checked-construction tests."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path

import sys
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from _final_wave_a_harness import (
    assert_clean_pass,
    run_kova,
    write_fixture,
)


class FinalWaveADomainModelingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gfwa-domain-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_newtype_and_domain_invariants_typecheck_cleanly(self) -> None:
        src = write_fixture(
            self.tmp,
            "domain_model.kova",
            """package domain_fixture

pub struct Port {
    value: i64,
}

impl Port {
    pub fn try_new(raw: i64) -> Option[Port] {
        if raw <= 0 || raw > 65535 { return None }
        return Some(Port { value: raw })
    }

    pub fn raw(self) -> i64 {
        return self.value
    }
}

pub enum OrderState {
    Draft,
    Confirmed(i64),
    Closed,
}

pub fn transition_amount(state: OrderState) -> i64 {
    return match state {
        OrderState.Draft => 0,
        OrderState.Confirmed(cents) => cents,
        OrderState.Closed => -1,
    }
}
""",
        )
        proc = run_kova(["check", str(src)], cwd=self.tmp)
        assert_clean_pass(proc)

    @unittest.skipUnless(shutil.which("z3") or os.environ.get("Z3_BIN"), "z3 not installed in environment")
    def test_verify_domain_model_succeeds_with_zero_violations(self) -> None:
        src = write_fixture(
            self.tmp,
            "domain_verify.kova",
            """package domain_verify_fixture

pub fn clamp_slot(v: i64) -> i64 {
    let mut acc: i64 = 0
    for i in 0..16 {
        acc += i
    }
    let _ = acc
    if v < 0 { return 0 }
    if v > 15 { return 15 }
    return v
}
""",
        )
        obl_path = self.tmp / "domain_g2.json"
        proc = run_kova(
            ["verify", "--emit-g2-obligations", str(obl_path), str(src)],
            cwd=self.tmp,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(obl_path.is_file())


if __name__ == "__main__":
    unittest.main()
