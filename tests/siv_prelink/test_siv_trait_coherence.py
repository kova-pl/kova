"""End-to-end CLI & parity tests for KOV-1540 (`siv_trait_coherence_v1`).

Run with:
    python3 -B tests/siv_prelink/test_siv_trait_coherence.py /path/to/kova
"""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SPEC_PATH = ROOT / "tests/cli/test_siv_trait_coherence_spec.py"
sys.path.insert(0, str(ROOT / "tests/cli"))
import test_siv_trait_coherence_spec as oracle  # noqa: E402


COMPILER = Path(os.environ.get("KOVA_BIN", "/tmp/kova-052-fresh/kova")).resolve()
if __name__ == "__main__" and len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
    COMPILER = Path(sys.argv.pop(1)).resolve()


def _blake3_hex(text):
    # Use the compiler's own hash check via valid emitted fixtures when mutating;
    # for digest recomputation we shell out to python's blake3 if available,
    # otherwise test via KBM/build_dag paths and exact digest tests.
    import importlib
    if importlib.util.find_spec("blake3"):
        import blake3
        return blake3.blake3(text.encode("utf-8")).hexdigest()
    return None


def _make_record(impl_pkg, trait_pkg, trait_name, type_pkg, type_name, span, receiver=None):
    file_path, line, col, end_line, end_col = span
    origin = [impl_pkg, file_path, line, col, end_line, end_col]
    trait_sym = oracle.package_symbol(trait_pkg, trait_name)
    recv_term = receiver if receiver is not None else [oracle.package_symbol(type_pkg, type_name), []]
    key = [trait_sym, recv_term]
    encoded_key = oracle.canonical_json(key)
    digest = oracle.fingerprint(encoded_key)
    return {
        "name": f"{trait_name} for {type_name}",
        "trait": trait_name,
        "type": type_name,
        "trait_pkg": trait_pkg,
        "type_pkg": type_pkg,
        "impl_pkg": impl_pkg,
        "origin": {
            "file": file_path,
            "line": line,
            "column": col,
            "end_line": end_line,
            "end_column": end_col,
        },
        "canonical_impl_id": oracle.canonical_json(origin),
        "canonical_key": key,
        "canonical_key_hash": digest,
        "sort_key": [digest, encoded_key, *origin],
    }


class SivTraitCoherenceCliTests(unittest.TestCase):
    def run_kova(self, *args, cwd=None, timeout=30):
        env = {
            **os.environ,
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KOVA_SOURCE_ROOT": str(ROOT),
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KEEL_FRONTEND_CACHE": "0",
            "KEEL_NO_CACHE": "1",
        }
        return subprocess.run(
            [str(COMPILER), *args],
            cwd=cwd or ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def emit_bmeta(self, files, entry_name):
        with tempfile.TemporaryDirectory(prefix="siv-coh-") as tmp:
            root = Path(tmp)
            for name, content in files.items():
                p = root / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")
            res = self.run_kova("check", str(root / entry_name), "--emit-bmeta", cwd=root)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            return json.loads(res.stdout)

    def test_emit_bmeta_matches_oracle_vector_and_visibility(self):
        source = (
            "package upstream\n"
            "pub trait Label { fn label(self) -> i64 }\n"
            "struct PrivateTy { pub n: i64 }\n"
            "impl Label for PrivateTy { fn label(self) -> i64 { return 1 } }\n"
            "pub struct PublicTy { pub n: i64 }\n"
            "impl Label for PublicTy { fn label(self) -> i64 { return 2 } }\n"
        )
        doc = self.emit_bmeta({"api.kova": source}, "api.kova")
        summary = doc["summary"]
        self.assertEqual(summary["required_extensions"], ["siv_trait_coherence_v1"])
        self.assertEqual(len(summary["impls"]), 1)
        rec = summary["impls"][0]
        expected = _make_record(
            "upstream", "upstream", "Label", "upstream", "PublicTy",
            ("api.kova", 6, 1, 6, 24),
        )
        for field in (
            "trait_pkg", "type_pkg", "impl_pkg", "origin",
            "canonical_impl_id", "canonical_key", "canonical_key_hash", "sort_key",
        ):
            self.assertEqual(rec[field], expected[field], f"mismatch on {field}")
        # Legacy display fields remain present.
        self.assertEqual(rec["trait"], "Label")
        self.assertEqual(rec["type"], "PublicTy")
        self.assertEqual(rec["name"], "Label for PublicTy")

    def test_emit_bmeta_generic_receiver_variable_numbering(self):
        source = (
            "package pkg\n"
            "pub trait Tag { fn tag(self) -> i64 }\n"
            "pub struct Pair[A, B] { pub a: A, pub b: B }\n"
            "impl[T] Tag for Pair[T, T] { fn tag(self) -> i64 { return 7 } }\n"
        )
        doc = self.emit_bmeta({"lib.kova": source}, "lib.kova")
        summary = doc["summary"]
        self.assertEqual(summary["required_extensions"], ["siv_trait_coherence_v1"])
        self.assertEqual(len(summary["impls"]), 1)
        rec = summary["impls"][0]
        self.assertEqual(
            rec["canonical_key"],
            [oracle.package_symbol("pkg", "Tag"), [oracle.package_symbol("pkg", "Pair"), [0, 0]]],
        )
        expected_hash = oracle.fingerprint(oracle.canonical_json(rec["canonical_key"]))
        self.assertEqual(rec["canonical_key_hash"], expected_hash)

    def test_emit_bmeta_sorted_by_canonical_sort_key(self):
        source = (
            "package app\n"
            "pub trait Z { fn z(self) -> i64 }\n"
            "pub trait A { fn a(self) -> i64 }\n"
            "pub struct Item { pub v: i64 }\n"
            "impl Z for Item { fn z(self) -> i64 { return 1 } }\n"
            "impl A for Item { fn a(self) -> i64 { return 2 } }\n"
        )
        doc = self.emit_bmeta({"app.kova": source}, "app.kova")
        impls = doc["summary"]["impls"]
        self.assertEqual(len(impls), 2)
        self.assertEqual(impls, sorted(impls, key=lambda r: r["sort_key"]))

    def test_source_alias_orphan_rejected_e0720(self):
        with tempfile.TemporaryDirectory(prefix="siv-coh-orphan-") as tmp:
            root = Path(tmp)
            (root / "mod_a.kova").write_text("package mod_a\npub struct T { pub x: i64 }\n", encoding="utf-8")
            (root / "mod_b.kova").write_text("package mod_b\npub trait Tr { fn f(self) -> i64 }\n", encoding="utf-8")
            (root / "mod_c.kova").write_text(
                "package mod_c\n"
                "import mod_a.{T}\n"
                "import mod_b.{Tr}\n"
                "pub type LocalAlias = T\n"
                "impl Tr for LocalAlias { fn f(self) -> i64 { return 1 } }\n",
                encoding="utf-8",
            )
            res = self.run_kova("check", str(root / "mod_c.kova"), cwd=root)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("E0720", res.stderr)
            self.assertIn(oracle.ORPHAN, res.stderr)

    def test_source_overlapping_impl_rejected_e0721(self):
        with tempfile.TemporaryDirectory(prefix="siv-coh-overlap-") as tmp:
            root = Path(tmp)
            (root / "ov.kova").write_text(
                "package ov\n"
                "pub trait Tag { fn tag(self) -> i64 }\n"
                "pub struct Box[T] { pub v: T }\n"
                "impl[T] Tag for Box[T] { fn tag(self) -> i64 { return 1 } }\n"
                "impl Tag for Box[i64] { fn tag(self) -> i64 { return 2 } }\n",
                encoding="utf-8",
            )
            res = self.run_kova("check", str(root / "ov.kova"), cwd=root)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("E0721", res.stderr)

    def test_source_dyn_trait_dispatch_works_with_coherence(self):
        with tempfile.TemporaryDirectory(prefix="siv-coh-dyn-") as tmp:
            root = Path(tmp)
            src = root / "dyn_ok.kova"
            src.write_text(
                "package dyn_ok\n"
                "pub trait Show { fn val(self) -> i64 }\n"
                "pub struct A { pub n: i64 }\n"
                "pub struct B { pub n: i64 }\n"
                "impl Show for A { fn val(self) -> i64 { return self.n } }\n"
                "impl Show for B { fn val(self) -> i64 { return self.n + 10 } }\n"
                "fn read(s: dyn Show) -> i64 { return s.val() }\n"
                "fn main() -> i64 {\n"
                "    let a = A { n: 5 }\n"
                "    let b = B { n: 7 }\n"
                "    return if read(a) + read(b) == 22 { 0 } else { 1 }\n"
                "}\n",
                encoding="utf-8",
            )
            out = root / "dyn_ok"
            res = self.run_kova("build", str(src), "-o", str(out), cwd=root, timeout=60)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            run = subprocess.run([str(out)], timeout=30, capture_output=True)
            self.assertEqual(run.returncode, 0, run.stderr)

    def test_siv_cross_major_packages_emit_distinct_canonical_keys(self):
        v1 = self.emit_bmeta({
            "mod.kova": 'Mod { name: "pkg", version: "1.0.0" }\n',
            "src/lib.kova": (
                "package pkg\n"
                "pub trait Tr { fn f(self) -> i64 }\n"
                "pub struct T { pub x: i64 }\n"
                "impl Tr for T { fn f(self) -> i64 { return 1 } }\n"
            ),
        }, "src/lib.kova")
        v2 = self.emit_bmeta({
            "mod.kova": 'Mod { name: "pkg/v2", version: "2.0.0" }\n',
            "src/lib.kova": (
                "package pkg\n"
                "pub trait Tr { fn f(self) -> i64 }\n"
                "pub struct T { pub x: i64 }\n"
                "impl Tr for T { fn f(self) -> i64 { return 2 } }\n"
            ),
        }, "src/lib.kova")
        self.assertEqual(v1["summary"]["required_extensions"], ["siv_trait_coherence_v1"])
        self.assertEqual(v2["summary"]["required_extensions"], ["siv_trait_coherence_v1"])
        self.assertEqual(len(v1["summary"]["impls"]), 1)
        self.assertEqual(len(v2["summary"]["impls"]), 1)
        r1 = v1["summary"]["impls"][0]
        r2 = v2["summary"]["impls"][0]
        self.assertEqual(r1["impl_pkg"], "pkg")
        self.assertEqual(r2["impl_pkg"], "pkg/v2")
        self.assertEqual(r2["trait_pkg"], "pkg/v2")
        self.assertEqual(r2["type_pkg"], "pkg/v2")
        self.assertEqual(r2["origin"]["file"], "src/lib.kova")
        self.assertEqual(r1["canonical_key"], ["$pkg.3_pkg2_Tr", ["$pkg.3_pkg1_T", []]])
        self.assertEqual(r2["canonical_key"], ["$pkg.6_pkg/v22_Tr", ["$pkg.6_pkg/v21_T", []]])
        self.assertEqual(r2["canonical_key_hash"], "64082576fc751726")
        self.assertNotEqual(r1["canonical_key_hash"], r2["canonical_key_hash"])

    def test_emit_bmeta_const_generic_and_composite_receivers(self):
        # [P1 #5/#7] Concrete const generic args emit RFC const terms with scalar type
        # and normalized unsigned 64-bit decimal bits, not unification vars.
        doc_c = self.emit_bmeta({
            "buf.kova": (
                "package buf\n"
                "pub trait Size { fn size(self) -> i64 }\n"
                "pub struct Buffer[const N: usize] { pub dummy: i64 }\n"
                "impl Size for Buffer[4] { fn size(self) -> i64 { return 4 } }\n"
                "impl Size for Buffer[8] { fn size(self) -> i64 { return 8 } }\n"
            ),
        }, "buf.kova")
        c_impls = doc_c["summary"]["impls"]
        self.assertEqual(len(c_impls), 2)
        c_bits = sorted([r["canonical_key"][1][1][0] for r in c_impls], key=lambda t: t[1][1][0])
        self.assertEqual(c_bits[0], ["const", [["usize", []], ["4", []]]])
        self.assertEqual(c_bits[1], ["const", [["usize", []], ["8", []]]])

        # [P1 #5] Signed negative i64 const arg emits declared scalar `i64` and two's-complement u64 bits.
        doc_s = self.emit_bmeta({
            "signed.kova": (
                "package signed\n"
                "pub trait Tag { fn tag(self) -> i64 }\n"
                "pub struct SignedBox[const K: i64] { pub v: i64 }\n"
                "impl Tag for SignedBox[-1] { fn tag(self) -> i64 { return 1 } }\n"
            ),
        }, "signed.kova")
        s_impls = doc_s["summary"]["impls"]
        self.assertEqual(len(s_impls), 1)
        self.assertEqual(s_impls[0]["canonical_key"][1][1][0], ["const", [["i64", []], ["18446744073709551615", []]]])

        # [P1 #7] Boolean const generic args encode scalar bool and "0"/"1" bits.
        doc_b = self.emit_bmeta({
            "flag.kova": (
                "package flag\n"
                "pub trait Mode { fn mode(self) -> i64 }\n"
                "pub struct Flag[const B: bool] { pub v: i64 }\n"
                "impl Mode for Flag[false] { fn mode(self) -> i64 { return 0 } }\n"
                "impl Mode for Flag[true] { fn mode(self) -> i64 { return 1 } }\n"
            ),
        }, "flag.kova")
        b_impls = doc_b["summary"]["impls"]
        self.assertEqual(len(b_impls), 2)
        b_terms = sorted([r["canonical_key"][1][1][0] for r in b_impls], key=lambda t: t[1][1][0])
        self.assertEqual(b_terms[0], ["const", [["bool", []], ["0", []]]])
        self.assertEqual(b_terms[1], ["const", [["bool", []], ["1", []]]])

        # [P1 #6/#8] Generic composite receiver args (slice/tuple/array length param) preserve binders.
        doc_comp = self.emit_bmeta({
            "comp.kova": (
                "package comp\n"
                "pub trait Tag { fn tag(self) -> i64 }\n"
                "pub struct Wrap[T] { pub v: T }\n"
                "impl[T] Tag for Wrap[[]T] { fn tag(self) -> i64 { return 1 } }\n"
                "impl[T] Tag for Wrap[(T, i64)] { fn tag(self) -> i64 { return 2 } }\n"
            ),
        }, "comp.kova")
        comp_impls = doc_comp["summary"]["impls"]
        self.assertEqual(len(comp_impls), 2)
        comp_args = sorted([r["canonical_key"][1][1][0] for r in comp_impls], key=lambda x: x[0])
        self.assertEqual(comp_args[0], ["slice", [0]])
        self.assertEqual(comp_args[1], ["tuple", [0, ["i64", []]]])

        # [P1 #8] Direct generic array length parameter emits binder 0 (not 2147483648 sentinel).
        doc_arr = self.emit_bmeta({
            "arr.kova": (
                "package arr\n"
                "pub trait Len { fn get_len(self) -> i64 }\n"
                "pub struct ArrBox[T] { pub v: T }\n"
                "impl[const N: usize] Len for ArrBox[[i64; N]] { fn get_len(self) -> i64 { return 1 } }\n"
            ),
        }, "arr.kova")
        arr_impls = doc_arr["summary"]["impls"]
        self.assertEqual(len(arr_impls), 1)
        self.assertEqual(arr_impls[0]["canonical_key"][1][1][0], ["array", [["i64", []], 0]])

    def test_source_three_way_overlap_reports_all_three_pairs(self):
        with tempfile.TemporaryDirectory(prefix="siv-tri-ov-") as tmp:
            root = Path(tmp)
            src = root / "tri.kova"
            src.write_text(
                "package tri\n"
                "pub trait Tr { fn f(self) -> i64 }\n"
                "pub struct T { pub x: i64 }\n"
                "impl Tr for T { fn f(self) -> i64 { return 1 } }\n"
                "impl Tr for T { fn f(self) -> i64 { return 2 } }\n"
                "impl Tr for T { fn f(self) -> i64 { return 3 } }\n",
                encoding="utf-8",
            )
            res = self.run_kova("check", str(src), cwd=root)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(res.stderr.count("error[E0721]"), 3, res.stderr)

    def test_consumer_over_bmeta_header_rejects_orphan_e0720(self):
        # Verify a published `.bmeta` dependency header (`owner_a.bmeta`) carrying
        # a legal canonical impl record is loaded alongside `owner_b.kova`, and a
        # consumer attempting `impl Tr for T` (owning neither) fails strictly with E0720.
        with tempfile.TemporaryDirectory(prefix="siv-xdep-ov-") as tmp:
            root = Path(tmp)
            (root / "owner_b.kova").write_text(
                "package owner_b\n"
                "pub trait Tr { fn f(self) -> i64 }\n",
                encoding="utf-8",
            )
            (root / "owner_a.kova").write_text(
                "package owner_a\n"
                "import owner_b.{Tr}\n"
                "pub struct T { pub x: i64 }\n"
                "impl Tr for T { fn f(self) -> i64 { return 1 } }\n",
                encoding="utf-8",
            )
            res_a = self.run_kova("check", str(root / "owner_a.kova"), "--emit-bmeta", cwd=root)
            self.assertEqual(res_a.returncode, 0, res_a.stderr)
            doc_a = json.loads(res_a.stdout)
            self.assertEqual(doc_a["summary"]["required_extensions"], ["siv_trait_coherence_v1"])
            self.assertEqual(len(doc_a["summary"]["impls"]), 1)
            (root / "owner_a.bmeta").write_text(res_a.stdout, encoding="utf-8")
            (root / "owner_a.kova").unlink()
            consumer = root / "consumer.kova"
            consumer.write_text(
                "package consumer\n"
                "import owner_a.{T}\n"
                "import owner_b.{Tr}\n"
                "impl Tr for T { fn f(self) -> i64 { return 2 } }\n",
                encoding="utf-8",
            )
            res_c = self.run_kova("check", str(consumer), cwd=root)
            self.assertNotEqual(res_c.returncode, 0, res_c.stdout + res_c.stderr)
            self.assertIn("E0720", res_c.stderr, res_c.stderr)

    def test_cached_source_dependency_preserves_canonical_coherence_records(self):
        # [P0 #1] Verify a project with a source dependency exporting a public impl
        # populates the cache on run 1 with valid export digest and actually hits on run 2.
        with tempfile.TemporaryDirectory(prefix="siv-cache-coh-") as tmp:
            root = Path(tmp)
            cache = root / "cache"
            dep = root / "dep"
            (dep / "src").mkdir(parents=True)
            (dep / "mod.kova").write_text('Mod { name: "dep", version: "1.0.0" }\n', encoding="utf-8")
            (dep / "src/lib.kova").write_text(
                "package dep\n"
                "pub trait Tr { fn f(self) -> i64 }\n"
                "pub struct T { pub x: i64 }\n"
                "impl Tr for T { fn f(self) -> i64 { return 1 } }\n",
                encoding="utf-8",
            )
            app = root / "app"
            (app / "src").mkdir(parents=True)
            (app / "mod.kova").write_text(
                'Mod {\n'
                '  name: "app",\n'
                '  version: "1.0.0",\n'
                '  deps: { dep: { package: "dep", version: "1.0.0", path: "../dep" } }\n'
                '}\n',
                encoding="utf-8",
            )
            (app / "src/main.kova").write_text(
                "package app\n"
                "import dep.{Tr, T}\n"
                "pub fn use_dep(t: T) -> i64 { return t.f() }\n"
                "fn main() -> i64 { return use_dep(T { x: 0 }) }\n",
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "KOVA_STD_DIR": str(ROOT / "std"),
                "KOVA_SOURCE_ROOT": str(ROOT),
                "KEEL_SOURCE_ROOT": str(ROOT),
                "KEEL_FRONTEND_CACHE": "1",
                "KEEL_NO_CACHE": "0",
                "KEEL_CACHE_DIR": str(cache),
            }
            out_obj = root / "app.o"
            res1 = subprocess.run(
                [str(COMPILER), "build", str(app), "--emit-obj", "-o", str(out_obj)],
                cwd=app, env=env, capture_output=True, text=True, timeout=90,
            )
            self.assertEqual(res1.returncode, 0, f"run 1: {res1.stdout}{res1.stderr}")
            entries = list((cache / "m22-qdb").glob("*dep*.exports"))
            self.assertTrue(len(entries) > 0, f"expected dep .exports sidecar under {cache}")
            self.assertIn(b"#siv_coh.", entries[0].read_bytes(), "dep .exports sidecar missing #siv_coh.")
            res2 = subprocess.run(
                [str(COMPILER), "build", str(app), "--emit-obj", "-o", str(out_obj), "--timings", "--format=json"],
                cwd=app, env=env, capture_output=True, text=True, timeout=90,
            )
            self.assertEqual(res2.returncode, 0, f"run 2: {res2.stdout}{res2.stderr}")
            combined = res2.stdout + res2.stderr
            hit_line = next(line for line in combined.splitlines() if "keel.build-timings.v1" in line)
            timings = json.loads(hit_line)
            self.assertTrue(
                timings.get("frontend_whole_hits", 0) >= 1 or timings.get("frontend_package_hits", 0) >= 1,
                f"expected actual cache hit on run 2, got: {timings}",
            )
            # Run 3: touch only app so whole-build cache misses and dep MUST hydrate from `.exports`.
            (app / "src/main.kova").write_text(
                "package app\n"
                "import dep.{Tr, T}\n"
                "pub fn use_dep(t: T) -> i64 { return t.f() + 1 }\n"
                "fn main() -> i64 { return use_dep(T { x: 0 }) }\n",
                encoding="utf-8",
            )
            res3 = subprocess.run(
                [str(COMPILER), "build", str(app), "--emit-obj", "-o", str(out_obj), "--timings", "--format=json"],
                cwd=app, env=env, capture_output=True, text=True, timeout=90,
            )
            self.assertEqual(res3.returncode, 0, f"run 3: {res3.stdout}{res3.stderr}")
            combined3 = res3.stdout + res3.stderr
            hit_line3 = next(line for line in combined3.splitlines() if "keel.build-timings.v1" in line)
            timings3 = json.loads(hit_line3)
            self.assertGreaterEqual(
                timings3.get("frontend_package_hits", 0), 1,
                f"expected dep package .exports hydration hit on run 3, got: {timings3}",
            )

    def test_shared_array_length_constraints_do_not_false_overlap(self):
        # [P1 #6] `(N, N, 1)` vs `(M, 2, M)` share no consistent assignment and must NOT emit E0721.
        doc = self.emit_bmeta({
            "arr_disjoint.kova": (
                "package arr_disjoint\n"
                "pub trait Eq3 { fn ok(self) -> i64 }\n"
                "pub struct Triple[A, B, C] { pub a: A, pub b: B, pub c: C }\n"
                "impl[const N: usize] Eq3 for Triple[[i64; N], [i64; N], [i64; 1]] { fn ok(self) -> i64 { return 1 } }\n"
                "impl[const M: usize] Eq3 for Triple[[i64; M], [i64; 2], [i64; M]] { fn ok(self) -> i64 { return 2 } }\n"
            ),
        }, "arr_disjoint.kova")
        self.assertEqual(len(doc["summary"]["impls"]), 2)

    def test_source_three_way_overlap_bytes_invariant_across_file_order(self):
        # [P1 #7] Canonical origin-sorted source E0721 bytes must not depend on traversal order.
        with tempfile.TemporaryDirectory(prefix="siv-ord-eq-") as tmp:
            root = Path(tmp)
            a_src = (
                "package ord_eq\n"
                "pub trait Tr { fn f(self) -> i64 }\n"
                "pub struct T { pub x: i64 }\n"
                "impl Tr for T { fn f(self) -> i64 { return 1 } }\n"
            )
            b_src = (
                "package ord_eq\n"
                "impl Tr for T { fn f(self) -> i64 { return 2 } }\n"
            )
            (root / "a.kova").write_text(a_src, encoding="utf-8")
            (root / "b.kova").write_text(b_src, encoding="utf-8")
            r1 = self.run_kova("check", str(root / "a.kova"), cwd=root)
            self.assertNotEqual(r1.returncode, 0)
            self.assertIn("E0721", r1.stderr)
            self.assertNotIn(" file ", r1.stderr, f"leaked numeric file id: {r1.stderr}")

            r2 = self.run_kova("check", str(root / "b.kova"), cwd=root)
            self.assertNotEqual(r2.returncode, 0)
            self.assertIn("E0721", r2.stderr)
            norm1 = r1.stderr.replace(str(root), "<ROOT>")
            norm2 = r2.stderr.replace(str(root), "<ROOT>")
            self.assertEqual(norm1, norm2, f"canonical E0721 bytes differed:\n--- r1 ---\n{norm1}\n--- r2 ---\n{norm2}")
            self.assertIn("a.kova:4:1", r1.stderr)
            self.assertIn("b.kova:2:1", r1.stderr)

    def test_structured_json_check_reports_coherence_error(self):
        # [P1 #8] `check --format=json` must include coherence failures in valid JSON output.
        with tempfile.TemporaryDirectory(prefix="siv-json-err-") as tmp:
            root = Path(tmp)
            src = root / "ov.kova"
            src.write_text(
                "package ov\n"
                "pub trait Tr { fn f(self) -> i64 }\n"
                "pub struct T { pub x: i64 }\n"
                "impl Tr for T { fn f(self) -> i64 { return 1 } }\n"
                "impl Tr for T { fn f(self) -> i64 { return 2 } }\n",
                encoding="utf-8",
            )
            res = self.run_kova("check", str(src), "--format=json", cwd=root)
            self.assertNotEqual(res.returncode, 0)
            payload = json.loads(res.stdout)
            diags = payload["targets"][0]["diagnostics"]
            self.assertTrue(any(d["code"] == "E0721" for d in diags), payload)

    def test_cross_package_trait_impl_preserves_siv_canonical_trait_pkg(self):
        # [P0 #4] When `consumer` implements `pkg/v2`'s trait `Tr` for its own local
        # nominal type `Local`, `trait_pkg` and `canonical_key[0]` must use `pkg/v2`
        # (never a `ki_<hash>` instance name).
        with tempfile.TemporaryDirectory(prefix="siv-xpkg-id-") as tmp:
            root = Path(tmp)
            dep = root / "dep_v2"
            (dep / "src").mkdir(parents=True)
            (dep / "mod.kova").write_text('Mod { name: "pkg/v2", version: "2.0.0" }\n', encoding="utf-8")
            (dep / "src/lib.kova").write_text(
                "package dep_v2\n"
                "pub trait Tr { fn f(self) -> i64 }\n",
                encoding="utf-8",
            )
            app = root / "app"
            (app / "src").mkdir(parents=True)
            (app / "mod.kova").write_text(
                'Mod {\n'
                '  name: "app",\n'
                '  version: "1.0.0",\n'
                '  deps: { v2: { package: "pkg/v2", version: "2.0.0", path: "../dep_v2" } }\n'
                '}\n',
                encoding="utf-8",
            )
            (app / "src/lib.kova").write_text(
                "package app\n"
                "import v2.{Tr}\n"
                "pub struct Local { pub x: i64 }\n"
                "impl Tr for Local { fn f(self) -> i64 { return self.x } }\n",
                encoding="utf-8",
            )
            res = self.run_kova("check", str(app / "src/lib.kova"), "--emit-bmeta", cwd=app, timeout=60)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            doc = json.loads(res.stdout)
            impls = doc["summary"]["impls"]
            self.assertEqual(len(impls), 1)
            rec = impls[0]
            self.assertEqual(rec["trait_pkg"], "pkg/v2")
            self.assertEqual(rec["type_pkg"], "app")
            self.assertEqual(rec["impl_pkg"], "app")
            self.assertEqual(rec["canonical_key"][0], oracle.package_symbol("pkg/v2", "Tr"))
            self.assertNotIn("ki_", json.dumps(rec))

    def test_imported_nominal_receiver_preserves_declared_const_scalar(self):
        # [R4 P1 #3] Implementing a local trait for an imported `Buffer[4]` (`const N: usize`)
        # must emit exact `["const", [["usize", []], ["4", []]]]` rather than falling back to u64.
        with tempfile.TemporaryDirectory(prefix="siv-imp-const-") as tmp:
            root = Path(tmp)
            dep = root / "dep_buf"
            (dep / "src").mkdir(parents=True)
            (dep / "mod.kova").write_text('Mod { name: "dep_buf", version: "1.0.0" }\n', encoding="utf-8")
            (dep / "src/lib.kova").write_text(
                "package dep_buf\n"
                "pub struct Buffer[const N: usize] { pub data: [u8; N] }\n",
                encoding="utf-8",
            )
            app = root / "app"
            (app / "src").mkdir(parents=True)
            (app / "mod.kova").write_text(
                'Mod {\n'
                '  name: "app",\n'
                '  version: "1.0.0",\n'
                '  deps: { dep_buf: { package: "dep_buf", version: "1.0.0", path: "../dep_buf" } }\n'
                '}\n',
                encoding="utf-8",
            )
            (app / "src/lib.kova").write_text(
                "package app\n"
                "import dep_buf.{Buffer}\n"
                "pub trait Tag { fn tag(self) -> i64 }\n"
                "impl Tag for Buffer[4] { fn tag(self) -> i64 { return 4 } }\n",
                encoding="utf-8",
            )
            res = self.run_kova("check", str(app / "src/lib.kova"), "--emit-bmeta", cwd=app, timeout=60)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            doc = json.loads(res.stdout)
            impls = doc["summary"]["impls"]
            self.assertEqual(len(impls), 1)
            rec = impls[0]
            self.assertEqual(
                rec["canonical_key"][1],
                [oracle.package_symbol("dep_buf", "Buffer"), [["const", [["usize", []], ["4", []]]]]],
                rec,
            )

    def test_imported_multi_const_param_preserves_every_declared_scalar(self):
        # [R5 P1 #3] Second and later imported const generic arguments must NOT read
        # consumer local `extra_u32` (since imported `type_param_start == 0`).
        with tempfile.TemporaryDirectory(prefix="siv-imp-mconst-") as tmp:
            root = Path(tmp)
            dep = root / "dep_grid"
            (dep / "src").mkdir(parents=True)
            (dep / "mod.kova").write_text('Mod { name: "dep_grid", version: "1.0.0" }\n', encoding="utf-8")
            (dep / "src/lib.kova").write_text(
                "package dep_grid\n"
                "pub struct Grid[const W: usize, const H: i64] { pub data: [u8; W] }\n",
                encoding="utf-8",
            )
            app = root / "app"
            (app / "src").mkdir(parents=True)
            (app / "mod.kova").write_text(
                'Mod {\n'
                '  name: "app",\n'
                '  version: "1.0.0",\n'
                '  deps: { dep_grid: { package: "dep_grid", version: "1.0.0", path: "../dep_grid" } }\n'
                '}\n',
                encoding="utf-8",
            )
            (app / "src/lib.kova").write_text(
                "package app\n"
                "import dep_grid.{Grid}\n"
                "pub struct LocalMask[const A: bool, const B: usize] { pub x: i64 }\n"
                "pub trait Tag { fn tag(self) -> i64 }\n"
                "impl Tag for Grid[4, -1] { fn tag(self) -> i64 { return 4 } }\n",
                encoding="utf-8",
            )
            res = self.run_kova("check", str(app / "src/lib.kova"), "--emit-bmeta", cwd=app, timeout=60)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            doc = json.loads(res.stdout)
            impls = doc["summary"]["impls"]
            self.assertEqual(len(impls), 1)
            rec = impls[0]
            self.assertEqual(
                rec["canonical_key"][1],
                [
                    oracle.package_symbol("dep_grid", "Grid"),
                    [
                        ["const", [["usize", []], ["4", []]]],
                        ["const", [["i64", []], ["18446744073709551615", []]]],
                    ],
                ],
                rec,
            )

    def test_implicit_source_dirs_entry_sets_root_namespace(self):
        # [R4 P1 #4] When manifest omits `entry` and configures `source_dirs: ["custom"]`,
        # `custom/main.kova`'s package name must serve as the canonical root namespace.
        with tempfile.TemporaryDirectory(prefix="siv-src-dirs-") as tmp:
            root = Path(tmp)
            (root / "custom").mkdir(parents=True)
            (root / "mod.kova").write_text(
                'Mod { name: "custom_pkg", version: "1.0.0", paths: ["custom"] }\n',
                encoding="utf-8",
            )
            (root / "custom/main.kova").write_text(
                "package custom_root\n"
                "pub trait RootTr { fn r(self) -> i64 }\n"
                "pub struct Local { pub x: i64 }\n"
                "impl RootTr for Local { fn r(self) -> i64 { return self.x } }\n"
                "fn main() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            (root / "custom/sub.kova").write_text(
                "package custom_root.sub\n"
                "pub trait SubTr { fn s(self) -> i64 }\n"
                "pub struct SubT { pub y: i64 }\n"
                "impl SubTr for SubT { fn s(self) -> i64 { return self.y } }\n",
                encoding="utf-8",
            )
            res = self.run_kova("check", str(root / "custom/main.kova"), "--emit-bmeta", cwd=root, timeout=60)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            doc = json.loads(res.stdout)
            impls = doc["summary"]["impls"]
            self.assertEqual(len(impls), 1)
            self.assertEqual(impls[0]["trait"], "RootTr")
            self.assertEqual(impls[0]["canonical_key"][0], oracle.package_symbol("custom_pkg", "RootTr"))
            res_sub = self.run_kova("check", str(root / "custom/sub.kova"), "--emit-bmeta", cwd=root, timeout=60)
            self.assertEqual(res_sub.returncode, 0, res_sub.stdout + res_sub.stderr)
            doc_sub = json.loads(res_sub.stdout)
            impls_sub = doc_sub["summary"]["impls"]
            self.assertEqual(len(impls_sub), 1)
            self.assertEqual(impls_sub[0]["canonical_key"][0], oracle.package_symbol("custom_pkg", "custom_root.sub.SubTr"))

    def test_multi_source_dirs_prefers_main_across_all_dirs_over_lib(self):
        # [R5 P1 #4] With paths: ["dir1", "dir2"] where dir1 has lib.kova and dir2 has main.kova,
        # canonical entry selection must choose dir2/main.kova (matching graph discovery).
        with tempfile.TemporaryDirectory(prefix="siv-multi-dirs-") as tmp:
            root = Path(tmp)
            (root / "dir1").mkdir(parents=True)
            (root / "dir2").mkdir(parents=True)
            (root / "mod.kova").write_text(
                'Mod { name: "multi_pkg", version: "1.0.0", paths: ["dir1", "dir2"] }\n',
                encoding="utf-8",
            )
            (root / "dir1/lib.kova").write_text(
                "package lib_ns\n"
                "pub trait LibTr { fn l(self) -> i64 }\n"
                "pub struct LibT { pub x: i64 }\n"
                "impl LibTr for LibT { fn l(self) -> i64 { return self.x } }\n",
                encoding="utf-8",
            )
            (root / "dir2/main.kova").write_text(
                "package main_ns\n"
                "pub trait MainTr { fn m(self) -> i64 }\n"
                "pub struct MainT { pub x: i64 }\n"
                "impl MainTr for MainT { fn m(self) -> i64 { return self.x } }\n"
                "fn main() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            res = self.run_kova("check", str(root / "dir1/lib.kova"), "--emit-bmeta", cwd=root, timeout=60)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            doc = json.loads(res.stdout)
            self.assertEqual(doc["summary"]["root_namespace"], "main_ns")
            self.assertEqual(doc["summary"]["impls"][0]["canonical_key"][0], oracle.package_symbol("multi_pkg", "lib_ns.LibTr"))

    def test_source_e0721_preserves_non_src_package_relative_dir(self):
        # [R6 P1] Overlapping impls in `<pkg>/dir1/a.kova` and `<pkg>/dir1/b.kova` must
        # report `dir1/a.kova` and `dir1/b.kova` relative to the manifest root (NOT bare basenames).
        with tempfile.TemporaryDirectory(prefix="siv-rel-dir1-") as tmp:
            root = Path(tmp)
            (root / "dir1").mkdir(parents=True)
            (root / "mod.kova").write_text(
                'Mod { name: "rel_pkg", version: "1.0.0", paths: ["dir1"] }\n',
                encoding="utf-8",
            )
            (root / "dir1/a.kova").write_text(
                "package rel_ns\n"
                "pub trait Tr { fn f(self) -> i64 }\n"
                "pub struct T { pub x: i64 }\n"
                "impl Tr for T { fn f(self) -> i64 { return 1 } }\n",
                encoding="utf-8",
            )
            (root / "dir1/b.kova").write_text(
                "package rel_ns\n"
                "impl Tr for T { fn f(self) -> i64 { return 2 } }\n",
                encoding="utf-8",
            )
            res = self.run_kova("check", str(root / "dir1/a.kova"), cwd=root)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("E0721", res.stderr)
            self.assertIn("dir1/a.kova:4:1", res.stderr, res.stderr)
            self.assertIn("dir1/b.kova:2:1", res.stderr, res.stderr)

    def test_json_check_reports_bmeta_missing_package_id_e0891(self):
        # [R4 P1 #6] Coherence-enabled header missing `summary.package_id` must emit
        # structured JSON diagnostics containing `E0891` and the artifact path.
        import importlib
        if not importlib.util.find_spec("blake3"):
            self.skipTest("python blake3 package not installed")
        import blake3
        base_doc = self.emit_bmeta({
            "upstream.kova": (
                "package upstream\n"
                "pub trait Label { fn label(self) -> i64 }\n"
                "pub struct Local { pub n: i64 }\n"
                "impl Label for Local { fn label(self) -> i64 { return 1 } }\n"
            ),
        }, "upstream.kova")
        del base_doc["summary"]["package_id"]
        canon = json.dumps(base_doc["summary"], separators=(",", ":"), sort_keys=True, ensure_ascii=False)
        dh = blake3.blake3(base_doc["declarations"].encode("utf-8")).hexdigest()
        base_doc["digest"] = blake3.blake3(f"kova.public.v1\n{dh}\n{canon}".encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory(prefix="siv-json-pid-") as tmp:
            root = Path(tmp)
            bmeta = root / "upstream.bmeta"
            bmeta.write_text(json.dumps(base_doc, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
            consumer = root / "consumer.kova"
            consumer.write_text("package consumer\nimport upstream.{Local}\nfn main() -> i64 { return 0 }\n", encoding="utf-8")
            res = self.run_kova("check", str(consumer), "--format=json", cwd=root)
            self.assertNotEqual(res.returncode, 0)
            payload = json.loads(res.stdout)
            diags = payload["targets"][0]["diagnostics"]
            self.assertTrue(any(d["code"] == "E0891" and "upstream.bmeta" in d["file"] for d in diags), payload)

    def test_bmeta_load_validates_coherence_extensions_and_records(self):
        # Verify E0890/E0891/E0720/E0721 through the real compiler bmeta loader
        # when blake3 is available to re-sign the outer envelope digest.
        import importlib
        if not importlib.util.find_spec("blake3"):
            self.skipTest("python blake3 package not installed")
        import blake3
        base_doc = self.emit_bmeta({
            "upstream.kova": (
                "package upstream\n"
                "pub trait Label { fn label(self) -> i64 }\n"
                "pub struct Local { pub n: i64 }\n"
                "impl Label for Local { fn label(self) -> i64 { return 1 } }\n"
            ),
        }, "upstream.kova")

        def resign(doc):
            canon = json.dumps(doc["summary"], separators=(",", ":"), sort_keys=True, ensure_ascii=False)
            dh = blake3.blake3(doc["declarations"].encode("utf-8")).hexdigest()
            doc["digest"] = blake3.blake3(f"kova.public.v1\n{dh}\n{canon}".encode("utf-8")).hexdigest()
            return json.dumps(doc, separators=(",", ":"), ensure_ascii=False)

        with tempfile.TemporaryDirectory(prefix="siv-bmeta-tamper-") as tmp:
            root = Path(tmp)
            consumer = root / "consumer.kova"
            consumer.write_text("package consumer\nimport upstream.{Local}\nfn main() -> i64 { return 0 }\n", encoding="utf-8")

            cases = []
            # Unknown extension -> E0890
            d1 = json.loads(json.dumps(base_doc))
            d1["summary"]["required_extensions"] = ["unknown_ext_v9"]
            cases.append(("E0890", d1))
            # Bad canonical_key_hash -> E0891
            d2 = json.loads(json.dumps(base_doc))
            d2["summary"]["impls"][0]["canonical_key_hash"] = "0000000000000000"
            cases.append(("E0891", d2))
            # Orphan record -> E0720
            d3 = json.loads(json.dumps(base_doc))
            d3["summary"]["impls"] = [_make_record("C", "B", "Tr", "A", "T", ("src/lib.kova", 7, 1, 7, 24))]
            cases.append(("E0720", d3))
            # Overlapping records -> E0721
            d4 = json.loads(json.dumps(base_doc))
            r_a = _make_record("A", "B", "Tr", "A", "T", ("src/t.kova", 12, 1, 12, 15))
            r_b = _make_record("B", "B", "Tr", "A", "T", ("src/tr.kova", 5, 1, 5, 17))
            d4["summary"]["impls"] = sorted([r_a, r_b], key=lambda r: r["sort_key"])
            cases.append(("E0721", d4))

            for expected_code, doc in cases:
                with self.subTest(expected_code=expected_code):
                    (root / "upstream.bmeta").write_text(resign(doc), encoding="utf-8")
                    res = self.run_kova("check", str(consumer), cwd=root)
                    self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                    self.assertIn(expected_code, res.stderr)


if __name__ == "__main__":
    unittest.main()
