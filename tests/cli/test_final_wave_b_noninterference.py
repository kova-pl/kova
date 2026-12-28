"""Final Wave B acceptance for annotation non-interference."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _final_wave_b_harness import FinalWaveBTestCase, build_and_run, clean_env


THEME_SOURCE = """\
struct Pair {
    left: i64,
    right: i64,
}

trait Scale {
    fn scale(self, by: i64) -> i64
}

impl Scale for Pair {
    fn scale(self, by: i64) -> i64 {
        return (self.left + self.right) * by
    }
}

fn bounded_sum(limit: i64) -> i64 {
    let mut i: i64 = 0
    let mut sum: i64 = 0
    while i < limit {
        sum += i
        i += 1
    }
    return sum
}

fn apply_twice(value: i64) -> i64 {
    let mut total = value
    let mut add = mut |x: i64| {
        total += x
    }
    add(value)
    add(value)
    return total
}

fn main() -> i64 {
    let pair = Pair { left: 20, right: 22 }
    let scaled = pair.scale(1)
    let ranged = bounded_sum(8)
    let closures = apply_twice(21)
    let total = scaled + ranged + closures
    println(f"theme total: {total}")
    return 0
}
"""


ANNOTATED_THEME_SOURCE = """\
struct Pair {
    left: i64,
    right: i64,
}

trait Scale {
    fn scale(self, by: i64) -> i64
}

impl Scale for Pair {
    @pure
    @no_io
    @no_alloc
    @no_suspend
    fn scale(self, by: i64) -> i64 {
        return (self.left + self.right) * by
    }
}

@pure
@no_io
@no_alloc
@no_suspend
@budget(max_heap_allocs: 0, max_stack_bytes: 4096)
@requires(limit >= 0)
@ensures(result >= 0)
fn bounded_sum(limit: i64) -> i64 {
    let mut i: i64 = 0
    let mut sum: i64 = 0
    while i < limit {
        sum += i
        i += 1
    }
    return sum
}

@no_io
@no_alloc
@no_suspend
fn apply_twice(value: i64) -> i64 {
    let mut total = value
    let mut add = mut |x: i64| {
        total += x
    }
    add(value)
    add(value)
    return total
}

fn main() -> i64 {
    let pair = Pair { left: 20, right: 22 }
    let scaled = pair.scale(1)
    let ranged = bounded_sum(8)
    let closures = apply_twice(21)
    let total = scaled + ranged + closures
    println(f"theme total: {total}")
    return 0
}
"""


def _assert_equivalent(test: unittest.TestCase, proc_bare, proc_annotated) -> None:
    test.assertEqual(proc_bare.returncode, proc_annotated.returncode, proc_annotated.stderr)
    test.assertEqual(proc_bare.stdout, proc_annotated.stdout, proc_annotated.stderr)


class TestKov2033FiveThemeAndAnnotationNonInterference(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-noninterference-")

    def test_five_theme_baseline_vs_annotated_equivalence(self) -> None:
        bare = build_and_run(self.work, THEME_SOURCE)
        self.assertEqual(bare.returncode, 0, bare.stderr)
        annotated = build_and_run(self.work, ANNOTATED_THEME_SOURCE)
        self.assertEqual(annotated.returncode, 0, annotated.stderr)
        _assert_equivalent(self, bare, annotated)

    def test_noninterference_without_z3(self) -> None:
        env = clean_env(strip_z3=True)
        bare = build_and_run(self.work, THEME_SOURCE, env=env)
        self.assertEqual(bare.returncode, 0, bare.stderr)
        annotated = build_and_run(self.work, ANNOTATED_THEME_SOURCE, env=env)
        self.assertEqual(annotated.returncode, 0, annotated.stderr)
        _assert_equivalent(self, bare, annotated)


if __name__ == "__main__":
    unittest.main()
