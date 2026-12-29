"""R18 PR-04 acceptance: BuildDag dependency indexing, O(S log S) symbol sort, and early cutoff scaling."""

import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()


CORRECTNESS_HARNESS = r'''
import stage1.build_dag.{
    BuildDag, BuildPlan, BuildSymbol, BuildBmeta, BuildUsedSymbol, BuildUsedSymbols,
    build_dag_new, build_dag_destroy, build_dag_add, build_dag_depend, build_dag_append,
    build_dag_plan, build_plan_destroy, build_symbol, build_sort_symbols, build_bmeta,
    build_bmeta_encode, build_bmeta_decode, build_bmeta_parse_json, build_early_cutoff, build_find_symbol,
    build_blake3_bytes, build_blake3_hex,
}
import stage1.build_dag_json.{build_less, build_str_eq, build_i64_text}
import stage1.storage.vec.{DomainVec}
import stage1.storage.bytes.{DomainBytes}

fn expect_ok[T](result: Result[T, String]) -> T {
    return match result {
        Ok(value) => value,
        Err(error) => {
            assert_msg(false, error)
            expect_ok(result)
        },
    }
}

fn expect_void(result: Result[void, String]) {
    result catch error { assert_msg(false, error) }
}

fn expect_err_msg[T](result: Result[T, String], expected: String) {
    match result {
        Ok(_) => assert_msg(false, "expected error: " + expected),
        Err(error) => assert_msg(build_str_eq(error, expected), "unexpected error: " + error),
    }
}

fn pad4(n: i64) -> String {
    let text = build_i64_text(n)
    if n < 10 { return "000" + text }
    if n < 100 { return "00" + text }
    if n < 1000 { return "0" + text }
    return text
}

fn make_sym(id: i64, body: String) -> BuildSymbol {
    let name = "sym_" + pad4(id)
    let sig = "pub fn " + name + "() -> i64"
    return build_symbol(id % 8, name, sig, (id % 5) == 0, (id % 7) == 0, body)
}

fn make_fast_sym(id: i64, digest_prefix: String) -> BuildSymbol {
    let name = "sym_" + pad4(id)
    let sig = "pub fn " + name + "() -> i64"
    return BuildSymbol {
        kind: 0, // Synthetic function signatures need no nominal summary.
        name: name,
        signature: sig,
        digest: digest_prefix + pad4(id),
        is_template: (id % 5) == 0,
        is_comptime: (id % 7) == 0,
    }
}

// Reference linear-scan implementations matching pre-optimization semantics.
fn ref_dag_depend(deps: DomainVec[i64], producer: i64) {
    let mut i = 0
    while i < deps.len() {
        if deps.index_get(i) == producer { return }
        i += 1
    }
    deps.push(producer)
}

fn ref_sort_symbols(symbols: DomainVec[BuildSymbol]) -> Result[DomainVec[BuildSymbol], String] {
    let sorted = DomainVec[BuildSymbol].new()
    let mut complete = false
    defer { if !complete { sorted.drop() } }
    let mut i = 0
    while i < symbols.len() {
        let symbol = symbols.index_get(i)
        if symbol.kind < 0 || symbol.kind > 7 || symbol.name.len() == 0 ||
            symbol.name.len() > 65535 || symbol.signature.len() > 65535 || symbol.digest.len() != 64 {
            return Err("invalid bmeta symbol")
        }
        sorted.push(symbol)
        let mut j = i
        while j > 0 && build_less(sorted.index_get(j).name, sorted.index_get(j - 1).name) {
            let prev = sorted.index_get(j - 1)
            sorted.set(j - 1, sorted.index_get(j))
            sorted.set(j, prev)
            j -= 1
        }
        i += 1
    }
    i = 1
    while i < sorted.len() {
        if build_str_eq(sorted.index_get(i - 1).name, sorted.index_get(i).name) {
            return Err("duplicate bmeta symbol")
        }
        i += 1
    }
    complete = true
    return Ok(sorted)
}

fn ref_find_symbol(metadata: BuildBmeta, name: String) -> i64 {
    let mut i = 0
    while i < metadata.symbols.len() {
        if build_str_eq(metadata.symbols.index_get(i).name, name) { return i }
        i += 1
    }
    return -1
}

fn ref_early_cutoff(previous: BuildBmeta, current: BuildBmeta, used: BuildUsedSymbols, recorded: bool) -> i64 {
    if build_str_eq(current.pkg, "") { return 0 }
    if !build_str_eq(previous.semantic, "") && build_str_eq(previous.semantic, current.semantic) { return 1 }
    if !recorded || !build_str_eq(used.pkg, current.pkg) { return 0 }
    let mut i = 0
    while i < used.referenced.len() {
        let ref = used.referenced.index_get(i)
        let found = ref_find_symbol(current, ref.name)
        if found < 0 || build_str_eq(ref.digest, "") { return 0 }
        if !build_str_eq(current.symbols.index_get(found).digest, ref.digest) { return 0 }
        i += 1
    }
    i = 0
    while i < used.negative.len() {
        if ref_find_symbol(current, used.negative.index_get(i)) >= 0 { return 0 }
        i += 1
    }
    return 2
}

// 1 & 7. 5,000 reverse, pseudo-random, and already-sorted symbols + byte-exact metadata/fingerprints.
fn test_5000_symbols_and_codec_parity() {
    let count = 5000
    let prefix = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789ab"
    let sorted_in = DomainVec[BuildSymbol].with_capacity(count)
    let reverse_in = DomainVec[BuildSymbol].with_capacity(count)
    let random_in = DomainVec[BuildSymbol].with_capacity(count)
    defer sorted_in.drop()
    defer reverse_in.drop()
    defer random_in.drop()

    let mut i = 0
    while i < count {
        sorted_in.push(make_fast_sym(i, prefix))
        reverse_in.push(make_fast_sym(count - 1 - i, prefix))
        // Bijective permutation mod 5000 (gcd(2503, 5000) == 1).
        let perm = (i * 2503 + 137) % count
        random_in.push(make_fast_sym(perm, prefix))
        i += 1
    }

    // Verify caller input order is preserved (not mutated).
    let first_rev_before = reverse_in.index_get(0).name
    let first_rand_before = random_in.index_get(0).name

    let artifact = build_blake3_hex("r18-artifact-v1")
    let bm_sorted = expect_ok(build_bmeta("scale_pkg", sorted_in, artifact))
    defer bm_sorted.symbols.drop()
    let bm_rev = expect_ok(build_bmeta("scale_pkg", reverse_in, artifact))
    defer bm_rev.symbols.drop()
    let bm_rand = expect_ok(build_bmeta("scale_pkg", random_in, artifact))
    defer bm_rand.symbols.drop()

    assert_msg(build_str_eq(reverse_in.index_get(0).name, first_rev_before), "reverse caller table mutated")
    assert_msg(build_str_eq(random_in.index_get(0).name, first_rand_before), "random caller table mutated")

    assert_eq(bm_sorted.symbols.len(), count)
    assert_eq(bm_rev.symbols.len(), count)
    assert_eq(bm_rand.symbols.len(), count)

    // Strictly sorted by build_less and identical across all three inputs.
    i = 0
    while i < count {
        let a = bm_sorted.symbols.index_get(i)
        let b = bm_rev.symbols.index_get(i)
        let c = bm_rand.symbols.index_get(i)
        assert_msg(build_str_eq(a.name, b.name), "rev order mismatch")
        assert_msg(build_str_eq(a.name, c.name), "rand order mismatch")
        if i > 0 {
            assert_msg(build_less(bm_sorted.symbols.index_get(i - 1).name, a.name), "not strictly sorted")
        }
        i += 1
    }

    // Exact semantic/link fingerprints and encoded bytes match.
    assert_msg(build_str_eq(bm_sorted.semantic, bm_rev.semantic), "semantic mismatch (rev)")
    assert_msg(build_str_eq(bm_sorted.semantic, bm_rand.semantic), "semantic mismatch (rand)")
    assert_msg(build_str_eq(bm_sorted.link, bm_rev.link), "link mismatch (rev)")
    assert_msg(build_str_eq(bm_sorted.link, bm_rand.link), "link mismatch (rand)")

    let bin_sorted = expect_ok(build_bmeta_encode(bm_sorted))
    defer bin_sorted.drop()
    let bin_rev = expect_ok(build_bmeta_encode(bm_rev))
    defer bin_rev.drop()
    let bin_rand = expect_ok(build_bmeta_encode(bm_rand))
    defer bin_rand.drop()
    assert_msg(bin_sorted.eq(bin_rev), "binary bytes mismatch (rev)")
    assert_msg(bin_sorted.eq(bin_rand), "binary bytes mismatch (rand)")

    let decoded = expect_ok(build_bmeta_decode(bin_sorted))
    defer decoded.symbols.drop()
    assert_msg(build_str_eq(decoded.semantic, bm_sorted.semantic), "decoded semantic mismatch")
    assert_msg(build_str_eq(decoded.link, bm_sorted.link), "decoded link mismatch")
    assert_eq(decoded.symbols.len(), count)

    // Verify binary search hits every sampled symbol and misses absent names.
    assert_eq(build_find_symbol(decoded, "sym_0000"), 0)
    assert_eq(build_find_symbol(decoded, "sym_2500"), 2500)
    assert_eq(build_find_symbol(decoded, "sym_4999"), 4999)
    assert_eq(build_find_symbol(decoded, "sym_5000"), -1)
    assert_eq(build_find_symbol(decoded, "aaa"), -1)
    assert_eq(build_find_symbol(decoded, "zzz"), -1)

    // Pin known native KBM3 semantic/link/binary vectors.
    let pinned_syms = DomainVec[BuildSymbol].new()
    defer pinned_syms.drop()
    pinned_syms.push(build_symbol(0, "map", "pub fn map[T](T) -> T", true, false, "{ return value }"))
    pinned_syms.push(build_symbol(0, "answer", "pub fn answer() -> i64", false, false, ""))
    let pinned = expect_ok(build_bmeta("math", pinned_syms, build_blake3_hex("object-v1")))
    defer pinned.symbols.drop()
    assert_msg(build_str_eq(pinned.semantic, "f3fdb45a48ea67c3550b074ccfb088195b33fb1f2ba2de9e7e8ac89cc495dc82"), "pinned semantic")
    assert_msg(build_str_eq(pinned.link, "a83c548212b68c6ffd68dd728fd03217e39484b9889f7681790012c0f3637bda"), "pinned link")
    let pinned_bin = expect_ok(build_bmeta_encode(pinned))
    defer pinned_bin.drop()
    assert_msg(build_str_eq(build_blake3_bytes(pinned_bin), "16ba41df0a572d2d1ef03d88e3750cfa144d314df5e236e355342248f441221a"), "pinned KBM3 hash")
}

// 2. Duplicate names, invalid digests, invalid symbol kinds, and empty names.
fn test_nominal_without_summary() {
    let symbols = DomainVec[BuildSymbol].new()
    defer symbols.drop()
    symbols.push(build_symbol(1, "S", "pub struct S {}", false, false, ""))
    let metadata = expect_ok(build_bmeta("missing", symbols, build_blake3_hex("artifact")))
    defer metadata.symbols.drop()
    expect_err_msg(build_bmeta_encode(metadata), "missing or invalid type openness metadata; rebuild dependency")
}

fn test_symbol_validation_errors() {
    let wire = "{\"summary\":{\"package\":\"old\",\"wire\":{\"types\":[{\"name\":\"T\"}]}}}"
    expect_err_msg(build_bmeta_parse_json(wire), "unsupported wire summary in BuildDag; rebuild dependency")
    let valid_a = make_sym(1, "body_a")
    let valid_b = make_sym(2, "body_b")

    let dup = DomainVec[BuildSymbol].new()
    defer dup.drop()
    dup.push(valid_b)
    dup.push(valid_a)
    dup.push(make_sym(1, "body_a_dup"))
    expect_err_msg(build_sort_symbols(dup), "duplicate bmeta symbol")

    let bad_digest = DomainVec[BuildSymbol].new()
    defer bad_digest.drop()
    bad_digest.push(BuildSymbol {
        kind: 0, name: "ok", signature: "pub fn ok()", digest: "not-a-valid-hex-digest",
        is_template: false, is_comptime: false,
    })
    expect_err_msg(build_sort_symbols(bad_digest), "invalid bmeta symbol")

    let upper_digest = DomainVec[BuildSymbol].new()
    defer upper_digest.drop()
    upper_digest.push(BuildSymbol {
        kind: 0, name: "ok", signature: "pub fn ok()",
        digest: "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        is_template: false, is_comptime: false,
    })
    expect_err_msg(build_sort_symbols(upper_digest), "invalid bmeta symbol")

    let bad_kind_low = DomainVec[BuildSymbol].new()
    defer bad_kind_low.drop()
    bad_kind_low.push(BuildSymbol {
        kind: -1, name: "ok", signature: "pub fn ok()", digest: valid_a.digest,
        is_template: false, is_comptime: false,
    })
    expect_err_msg(build_sort_symbols(bad_kind_low), "invalid bmeta symbol")

    let bad_kind_high = DomainVec[BuildSymbol].new()
    defer bad_kind_high.drop()
    bad_kind_high.push(BuildSymbol {
        kind: 8, name: "ok", signature: "pub fn ok()", digest: valid_a.digest,
        is_template: false, is_comptime: false,
    })
    expect_err_msg(build_sort_symbols(bad_kind_high), "invalid bmeta symbol")

    let empty_name = DomainVec[BuildSymbol].new()
    defer empty_name.drop()
    empty_name.push(BuildSymbol {
        kind: 0, name: "", signature: "pub fn ()", digest: valid_a.digest,
        is_template: false, is_comptime: false,
    })
    expect_err_msg(build_sort_symbols(empty_name), "invalid bmeta symbol")
}

// 3 & 6 (DAG part). High fan-in, duplicates, order preservation, invalid IDs, self-cycle, cycle, append, and manual struct literal.
fn test_dag_indexing_invariants_and_append() {
    let dag = build_dag_new()
    defer build_dag_destroy(dag)
    let sink = build_dag_add(dag, "sink")
    let fan_in = 1200
    let mut i = 0
    while i < fan_in {
        let _id = build_dag_add(dag, "dep_" + build_i64_text(i))
        i += 1
    }

    let ref_deps = DomainVec[i64].new()
    defer ref_deps.drop()

    // Insert edges in a non-monotonic sequence with heavy duplicates, crossing the linear->indexed threshold.
    i = 0
    while i < fan_in {
        let prod = 1 + ((i * 521 + 17) % fan_in)
        expect_void(build_dag_depend(dag, sink, prod))
        ref_dag_depend(ref_deps, prod)
        // Re-insert earlier edges as duplicates both before and after indexing activates.
        if i > 0 {
            let dup_prod = 1 + (((i / 2) * 521 + 17) % fan_in)
            expect_void(build_dag_depend(dag, sink, dup_prod))
            ref_dag_depend(ref_deps, dup_prod)
        }
        i += 1
    }

    let actual_deps = dag.dependencies.index_get(sink)
    assert_eq(actual_deps.len(), ref_deps.len())
    assert_eq(actual_deps.len(), fan_in)
    i = 0
    while i < fan_in {
        assert_eq(actual_deps.index_get(i), ref_deps.index_get(i))
        i += 1
    }

    // Invalid IDs.
    expect_err_msg(build_dag_depend(dag, -1, 0), "invalid build dependency")
    expect_err_msg(build_dag_depend(dag, sink, fan_in + 10), "invalid build dependency")
    expect_err_msg(build_dag_depend(dag, fan_in + 10, 0), "invalid build dependency")

    // Plan succeeds and places all producers in batch 0, sink in batch 1.
    let plan = expect_ok(build_dag_plan(dag, sink))
    defer build_plan_destroy(plan)
    assert_eq(plan.batches.len(), 2)
    assert_eq(plan.batches.index_get(0).len(), fan_in)
    assert_eq(plan.batches.index_get(1).len(), 1)
    assert_eq(plan.batches.index_get(1).index_get(0), sink)

    // Append a high-fan-in source DAG, destroy source immediately, and verify ownership independence.
    let dst = build_dag_new()
    defer build_dag_destroy(dst)
    let _base = build_dag_add(dst, "base")

    let src = build_dag_new()
    let src_sink = build_dag_add(src, "src_sink")
    i = 0
    while i < 64 {
        let p = build_dag_add(src, "src_p_" + build_i64_text(i))
        expect_void(build_dag_depend(src, src_sink, p))
        expect_void(build_dag_depend(src, src_sink, p))
        i += 1
    }
    let offset = expect_ok(build_dag_append(dst, src))
    assert_eq(offset, 1)
    build_dag_destroy(src)

    // Mutate appended high-fan-in node in dst after source destruction.
    expect_void(build_dag_depend(dst, offset + src_sink, 0))
    expect_void(build_dag_depend(dst, offset + src_sink, 0))
    assert_eq(dst.dependencies.index_get(offset + src_sink).len(), 65)
    let dst_plan = expect_ok(build_dag_plan(dst, offset + src_sink))
    defer build_plan_destroy(dst_plan)
    assert_eq(dst_plan.order.len(), 66)

    // Self-append dst onto itself.
    let self_offset = expect_ok(build_dag_append(dst, dst))
    assert_eq(self_offset, 66)
    let self_plan = expect_ok(build_dag_plan(dst, self_offset + offset + src_sink))
    defer build_plan_destroy(self_plan)
    assert_eq(self_plan.order.len(), 66)

    // Self-cycle and normal cycle diagnostics.
    let self_cyc = build_dag_new()
    defer build_dag_destroy(self_cyc)
    let s0 = build_dag_add(self_cyc, "self_node")
    expect_void(build_dag_depend(self_cyc, s0, s0))
    expect_err_msg(build_dag_plan(self_cyc, s0), "Step DAG cycle blocks `self_node`")

    let cyc = build_dag_new()
    defer build_dag_destroy(cyc)
    let a = build_dag_add(cyc, "alpha")
    let b = build_dag_add(cyc, "beta")
    expect_void(build_dag_depend(cyc, a, b))
    expect_void(build_dag_depend(cyc, b, a))
    expect_err_msg(build_dag_plan(cyc, -1), "Step DAG cycle blocks `alpha`")
    expect_err_msg(build_dag_append(dst, cyc), "Step DAG cycle blocks `alpha`")

    // Public struct literal compatibility (omitting dependency_sets).
    let manual = BuildDag {
        names: DomainVec[String].new(),
        dependencies: DomainVec[DomainVec[i64]].new(),
    }
    defer build_dag_destroy(manual)
    let m0 = build_dag_add(manual, "m0")
    let m1 = build_dag_add(manual, "m1")
    expect_void(build_dag_depend(manual, m0, m1))
    expect_void(build_dag_depend(manual, m0, m1))
    assert_eq(manual.dependencies.index_get(m0).len(), 1)
}

// 4, 5 & 6 (cutoff part). Cutoff verdicts, unsorted manual BuildBmeta, duplicates, and differential checks.
fn test_early_cutoff_and_unsorted_compat() {
    let syms_v1 = DomainVec[BuildSymbol].new()
    defer syms_v1.drop()
    let mut i = 0
    while i < 120 {
        syms_v1.push(make_sym(i, "v1"))
        i += 1
    }
    let bm_v1 = expect_ok(build_bmeta("demo", syms_v1, ""))
    defer bm_v1.symbols.drop()

    // Case A: Semantic hit -> 1 (even when recorded == false).
    let empty_used = BuildUsedSymbols {
        pkg: "other",
        referenced: DomainVec[BuildUsedSymbol].new(),
        negative: DomainVec[String].new(),
    }
    defer empty_used.referenced.drop()
    defer empty_used.negative.drop()
    assert_eq(build_early_cutoff(bm_v1, bm_v1, empty_used, false), 1)
    assert_eq(build_early_cutoff(bm_v1, bm_v1, empty_used, false), ref_early_cutoff(bm_v1, bm_v1, empty_used, false))

    // Case B: Only unused export changed -> 2; missing usage -> 0.
    let syms_v2 = DomainVec[BuildSymbol].new()
    defer syms_v2.drop()
    i = 0
    while i < 120 {
        syms_v2.push(make_sym(i, if i == 119 { "v2_unused_changed" } else { "v1" }))
        i += 1
    }
    let bm_v2 = expect_ok(build_bmeta("demo", syms_v2, ""))
    defer bm_v2.symbols.drop()

    let used = BuildUsedSymbols {
        pkg: "demo",
        referenced: DomainVec[BuildUsedSymbol].new(),
        negative: DomainVec[String].new(),
    }
    defer used.referenced.drop()
    defer used.negative.drop()
    let s10 = bm_v1.symbols.index_get(10)
    let s50 = bm_v1.symbols.index_get(50)
    used.referenced.push(BuildUsedSymbol { name: s10.name, digest: s10.digest })
    used.referenced.push(BuildUsedSymbol { name: s50.name, digest: s50.digest })
    used.negative.push("sym_9999")

    assert_eq(build_early_cutoff(bm_v1, bm_v2, used, true), 2)
    assert_eq(build_early_cutoff(bm_v1, bm_v2, used, false), 0)
    assert_eq(build_early_cutoff(bm_v1, bm_v2, empty_used, true), 0)

    // Case C: Referenced symbol changed -> 0.
    let syms_v3 = DomainVec[BuildSymbol].new()
    defer syms_v3.drop()
    i = 0
    while i < 120 {
        syms_v3.push(make_sym(i, if i == 50 { "v3_used_changed" } else { "v1" }))
        i += 1
    }
    let bm_v3 = expect_ok(build_bmeta("demo", syms_v3, ""))
    defer bm_v3.symbols.drop()
    assert_eq(build_early_cutoff(bm_v1, bm_v3, used, true), 0)

    // Case D: Negative symbol newly added -> 0.
    let syms_v4 = DomainVec[BuildSymbol].new()
    defer syms_v4.drop()
    i = 0
    while i < 120 {
        syms_v4.push(make_sym(i, "v1"))
        i += 1
    }
    syms_v4.push(make_sym(9999, "newly_exported"))
    let bm_v4 = expect_ok(build_bmeta("demo", syms_v4, ""))
    defer bm_v4.symbols.drop()
    assert_eq(build_early_cutoff(bm_v1, bm_v4, used, true), 0)

    // Differential assertion across sorted inputs.
    assert_eq(build_early_cutoff(bm_v1, bm_v2, used, true), ref_early_cutoff(bm_v1, bm_v2, used, true))
    assert_eq(build_early_cutoff(bm_v1, bm_v2, used, false), ref_early_cutoff(bm_v1, bm_v2, used, false))
    assert_eq(build_early_cutoff(bm_v1, bm_v3, used, true), ref_early_cutoff(bm_v1, bm_v3, used, true))
    assert_eq(build_early_cutoff(bm_v1, bm_v4, used, true), ref_early_cutoff(bm_v1, bm_v4, used, true))

    // Case E: Manually constructed UNSORTED BuildBmeta with duplicate names (first-match semantics).
    let manual_syms = DomainVec[BuildSymbol].new()
    defer manual_syms.drop()
    let dup_first = make_sym(42, "first_body")
    let dup_second = make_sym(42, "second_body")
    let other_z = make_sym(99, "z_body")
    let other_a = make_sym(1, "a_body")
    manual_syms.push(other_z)
    manual_syms.push(dup_first)
    manual_syms.push(other_a)
    manual_syms.push(dup_second)

    let manual_cur = BuildBmeta {
        pkg: "manual",
        semantic: build_blake3_hex("manual-v2"),
        link: build_blake3_hex("manual-link-v2"),
        symbols: manual_syms,
        payload: "",
    }
    let manual_prev = BuildBmeta {
        pkg: "manual",
        semantic: build_blake3_hex("manual-v1"),
        link: build_blake3_hex("manual-link-v1"),
        symbols: manual_syms,
        payload: "",
    }

    // First-match index must be 1 (dup_first), not 3 (dup_second).
    assert_eq(build_find_symbol(manual_cur, dup_first.name), 1)
    assert_eq(build_find_symbol(manual_cur, dup_first.name), ref_find_symbol(manual_cur, dup_first.name))

    let used_first = BuildUsedSymbols {
        pkg: "manual",
        referenced: DomainVec[BuildUsedSymbol].new(),
        negative: DomainVec[String].new(),
    }
    defer used_first.referenced.drop()
    defer used_first.negative.drop()
    used_first.referenced.push(BuildUsedSymbol { name: dup_first.name, digest: dup_first.digest })
    used_first.referenced.push(BuildUsedSymbol { name: other_a.name, digest: other_a.digest })
    used_first.negative.push("absent_symbol")
    assert_eq(build_early_cutoff(manual_prev, manual_cur, used_first, true), 2)
    assert_eq(build_early_cutoff(manual_prev, manual_cur, used_first, true), ref_early_cutoff(manual_prev, manual_cur, used_first, true))

    // Matching only the second duplicate's digest must return 0 (matching linear first-hit semantics).
    let used_second = BuildUsedSymbols {
        pkg: "manual",
        referenced: DomainVec[BuildUsedSymbol].new(),
        negative: DomainVec[String].new(),
    }
    defer used_second.referenced.drop()
    defer used_second.negative.drop()
    used_second.referenced.push(BuildUsedSymbol { name: dup_second.name, digest: dup_second.digest })
    assert_eq(build_early_cutoff(manual_prev, manual_cur, used_second, true), 0)
    assert_eq(build_early_cutoff(manual_prev, manual_cur, used_second, true), ref_early_cutoff(manual_prev, manual_cur, used_second, true))

    // Negative symbol present in unsorted table -> 0.
    used_first.negative.push(other_z.name)
    assert_eq(build_early_cutoff(manual_prev, manual_cur, used_first, true), 0)
    assert_eq(build_early_cutoff(manual_prev, manual_cur, used_first, true), ref_early_cutoff(manual_prev, manual_cur, used_first, true))

    // Differential check between build_sort_symbols and ref_sort_symbols on 200 pseudo-random symbols.
    let diff_in = DomainVec[BuildSymbol].new()
    defer diff_in.drop()
    i = 0
    while i < 200 {
        let id = (i * 131 + 19) % 200
        diff_in.push(make_sym(id, "diff"))
        i += 1
    }
    let opt_sorted = expect_ok(build_sort_symbols(diff_in))
    defer opt_sorted.drop()
    let ref_sorted = expect_ok(ref_sort_symbols(diff_in))
    defer ref_sorted.drop()
    assert_eq(opt_sorted.len(), ref_sorted.len())
    i = 0
    while i < opt_sorted.len() {
        assert_msg(build_str_eq(opt_sorted.index_get(i).name, ref_sorted.index_get(i).name), "diff sort name mismatch")
        assert_msg(build_str_eq(opt_sorted.index_get(i).digest, ref_sorted.index_get(i).digest), "diff sort digest mismatch")
        i += 1
    }
}

fn main() -> i64 {
    test_5000_symbols_and_codec_parity()
    test_nominal_without_summary()
    test_symbol_validation_errors()
    test_dag_indexing_invariants_and_append()
    test_early_cutoff_and_unsorted_compat()
    return 0
}
'''


SCALING_HARNESS_TEMPLATE = r'''
import stage1.build_dag.{
    BuildSymbol, BuildBmeta, BuildUsedSymbol, BuildUsedSymbols,
    build_dag_new, build_dag_destroy, build_dag_add, build_dag_depend,
    build_sort_symbols, build_bmeta, build_early_cutoff, build_blake3_hex,
}
import stage1.build_dag_json.{build_i64_text}
import stage1.storage.vec.{DomainVec}

fn pad5(n: i64) -> String {
    let text = build_i64_text(n)
    if n < 10 { return "0000" + text }
    if n < 100 { return "000" + text }
    if n < 1000 { return "00" + text }
    if n < 10000 { return "0" + text }
    return text
}

fn main() -> i64 {
    let n: i64 = __SCALE_N__
    let prefix = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789a"

    // 1. High-fan-in DAG deduplication: N distinct + N duplicate edges on a single consumer.
    let dag = build_dag_new()
    defer build_dag_destroy(dag)
    let sink = build_dag_add(dag, "sink")
    let mut i = 0
    while i < n {
        let _id = build_dag_add(dag, "n_" + build_i64_text(i))
        i += 1
    }
    i = 0
    while i < n {
        build_dag_depend(dag, sink, 1 + i) catch { assert(false) }
        build_dag_depend(dag, sink, 1 + (i / 2)) catch { assert(false) }
        i += 1
    }
    assert_eq(dag.dependencies.index_get(sink).len(), n)

    // 2. Reverse-ordered symbol sort (N symbols).
    let syms = DomainVec[BuildSymbol].with_capacity(n)
    defer syms.drop()
    i = 0
    while i < n {
        let id = n - 1 - i
        let name = "sym_" + pad5(id)
        syms.push(BuildSymbol {
            kind: id % 8,
            name: name,
            signature: "pub fn " + name + "() -> i64",
            digest: prefix + pad5(id),
            is_template: false,
            is_comptime: false,
        })
        i += 1
    }
    let sorted = build_sort_symbols(syms) catch {
        assert(false)
        DomainVec[BuildSymbol].new()
    }
    defer sorted.drop()
    assert_eq(sorted.len(), n)

    // 3. Early cutoff with N symbols and N/2 referenced + N/4 negative lookups (both sorted and unsorted).
    let prev = BuildBmeta {
        pkg: "bench",
        semantic: build_blake3_hex("prev"),
        link: build_blake3_hex("prev-link"),
        symbols: sorted,
        payload: "",
        symbols_sorted: true,
    }
    let cur_sorted = BuildBmeta {
        pkg: "bench",
        semantic: build_blake3_hex("cur"),
        link: build_blake3_hex("cur-link"),
        symbols: sorted,
        payload: "",
        symbols_sorted: true,
    }
    let cur_unsorted = BuildBmeta {
        pkg: "bench",
        semantic: build_blake3_hex("cur"),
        link: build_blake3_hex("cur-link"),
        symbols: syms,
        payload: "",
    }
    let used = BuildUsedSymbols {
        pkg: "bench",
        referenced: DomainVec[BuildUsedSymbol].with_capacity(n / 2),
        negative: DomainVec[String].with_capacity(n / 4),
    }
    defer used.referenced.drop()
    defer used.negative.drop()
    i = 0
    while i < n / 2 {
        let sym = sorted.index_get(i * 2)
        used.referenced.push(BuildUsedSymbol { name: sym.name, digest: sym.digest })
        i += 1
    }
    i = 0
    while i < n / 4 {
        used.negative.push("missing_" + pad5(i))
        i += 1
    }
    assert_eq(build_early_cutoff(prev, cur_sorted, used, true), 2)
    assert_eq(build_early_cutoff(prev, cur_unsorted, used, true), 2)
    return 0
}
'''


class BuildDagScalingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.compiler = KOVA
        self.env = {
            **os.environ,
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KEEL_STD_DIR": str(ROOT / "std"),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KEEL_NOOP_FASTPATH": "0",
            "KEEL_FRONTEND_CACHE": "0",
            "KEEL_NO_CACHE": "0",
            "KOVA_CACHE_GC_INTERVAL_SECONDS": "disabled",
            "KOVA_CACHE_DIR": str(self.root / "cache"),
        }
        for name in ("KEEL_CACHE_DIR", "KEEL_GLOBAL_CACHE_DIR", "KEEL_INSTALLED_ROOT"):
            self.env.pop(name, None)
        self.assertTrue(KOVA.is_file(), f"Set KOVA_BIN to Stage-1: {KOVA}")

    def write(self, name: str, text: str) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def run_kova(self, *args, status=0, timeout=180):
        result = subprocess.run(
            [str(self.compiler), *map(str, args)],
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        self.assertEqual(
            result.returncode,
            status,
            "\n".join((result.stdout + result.stderr).splitlines()[-80:]),
        )
        return result

    def test_build_dag_and_bmeta_correctness_differential(self):
        source = self.write("r18_correctness.kova", CORRECTNESS_HARNESS)
        binary = self.root / f"r18_correctness{EXE}"
        self.run_kova("build", source, "--opt=2", "-o", binary)
        run = subprocess.run(
            [str(binary)],
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_scaling_trend_is_subquadratic(self):
        timings = {}
        for scale in (500, 4000):
            source = self.write(
                f"r18_scale_{scale}.kova",
                SCALING_HARNESS_TEMPLATE.replace("__SCALE_N__", str(scale)),
            )
            binary = self.root / f"r18_scale_{scale}{EXE}"
            self.run_kova("build", source, "--opt=2", "-o", binary)
            t0 = time.perf_counter()
            run = subprocess.run(
                [str(binary)],
                cwd=self.root,
                env=self.env,
                text=True,
                capture_output=True,
                timeout=60,
            )
            elapsed = time.perf_counter() - t0
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            timings[scale] = elapsed

        # An 8x scale increase would be ~64x slower under O(N^2); with O(D) / O(S log S) / O(U log S)
        # it stays comfortably sub-quadratic and finishes well within a few seconds.
        small = max(timings[500], 0.005)
        ratio = timings[4000] / small
        self.assertLess(
            timings[4000],
            15.0,
            f"4000-scale workload took {timings[4000]:.3f}s (500-scale: {timings[500]:.3f}s)",
        )
        self.assertLess(
            ratio,
            32.0,
            f"Scaling ratio 4000/500 = {ratio:.2f}x looks quadratic ({timings})",
        )


if __name__ == "__main__":
    unittest.main()
