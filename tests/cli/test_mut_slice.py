"""Tests for MutSlice[T], split_at_mut borrow exclusivity, and LLVM noalias vectorization."""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def resolve_compiler() -> Path:
    env = os.environ.get("KOVA_BIN")
    if env:
        return Path(env).resolve()
    for rel in (
        "build/kova",
        "build/macos-arm64-release/stage1-bin/kova",
        "build/macos-arm64-release/kova",
        "build/local-dev/stage1-bin/kova",
        "build/linux-x64-release/stage1-bin/kova",
    ):
        cand = ROOT / rel
        if cand.is_file():
            return cand.resolve()
    return (ROOT / "build/kova").resolve()


COMPILER = resolve_compiler()


class MutSliceTests(unittest.TestCase):
    def run_kova(self, *args, cwd=None):
        return subprocess.run(
            [str(COMPILER), *args],
            cwd=cwd or str(ROOT),
            capture_output=True,
            text=True,
            timeout=180,
        )

    def test_conformance_runtime(self):
        res = self.run_kova("run", str(ROOT / "tests/conformance/test_mut_slice.kova"), "--verify-llvm", "-O3")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_borrow_exclusivity_rejects_aliasing_and_allows_split_at_mut(self):
        cases = [
            (
                "vec_push_while_mut_slice_live",
                """import std.collections.{Vec}
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    let s = v.as_mut_slice()
    v.push(2)
    s[0] = 3
}
""",
                "E0712",
            ),
            (
                "vec_read_while_mut_slice_live",
                """import std.collections.{Vec}
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    let s = v.as_mut_slice()
    let n = v.len()
    s[0] = n
}
""",
                "E0712",
            ),
            (
                "overlapping_subslice_mut",
                """fn main() {
    let s: []mut i64 = [1, 2, 3, 4]
    let a = s[0..2]
    let b = s[1..3]
    a[0] = 5
    b[0] = 6
}
""",
                "E0712",
            ),
            (
                "parent_slice_access_while_split_live",
                """import std.core.{split_at_mut}
fn main() {
    let s: []mut i64 = [1, 2, 3, 4]
    let (l, r) = split_at_mut(s, 2)
    s[0] = 9
    l[0] = 1
    r[0] = 2
}
""",
                "E0712",
            ),
            # 1. Dynamic subslices violating noalias
            (
                "dynamic_subslice_noalias_overlap",
                """fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn bad(s: []mut i64, n: i64, m: i64) {
    pair(s[0..n], s[0..m])
}
""",
                "E0712",
            ),
            (
                "inclusive_symbolic_subslice_overlap",
                """fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn bad(s: []mut i64, mid: i64, n: i64) {
    pair(s[0..=mid], s[mid..n])
}
""",
                "E0712",
            ),
            # 2. copy_from_slice element type validation
            (
                "copy_from_slice_elem_type_mismatch",
                """fn main() {
    let dst: []mut i64 = [1, 2]
    let src: []u8 = [3, 4]
    dst.copy_from_slice(src)
}
""",
                "E0202",
            ),
            (
                "copy_from_slice_non_slice_arg",
                """fn main() {
    let dst: []mut i64 = [1, 2]
    dst.copy_from_slice(42)
}
""",
                "E0202",
            ),
            # 3. Borrowed return values attributed to all borrowable parameters
            (
                "borrowed_return_second_param_mutated",
                """fn pick(a: []mut i64, b: []mut i64) -> []mut i64 {
    return b
}
fn main() {
    let x: []mut i64 = [1, 2]
    let y: []mut i64 = [3, 4]
    let r = pick(x, y)
    y[0] = 99
    r[0] = 1
}
""",
                "E0712",
            ),
            (
                "borrowed_return_non_slice_first_param",
                """fn pick_cond(c: bool, a: []mut i64, b: []mut i64) -> []mut i64 {
    if c { return a }
    return b
}
fn main() {
    let x: []mut i64 = [1, 2]
    let y: []mut i64 = [3, 4]
    let r = pick_cond(false, x, y)
    y[0] = 99
    r[0] = 1
}
""",
                "E0712",
            ),
            (
                "borrowed_return_direct_call_alias_second_arg",
                """fn pick(a: []mut i64, b: []mut i64) -> []mut i64 { return b }
fn take2(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn main() {
    let x: []mut i64 = [1, 2]
    let y: []mut i64 = [3, 4]
    take2(pick(x, y), y)
}
""",
                "E0712",
            ),
            (
                "borrowed_return_second_param_local_escape",
                """fn pick(a: []mut i64, b: []mut i64) -> []mut i64 { return b }
fn bad(a: []mut i64) -> []mut i64 {
    let mut local_arr: [i64; 2] = [1, 2]
    let r = pick(a, local_arr.as_mut_slice())
    return r
}
""",
                "E0712",
            ),
            # 4. ChunksMut retains backing-storage loan
            (
                "chunks_mut_vec_push_while_iter_live",
                """import std.collections.{Vec}
import std.core.{chunks_mut}
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    let mut it = chunks_mut(v.as_mut_slice(), 1)
    v.push(2)
    let _ = it.next()
}
""",
                "E0712",
            ),
            (
                "chunks_mut_vec_push_while_chunk_live",
                """import std.collections.{Vec}
import std.core.{chunks_mut}
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    let mut it = chunks_mut(v.as_mut_slice(), 1)
    let Some(c) = it.next() else { return }
    v.push(2)
    c[0] = 9
}
""",
                "E0712",
            ),
            (
                "chunks_mut_escape_local_array",
                """import std.core.{ChunksMut, chunks_mut}
fn bad() -> ChunksMut[i64] {
    let mut arr: [i64; 4] = [1, 2, 3, 4]
    return chunks_mut(arr.as_mut_slice(), 2)
}
""",
                "E0712",
            ),
            # 5. Tuple/aggregate return checking validates every component
            (
                "return_tuple_second_component_escapes",
                """fn bad(param: []mut i64) -> ([]mut i64, []mut i64) {
    let mut local_arr: [i64; 2] = [1, 2]
    return (param.subslice_mut(0, 1), local_arr.as_mut_slice())
}
""",
                "E0712",
            ),
            (
                "return_struct_second_field_escapes",
                """struct Pair { a: []mut i64, b: []mut i64 }
fn bad(param: []mut i64) -> Pair {
    let mut local_arr: [i64; 2] = [1, 2]
    return Pair { a: param.subslice_mut(0, 1), b: local_arr.as_mut_slice() }
}
""",
                "E0712",
            ),
            (
                "return_array_second_elem_escapes",
                """fn bad(param: []mut i64) -> [[]mut i64; 2] {
    let mut local_arr: [i64; 2] = [1, 2]
    return [param.subslice_mut(0, 1), local_arr.as_mut_slice()]
}
""",
                "E0712",
            ),
            (
                "return_enum_payload_escapes",
                """fn bad() -> Option[[]mut i64] {
    let mut local_arr: [i64; 2] = [1, 2]
    return Some(local_arr.as_mut_slice())
}
""",
                "E0712",
            ),
            # 6. Mutable subslices derived from struct fields preserve provenance
            (
                "struct_field_subslice_mut_invalidated",
                """struct Container { data: []mut i64 }
fn bad(mut c: Container) {
    let a = c.data.subslice_mut(0, 2)
    c.data[0] = 9
    a[0] = 1
}
""",
                "E0712",
            ),
            (
                "struct_field_overlapping_subslice_call",
                """struct Container { data: []mut i64 }
fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn bad(c: Container) {
    pair(c.data.subslice_mut(0, 3), c.data.subslice_mut(2, 4))
}
""",
                "E0712",
            ),
            (
                "struct_field_local_subslice_escape",
                """struct Holder { arr: [i64; 4] }
fn bad() -> []mut i64 {
    let mut h = Holder { arr: [1, 2, 3, 4] }
    return h.arr.as_mut_slice().subslice_mut(0, 2)
}
""",
                "E0712",
            ),
            # 7. User-defined function names do not bypass mutation checking
            (
                "user_fn_named_len_mutates_borrowed_slice",
                """fn len(s: []mut i64) -> i64 {
    s[0] = 99
    return s.len()
}
fn main() {
    let s: []mut i64 = [1, 2, 3]
    let r = s.as_slice()
    let _ = len(s)
    let _x = r[0]
}
""",
                "E0712",
            ),
            (
                "user_fn_named_get_mutates_borrowed_slice",
                """fn get(s: []mut i64, i: i64) -> i64 {
    s[0] = 99
    return s[i]
}
fn main() {
    let s: []mut i64 = [1, 2, 3]
    let r = s.as_slice()
    let _ = get(s, 0)
    let _x = r[0]
}
""",
                "E0712",
            ),
            # R2-1: Direct calls returning []T (or Option/Result/tuple/struct containing []T)
            (
                "r2_1_std_core_as_slice_invalidated",
                """import std.core.{as_slice}
fn main() {
    let s: []mut i64 = [1, 2, 3]
    let r = as_slice(s)
    s[0] = 9
    let _x = r[0]
}
""",
                "E0712",
            ),
            (
                "r2_1_direct_call_option_ro_slice_invalidated",
                """fn view_opt(s: []mut i64) -> Option[[]i64] {
    return Some(s.as_slice())
}
fn main() {
    let s: []mut i64 = [1, 2, 3]
    let Some(r) = view_opt(s) else { return }
    s[0] = 9
    let _x = r[0]
}
""",
                "E0712",
            ),
            (
                "r2_1_direct_call_struct_ro_slice_invalidated",
                """struct RoView { data: []i64 }
fn make_view(s: []mut i64) -> RoView {
    return RoView { data: s.as_slice() }
}
fn main() {
    let s: []mut i64 = [1, 2, 3]
    let v = make_view(s)
    s[0] = 9
    let _x = v.data[0]
}
""",
                "E0712",
            ),
            # R2-2: match and if let pattern bindings propagate loans
            (
                "r2_2_match_pattern_binding_invalidated",
                """import std.collections.{Vec}
import std.core.{chunks_mut}
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    let mut it = chunks_mut(v.as_mut_slice(), 1)
    match it.next() {
        Some(c) => {
            v.push(2)
            c[0] = 9
        }
        None => {}
    }
}
""",
                "E0712",
            ),
            (
                "r2_2_if_let_pattern_binding_invalidated",
                """import std.collections.{Vec}
import std.core.{chunks_mut}
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    let mut it = chunks_mut(v.as_mut_slice(), 1)
    if let Some(c) = it.next() {
        v.push(2)
        c[0] = 9
    }
}
""",
                "E0712",
            ),
            (
                "r2_2_match_pattern_local_escape",
                """fn bad(fallback: []mut i64) -> []mut i64 {
    let mut arr: [i64; 2] = [1, 2]
    let opt = Some(arr.as_mut_slice())
    return match opt {
        Some(x) => x,
        None => fallback,
    }
}
""",
                "E0712",
            ),
            # R2-3: Struct borrow detection walks fields recursively (not hardcoded to ChunksMut)
            (
                "r2_3_user_struct_holding_mut_slice_invalidated",
                """import std.collections.{Vec}
struct MyBuf { data: []mut i64 }
fn wrap(s: []mut i64) -> MyBuf {
    return MyBuf { data: s }
}
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    let b = wrap(v.as_mut_slice())
    v.push(2)
    b.data[0] = 9
}
""",
                "E0712",
            ),
            (
                "r2_3_generic_struct_holding_mut_slice_escape",
                """struct Boxed[T] { val: T }
fn bad() -> Boxed[[]mut i64] {
    let mut arr: [i64; 2] = [1, 2]
    return Boxed[[]mut i64] { val: arr.as_mut_slice() }
}
""",
                "E0712",
            ),
            # R2-4: Direct struct field reads `let a = c.data`
            (
                "r2_4_struct_field_direct_read_alias",
                """struct Container { data: []mut i64 }
fn bad(mut c: Container) {
    let a = c.data
    c.data[0] = 9
    a[0] = 1
}
""",
                "E0712",
            ),
            # R2-5: check_return_borrow_escape ordering on block return and tail expr
            (
                "r2_5_return_block_expr_local_escape",
                """fn bad() -> []mut i64 {
    return {
        let mut arr: [i64; 2] = [1, 2]
        let s = arr.as_mut_slice()
        s
    }
}
""",
                "E0712",
            ),
            (
                "r2_5_tail_block_expr_local_escape",
                """fn bad() -> []mut i64 {
    {
        let mut arr: [i64; 2] = [1, 2]
        let s = arr.as_mut_slice()
        s
    }
}
""",
                "E0712",
            ),
            # R2-6: Nested subslices with non-equal start offsets
            (
                "r2_6_nested_subslice_unequal_starts_overlap",
                """fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn bad(s: []mut i64) {
    pair(s[1..5][0..2], s[0..4][2..4])
}
""",
                "E0712",
            ),
            (
                "r2_6_nested_subslice_dynamic_outer_overlap",
                """fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn bad(s: []mut i64, i: i64, j: i64) {
    pair(s[i..][0..2], s[j..][2..4])
}
""",
                "E0712",
            ),
            # R2-7: Generic method ret_ty, indirect calls, control-flow call args
            (
                "r2_7_generic_method_substituted_ret_ty_loan",
                """import std.collections.{Vec}
struct Holder[T] { val: T }
impl[T] Holder[T] {
    fn get(self) -> T {
        return self.val
    }
}
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    let h = Holder[[]mut i64] { val: v.as_mut_slice() }
    let s = h.get()
    v.push(2)
    s[0] = 9
}
""",
                "E0712",
            ),
            (
                "r2_7_indirect_call_borrow_loan_invalidated",
                """fn pick(a: []mut i64, b: []mut i64) -> []mut i64 { return b }
fn main() {
    let x: []mut i64 = [1, 2]
    let y: []mut i64 = [3, 4]
    let f: fn([]mut i64, []mut i64) -> []mut i64 = pick
    let r = f(x, y)
    y[0] = 99
    r[0] = 1
}
""",
                "E0712",
            ),
            (
                "r2_7_indirect_call_direct_alias_in_call",
                """fn pick(a: []mut i64, b: []mut i64) -> []mut i64 { return b }
fn take2(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn main() {
    let x: []mut i64 = [1, 2]
    let y: []mut i64 = [3, 4]
    let f: fn([]mut i64, []mut i64) -> []mut i64 = pick
    take2(f(x, y), y)
}
""",
                "E0712",
            ),
            (
                "r2_7_control_flow_if_arg_alias",
                """fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn bad(s: []mut i64, c: bool) {
    pair(if c { s[0..2] } else { s[1..3] }, s[2..4])
}
""",
                "E0712",
            ),
            (
                "r2_7_control_flow_match_arg_alias",
                """fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn bad(s: []mut i64, flag: bool) {
    pair(match flag { true => s[0..2], false => s[1..3] }, s[2..4])
}
""",
                "E0712",
            ),
            (
                "r2_7_control_flow_block_arg_alias",
                """fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn bad(s: []mut i64) {
    pair({ s[1..3] }, s[2..4])
}
""",
                "E0712",
            ),
            # R2-8: Structs containing []mut T passed by value invalidate active borrows
            (
                "r2_8_struct_with_mut_slice_by_value_invalidates",
                """struct Wrap { data: []mut i64 }
fn mutate_wrap(w: Wrap) { w.data[0] = 99 }
fn main() {
    let s: []mut i64 = [1, 2, 3]
    let w = Wrap { data: s }
    let r = w.data.as_slice()
    mutate_wrap(w)
    let _x = r[0]
}
""",
                "E0712",
            ),
            (
                "r2_8_struct_with_mut_slice_by_value_indirect_call",
                """struct Wrap { data: []mut i64 }
fn mutate_wrap(w: Wrap) { w.data[0] = 99 }
fn main() {
    let s: []mut i64 = [1, 2, 3]
    let w = Wrap { data: s }
    let r = w.data.as_slice()
    let f: fn(Wrap) -> void = mutate_wrap
    f(w)
    let _x = r[0]
}
""",
                "E0712",
            ),
            # R3-1: extract_slice_place_path allowlist & collect_slice_place_paths fallback
            (
                "r3_1_tail_call_subslice_overlap",
                """fn tail(s: []mut i64) -> []mut i64 { return s[1..] }
fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn bad(s: []mut i64) {
    pair(tail(s)[0..2], s[2..4])
}
""",
                "E0712",
            ),
            (
                "r3_1_pick_call_subslice_second_arg_alias",
                """fn pick(a: []mut i64, b: []mut i64) -> []mut i64 { return b }
fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn bad(x: []mut i64, y: []mut i64) {
    pair(pick(x, y)[0..1], y[2..3])
}
""",
                "E0712",
            ),
            (
                "r3_1_pick_call_subslice_mut_second_arg_alias",
                """fn pick(a: []mut i64, b: []mut i64) -> []mut i64 { return b }
fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn bad(x: []mut i64, y: []mut i64) {
    pair(pick(x, y).subslice_mut(0, 1), y[2..3])
}
""",
                "E0712",
            ),
            (
                "r3_1_if_expr_subslice_branch_alias",
                """fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn bad(x: []mut i64, y: []mut i64, c: bool) {
    pair((if c { x } else { y })[0..1], y[2..3])
}
""",
                "E0712",
            ),
            (
                "r3_1_if_expr_field_branch_alias",
                """struct Wrap { data: []mut i64 }
fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn bad(w1: Wrap, w2: Wrap, c: bool) {
    pair((if c { w1 } else { w2 }).data, w2.data)
}
""",
                "E0712",
            ),
            # R3-2: collect_expr_borrow_roots traverses control-flow and aggregates
            (
                "r3_2_if_expr_field_borrow_root",
                """struct Container { data: []mut i64 }
fn bad(mut c1: Container, mut c2: Container, flag: bool) {
    let r = (if flag { c1 } else { c2 }).data
    c2.data[0] = 9
    r[0] = 1
}
""",
                "E0712",
            ),
            (
                "r3_2_if_expr_subslice_borrow_root",
                """fn bad(x: []mut i64, y: []mut i64, flag: bool) {
    let r = (if flag { x } else { y })[0..2]
    y[0] = 9
    r[0] = 1
}
""",
                "E0712",
            ),
            (
                "r3_2_block_expr_as_mut_slice_escape",
                """fn bad() -> []mut i64 {
    return ({
        let mut arr: [i64; 2] = [1, 2]
        arr
    }).as_mut_slice()
}
""",
                "E0712",
            ),
            (
                "r3_2_match_expr_subslice_borrow_root",
                """fn bad(x: []mut i64, y: []mut i64, flag: bool) {
    let r = (match flag { true => x, false => y })[0..2]
    y[0] = 9
    r[0] = 1
}
""",
                "E0712",
            ),
            # R3-3: Trait method calls set HIR_EFLAG_BORROW_LOAN (static, generic, dyn)
            (
                "r3_3_generic_trait_method_borrow_invalidated",
                """trait BufView {
    fn view_mut(mut self) -> []mut i64
    fn mutate(mut self)
}
fn bad[T: BufView](mut x: T) {
    let s = x.view_mut()
    x.mutate()
    s[0] = 1
}
""",
                "E0712",
            ),
            (
                "r3_3_dyn_trait_method_borrow_invalidated",
                """trait BufView {
    fn view_mut(mut self) -> []mut i64
    fn mutate(mut self)
}
fn bad(mut x: dyn BufView) {
    let s = x.view_mut()
    x.mutate()
    s[0] = 1
}
""",
                "E0712",
            ),
            (
                "r3_3_static_trait_call_borrow_invalidated",
                """trait Picker {
    fn pick(a: []mut i64, b: []mut i64) -> []mut i64
}
fn bad[T: Picker](x: []mut i64, y: []mut i64) {
    let r = T.pick(x, y)
    y[0] = 9
    r[0] = 1
}
""",
                "E0712",
            ),
            # R3-4: HIR_PAT_STRUCT in collect_pat_locals_b
            (
                "r3_4_struct_pattern_destructure_invalidated",
                """import std.collections.{Vec}
struct Wrap { data: []mut i64 }
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    let w = Wrap { data: v.as_mut_slice() }
    let Wrap { data: d } = w
    v.push(2)
    d[0] = 9
}
""",
                "E0712",
            ),
            (
                "r3_4_match_struct_pattern_invalidated",
                """struct Wrap { data: []mut i64 }
fn main() {
    let s: []mut i64 = [1, 2, 3]
    let w = Wrap { data: s }
    match w {
        Wrap { data: d } => {
            s[0] = 9
            d[0] = 1
        }
    }
}
""",
                "E0712",
            ),
            # R3-5: HIR_TY_ENUM in slice-containment helpers
            (
                "r3_5_enum_with_mut_slice_by_value_invalidates",
                """enum Slot {
    Mut([]mut i64),
    Empty,
}
fn mutate_slot(m: Slot) {
    match m {
        Slot.Mut(s) => { s[0] = 99 }
        Slot.Empty => {}
    }
}
fn view_slot(m: Slot) -> []i64 {
    match m {
        Slot.Mut(s) => { return s.as_slice() }
        Slot.Empty => {
            let empty: []i64 = []
            return empty
        }
    }
}
fn main() {
    let s: []mut i64 = [1, 2, 3]
    let m = Slot.Mut(s)
    let r = view_slot(m)
    mutate_slot(m)
    let _x = r[0]
}
""",
                "E0712",
            ),
            (
                "r3_5_generic_enum_ro_slice_return_loan",
                """enum MaybeView[T] {
    View(T),
    Empty,
}
fn wrap_view(s: []mut i64) -> MaybeView[[]i64] {
    return MaybeView[[]i64].View(s.as_slice())
}
fn main() {
    let s: []mut i64 = [1, 2, 3]
    let mv = wrap_view(s)
    s[0] = 9
    match mv {
        MaybeView.View(r) => { let _x = r[0] }
        MaybeView.Empty => {}
    }
}
""",
                "E0712",
            ),
            # R3-6: Instance methods on []mut T-bearing structs and traits returning []T
            (
                "r3_6_mut_slice_struct_method_returning_ro_slice",
                """struct Wrap { data: []mut i64 }
impl Wrap {
    fn view(self) -> []i64 {
        return self.data.as_slice()
    }
}
fn main() {
    let s: []mut i64 = [1, 2, 3]
    let mut w = Wrap { data: s }
    let r = w.view()
    w.data[0] = 9
    let _x = r[0]
}
""",
                "E0712",
            ),
            (
                "r3_6_trait_method_returning_ro_slice_invalidated",
                """trait ReadWrite {
    fn view(self) -> []i64
    fn mutate(mut self)
}
fn bad[T: ReadWrite](mut x: T) {
    let r = x.view()
    x.mutate()
    let _v = r[0]
}
""",
                "E0712",
            ),
            # R4-1: Non-builtin as_slice/as_mut_slice methods must not be unwrapped as zero-offset views
            (
                "r4_1_non_builtin_as_mut_slice_no_unwrap",
                """struct OffsetView { buf: []mut i64 }
impl OffsetView {
    fn as_mut_slice(self) -> []mut i64 {
        return self.buf[0..4]
    }
    fn as_slice(self) -> []i64 {
        return self.buf[1..4].as_slice()
    }
}
fn mix(a: []mut i64, b: []i64) { a[0] = b[0] }
fn main() {
    let s: []mut i64 = [1, 2, 3, 4]
    let v = OffsetView { buf: s }
    mix(v.as_mut_slice()[0..2], v.as_slice()[2..3])
}
""",
                "E0712",
            ),
            # R4-2: HIR_EFLAG_BORROW_LOAN call returning []mut T from non-mut-self opaque trait receiver
            (
                "r4_2_opaque_trait_non_mut_self_view_mut_invalidates_view",
                """trait DualView {
    fn view(self) -> []i64
    fn view_mut(self) -> []mut i64
}
fn bad[T: DualView](x: T) {
    let r = x.view()
    let m = x.view_mut()
    m[0] = 9
    let _v = r[0]
}
""",
                "E0712",
            ),
            # R4-3: Static trait calls taking HIR_TY_PARAM
            (
                "r4_3_static_trait_call_param_ro_then_rw",
                """trait StaticView {
    fn ro(x: Self) -> []i64
    fn rw(x: Self) -> []mut i64
}
fn bad[T: StaticView](x: T) {
    let r = T.ro(x)
    let m = T.rw(x)
    m[0] = 9
    let _v = r[0]
}
""",
                "E0712",
            ),
            (
                "r4_3_static_trait_call_param_alias_pair",
                """trait StaticMut {
    fn rw(x: Self) -> []mut i64
}
fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn bad[T: StaticMut](x: T) {
    pair(T.rw(x), T.rw(x))
}
""",
                "E0712",
            ),
            # R4-4: Instance method borrowing non-self []mut T arg and returning []T
            (
                "r4_4_instance_method_borrowing_non_self_arg_ro_slice",
                """struct Projector { scale: i64 }
impl Projector {
    fn view(self, s: []mut i64) -> []i64 {
        return s.as_slice()
    }
}
fn main() {
    let p = Projector { scale: 1 }
    let s: []mut i64 = [1, 2, 3]
    let r = p.view(s)
    s[0] = 9
    let _x = r[0]
}
""",
                "E0712",
            ),
            # R4-5: Non-subslice HIR_EXPR_INDEX on arrays/slices of []mut T
            (
                "r4_5_non_subslice_index_call_aliasing",
                """fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn main() {
    let s: []mut i64 = [1, 2, 3]
    pair([s][0], s)
}
""",
                "E0712",
            ),
            (
                "r4_5_non_subslice_index_borrow_roots",
                """fn main() {
    let s: []mut i64 = [1, 2, 3]
    let arr: [[]mut i64; 1] = [s]
    let r = arr[0].as_slice()
    s[0] = 9
    let _x = r[0]
}
""",
                "E0712",
            ),
            (
                "r4_5_non_subslice_index_loan_owners",
                """fn main() {
    let s: []mut i64 = [1, 2, 3]
    let arr: [[]mut i64; 1] = [s]
    let m = arr[0]
    s[0] = 9
    let _x = m[0]
}
""",
                "E0712",
            ),
        ]
        for name, src, expected_err in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as work:
                p = Path(work) / f"{name}.kova"
                p.write_text(src)
                res = self.run_kova("check", str(p), cwd=work)
                self.assertNotEqual(res.returncode, 0, f"{name} unexpectedly succeeded:\n{res.stdout}\n{res.stderr}")
                self.assertIn(expected_err, res.stdout + res.stderr)

    def test_r1_positive_regressions(self):
        cases = [
            (
                "disjoint_symbolic_and_const_subslice_calls",
                """fn pair(a: []mut i64, b: []mut i64) {
    if a.len() > 0 && b.len() > 0 { a[0] = b[0] }
}
fn ok(s: []mut i64, mid: i64, n: i64) {
    pair(s[0..mid], s[mid..n])
    pair(s[..mid], s[mid..])
    pair(s[0..2], s[2..4])
    pair(s[2..2], s[0..4])
}
""",
            ),
            (
                "copy_from_slice_valid_slice_and_mut_slice",
                """fn main() {
    let dst: []mut i64 = [0, 0]
    let ro: []i64 = [1, 2]
    let rw: []mut i64 = [3, 4]
    dst.copy_from_slice(ro)
    dst.copy_from_slice(rw)
}
""",
            ),
            (
                "borrowed_return_non_overlapping_nll",
                """fn pick(a: []mut i64, b: []mut i64) -> []mut i64 { return b }
fn main() {
    let x: []mut i64 = [1, 2]
    let y: []mut i64 = [3, 4]
    let r = pick(x, y)
    r[0] = 7
    y[0] = 8
}
""",
            ),
            (
                "chunks_mut_scoped_then_vec_push",
                """import std.collections.{Vec}
import std.core.{chunks_mut}
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    {
        let mut it = chunks_mut(v.as_mut_slice(), 1)
        let _ = it.next()
    }
    v.push(2)
}
""",
            ),
            (
                "return_param_tuple_and_struct",
                """struct Pair { a: []mut i64, b: []mut i64 }
fn ok_tup(p: []mut i64) -> ([]mut i64, []mut i64) {
    return (p.subslice_mut(0, 1), p.subslice_mut(1, 2))
}
fn ok_struct(p: []mut i64, q: []mut i64) -> Pair {
    return Pair { a: p.subslice_mut(0, 1), b: q.subslice_mut(0, 1) }
}
""",
            ),
            (
                "struct_field_disjoint_subslice_and_distinct_fields",
                """struct Two { a: []mut i64, b: []mut i64 }
fn pair(x: []mut i64, y: []mut i64) { x[0] = y[0] }
fn ok(t: Two) {
    pair(t.a.subslice_mut(0, 2), t.a.subslice_mut(2, 4))
    pair(t.a.subslice_mut(0, 2), t.b.subslice_mut(0, 2))
}
""",
            ),
            (
                "readonly_slice_param_and_builtin_len_while_borrowed",
                """fn read_len(s: []i64) -> i64 { return s.len() }
fn main() {
    let s: []mut i64 = [1, 2, 3]
    let r = s.as_slice()
    let a = s.len()
    let b = read_len(s)
    let _c = r[0] + a + b
}
""",
            ),
            (
                "r2_positive_nested_subslice_equal_start_disjoint",
                """fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn ok(s: []mut i64, off: i64) {
    pair(s[1..5][0..2], s[1..5][2..4])
    pair(s[off..][0..2], s[off..][2..4])
}
""",
            ),
            (
                "r2_positive_if_let_and_match_nll_then_push",
                """import std.collections.{Vec}
import std.core.{chunks_mut}
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    let mut it = chunks_mut(v.as_mut_slice(), 1)
    if let Some(c) = it.next() {
        c[0] = 7
    }
    v.push(2)
}
""",
            ),
            (
                "r2_positive_control_flow_disjoint_args",
                """fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn ok(s: []mut i64, c: bool) {
    pair(if c { s[0..2] } else { s[0..1] }, s[2..4])
}
""",
            ),
            (
                "r3_positive_zero_offset_view_disjoint_subslice",
                """fn pair(a: []mut i64, b: []mut i64) { a[0] = b[0] }
fn ok() {
    let mut arr: [i64; 4] = [1, 2, 3, 4]
    pair(arr.as_mut_slice()[0..2], arr.as_mut_slice()[2..4])
}
""",
            ),
        ]
        for name, src in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as work:
                p = Path(work) / f"{name}.kova"
                p.write_text(src)
                res = self.run_kova("check", str(p), cwd=work)
                self.assertEqual(res.returncode, 0, f"{name} unexpectedly failed:\n{res.stdout}\n{res.stderr}")

    def test_llvm_noalias_and_autovectorization(self):
        src = """import std.core.{MutSlice}

pub fn vec_add(dst: MutSlice[f64], a: MutSlice[f64], b: MutSlice[f64]) {
    let n = dst.len()
    if n > a.len() || n > b.len() { return }
    for i in 0..n {
        dst[i] = a[i] + b[i]
    }
}

fn main() -> i64 {
    let a: []mut f64 = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0]
    let b: []mut f64 = [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0]
    let dst: []mut f64 = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    vec_add(dst, a, b)
    if dst[0] > 0.0 { return 0 }
    return 1
}
"""
        with tempfile.TemporaryDirectory() as work:
            p = Path(work) / "vec_add.kova"
            out = Path(work) / "vec_add"
            p.write_text(src)
            res = self.run_kova("check", "--emit-llvm", "-O3", str(p), cwd=work)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            ir = res.stdout
            m = re.search(r"define[^\n]*@kova_fn_vec_add\(([^\n]*)\)[^\n]*\{", ir)
            self.assertIsNotNone(m, f"vec_add IR signature not found:\n{ir[:2000]}")
            sig = m.group(1)
            self.assertGreaterEqual(
                sig.count("noalias"),
                3,
                f"Expected 3 noalias pointer params on vec_add, got: {sig}",
            )
            # Extract vec_add body and verify vectorization occurred without runtime alias memcheck
            body_start = m.start()
            next_def = ir.find("\ndefine ", body_start + 1)
            vec_add_ir = ir[body_start : next_def if next_def != -1 else len(ir)]
            self.assertIn("vector.body", vec_add_ir, f"Expected loop auto-vectorization in vec_add:\n{vec_add_ir}")
            self.assertNotIn("memcheck", vec_add_ir, f"Unexpected runtime alias memcheck in vec_add:\n{vec_add_ir}")


if __name__ == "__main__":
    unittest.main()
