"""CLI conformance & acceptance tests for KOV-1822:
NonCopy slice & Vec in-place views (`view_at` / `view_mut_at`) and non-escape / no-suspend enforcement.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
CONFORMANCE_TEST = ROOT / "tests/conformance/noncopy_slice_views_test.kova"
BENCH_SOURCE = ROOT / "tests/conformance/noncopy_slice_views_bench.kova"


def resolve_kova() -> str:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin and Path(env_bin).exists():
        return str(Path(env_bin).resolve())
    found = shutil.which("kova")
    if found:
        return found
    exe_name = "kova.exe" if os.name == "nt" else "kova"
    fallback = ROOT / "build" / exe_name
    if fallback.exists():
        return str(fallback)
    raise AssertionError(f"kova compiler binary not found (set KOVA_BIN or build/{exe_name})")


BUCKET_HEADER = """\
import std.collections.{Vec}
import std.core.{view_at as core_view_at, view_mut_at as core_view_mut_at}
import std.core.slice.{view_at, view_mut_at}
import std.time.{Duration}

@unique
struct Bucket {
    pub id: i64,
    pub total: i64,
    pub items: Vec[i64],
}

fn make_bucket(id: i64) -> Bucket {
    let mut items = Vec[i64].new()
    items.push(42)
    return Bucket { id: id, total: id * 10, items: move items }
}
"""

NEGATIVE_CASES: list[tuple[str, str, set[str]]] = [
    # 1. Returning / escaping short-borrowed views (direct, tail, field move, tuple/struct, closure, outer var)
    (
        "escape_vec_view_at_return_elem",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let _ = v.view_at(0, |elem| elem)
}
""",
        {"E0713"},
    ),
    (
        "escape_vec_view_mut_at_move_field",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let _ = v.view_mut_at(0, |mut elem| { return move elem.items })
}
""",
        {"E0713"},
    ),
    (
        "escape_view_at_tuple_noncopy",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let _ = view_at(v.as_slice(), 0, |elem| (elem, 1))
}
""",
        {"E0713"},
    ),
    (
        "escape_view_at_struct_noncopy",
        BUCKET_HEADER
        + """
struct Wrapper { pub b: Bucket }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let _ = core_view_at(v.as_slice(), 0, |elem| Wrapper { b: elem })
}
""",
        {"E0713"},
    ),
    (
        "escape_view_at_tuple_slice",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let Some(pair) = view_at(v.as_slice(), 0, |elem| (elem.items.as_slice(), elem.id)) else { return }
    v.clear()
    let _ = pair.0[0]
}
""",
        {"E0712"},
    ),
    (
        "escape_view_mut_at_struct_mut_slice",
        BUCKET_HEADER
        + """
struct MutBox { pub s: []mut i64 }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let Some(w) = core_view_mut_at(v.as_mut_slice(), 0, |mut elem| MutBox { s: elem.items.as_mut_slice() }) else { return }
    v.clear()
    w.s[0] = 99
}
""",
        {"E0712"},
    ),
    (
        "escape_view_at_field_borrow_ref",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let Some(r) = view_at(v.as_slice(), 0, |elem| field(Bucket.id).borrow(elem)) else { return }
    v.clear()
    let _ = *r
}
""",
        {"E0712"},
    ),
    (
        "escape_vec_view_at_named_leak_slice_after_clear",
        BUCKET_HEADER
        + """
fn leak_slice(elem: Bucket) -> []i64 { return elem.items.as_slice() }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let Some(s) = v.view_at(0, leak_slice) else { return }
    v.clear()
    let _ = s[0]
}
""",
        {"E0712"},
    ),
    (
        "escape_vec_view_at_named_leak_box_after_clear",
        BUCKET_HEADER
        + """
struct ViewBox { pub s: []i64 }
fn leak_box(elem: Bucket) -> ViewBox { return ViewBox { s: elem.items.as_slice() } }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let Some(w) = v.view_at(0, leak_box) else { return }
    v.clear()
    let _ = w.s[0]
}
""",
        {"E0712"},
    ),
    (
        "escape_vec_view_at_named_leak_return_local",
        BUCKET_HEADER
        + """
fn leak_slice(elem: Bucket) -> []i64 { return elem.items.as_slice() }
fn bad() -> Option[[]i64] {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    return v.view_at(0, leak_slice)
}
fn main() { let _ = bad() }
""",
        {"E0712"},
    ),
    (
        "escape_view_at_closure_capturing_elem",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let Some(f) = v.view_at(0, |elem| { || -> i64 { elem.items.len() } }) else { return }
    v.clear()
    let _ = f()
}
""",
        {"E0933", "E0713"},
    ),
    (
        "escape_view_mut_at_move_closure_capturing_mut_slice",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let Some(mut f) = v.view_mut_at(0, |mut elem| {
        let s = elem.items.as_mut_slice()
        move || -> void { s[0] = 99 }
    }) else { return }
    v.clear()
    f()
}
""",
        {"E0933", "E0712"},
    ),
    (
        "escape_closure_assign_to_outer_mut_var",
        BUCKET_HEADER
        + """
fn run_mut[T](v: []T, mut cb: mut fn(T) -> void) { cb(v[0]) }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let mut escaped: Option[[]i64] = None
    run_mut(v.as_slice(), mut |elem| {
        escaped = Some(elem.items.as_slice())
    })
    v.clear()
    if let Some(s) = escaped { let _ = s[0] }
}
""",
        {"E0712"},
    ),
    (
        "escape_closure_push_to_outer_vec",
        BUCKET_HEADER
        + """
fn run_mut[T](v: []T, mut cb: mut fn(T) -> void) { cb(v[0]) }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let mut out = Vec[[]i64].new()
    run_mut(v.as_slice(), mut |elem| {
        out.push(elem.items.as_slice())
    })
    v.clear()
    let _ = out.index_get(0)[0]
}
""",
        {"E0712"},
    ),
    (
        "escape_alias_outer_mut_slice_view_at",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let dummy: [1]i64 = [0]
    let mut slots: [1][]i64 = [dummy[0..1]]
    let ms = slots.as_mut_slice()
    let _ = v.view_at(0, |elem| {
        let alias = ms
        alias[0] = elem.items.as_slice()
        return 0
    })
    v.clear()
    let _ = slots[0][0]
}
""",
        {"E0712"},
    ),
    (
        "escape_alias_outer_mut_slice_view_mut_at",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let mut dummy: [1]i64 = [0]
    let mut slots: [1][]mut i64 = [dummy.as_mut_slice()]
    let ms = slots.as_mut_slice()
    let _ = v.view_mut_at(0, |mut elem| {
        let alias = ms
        alias[0] = elem.items.as_mut_slice()
        return 0
    })
    v.clear()
    slots[0][0] = 99
}
""",
        {"E0712"},
    ),
    (
        "escape_non_move_setter_helper_view_at",
        BUCKET_HEADER
        + """
fn put_at(dst: []mut []i64, s: []i64) { dst[0] = s }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let dummy: [1]i64 = [0]
    let mut slots: [1][]i64 = [dummy[0..1]]
    let ms = slots.as_mut_slice()
    let _ = v.view_at(0, |elem| {
        put_at(ms, elem.items.as_slice())
        return 0
    })
    v.clear()
    let _ = slots[0][0]
}
""",
        {"E0712"},
    ),
    (
        "escape_non_move_mut_param_stash_closure",
        BUCKET_HEADER
        + """
fn run_mut[T](v: []T, mut cb: mut fn(T) -> void) { cb(v[0]) }
fn stash(mut dst: Option[[]i64], s: []i64) { dst = Some(s) }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let mut escaped: Option[[]i64] = None
    run_mut(v.as_slice(), mut |elem| {
        stash(mut escaped, elem.items.as_slice())
    })
    v.clear()
    if let Some(s) = escaped { let _ = s[0] }
}
""",
        {"E0712"},
    ),
    (
        "escape_move_closure_capturing_outer_mut_slice",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let dummy: [1]i64 = [0]
    let mut slots: [1][]i64 = [dummy[0..1]]
    let ms = slots.as_mut_slice()
    let _ = v.view_at(0, move mut |elem| {
        ms[0] = elem.items.as_slice()
        return 0
    })
    v.clear()
    let _ = slots[0][0]
}
""",
        {"E0712"},
    ),
    (
        "escape_nested_closure_depth_flattening",
        BUCKET_HEADER
        + """
fn run_mut[T](v: []T, mut cb: mut fn(T) -> void) { cb(v[0]) }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let mut escaped: Option[[]i64] = None
    run_mut(v.as_slice(), mut |elem| {
        let mut inner = mut || {
            escaped = Some(elem.items.as_slice())
        }
        inner()
    })
    v.clear()
    if let Some(s) = escaped { let _ = s[0] }
}
""",
        {"E0712"},
    ),
    (
        "escape_nested_closure_transitive_capture",
        BUCKET_HEADER
        + """
fn run_mut[T](v: []T, mut cb: mut fn(T) -> void) { cb(v[0]) }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let mut escaped: Option[fn() -> i64] = None
    run_mut(v.as_slice(), mut |elem| {
        let inner = || -> i64 { elem.items.len() }
        let outer = move || -> i64 { inner() }
        escaped = Some(outer)
    })
    v.clear()
    if let Some(f) = escaped { let _ = f() }
}
""",
        {"E0933", "E0713", "E0712"},
    ),
    (
        "escape_struct_slot_mut_slice_helper",
        BUCKET_HEADER
        + """
struct Slot { pub ms: []mut []i64 }
fn put_slot(w: Slot, s: []i64) { w.ms[0] = s }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let dummy: [1]i64 = [0]
    let mut slots: [1][]i64 = [dummy[0..1]]
    let w = Slot { ms: slots.as_mut_slice() }
    let _ = v.view_at(0, |elem| {
        put_slot(w, elem.items.as_slice())
        return 0
    })
    v.clear()
    let _ = slots[0][0]
}
""",
        {"E0712"},
    ),
    (
        "escape_subslice_mut_assign_view_at",
        BUCKET_HEADER
        + """
import std.core.mut_slice.{subslice_mut}
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let dummy: [1]i64 = [0]
    let mut slots: [1][]i64 = [dummy[0..1]]
    let ms = slots.as_mut_slice()
    let _ = v.view_at(0, |elem| {
        subslice_mut(ms, 0, 1)[0] = elem.items.as_slice()
        return 0
    })
    v.clear()
    let _ = slots[0][0]
}
""",
        {"E0712"},
    ),
    (
        "escape_subslice_mut_helper_view_at",
        BUCKET_HEADER
        + """
import std.core.mut_slice.{subslice_mut}
fn put_at(dst: []mut []i64, s: []i64) { dst[0] = s }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let dummy: [1]i64 = [0]
    let mut slots: [1][]i64 = [dummy[0..1]]
    let ms = slots.as_mut_slice()
    let _ = v.view_at(0, |elem| {
        put_at(subslice_mut(ms, 0, 1), elem.items.as_slice())
        return 0
    })
    v.clear()
    let _ = slots[0][0]
}
""",
        {"E0712"},
    ),
    (
        "escape_block_wrapped_mut_slice_assign_view_at",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let dummy: [1]i64 = [0]
    let mut slots: [1][]i64 = [dummy[0..1]]
    let ms = slots.as_mut_slice()
    let _ = v.view_at(0, |elem| {
        ({ let alias = ms; alias })[0] = elem.items.as_slice()
        return 0
    })
    v.clear()
    let _ = slots[0][0]
}
""",
        {"E0712"},
    ),
    (
        "escape_if_wrapped_mut_slice_helper_view_at",
        BUCKET_HEADER
        + """
fn put_at(dst: []mut []i64, s: []i64) { dst[0] = s }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let dummy: [1]i64 = [0]
    let mut slots: [1][]i64 = [dummy[0..1]]
    let ms = slots.as_mut_slice()
    let _ = v.view_at(0, |elem| {
        put_at(if true { ms } else { ms }, elem.items.as_slice())
        return 0
    })
    v.clear()
    let _ = slots[0][0]
}
""",
        {"E0712"},
    ),
    (
        "escape_inline_struct_lit_mut_slice_helper_view_at",
        BUCKET_HEADER
        + """
struct Slot { pub ms: []mut []i64 }
fn put_slot(w: Slot, s: []i64) { w.ms[0] = s }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let dummy: [1]i64 = [0]
    let mut slots: [1][]i64 = [dummy[0..1]]
    let ms = slots.as_mut_slice()
    let _ = v.view_at(0, |elem| {
        put_slot(Slot { ms: ms }, elem.items.as_slice())
        return 0
    })
    v.clear()
    let _ = slots[0][0]
}
""",
        {"E0712"},
    ),
    (
        "escape_inline_tuple_and_some_mut_slice_helper_view_at",
        BUCKET_HEADER
        + """
fn put_opt(dst: Option[[]mut []i64], s: []i64) {
    if let Some(m) = dst { m[0] = s }
}
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let dummy: [1]i64 = [0]
    let mut slots: [1][]i64 = [dummy[0..1]]
    let ms = slots.as_mut_slice()
    let _ = v.view_at(0, |elem| {
        put_opt(Some(ms), elem.items.as_slice())
        return 0
    })
    v.clear()
    let _ = slots[0][0]
}
""",
        {"E0712"},
    ),
    (
        "escape_inline_tuple_mut_slice_helper_view_at",
        BUCKET_HEADER
        + """
fn put_tup(dst: ([]mut []i64, i64), s: []i64) { dst.0[0] = s }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let dummy: [1]i64 = [0]
    let mut slots: [1][]i64 = [dummy[0..1]]
    let ms = slots.as_mut_slice()
    let _ = v.view_at(0, |elem| {
        put_tup((ms, 0), elem.items.as_slice())
        return 0
    })
    v.clear()
    let _ = slots[0][0]
}
""",
        {"E0712"},
    ),
    (
        "escape_return_vec_of_mut_slice_from_view_mut_at",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let Some(vs) = v.view_mut_at(0, |mut elem| {
        let mut r = Vec[[]mut i64].new()
        r.push(elem.items.as_mut_slice())
        return move r
    }) else { return }
    v.clear()
    vs.index_get(0)[0] = 99
}
""",
        {"E0712"},
    ),
    (
        "escape_return_vec_of_mut_slice_from_view_mut_at_across_sleep",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let Some(vs) = v.view_mut_at(0, |mut elem| {
        let mut r = Vec[[]mut i64].new()
        r.push(elem.items.as_mut_slice())
        return move r
    }) else { return }
    sleep(Duration.from_ms(1))
    vs.index_get(0)[0] = 99
}
""",
        {"E0952", "E0712"},
    ),
    (
        "escape_return_local_vec_of_ro_slice",
        BUCKET_HEADER
        + """
fn bad_local_vec() -> Vec[[]i64] {
    let arr: [2]i64 = [1, 2]
    let mut r = Vec[[]i64].new()
    r.push(arr[0..2])
    return move r
}
fn main() { let _ = bad_local_vec() }
""",
        {"E0712"},
    ),
    (
        "escape_closure_local_vec_to_outer_option",
        BUCKET_HEADER
        + """
fn run_mut[T](v: []T, mut cb: mut fn(T) -> void) { cb(v[0]) }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let mut escaped: Option[Vec[[]i64]] = None
    run_mut(v.as_slice(), mut |elem| {
        let mut r = Vec[[]i64].new()
        r.push(elem.items.as_slice())
        escaped = Some(move r)
    })
    v.clear()
    if let Some(vs) = escaped { let _ = vs.index_get(0)[0] }
}
""",
        {"E0712"},
    ),
    (
        "escape_return_vec_of_ro_slice_from_view_at_return_local",
        BUCKET_HEADER
        + """
fn bad() -> Option[Vec[[]i64]] {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    return v.view_at(0, |elem| {
        let mut r = Vec[[]i64].new()
        r.push(elem.items.as_slice())
        return move r
    })
}
fn main() { let _ = bad() }
""",
        {"E0712"},
    ),
    (
        "escape_return_rebound_vec_of_ro_slice",
        BUCKET_HEADER
        + """
fn bad_rebound_vec() -> Vec[[]i64] {
    let arr: [2]i64 = [1, 2]
    let mut r = Vec[[]i64].new()
    r.push(arr[0..2])
    let r2 = move r
    return move r2
}
fn main() { let _ = bad_rebound_vec() }
""",
        {"E0712"},
    ),
    (
        "escape_return_rebound_vec_from_view_at",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let Some(vs) = v.view_at(0, |elem| {
        let mut r = Vec[[]i64].new()
        r.push(elem.items.as_slice())
        let r2 = move r
        return move r2
    }) else { return }
    v.clear()
    let _ = vs.index_get(0)[0]
}
""",
        {"E0712"},
    ),
    (
        "escape_return_option_wrapped_vec_of_ro_slice",
        BUCKET_HEADER
        + """
fn bad_opt_vec() -> Option[Vec[[]i64]] {
    let arr: [2]i64 = [1, 2]
    let mut r = Vec[[]i64].new()
    r.push(arr[0..2])
    let w = Some(move r)
    return move w
}
fn main() { let _ = bad_opt_vec() }
""",
        {"E0712"},
    ),
    (
        "escape_return_tuple_wrapped_vec_of_ro_slice",
        BUCKET_HEADER
        + """
fn bad_tuple_vec() -> (Vec[[]i64], i64) {
    let arr: [2]i64 = [1, 2]
    let mut r = Vec[[]i64].new()
    r.push(arr[0..2])
    let t = (move r, 1)
    return move t
}
fn main() { let _ = bad_tuple_vec() }
""",
        {"E0712"},
    ),
    (
        "escape_return_struct_wrapped_vec_of_ro_slice",
        BUCKET_HEADER
        + """
@unique
struct BoxV { pub v: Vec[[]i64] }
fn bad_struct_vec() -> BoxV {
    let arr: [2]i64 = [1, 2]
    let mut r = Vec[[]i64].new()
    r.push(arr[0..2])
    let b = BoxV { v: move r }
    return move b
}
fn main() { let _ = bad_struct_vec() }
""",
        {"E0712"},
    ),
    (
        "escape_return_assigned_vec_of_ro_slice",
        BUCKET_HEADER
        + """
fn bad_assign_vec() -> Vec[[]i64] {
    let arr: [2]i64 = [1, 2]
    let mut r = Vec[[]i64].new()
    r.push(arr[0..2])
    let mut r2 = Vec[[]i64].new()
    r2 = move r
    return move r2
}
fn main() { let _ = bad_assign_vec() }
""",
        {"E0712"},
    ),
    (
        "escape_return_field_assigned_vec_of_ro_slice",
        BUCKET_HEADER
        + """
@unique
struct HolderV { pub v: Vec[[]i64] }
fn bad_field_assign_vec() -> HolderV {
    let arr: [2]i64 = [1, 2]
    let mut r = Vec[[]i64].new()
    r.push(arr[0..2])
    let mut h = HolderV { v: Vec[[]i64].new() }
    h.v = move r
    return move h
}
fn main() { let _ = bad_field_assign_vec() }
""",
        {"E0712"},
    ),
    (
        "escape_return_if_let_unwrapped_vec_of_ro_slice",
        BUCKET_HEADER
        + """
fn bad_if_let_vec() -> Vec[[]i64] {
    let arr: [2]i64 = [1, 2]
    let mut r = Vec[[]i64].new()
    r.push(arr[0..2])
    if let Some(inner) = Some(move r) {
        return move inner
    }
    return Vec[[]i64].new()
}
fn main() { let _ = bad_if_let_vec() }
""",
        {"E0712"},
    ),
    (
        "escape_return_outer_vec_mutated_in_closure",
        BUCKET_HEADER
        + """
fn call_mut(mut f: mut fn() -> void) { f() }
fn bad_closure_push_outer() -> Vec[[]i64] {
    let arr: [2]i64 = [1, 2]
    let mut out = Vec[[]i64].new()
    call_mut(mut || { out.push(arr[0..2]) })
    return move out
}
fn main() { let _ = bad_closure_push_outer() }
""",
        {"E0712"},
    ),
    (
        "uaf_vec_of_ro_slice_as_slice_after_clear",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    let mut r = Vec[[]i64].new()
    r.push(v.as_slice())
    let rs = r.as_slice()
    v.clear()
    let _ = rs[0][0]
}
""",
        {"E0712"},
    ),
    (
        "uaf_vec_of_ro_slice_indexed_elem_after_clear",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    let mut r = Vec[[]i64].new()
    r.push(v.as_slice())
    let s = r.as_slice()[0]
    v.clear()
    let _ = s[0]
}
""",
        {"E0712"},
    ),
    (
        "uaf_vec_of_mut_slice_as_mut_slice_after_clear",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    let mut r = Vec[[]mut i64].new()
    r.push(v.as_mut_slice())
    let rs = r.as_mut_slice()
    v.clear()
    rs[0][0] = 99
}
""",
        {"E0712"},
    ),
    # 2. Holding illegal mutable/short view across a suspend point
    (
        "suspend_select_inside_view_mut_at",
        BUCKET_HEADER
        + """
fn wait_tick() -> i64 { return select { tick_ns(0) => 1 } }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let _ = view_mut_at(v.as_mut_slice(), 0, |mut elem| {
        let d = wait_tick()
        elem.total += d
        return elem.total
    })
}
""",
        {"E0971"},
    ),
    (
        "suspend_sleep_inside_vec_view_mut_at",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let _ = v.view_mut_at(0, |mut elem| {
        sleep(Duration.from_ms(1))
        elem.total += 1
        return elem.total
    })
}
""",
        {"E0971"},
    ),
    (
        "suspend_channel_recv_inside_core_view_mut_at",
        BUCKET_HEADER
        + """
import std.sync.{Channel}
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let ch = Channel[i64].create(1)
    defer ch.destroy()
    let _ = core_view_mut_at(v.as_mut_slice(), 0, |mut elem| {
        let d = ch.recv() catch { 0 }
        elem.total += d
        return elem.total
    })
}
""",
        {"E0971"},
    ),
    (
        "suspend_named_fn_passed_to_view_mut_at",
        BUCKET_HEADER
        + """
fn suspending_visit(mut elem: Bucket) -> i64 {
    sleep(Duration.from_ms(1))
    elem.total += 1
    return elem.total
}
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let _ = view_mut_at(v.as_mut_slice(), 0, suspending_visit)
}
""",
        {"E0971"},
    ),
    (
        "suspend_select_inside_view_at",
        BUCKET_HEADER
        + """
fn wait_tick() -> i64 { return select { tick_ns(0) => 1 } }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let _ = v.view_at(0, |elem| elem.total + wait_tick())
}
""",
        {"E0971"},
    ),
    (
        "hold_mut_slice_view_across_suspend_then_view_mut_at",
        BUCKET_HEADER
        + """
fn wait_tick() -> i64 { return select { tick_ns(0) => 1 } }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let s = v.as_mut_slice()
    let _ = wait_tick()
    let _ = view_mut_at(s, 0, |mut elem| { elem.total += 1; return elem.total })
}
""",
        {"E0952"},
    ),
    (
        "hold_mut_slice_view_across_sleep_then_mutate",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let s = v.as_mut_slice()
    sleep(Duration.from_ms(1))
    s[0].total += 1
}
""",
        {"E0952"},
    ),
    (
        "suspend_hold_noncopy_mut_slice_param_across_sleep",
        BUCKET_HEADER
        + """
fn hold_param(s: []mut Bucket) {
    sleep(Duration.from_ms(1))
    s[0].total += 1
}
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    hold_param(v.as_mut_slice())
}
""",
        {"E0952"},
    ),
    (
        "suspend_hold_noncopy_mut_slice_struct_param_across_sleep",
        BUCKET_HEADER
        + """
struct MutBox { pub s: []mut Bucket }
fn hold_box(w: MutBox) {
    sleep(Duration.from_ms(1))
    w.s[0].total += 1
}
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    hold_box(MutBox { s: v.as_mut_slice() })
}
""",
        {"E0952"},
    ),
    (
        "suspend_dyn_trait_method_with_live_mut_slice",
        BUCKET_HEADER
        + """
trait Sleeper { fn wait(self) -> void }
struct RealSleeper {}
impl Sleeper for RealSleeper {
    fn wait(self) -> void { sleep(Duration.from_ms(1)) }
}
fn do_dyn(sl: dyn Sleeper, mut v: Vec[Bucket]) {
    let s = v.as_mut_slice()
    sl.wait()
    s[0].total += 1
}
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let rs = RealSleeper {}
    do_dyn(rs, mut v)
}
""",
        {"E0952"},
    ),
    (
        "suspend_opaque_fn_param_with_live_mut_slice",
        BUCKET_HEADER
        + """
fn do_sleep() { sleep(Duration.from_ms(1)) }
fn call_with_slice(mut v: Vec[Bucket], f: fn() -> void) {
    let s = v.as_mut_slice()
    f()
    s[0].total += 1
}
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    call_with_slice(mut v, do_sleep)
}
""",
        {"E0952"},
    ),
    # 3. Continuing to use a view after container growth / reallocation
    (
        "reallocate_vec_push_inside_view_at",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let _ = v.view_at(0, mut |elem| {
        v.push(make_bucket(2))
        return elem.id
    })
}
""",
        {"E0944"},
    ),
    (
        "reallocate_vec_reserve_inside_view_at",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let _ = view_at(v.as_slice(), 0, mut |elem| {
        v.reserve(64)
        return elem.id
    })
}
""",
        {"E0944"},
    ),
    (
        "reallocate_vec_clear_inside_view_mut_at",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let _ = v.view_mut_at(0, |mut elem| {
        v.clear()
        elem.total += 1
        return elem.total
    })
}
""",
        {"E0944"},
    ),
    (
        "use_ro_slice_view_after_vec_push",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let s = v.as_slice()
    v.push(make_bucket(2))
    let _ = view_at(s, 0, |elem| elem.id)
}
""",
        {"E0712"},
    ),
    (
        "use_mut_slice_view_after_vec_reserve",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let s = v.as_mut_slice()
    v.reserve(64)
    let _ = view_mut_at(s, 0, |mut elem| { elem.total += 1; return elem.total })
}
""",
        {"E0712"},
    ),
    (
        "use_mut_slice_view_after_vec_clear",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let s = v.as_mut_slice()
    v.clear()
    let _ = core_view_mut_at(s, 0, |mut elem| { elem.total += 1; return elem.total })
}
""",
        {"E0712"},
    ),
    # 4. Simultaneous aliasing mutable views / reading while mut-viewed
    (
        "aliasing_nested_vec_view_mut_at",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    v.push(make_bucket(2))
    let _ = v.view_mut_at(0, |mut a| {
        let _ = v.view_mut_at(1, |mut b| { b.total += 1; return b.total })
        a.total += 1
        return a.total
    })
}
""",
        {"E0944"},
    ),
    (
        "aliasing_nested_slice_view_mut_at",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    v.push(make_bucket(2))
    let s = v.as_mut_slice()
    let _ = view_mut_at(s, 0, |mut a| {
        let _ = view_mut_at(s, 1, |mut b| { b.total += 1; return b.total })
        a.total += 1
        return a.total
    })
}
""",
        {"E0944"},
    ),
    (
        "aliasing_read_vec_while_mut_viewed",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let _ = v.view_mut_at(0, |mut a| {
        let x = v.view_at(0, |b| b.total) ?? 0
        a.total += x
        return a.total
    })
}
""",
        {"E0944"},
    ),
    (
        "aliasing_read_slice_while_mut_viewed",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let s = v.as_mut_slice()
    let _ = view_mut_at(s, 0, |mut a| {
        let x = s[0].total
        a.total += x
        return a.total
    })
}
""",
        {"E0944"},
    ),
    (
        "aliasing_mut_view_while_read_viewed",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let s = v.as_mut_slice()
    let _ = view_at(s, 0, |a| {
        let _ = view_mut_at(s, 0, |mut b| { b.total += 1; return b.total })
        return a.total
    })
}
""",
        {"E0944"},
    ),
    (
        "aliasing_two_simultaneous_mut_slices",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    v.push(make_bucket(2))
    let s1 = v.as_mut_slice()
    let s2 = v.as_mut_slice()
    let _ = view_mut_at(s1, 0, |mut a| { a.total += 1; return a.total })
    let _ = view_mut_at(s2, 1, |mut b| { b.total += 1; return b.total })
}
""",
        {"E0712"},
    ),
]

POSITIVE_CHECK_CASES: list[tuple[str, str]] = [
    (
        "outer_slice_assign_in_mut_closure",
        """
fn call_mut(mut cb: mut fn() -> void) { cb() }
fn main() {
    let arr: [2]i64 = [1, 2]
    let outer_s = arr[0..2]
    let mut dst: Option[[]i64] = None
    let mut callback = mut || { dst = Some(outer_s) }
    call_mut(mut callback)
    if let Some(s) = dst { assert_eq(s[0], 1) }
}
""",
    ),
    (
        "outer_vec_slice_push_in_mut_closure",
        """
import std.collections.{Vec}
fn call_mut(mut cb: mut fn() -> void) { cb() }
fn main() {
    let mut backing = Vec[i64].new()
    backing.push(7)
    let outer_s = backing.as_slice()
    let mut out = Vec[[]i64].new()
    let mut callback = mut || { out.push(outer_s) }
    call_mut(mut callback)
    assert_eq(out.index_get(0)[0], 7)
}
""",
    ),
    (
        "outer_param_slice_assign_in_mut_closure",
        """
fn call_mut(mut cb: mut fn() -> void) { cb() }
fn stash_outer(outer_s: []i64) -> i64 {
    let mut dst: Option[[]i64] = None
    let mut callback = mut || { dst = Some(outer_s) }
    call_mut(mut callback)
    return if let Some(s) = dst { s[0] } else { 0 }
}
fn main() {
    let arr: [2]i64 = [9, 8]
    assert_eq(stash_outer(arr[0..2]), 9)
}
""",
    ),
    (
        "no_suspend_fn_param_with_live_mut_slice",
        BUCKET_HEADER
        + """
@no_suspend
fn noop() {}
fn call_sync(mut v: Vec[Bucket], f: @no_suspend fn() -> void) {
    let s = v.as_mut_slice()
    f()
    s[0].total += 1
}
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    call_sync(mut v, noop)
}
""",
    ),
    (
        "no_suspend_dyn_trait_with_live_mut_slice",
        BUCKET_HEADER
        + """
trait SyncRunner { @no_suspend fn run(self) -> void }
struct NoopRunner {}
impl SyncRunner for NoopRunner {
    @no_suspend
    fn run(self) -> void {}
}
fn do_sync_dyn(r: dyn SyncRunner, mut v: Vec[Bucket]) {
    let s = v.as_mut_slice()
    r.run()
    s[0].total += 1
}
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let nr = NoopRunner {}
    do_sync_dyn(nr, mut v)
}
""",
    ),
    (
        "noncopy_mut_slice_param_nll_dead_before_suspend",
        BUCKET_HEADER
        + """
fn hold_param_nll(s: []mut Bucket) {
    s[0].total += 1
    sleep(Duration.from_ms(1))
}
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    hold_param_nll(v.as_mut_slice())
}
""",
    ),
    (
        "local_slot_with_outer_scalar_tag_in_view_at",
        BUCKET_HEADER
        + """
struct TaggedSlot { pub ms: []mut []i64, pub tag: i64 }
fn put_tagged(w: TaggedSlot, s: []i64) { w.ms[0] = s }
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let outer_tag: i64 = 7
    let dummy: [1]i64 = [0]
    let _ = v.view_at(0, |elem| {
        let mut local_slots: [1][]i64 = [dummy[0..1]]
        put_tagged(TaggedSlot { ms: local_slots.as_mut_slice(), tag: outer_tag }, elem.items.as_slice())
        return local_slots[0][0] + outer_tag
    })
}
""",
    ),
    (
        "local_opt_initialized_with_outer_slice_rebound_in_view_at",
        BUCKET_HEADER
        + """
fn main() {
    let mut v = Vec[Bucket].new()
    v.push(make_bucket(1))
    let outer_arr: [1]i64 = [5]
    let outer_s = outer_arr[0..1]
    let _ = v.view_at(0, |elem| {
        let mut local_opt: Option[[]i64] = Some(outer_s)
        local_opt = Some(elem.items.as_slice())
        return if let Some(s) = local_opt { s[0] } else { 0 }
    })
}
""",
    ),
    (
        "repeated_container_push_of_mut_slice_struct_keys",
        """
import std.collections.{Vec}
struct HandleKey { pub id: i64, pub log: []mut i64 }
fn main() {
    let log: []mut i64 = [0; 4]
    let mut keys = Vec[HandleKey].new()
    keys.push(HandleKey { id: 1, log: log })
    keys.push(HandleKey { id: 2, log: log })
    assert_eq(keys.len(), 2)
}
""",
    ),
    (
        "rebound_closure_local_vec_holding_outer_slice_escaped_ok",
        """
import std.collections.{Vec}
fn run_mut(mut f: mut fn() -> void) { f() }
fn main() {
    let outer_arr: [2]i64 = [10, 20]
    let outer_s = outer_arr[0..2]
    let mut escaped: Option[Vec[[]i64]] = None
    let mut callback = mut || {
        let mut r = Vec[[]i64].new()
        r.push(outer_s)
        let r2 = move r
        escaped = Some(move r2)
    }
    run_mut(mut callback)
    if let Some(vs) = escaped {
        assert_eq(vs.index_get(0)[1], 20)
    }
}
""",
    ),
    (
        "multihop_rebound_container_returning_param_slice_ok",
        """
import std.collections.{Vec}
fn wrap_nested(s: []i64) -> Vec[Vec[[]i64]] {
    let mut c1 = Vec[[]i64].new()
    c1.push(s)
    let c1b = move c1
    let mut c2 = Vec[Vec[[]i64]].new()
    c2.push(move c1b)
    return move c2
}
fn main() {
    let arr: [2]i64 = [3, 4]
    let out = wrap_nested(arr[0..2])
    assert_eq(out.len(), 1)
}
""",
    ),
    (
        "empty_nested_slice_vec_return_ok",
        """
import std.collections.{Vec}
fn make_empty_nested() -> Vec[Vec[[]i64]] {
    let c1 = Vec[[]i64].new()
    let mut c2 = Vec[Vec[[]i64]].new()
    c2.push(move c1)
    return move c2
}
fn main() {
    let out = make_empty_nested()
    assert_eq(out.len(), 1)
}
""",
    ),
]

POSIX_BUDGET_ZERO_ALLOC_SOURCE = """\
import std.collections.{Vec}
import std.core.slice.{view_at, view_mut_at}

@unique
struct NonCopyBucket {
    pub id: i64,
    pub total: i64,
    pub items: Vec[i64],
}

@test("1M view_at and view_mut_at on NonCopy array under @budget(max_heap_allocs: 0)")
@budget(max_heap_allocs: 0)
fn test_budget_zero_alloc_view_at_and_mut() -> void {
    let mut b0 = NonCopyBucket { id: 0, total: 10, items: Vec[i64].new() }
    let mut b1 = NonCopyBucket { id: 1, total: 20, items: Vec[i64].new() }
    let mut b2 = NonCopyBucket { id: 2, total: 30, items: Vec[i64].new() }
    let mut b3 = NonCopyBucket { id: 3, total: 40, items: Vec[i64].new() }
    let mut buckets: [4]NonCopyBucket = [move b0, move b1, move b2, move b3]

    let mut sum: i64 = 0
    let mut i: i64 = 0
    while i < 1000000 {
        let idx = i & 3
        let cur = view_at(buckets[0..4], idx, |elem| elem.total + elem.items.len()) ?? -1
        sum += cur
        let _ = view_mut_at(buckets.as_mut_slice(), idx, |mut elem| {
            elem.total += 1
            return elem.total
        })
        i += 1
    }
    assert(sum > 0)
    assert_eq(view_at(buckets[0..4], 0, |elem| elem.total) ?? -1, 250010)
    assert_eq(view_at(buckets[0..4], 3, |elem| elem.total) ?? -1, 250040)
}
"""


class NonCopySliceViewsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.kova = resolve_kova()
        self.env = {
            **os.environ,
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KOVA_NO_CACHE": "1",
        }

    def run_cli(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.kova, *args],
            cwd=cwd or ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )

    def test_conformance_suite_passes_under_sanitize_mem(self) -> None:
        run = self.run_cli("test", "--sanitize=mem", str(CONFORMANCE_TEST))
        self.assertEqual(run.returncode, 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}")
        for expected in (
            "test_noncopy_inplace_views_and_address_identity",
            "test_noncopy_view_bounds_safety",
            "test_one_million_noncopy_accesses_zero_alloc_zero_copy",
        ):
            self.assertIn(f"[PASS] {expected}", run.stdout, run.stdout)

    def test_one_million_access_release_benchmark_zero_alloc_zero_copy(self) -> None:
        exe_name = "noncopy_views_bench.exe" if os.name == "nt" else "noncopy_views_bench"
        with tempfile.TemporaryDirectory(prefix="kova-noncopy-bench-") as tmpdir:
            exe = Path(tmpdir) / exe_name
            build = self.run_cli(
                "build",
                str(BENCH_SOURCE),
                "--release",
                "-o",
                str(exe),
                cwd=Path(tmpdir),
            )
            self.assertEqual(build.returncode, 0, f"stdout:\n{build.stdout}\nstderr:\n{build.stderr}")
            run = subprocess.run(
                [str(exe)],
                cwd=tmpdir,
                env=self.env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                check=False,
            )
            self.assertEqual(run.returncode, 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}")
            metrics = json.loads(run.stdout.strip().splitlines()[-1])
            self.assertEqual(metrics["accesses"], 1_000_000)
            self.assertEqual(metrics["alloc_count_delta"], 0)
            self.assertEqual(metrics["live_bytes_delta"], 0)
            self.assertEqual(metrics["copy_count"], 0)
            self.assertEqual(metrics["loop_drop_count"], 0)
            self.assertEqual(metrics["final_drop_count"], 4)
            self.assertEqual(metrics["addr_mismatches"], 0)
            self.assertGreater(metrics["checksum"], 0)

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "native allocator hooks")
    def test_posix_budget_max_heap_allocs_zero(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-noncopy-budget-") as tmpdir:
            src = Path(tmpdir) / "budget_noncopy_views_test.kova"
            src.write_text(POSIX_BUDGET_ZERO_ALLOC_SOURCE, encoding="utf-8")
            run = self.run_cli("test", str(src), cwd=Path(tmpdir))
            self.assertEqual(run.returncode, 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}")
            self.assertIn("[PASS] test_budget_zero_alloc_view_at_and_mut", run.stdout)

    def test_release_o3_ir_zero_alloca_zero_memcpy_in_hot_loop(self) -> None:
        ir_src = """\
import std.collections.{Vec}
import std.core.slice.{view_at, view_mut_at}

@unique
struct Rec {
    pub id: i64,
    pub total: i64,
    pub pad0: i64,
    pub pad1: i64,
    pub items: Vec[i64],
}

pub fn hot_loop(records: []mut Rec) -> i64 {
    let mut sum: i64 = 0
    let mut i: i64 = 0
    while i < 1000000 {
        let idx = i & 3
        let cur = view_at(records, idx, |rec| rec.total + rec.items.len()) ?? 0
        sum += cur
        let _ = view_mut_at(records, idx, |mut rec| {
            rec.total += 1
            return rec.total
        })
        i += 1
    }
    return sum
}

fn main() {}
"""
        with tempfile.TemporaryDirectory(prefix="kova-noncopy-ir-") as tmpdir:
            src = Path(tmpdir) / "hot_loop.kova"
            src.write_text(ir_src, encoding="utf-8")
            run = self.run_cli("check", "--emit-llvm", "-O3", str(src), cwd=Path(tmpdir))
            self.assertEqual(run.returncode, 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}")
            ir = run.stdout
            start = ir.find("@kova_fn_hot_loop(")
            self.assertNotEqual(start, -1, f"hot_loop IR not found:\n{ir[:2000]}")
            end = ir.find("\ndefine ", start + 1)
            fn_ir = ir[start : end if end != -1 else len(ir)]
            self.assertNotIn("alloca ", fn_ir, fn_ir)
            self.assertNotIn("llvm.memcpy", fn_ir, fn_ir)
            self.assertNotIn("llvm.memmove", fn_ir, fn_ir)
            self.assertNotIn("buffer_alloc", fn_ir, fn_ir)

    def test_positive_borrow_and_suspend_edge_cases(self) -> None:
        for name, source in POSITIVE_CHECK_CASES:
            with self.subTest(case=name), tempfile.TemporaryDirectory(prefix=f"kov1822-pos-{name}-") as tmpdir:
                src = Path(tmpdir) / f"{name}.kova"
                src.write_text(source, encoding="utf-8")
                run = self.run_cli("check", str(src), "--format=json", cwd=Path(tmpdir))
                self.assertEqual(
                    run.returncode,
                    0,
                    f"{name} unexpectedly failed:\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}",
                )

    def test_all_negative_compile_fail_cases(self) -> None:
        for name, source, expected_codes in NEGATIVE_CASES:
            with self.subTest(case=name), tempfile.TemporaryDirectory(prefix=f"kov1822-{name}-") as tmpdir:
                src = Path(tmpdir) / f"{name}.kova"
                src.write_text(source, encoding="utf-8")
                run = self.run_cli("check", str(src), "--format=json", cwd=Path(tmpdir))
                self.assertEqual(
                    run.returncode,
                    1,
                    f"{name} unexpectedly succeeded:\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}",
                )
                report = json.loads(run.stdout)
                diags = list(report.get("diagnostics", []))
                for target in report.get("targets", []):
                    diags.extend(target.get("diagnostics", []))
                found_codes = {d.get("code") for d in diags}
                self.assertTrue(
                    bool(found_codes & expected_codes),
                    f"{name}: expected one of {expected_codes}, got {diags}",
                )


if __name__ == "__main__":
    unittest.main()
