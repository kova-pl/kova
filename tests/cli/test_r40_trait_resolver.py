"""Regression tests for PR-02: trait default methods, coherence, associated types, and dispatch slots."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def _resolve_kova_binary() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        return Path(env_bin).resolve()
    for candidate in (
        ROOT / "build" / "kova",
        ROOT / "build" / "local-dev" / "kova",
        ROOT / "build" / "linux-x64-release" / "kova",
    ):
        if candidate.is_file():
            return candidate.resolve()
    return (ROOT / "build" / "kova").resolve()


BINARY = _resolve_kova_binary()
if __name__ == "__main__" and len(sys.argv) > 1 and Path(sys.argv[1]).is_file():
    BINARY = Path(sys.argv.pop(1)).resolve()


class R40TraitResolverTests(unittest.TestCase):
    def _run(self, cwd: Path, *args: str, expected_status: int | None = 0) -> subprocess.CompletedProcess:
        if not BINARY.is_file():
            self.skipTest(f"kova binary not found at {BINARY}; set KOVA_BIN or build target kova")
        env = os.environ.copy()
        env.setdefault("KOVA_NO_CACHE", "1")
        result = subprocess.run(
            [str(BINARY), *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        if expected_status is None:
            self.assertNotEqual(
                result.returncode,
                0,
                f"expected non-zero exit for {args}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
            )
        else:
            self.assertEqual(
                result.returncode,
                expected_status,
                f"expected exit {expected_status} for {args}, got {result.returncode}\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
            )
        return result

    def _diagnostics(self, cwd: Path, target: str) -> list[dict]:
        res = self._run(cwd, "check", "--format=json", target, expected_status=1)
        payload = json.loads(res.stdout)
        diags: list[dict] = []
        for entry in payload.get("targets", []):
            diags.extend(entry.get("diagnostics", []))
        return diags

    def test_imported_compare_effect_does_not_leak_to_partial_eq(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.kova").write_text("""\
import std.cmp.{Eq}
import std.collections.btree.{BTreeKey}

@no_suspend
fn ordered[K: BTreeKey](a: K, b: K) -> bool { return a.compare(b) < 0 }
@no_suspend
fn equal[K: Eq](a: K, b: K) -> bool { return a.eq(b) }
fn main() {}
""", encoding="utf-8")
            res = self._run(root, "check", "main.kova", expected_status=None)
            output = res.stdout + res.stderr
            self.assertIn("[E0971]", output)
            self.assertIn("equal -> trait call `eq`", output)
            self.assertNotIn("ordered ->", output)

    def test_cross_package_default_method_unavailable_emits_e0723(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "prov.kova").write_text(
                "package prov\n"
                "pub trait Greeter {\n"
                "    fn greet(self) -> i64 { return 10 }\n"
                "    fn id(self) -> i64\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "main.kova").write_text(
                "import prov.{Greeter}\n"
                "struct User { uid: i64 }\n"
                "impl Greeter for User {\n"
                "    fn id(self) -> i64 { return self.uid }\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    let u = User { uid: 7 }\n"
                "    return u.id()\n"
                "}\n",
                encoding="utf-8",
            )
            diags = self._diagnostics(root, "main.kova")
            self.assertTrue(
                any(d["code"] == "E0723" and "greet" in d["message"] for d in diags),
                diags,
            )

    def test_cross_file_generic_impl_default_method_preserves_type_params(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "app"
            pkg.mkdir()
            (pkg / "trait_def.kova").write_text(
                "package app\n"
                "trait Tagged {\n"
                "    fn tag(self) -> i64 { return 10 }\n"
                "    fn value(self) -> i64\n"
                "}\n",
                encoding="utf-8",
            )
            (pkg / "main.kova").write_text(
                "package app\n"
                "struct Wrap[T] { inner: T }\n"
                "impl[T] Tagged for Wrap[T] {\n"
                "    fn value(self) -> i64 { return builtin.size_of[T]() }\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    let w1 = Wrap[i64] { inner: 1 }\n"
                "    let w2 = Wrap[u8] { inner: 2 }\n"
                "    return w1.tag() + w1.value() + w2.tag() + w2.value()\n"
                "}\n",
                encoding="utf-8",
            )
            self._run(pkg, "check", "main.kova", expected_status=0)
            self._run(pkg, "run", "main.kova", "--verify-llvm", expected_status=29)

    def test_foreign_trait_on_foreign_type_emits_e0720(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "prov.kova").write_text(
                "package prov\n"
                "pub trait Marker { fn mark(self) -> i64 }\n"
                "pub struct Foreign { x: i64 }\n",
                encoding="utf-8",
            )
            (root / "orphan_struct.kova").write_text(
                "import prov.{Marker, Foreign}\n"
                "impl Marker for Foreign {\n"
                "    fn mark(self) -> i64 { return self.x }\n"
                "}\n"
                "fn main() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            diags_struct = self._diagnostics(root, "orphan_struct.kova")
            self.assertTrue(
                any(d["code"] == "E0720" for d in diags_struct),
                diags_struct,
            )

            (root / "orphan_prim.kova").write_text(
                "import prov.{Marker}\n"
                "impl Marker for i64 {\n"
                "    fn mark(self) -> i64 { return self }\n"
                "}\n"
                "fn main() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            diags_prim = self._diagnostics(root, "orphan_prim.kova")
            self.assertTrue(
                any(d["code"] == "E0720" for d in diags_prim),
                diags_prim,
            )

            (root / "local_ok.kova").write_text(
                "import prov.{Marker}\n"
                "struct Local { x: i64 }\n"
                "impl Marker for Local {\n"
                "    fn mark(self) -> i64 { return self.x }\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    let l = Local { x: 11 }\n"
                "    return l.mark()\n"
                "}\n",
                encoding="utf-8",
            )
            self._run(root, "check", "local_ok.kova", expected_status=0)

    def test_missing_associated_type_emits_e0722(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.kova").write_text(
                "trait Iter {\n"
                "    type Item\n"
                "    fn next(self) -> Self.Item\n"
                "}\n"
                "struct Counter { v: i64 }\n"
                "impl Iter for Counter {\n"
                "    fn next(self) -> i64 { return self.v }\n"
                "}\n"
                "fn main() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            diags = self._diagnostics(root, "main.kova")
            self.assertTrue(
                any(d["code"] == "E0722" and "Item" in d["message"] for d in diags),
                diags,
            )

    def test_associated_type_self_assoc_substitution_and_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ok.kova").write_text(
                "trait Iter {\n"
                "    type Item\n"
                "    fn next(self) -> Self.Item\n"
                "    fn peek(self) -> Self.Item\n"
                "}\n"
                "struct Counter { v: i64 }\n"
                "impl Iter for Counter {\n"
                "    type Item = i64\n"
                "    fn next(self) -> i64 { return self.v }\n"
                "    fn peek(self) -> Self.Item { return self.v + 1 }\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    let c = Counter { v: 20 }\n"
                "    return c.next() + c.peek()\n"
                "}\n",
                encoding="utf-8",
            )
            self._run(root, "check", "ok.kova", expected_status=0)
            self._run(root, "run", "ok.kova", "--verify-llvm", expected_status=41)

            (root / "bad_sig.kova").write_text(
                "trait Iter {\n"
                "    type Item\n"
                "    fn next(self) -> Self.Item\n"
                "}\n"
                "struct Counter { v: i64 }\n"
                "impl Iter for Counter {\n"
                "    type Item = i64\n"
                "    fn next(self) -> bool { return true }\n"
                "}\n"
                "fn main() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            diags = self._diagnostics(root, "bad_sig.kova")
            self.assertTrue(
                any(d["code"] == "E0724" and "next" in d["message"] for d in diags),
                diags,
            )

    def test_multi_param_trait_local_and_imported_overlap_e0721(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "prov.kova").write_text(
                "package prov\n"
                "pub trait Pair[A, B] {\n"
                "    fn merge(self, a: A, b: B) -> i64\n"
                "}\n"
                "impl[T] Pair[i64, String] for T {\n"
                "    fn merge(self, a: i64, b: String) -> i64 { return a }\n"
                "}\n",
                encoding="utf-8",
            )
            # Non-overlapping second trait argument must be accepted
            (root / "imported_ok.kova").write_text(
                "import prov.{Pair}\n"
                "struct Local { v: i64 }\n"
                "impl Pair[i64, bool] for Local {\n"
                "    fn merge(self, a: i64, b: bool) -> i64 { return self.v + a }\n"
                "}\n"
                "fn main() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            self._run(root, "check", "imported_ok.kova", expected_status=0)

            # Overlapping both trait arguments with imported blanket impl must emit E0721
            (root / "imported_dup.kova").write_text(
                "import prov.{Pair}\n"
                "struct Local { v: i64 }\n"
                "impl Pair[i64, String] for Local {\n"
                "    fn merge(self, a: i64, b: String) -> i64 { return self.v + a }\n"
                "}\n"
                "fn main() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            diags_imp = self._diagnostics(root, "imported_dup.kova")
            self.assertTrue(
                any(d["code"] == "E0721" for d in diags_imp),
                diags_imp,
            )

            # Local 3-parameter trait overlap check
            (root / "local_dup.kova").write_text(
                "trait Tri[A, B, C] {\n"
                "    fn eval(self) -> i64\n"
                "}\n"
                "struct S { v: i64 }\n"
                "impl Tri[i64, bool, String] for S {\n"
                "    fn eval(self) -> i64 { return 1 }\n"
                "}\n"
                "impl Tri[i64, bool, i64] for S {\n"
                "    fn eval(self) -> i64 { return 2 }\n"
                "}\n"
                "impl Tri[i64, bool, String] for S {\n"
                "    fn eval(self) -> i64 { return 3 }\n"
                "}\n"
                "fn main() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            diags_loc = self._diagnostics(root, "local_dup.kova")
            self.assertTrue(
                any(d["code"] == "E0721" for d in diags_loc),
                diags_loc,
            )

    def test_mixed_default_and_custom_methods_preserve_dyn_vtable_slots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.kova").write_text(
                "trait Ops {\n"
                "    fn first(self) -> i64 { return 1 }\n"
                "    fn second(self) -> i64\n"
                "    fn third(self) -> i64 { return 3 }\n"
                "    fn fourth(self) -> i64\n"
                "}\n"
                "struct Num { v: i64 }\n"
                "impl Ops for Num {\n"
                "    fn fourth(self) -> i64 { return self.v + 40 }\n"
                "    fn second(self) -> i64 { return self.v + 20 }\n"
                "}\n"
                "fn call_dyn(d: dyn Ops) -> i64 {\n"
                "    return d.first() * 1 + d.second() + d.third() + d.fourth()\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    let n = Num { v: 2 }\n"
                "    let d: dyn Ops = n\n"
                "    return call_dyn(d)\n"
                "}\n",
                encoding="utf-8",
            )
            # 1 + (2+20) + 3 + (2+40) = 68
            self._run(root, "check", "main.kova", expected_status=0)
            self._run(root, "run", "main.kova", "--verify-llvm", expected_status=68)

    def test_multi_param_trait_non_overlapping_local_and_imported_run_without_link_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Local non-overlapping 3-arg trait impls on the same receiver must link & run cleanly
            (root / "local_run.kova").write_text(
                "trait Tri[A, B, C] {\n"
                "    fn eval(self) -> i64\n"
                "}\n"
                "struct S { v: i64 }\n"
                "impl Tri[i64, bool, String] for S {\n"
                "    fn eval(self) -> i64 { return self.v + 10 }\n"
                "}\n"
                "impl Tri[i64, bool, i64] for S {\n"
                "    fn eval(self) -> i64 { return self.v + 20 }\n"
                "}\n"
                "fn call_str[T: Tri[i64, bool, String]](x: T) -> i64 { return x.eval() }\n"
                "fn call_int[T: Tri[i64, bool, i64]](x: T) -> i64 { return x.eval() }\n"
                "fn main() -> i64 {\n"
                "    let s = S { v: 3 }\n"
                "    return call_str[S](s) + call_int[S](s)\n"
                "}\n",
                encoding="utf-8",
            )
            self._run(root, "check", "local_run.kova", expected_status=0)
            self._run(root, "run", "local_run.kova", "--verify-llvm", expected_status=36)

            # Cross-package imported non-overlapping 3-arg trait impls on the same receiver
            (root / "prov_tri.kova").write_text(
                "package prov_tri\n"
                "pub trait Tri[A, B, C] {\n"
                "    fn eval(self) -> i64\n"
                "}\n"
                "pub struct S { pub v: i64 }\n"
                "impl Tri[i64, bool, String] for S {\n"
                "    fn eval(self) -> i64 { return self.v + 11 }\n"
                "}\n"
                "impl Tri[i64, bool, i64] for S {\n"
                "    fn eval(self) -> i64 { return self.v + 22 }\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "imported_run.kova").write_text(
                "import prov_tri.{Tri, S}\n"
                "fn call_str[T: Tri[i64, bool, String]](x: T) -> i64 { return x.eval() }\n"
                "fn call_int[T: Tri[i64, bool, i64]](x: T) -> i64 { return x.eval() }\n"
                "fn main() -> i64 {\n"
                "    let s = S { v: 4 }\n"
                "    return call_str[S](s) + call_int[S](s)\n"
                "}\n",
                encoding="utf-8",
            )
            self._run(root, "check", "imported_run.kova", expected_status=0)
            self._run(root, "run", "imported_run.kova", "--verify-llvm", expected_status=41)

    def test_cross_package_same_named_traits_coherence_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg_a.kova").write_text(
                "package pkg_a\n"
                "pub trait Pair[A, B] {\n"
                "    fn merge(self, a: A, b: B) -> i64\n"
                "}\n"
                "impl[T] Pair[i64, String] for T {\n"
                "    fn merge(self, a: i64, b: String) -> i64 { return a }\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "pkg_b.kova").write_text(
                "package pkg_b\n"
                "pub trait Pair[A, B] {\n"
                "    fn merge(self, a: A, b: B) -> i64\n"
                "}\n",
                encoding="utf-8",
            )
            # Implementing pkg_a.Pair[i64, String] overlaps pkg_a's blanket impl -> E0721
            (root / "conflict_a.kova").write_text(
                "import pkg_a\n"
                "import pkg_b\n"
                "struct Local { v: i64 }\n"
                "impl pkg_a.Pair[i64, String] for Local {\n"
                "    fn merge(self, a: i64, b: String) -> i64 { return self.v + a }\n"
                "}\n"
                "fn main() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            diags_a = self._diagnostics(root, "conflict_a.kova")
            self.assertTrue(
                any(d["code"] == "E0721" for d in diags_a),
                diags_a,
            )

            # Implementing pkg_b.Pair[i64, String] does NOT overlap pkg_a's blanket impl -> must pass
            (root / "ok_b.kova").write_text(
                "import pkg_a\n"
                "import pkg_b\n"
                "struct Local { v: i64 }\n"
                "impl pkg_b.Pair[i64, String] for Local {\n"
                "    fn merge(self, a: i64, b: String) -> i64 { return self.v + a }\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    let l = Local { v: 12 }\n"
                "    return l.merge(5, \"ok\")\n"
                "}\n",
                encoding="utf-8",
            )
            self._run(root, "check", "ok_b.kova", expected_status=0)
            self._run(root, "run", "ok_b.kova", "--verify-llvm", expected_status=17)

    def test_generic_trait_default_method_binds_trait_type_params(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.kova").write_text(
                "trait Mapper[A] {\n"
                "    fn passthrough(self, a: A) -> A { return a }\n"
                "    fn map(self, a: A) -> i64\n"
                "}\n"
                "struct Num { base: i64 }\n"
                "impl Mapper[i64] for Num {\n"
                "    fn map(self, a: i64) -> i64 { return self.base + a }\n"
                "}\n"
                "struct Wrap[A] { inner: A }\n"
                "impl[A] Mapper[bool] for Wrap[A] {\n"
                "    fn map(self, a: bool) -> i64 { return if a { 7 } else { 0 } }\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    let n = Num { base: 10 }\n"
                "    let p = n.passthrough(5)\n"
                "    let w = Wrap[i64] { inner: 99 }\n"
                "    let flag = w.passthrough(true)\n"
                "    return n.map(p) + w.map(flag)\n"
                "}\n",
                encoding="utf-8",
            )
            # n.map(5) = 15, w.map(true) = 7 -> 22
            self._run(root, "check", "main.kova", expected_status=0)
            self._run(root, "run", "main.kova", "--verify-llvm", expected_status=22)

    def test_orphan_builtin_drop_and_no_cascading_e0721(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "prov.kova").write_text(
                "package prov\n"
                "pub trait Marker { fn mark(self) -> i64 }\n"
                "pub struct Foreign { pub x: i64 }\n"
                "impl Marker for Foreign {\n"
                "    fn mark(self) -> i64 { return self.x }\n"
                "}\n",
                encoding="utf-8",
            )
            # Built-in Drop on foreign struct must emit E0720
            (root / "orphan_drop_struct.kova").write_text(
                "import prov.{Foreign}\n"
                "impl Drop for Foreign {\n"
                "    fn drop(move self) {}\n"
                "}\n"
                "fn main() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            diags_drop_s = self._diagnostics(root, "orphan_drop_struct.kova")
            self.assertTrue(
                any(d["code"] == "E0720" for d in diags_drop_s),
                diags_drop_s,
            )

            # Built-in Drop on primitive must emit E0720
            (root / "orphan_drop_prim.kova").write_text(
                "impl Drop for i64 {\n"
                "    fn drop(move self) {}\n"
                "}\n"
                "fn main() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            diags_drop_p = self._diagnostics(root, "orphan_drop_prim.kova")
            self.assertTrue(
                any(d["code"] == "E0720" for d in diags_drop_p),
                diags_drop_p,
            )

            # Orphan impl overlapping upstream impl must emit E0720 ONLY (no cascading E0721)
            (root / "orphan_no_cascade.kova").write_text(
                "import prov.{Marker, Foreign}\n"
                "impl Marker for Foreign {\n"
                "    fn mark(self) -> i64 { return self.x + 1 }\n"
                "}\n"
                "fn main() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            diags_nc = self._diagnostics(root, "orphan_no_cascade.kova")
            self.assertTrue(any(d["code"] == "E0720" for d in diags_nc), diags_nc)
            self.assertFalse(any(d["code"] == "E0721" for d in diags_nc), diags_nc)

    def test_associated_type_references_prior_self_assoc(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.kova").write_text(
                "trait Chain {\n"
                "    type First\n"
                "    type Second\n"
                "    fn get(self) -> Self.Second\n"
                "}\n"
                "struct Boxed { v: i64 }\n"
                "impl Chain for Boxed {\n"
                "    type First = i64\n"
                "    type Second = Self.First\n"
                "    fn get(self) -> Self.Second { return self.v }\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    let b = Boxed { v: 19 }\n"
                "    return b.get()\n"
                "}\n",
                encoding="utf-8",
            )
            self._run(root, "check", "main.kova", expected_status=0)
            self._run(root, "run", "main.kova", "--verify-llvm", expected_status=19)

    def test_cross_package_single_non_colliding_generic_trait_impls_link_and_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "prov_single.kova").write_text(
                "package prov_single\n"
                "pub trait Pair[A, B] {\n"
                "    fn merge(self) -> i64\n"
                "}\n"
                "pub trait Conv[A] {\n"
                "    fn conv(self) -> i64\n"
                "}\n"
                "pub trait From[A] {\n"
                "    fn from(x: A) -> Self\n"
                "}\n"
                "pub struct S { pub v: i64 }\n"
                "impl Pair[i64, String] for S {\n"
                "    fn merge(self) -> i64 { return self.v + 10 }\n"
                "}\n"
                "impl Conv[i64] for S {\n"
                "    fn conv(self) -> i64 { return self.v + 20 }\n"
                "}\n"
                "impl From[i64] for S {\n"
                "    fn from(x: i64) -> Self { return S { v: x } }\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "main.kova").write_text(
                "import prov_single.{Pair, Conv, From, S}\n"
                "fn run_pair[T: Pair[i64, String]](x: T) -> i64 { return x.merge() }\n"
                "fn run_conv[T: Conv[i64]](x: T) -> i64 { return x.conv() }\n"
                "fn main() -> i64 {\n"
                "    let s = S.from(5)\n"
                "    return run_pair[S](s) + run_conv[S](s)\n"
                "}\n",
                encoding="utf-8",
            )
            # (5 + 10) + (5 + 20) = 40
            self._run(root, "check", "main.kova", expected_status=0)
            self._run(root, "run", "main.kova", "--verify-llvm", expected_status=40)

    def test_cross_package_exported_generic_fn_multi_param_public_and_private_trait_bounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "prov_gen.kova").write_text(
                "package prov_gen\n"
                "pub trait Tri[A, B, C] {\n"
                "    fn eval(self) -> i64\n"
                "}\n"
                "trait Secret[A, B] {\n"
                "    fn secret_eval(self) -> i64\n"
                "}\n"
                "pub struct S { pub v: i64 }\n"
                "impl Tri[i64, bool, String] for S {\n"
                "    fn eval(self) -> i64 { return self.v + 11 }\n"
                "}\n"
                "impl Tri[i64, bool, i64] for S {\n"
                "    fn eval(self) -> i64 { return self.v + 22 }\n"
                "}\n"
                "impl Secret[i64, String] for S {\n"
                "    fn secret_eval(self) -> i64 { return self.v + 11 }\n"
                "}\n"
                "impl Secret[i64, i64] for S {\n"
                "    fn secret_eval(self) -> i64 { return self.v + 22 }\n"
                "}\n"
                "pub fn call_str[T: Tri[i64, bool, String]](x: T) -> i64 { return x.eval() }\n"
                "pub fn call_int[T: Tri[i64, bool, i64]](x: T) -> i64 { return x.eval() }\n"
                "pub fn use_str[T: Secret[i64, String]](x: T) -> i64 { return x.secret_eval() }\n"
                "pub fn use_int[T: Secret[i64, i64]](x: T) -> i64 { return x.secret_eval() }\n",
                encoding="utf-8",
            )
            (root / "main_pub.kova").write_text(
                "import prov_gen.{S, call_str, call_int}\n"
                "fn main() -> i64 {\n"
                "    let s = S { v: 4 }\n"
                "    return call_str[S](s) + call_int[S](s)\n"
                "}\n",
                encoding="utf-8",
            )
            # (4 + 11) + (4 + 22) = 41 (not 30)
            self._run(root, "check", "main_pub.kova", expected_status=0)
            self._run(root, "run", "main_pub.kova", "--verify-llvm", expected_status=41)

            (root / "main_priv.kova").write_text(
                "import prov_gen.{S, use_str, use_int}\n"
                "fn main() -> i64 {\n"
                "    let s = S { v: 4 }\n"
                "    return use_str[S](s) + use_int[S](s)\n"
                "}\n",
                encoding="utf-8",
            )
            # (4 + 11) + (4 + 22) = 41 (no E0210)
            self._run(root, "check", "main_priv.kova", expected_status=0)
            self._run(root, "run", "main_priv.kova", "--verify-llvm", expected_status=41)

    def test_same_named_traits_from_two_packages_on_one_receiver_no_link_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg_a.kova").write_text(
                "package pkg_a\n"
                "pub trait Pair[A, B] {\n"
                "    fn eval(self) -> i64\n"
                "}\n"
                "pub trait Marker {\n"
                "    fn mark(self) -> i64\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "pkg_b.kova").write_text(
                "package pkg_b\n"
                "pub trait Pair[A, B] {\n"
                "    fn eval(self) -> i64\n"
                "}\n"
                "pub trait Marker {\n"
                "    fn mark(self) -> i64\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "main.kova").write_text(
                "import pkg_a\n"
                "import pkg_b\n"
                "struct S { v: i64 }\n"
                "impl pkg_a.Pair[i64, bool] for S {\n"
                "    fn eval(self) -> i64 { return self.v + 10 }\n"
                "}\n"
                "impl pkg_b.Pair[i64, bool] for S {\n"
                "    fn eval(self) -> i64 { return self.v + 20 }\n"
                "}\n"
                "impl pkg_a.Marker for S {\n"
                "    fn mark(self) -> i64 { return self.v + 3 }\n"
                "}\n"
                "impl pkg_b.Marker for S {\n"
                "    fn mark(self) -> i64 { return self.v + 7 }\n"
                "}\n"
                "fn c1[T: pkg_a.Pair[i64, bool]](x: T) -> i64 { return x.eval() }\n"
                "fn c2[T: pkg_b.Pair[i64, bool]](x: T) -> i64 { return x.eval() }\n"
                "fn m1[T: pkg_a.Marker](x: T) -> i64 { return x.mark() }\n"
                "fn m2[T: pkg_b.Marker](x: T) -> i64 { return x.mark() }\n"
                "fn main() -> i64 {\n"
                "    let s = S { v: 1 }\n"
                "    return c1[S](s) + c2[S](s) + m1[S](s) + m2[S](s)\n"
                "}\n",
                encoding="utf-8",
            )
            # (1+10) + (1+20) + (1+3) + (1+7) = 11 + 21 + 4 + 8 = 44 (not 22+8=30)
            self._run(root, "check", "main.kova", expected_status=0)
            self._run(root, "run", "main.kova", "--verify-llvm", expected_status=44)

    def test_generic_impl_trait_arg_unification_shares_bindings_across_head_and_args(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Matching Pair[i64, i64] on Wrap[i64] succeeds
            (root / "match_ok.kova").write_text(
                "trait Pair[A, B] {\n"
                "    fn tag(self) -> i64\n"
                "}\n"
                "struct Wrap[T] { v: T }\n"
                "impl[T] Pair[T, T] for Wrap[T] {\n"
                "    fn tag(self) -> i64 { return 11 }\n"
                "}\n"
                "fn call_same[U: Pair[i64, i64]](x: U) -> i64 { return x.tag() }\n"
                "fn main() -> i64 {\n"
                "    let w = Wrap[i64] { v: 1 }\n"
                "    return call_same[Wrap[i64]](w)\n"
                "}\n",
                encoding="utf-8",
            )
            self._run(root, "check", "match_ok.kova", expected_status=0)
            self._run(root, "run", "match_ok.kova", "--verify-llvm", expected_status=11)

            # Mismatched Pair[i64, String] on Wrap[i64] must be rejected with E0210
            (root / "mismatch_err.kova").write_text(
                "trait Pair[A, B] {\n"
                "    fn tag(self) -> i64\n"
                "}\n"
                "struct Wrap[T] { v: T }\n"
                "impl[T] Pair[T, T] for Wrap[T] {\n"
                "    fn tag(self) -> i64 { return 11 }\n"
                "}\n"
                "fn call_diff[U: Pair[i64, String]](x: U) -> i64 { return x.tag() }\n"
                "fn main() -> i64 {\n"
                "    let w = Wrap[i64] { v: 1 }\n"
                "    return call_diff[Wrap[i64]](w)\n"
                "}\n",
                encoding="utf-8",
            )
            diags = self._diagnostics(root, "mismatch_err.kova")
            self.assertTrue(any(d["code"] == "E0210" for d in diags), diags)


if __name__ == "__main__":
    unittest.main()
