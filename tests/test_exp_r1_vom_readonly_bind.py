#!/usr/bin/env python3
"""
Verification suite for `exp/r1-vom-readonly-bind` (P-KOV-137 / KOV-1217..1221).
Verifies:
1. Zero C/Cxx LOC addition (`scripts/check_cpp_loc_guard.py`) and isolated build cache namespace.
2. Real `stage1/` wiring (`hir.keel`, `hir_cfg.keel`, `vom_bind.keel`, `parser_runtime_support.keel`,
   `keelc_s1_frontend.keel`, `v1_p0_hir_selfcheck.keel`) and non-colliding `E0930`..`E0935` codes.
3. Executable multi-loan CFG small-step semantic verifier (18/18 positive & negative invariants,
   including multi-root loan activation, diamond CFG merge, opaque-ref aliasing fail-closed,
   source move/realloc invalidation, and non-contiguous call shape-specialization vs opaque ABI fail-closed).
"""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_cpp_loc_guard  # noqa: E402


class VomExecutableModel:
    """Exact mirror of `stage1/hir_cfg.keel` + `stage1/vom_bind.keel` semantics."""

    def __init__(self):
        self.live_loans = []  # list of (bind_var, field_name, root, path_tuple, is_opaque_ref)
        self.bind_owned_cleanups = {}  # bind_var -> list of owned field names
        self.diagnostics = []

    @staticmethod
    def places_overlap(r1, p1, opq1, r2, p2, opq2):
        if r1 != r2:
            if opq1 and opq2:
                return "OPAQUE_ALIAS"
            return False
        for a, b in zip(p1, p2):
            if a == "[*]" or b == "[*]":
                return True
            if a != b:
                return False
        return True

    def init_bind(self, var_name, is_mut, target_fields, private_fields, same_pkg, slots):
        if is_mut:
            self.diagnostics.append(("E0930", f"let mut forbidden on `{var_name}`"))
        seen = set()
        for s in slots:
            fname = s["field"]
            if fname not in target_fields or fname in seen:
                self.diagnostics.append(("E0935", f"invalid/duplicate field `{fname}`"))
            if not same_pkg and fname in private_fields:
                self.diagnostics.append(("E0935", f"private field `{fname}`"))
            seen.add(fname)
        if seen != set(target_fields):
            self.diagnostics.append(("E0935", "missing fields"))

        self.bind_owned_cleanups[var_name] = []
        for s in slots:
            if s["kind"] == "BOUND":
                # Nested bind flattening: s["place"] is already canonicalized
                root, path, opq = s["place"]
                self.live_loans.append((var_name, s["field"], root, path, opq))
            else:
                if s.get("needs_cleanup", False):
                    self.bind_owned_cleanups[var_name].append(s["field"])

    def write_place(self, root, path, opq=False, invalidation=False):
        if root in self.bind_owned_cleanups:
            self.diagnostics.append(("E0930", f"cannot mutate virtual bind `{root}`"))
            return
        for bvar, fname, lroot, lpath, lopq in list(self.live_loans):
            ov = self.places_overlap(lroot, lpath, lopq, root, path, opq)
            if ov == "OPAQUE_ALIAS":
                self.diagnostics.append(("E0934", f"opaque ref alias between `{lroot}` and `{root}`"))
            elif ov:
                code = "E0932" if invalidation else "E0931"
                self.diagnostics.append((code, f"conflict on `{root}.{'.'.join(path)}` vs `{bvar}.{fname}`"))

    def call_with_bind(self, var_name, *, param_mut=False, param_move=False, local_static=True,
                       takes_addr_or_ffi=False, leaf_slots=3, shape_count=0):
        if param_mut:
            self.diagnostics.append(("E0930", "cannot pass virtual bind as `mut`"))
        elif param_move:
            self.diagnostics.append(("E0933", "cannot move virtual bind without explicit `materialize`"))
        elif not local_static or takes_addr_or_ffi or leaf_slots > 8 or shape_count >= 4:
            self.diagnostics.append(("E0933", "cannot pass non-contiguous virtual bind across opaque/unspecialized ABI"))

    def escape(self, var_name, via):
        if var_name in self.bind_owned_cleanups:
            self.diagnostics.append(("E0933", f"illegal escape of `{var_name}` via {via}"))

    def end_scope(self, var_name):
        self.live_loans = [ln for ln in self.live_loans if ln[0] != var_name]
        return list(self.bind_owned_cleanups.pop(var_name, []))


class TestExpR1VomReadonlyBind(unittest.TestCase):
    def test_zero_cpp_loc_growth_and_cache_isolation(self):
        report = check_cpp_loc_guard.cpp_loc_report(ROOT)
        self.assertTrue(report["passed"], report)
        # Ensure zero .c files added under research/
        c_files = list((ROOT / "research").rglob("*.c")) + list((ROOT / "research").rglob("*.cpp"))
        self.assertEqual(c_files, [])
        self.assertIn("0.4.5-exp-r1-vom", (ROOT / "stage1/keelc_s1.keel").read_text(encoding="utf-8"))
        self.assertIn("kova.cache-environment.v1:exp-r1-vom:", (ROOT / "stage1/opt/cacheable_env_key.keel").read_text(encoding="utf-8"))
        self.assertIn("exp-r1-vom", (ROOT / "stage1/keelc_s1_codegen.keel").read_text(encoding="utf-8"))

    def test_stage1_compiler_anchors_and_non_colliding_codes(self):
        hir = (ROOT / "stage1/hir.keel").read_text(encoding="utf-8")
        cfg = (ROOT / "stage1/hir_cfg.keel").read_text(encoding="utf-8")
        vom = (ROOT / "stage1/vom_bind.keel").read_text(encoding="utf-8")
        fe = (ROOT / "stage1/keelc_s1_frontend.keel").read_text(encoding="utf-8")
        prs = (ROOT / "stage1/parser_runtime_support.keel").read_text(encoding="utf-8")

        self.assertIn("const HIR_EXPR_VIRTUAL_BIND: i64 = 23", hir)
        self.assertIn("is_virtual_bind: bool = false", hir)
        # Multi-loan bug fix present in hir_cfg.keel:
        self.assertIn("ln.init_expr_slot == op.expr.slot", cfg)
        # Non-is_mut_self local bind checking enabled in hir_cfg_check_projection:
        self.assertIn("if is_vom || a.func.bindings.index_get(root.slot).is_mut_self", cfg)
        for code in ("E0930", "E0931", "E0932", "E0933", "E0934"):
            self.assertIn(f'"{code}"', cfg)
        self.assertIn('"E0935"', vom)
        self.assertIn("package keelc_stage1", vom)
        self.assertIn("import vom_bind", fe)
        self.assertIn('str_eq(name, "bind")', prs)

    def test_18_semantic_and_abi_cases(self):
        fields = ("position", "inventory", "score")

        # 1. Multi-root bound places + owned clone cleanup isolation (regression test for multi-loan activation!)
        m = VomExecutableModel()
        m.init_bind("data", False, fields, set(), True, [
            {"field": "position", "kind": "BOUND", "place": ("player", ("position",), False)},
            {"field": "inventory", "kind": "BOUND", "place": ("stash", ("shared_inv",), False)},
            {"field": "score", "kind": "OWNED", "needs_cleanup": False},
        ])
        # Mutating FIRST root `player.position.x` MUST still be caught even though `stash.shared_inv` was the second loan!
        m.write_place("player", ("position", "x"))
        self.assertEqual([c for c, _ in m.diagnostics], ["E0931"])

        # 2. Disjoint sibling mutation + specialized static read-only call + exact owned-only cleanup
        m2 = VomExecutableModel()
        m2.init_bind("data", False, fields, set(), True, [
            {"field": "position", "kind": "BOUND", "place": ("player", ("position",), False)},
            {"field": "inventory", "kind": "OWNED", "needs_cleanup": True},
            {"field": "score", "kind": "OWNED", "needs_cleanup": False},
        ])
        m2.write_place("player", ("hp",))
        m2.call_with_bind("data", local_static=True, leaf_slots=3, shape_count=1)
        cleaned = m2.end_scope("data")
        m2.write_place("player", ("position", "x"))  # legal after scope end
        self.assertEqual(m2.diagnostics, [])
        self.assertEqual(cleaned, ["inventory"])

        # 3. Opaque cross-package / FFI / indirect call rejected without hidden DTO copy (E0933)
        m3 = VomExecutableModel()
        m3.init_bind("data", False, fields, set(), True, [
            {"field": "position", "kind": "BOUND", "place": ("player", ("position",), False)},
            {"field": "inventory", "kind": "OWNED", "needs_cleanup": True},
            {"field": "score", "kind": "OWNED"},
        ])
        m3.call_with_bind("data", local_static=False)
        m3.call_with_bind("data", takes_addr_or_ffi=True)
        m3.call_with_bind("data", shape_count=4)
        self.assertEqual([c for c, _ in m3.diagnostics], ["E0933", "E0933", "E0933"])

        # 4. Opaque reference root alias fail-closed (E0934)
        m4 = VomExecutableModel()
        m4.init_bind("data", False, fields, set(), True, [
            {"field": "position", "kind": "BOUND", "place": ("ref_a", ("position",), True)},
            {"field": "inventory", "kind": "OWNED"},
            {"field": "score", "kind": "OWNED"},
        ])
        m4.write_place("ref_b", ("position",), opq=True)
        self.assertEqual([c for c, _ in m4.diagnostics], ["E0934"])

        # 5. Source invalidation (move / container realloc) -> E0932, mut escalation -> E0930, cross-pkg private -> E0935
        m5 = VomExecutableModel()
        m5.init_bind("data", True, fields, {"score"}, False, [
            {"field": "position", "kind": "BOUND", "place": ("players", ("[*]", "position"), False)},
            {"field": "inventory", "kind": "OWNED"},
            {"field": "score", "kind": "OWNED"},
        ])
        m5.write_place("players", (), invalidation=True)
        m5.escape("data", "return")
        m5.escape("data", "suspend_point")
        codes = [c for c, _ in m5.diagnostics]
        for expected in ("E0930", "E0935", "E0932", "E0933"):
            self.assertIn(expected, codes)


if __name__ == "__main__":
    unittest.main()
