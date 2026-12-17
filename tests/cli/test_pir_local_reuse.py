"""KOV-1556 checks for the streaming producer and the local reuse boundary."""

import json
import os
import unittest

from test_direct_x86_64_pir_diff import CompilerTest, ROOT


DRIVER = r"""
package pir_local_reuse

import stage1.llvm_kir_module.{LkpBodySource, lkp_with_body_source}
import stage1.llvm_kir_parse.{
    LkpCguOptions, lkp_free_module, lkp_free_shards, lkp_parse_kir, lkp_partition_cgus,
}
import stage1.pir.kpir_codec.{kpir_decode, kpir_encode}
import stage1.pir.kpir_incremental.{KpirDeclarationRead, kpir_declaration_digest}
import stage1.pir.lkp_from_pir.{lkp_from_pir, lkp_from_pir_destroy}
import stage1.pir.lkp_to_pir.{
    PirVerification, lkp_pir_build_source, lkp_pir_check_abi, lkp_pir_verify_with_input, lkp_to_pir, lkpp_identity_budget,
}
import stage1.pir.pir_hash.{PIR_MAX_HASH_BYTES}
import stage1.pir.pir_model.{PirDigest, pir_digest_eq}
import stage1.pir.pir_verify_scc.{PIR_EFFECT_SUSPEND, PirEffectContract}
import stage1.storage.map.{DomainSet}
import stage1.storage.vec.{DomainVec}
import std.fmt.{fmt_u64}

fn key(text: String, fingerprint: String) -> Result[(PirDigest, String), String] {
    let module = try lkp_parse_kir("KIR 2\n" + text)
    defer lkp_free_module(module)
    let pir = lkp_to_pir(module, "unit.kova") catch { return Err("lowering") }
    defer pir.destroy()
    let digest = pir.read_pools().pods.index_get(0).body_blake3
    let mut f = module.functions.index_get(0)
    f.pir_cache_key = fmt_u64(digest.word0) + "/" + fmt_u64(digest.word1) + "/" +
        fmt_u64(digest.word2) + "/" + fmt_u64(digest.word3)
    let _stored = module.functions.set(0, f)
    let units = lkp_partition_cgus(module, 1, LkpCguOptions { fingerprint: fingerprint })
    defer lkp_free_shards(units)
    return Ok((digest, units.index_get(0).key))
}

fn changed(a: String, b: String) -> Result[bool, String] {
    let left = try key(a, "target")
    let right = try key(b, "target")
    return Ok(!pir_digest_eq(left.0, right.0) && left.1 != right.1)
}

fn check_bindings() -> Result[void, String] {
    let head = "KIR 2\nFN earlier i64\n"
    let tail = "RET (int 0)\nENDFN\nFN later i64 x:i64\nLET y i64 (var x)\nRET (var y)\nENDFN\n"
    let before = head + tail
    let after = head + "LET extra i64 (int 1)\n" + tail
    let original = try lkp_parse_kir(before)
    defer lkp_free_module(original)
    let edited = try lkp_parse_kir(after)
    defer lkp_free_module(edited)
    let left = lkp_to_pir(original, "unit.kova") catch { return Err("original lowering") }
    defer left.destroy()
    let right = lkp_to_pir(edited, "unit.kova") catch { return Err("edited lowering") }
    defer right.destroy()
    // Compare the materialized signature bytes, including parameter names.
    lkp_pir_check_abi(edited, left.read_pools()) catch { return Err("signature changed") }
    let digest = left.read_pools().pods.index_get(1).body_blake3
    if !pir_digest_eq(digest, right.read_pools().pods.index_get(1).body_blake3) {
        return Err("later materialized body changed")
    }
    let views = DomainSet[String].create()
    defer views.destroy()
    let contracts = DomainVec[PirEffectContract].new()
    defer contracts.destroy()
    for phase in 0..2 {
        let text = if phase == 0 { before } else { after }
        try lkp_with_body_source[void](text, None, |source: LkpBodySource| -> Result[void, String] {
            let (pir, status) = try lkp_pir_build_source(source, "unit.kova", views, contracts, None)
            defer pir.destroy()
            match status { PirVerification.Published => {}, _ => { return Err("stream publication") }, }
            if !pir_digest_eq(digest, pir.read_pools().pods.index_get(1).body_blake3) {
                return Err("later streamed body changed")
            }
            return Ok(void)
        })
    }
    return Ok(void)
}

fn check_cgu_members() -> Result[void, String] {
    let module = try lkp_parse_kir("KIR 2\nEXT ignored void\n" +
        "FN helper i64\nRET (int 1)\nENDFN\nFN main i64\nRET (call helper)\nENDFN\n")
    defer lkp_free_module(module)
    let mut helper = module.functions.index_get(1)
    helper.pir_invalidated = true
    let _stored = module.functions.set(1, helper)
    let mut config = LkpCguOptions { mode: "consistent-hash", fingerprint: "target", line_tables: true }
    let full = lkp_partition_cgus(module, 8, config)
    defer lkp_free_shards(full)
    config.definitions_only = true
    let native = lkp_partition_cgus(module, 8, config)
    defer lkp_free_shards(native)
    if full.len() != 8 || native.len() != 8 { return Err("bucket count") }
    let mut total = 0
    let mut invalidated = 0
    for i in 0..8 {
        let expected = full.index_get(i)
        let actual = native.index_get(i)
        if expected.key_source != actual.key_source || expected.key != actual.key ||
            expected.invalidated != actual.invalidated { return Err("shard key changed") }
        if actual.invalidated { invalidated += 1 }
        let mut position = 0
        for entry in expected.symbols {
            if entry.declaration { continue }
            let symbol = actual.symbols.index_get(position)
            if symbol.declaration || entry.function_id != symbol.function_id ||
                entry.symbol != symbol.symbol { return Err("definition order changed") }
            position += 1
        }
        if position != actual.symbols.len() { return Err("extra shard symbol") }
        total += position
    }
    if total != 2 || invalidated != 1 { return Err("shard membership") }
    return Ok(void)
}

fn check() -> Result[i64, String] {
    try check_cgu_members()
    try check_bindings()
    // Two valid bodies already occupy more than one hash budget.
    let start = 2 * (PIR_MAX_HASH_BYTES - 1)
    let end = start + PIR_MAX_HASH_BYTES - 32
    lkpp_identity_budget(start, end, 32) catch { return Ok(21) }
    if let Ok(_) = lkpp_identity_budget(start, end, 33) { return Ok(22) }

    let scalar = "FN a i64\nRET (int 1)\nENDFN\n"
    let first = "STRUCT B x:i64\n"
    let second = "STRUCT B x:u8 y:ptr:i64\n"
    let a = try key(first + scalar, "target")
    let b = try key(second + scalar, "target")
    if !pir_digest_eq(a.0, b.0) || a.1 == "" || a.1 != b.1 { return Ok(1) }
    let other = try key(first + scalar, "other-target")
    if a.1 == other.1 { return Ok(2) }
    let original = try lkp_parse_kir("KIR 2\n" + first + scalar)
    defer lkp_free_module(original)
    let edited = try lkp_parse_kir("KIR 2\n" + second + scalar)
    defer lkp_free_module(edited)
    let old = lkp_to_pir(original, "unit.kova") catch { return Ok(3) }
    defer old.destroy()
    if let Ok(wrong) = lkp_from_pir(edited, old) { lkp_from_pir_destroy(wrong); return Ok(4) }

    let body_only = "FN a i64\nRET (sizeof struct:B)\nENDFN\n"
    if !(try changed(first + body_only, second + body_only)) { return Ok(20) }
    let graph = "STRUCT C child:struct:D\nFN a i64 c:struct:C\nRET (int 1)\nENDFN\n"
    let d = "STRUCT D parent:ptr:struct:C n:i64\n"
    if !(try changed(d + graph, "STRUCT D parent:ptr:struct:C n:u8\n" + graph)) { return Ok(5) }
    let renumbered = try key(first + d + graph, "target")
    let plain = try key(d + graph, "target")
    if !pir_digest_eq(plain.0, renumbered.0) { return Ok(6) }
    let call = "FN a i64\nRET (call b)\nENDFN\nFN b i64\nRET (int 0)\nENDFN\n"
    if !(try changed(call, call + "ATTR fn b noinline\n")) { return Ok(7) }
    let read = "FN a i64\nRET (CTX_ID 17)\nENDFN\n"
    if !(try changed("CTX_KEY 17 i64\n" + read, "CTX_KEY 17 u8\n" + read)) { return Ok(8) }

    let text = "KIR 2\n; @file 0 \"unit.kova\"\n; @loc 0 2 1 pub\nFN a i64 input:i64\n" +
        "EXPR (ctx_get 17 i64)\nRET (call b (var input))\nENDFN\n" +
        "FN b i64 value:i64\nLET copy i64 (var value)\nRET (var copy)\nENDFN\nATTR fn b may_suspend\n"
    let module = try lkp_parse_kir(text)
    defer lkp_free_module(module)
    let full = lkp_to_pir(module, "unit.kova") catch { return Ok(9) }
    defer full.destroy()
    let expected = kpir_encode(full) catch { return Ok(10) }
    defer expected.destroy()
    let views = DomainSet[String].create()
    defer views.destroy()
    let contracts = DomainVec[PirEffectContract].new()
    defer contracts.destroy()
    return lkp_with_body_source[i64](text, None, |source: LkpBodySource| -> Result[i64, String] {
        let before = source.declarations().types.len()
        let (pir, status) = try lkp_pir_build_source(source, "unit.kova", views, contracts, None)
        defer pir.destroy()
        match status { PirVerification.Published => {}, _ => { return Ok(11) }, }
        if source.declarations().types.len() <= before { return Ok(12) }
        let actual = kpir_encode(pir) catch { return Ok(13) }
        defer actual.destroy()
        if !actual.eq(expected) { return Ok(14) }
        let decoded = kpir_decode(actual) catch { return Ok(15) }
        defer decoded.destroy()
        if let Ok(unverified) = lkp_from_pir(module, decoded) {
            lkp_from_pir_destroy(unverified)
            return Ok(23)
        }
        let restored = lkp_pir_verify_with_input(module, decoded, views, Some(contracts), "unit.kova") catch { return Ok(24) }
        match restored { PirVerification.Published => {}, _ => { return Ok(25) }, }
        let projected = try lkp_from_pir(module, decoded)
        defer lkp_from_pir_destroy(projected)
        for pod in decoded.read_pools().pods {
            if (pod.effect_mask & PIR_EFFECT_SUSPEND) == 0 { return Ok(16) }
        }
        let reads = DomainVec[KpirDeclarationRead].new()
        defer reads.destroy()
        let mut prior = pir.read_pools().pods.index_get(0).body_blake3
        for revision in 1..3 {
            let value = if revision == 1 { "1" } else { "2" }
            let digest = kpir_declaration_digest(value) catch { return Ok(17) }
            reads.clear()
            reads.push(KpirDeclarationRead { function: "a", declaration: "const limit", digest: digest })
            let (next, _) = try lkp_pir_build_source(source, "unit.kova", views, contracts, Some(reads))
            defer next.destroy()
            let pods = next.read_pools().pods
            if pir_digest_eq(prior, pods.index_get(0).body_blake3) ||
                !pir_digest_eq(pir.read_pools().pods.index_get(1).body_blake3, pods.index_get(1).body_blake3) {
                return Ok(18)
            }
            prior = pods.index_get(0).body_blake3
        }
        return Ok(0)
    })
}

fn main() -> i64 { return check() catch message { println(message); 19 } }
"""


class StreamingPasses(unittest.TestCase):
    def test_one_lowering_visit_then_check_suspending_pods(self):
        source = (ROOT / "compiler/pir/lkp_to_pir.kova").read_text(encoding="utf-8")
        self.assertEqual(source.count("source.visit(None,"), 1)
        self.assertEqual(source.count("source.visit("), 1)
        self.assertIn("pir_verify_semantics(pir, contracts)", source)
        verifier = (ROOT / "compiler/pir/pir_borrow_verify.kova").read_text(encoding="utf-8")
        walk = verifier.split("pub fn pir_verify_semantics(", 1)[1]
        # Both execution modes consume the same filtered index list.
        self.assertEqual(walk.count("suspend_indices.push("), 1)
        self.assertIn("if (pools.pods.index_get(i).effect_mask & PIR_EFFECT_SUSPEND) != 0 { "
                      "suspend_indices.push(i) }", " ".join(walk.split()))
        self.assertLess(walk.index("suspend_indices.push(i)"), walk.index("for idx in suspend_indices"))
        self.assertIn("pb_verify_suspend_pods_parallel(pir, pools, suspend_indices,", walk)
        worker, dispatch = walk.split("fn pb_run_verify_worker(", 1)[1].split(
            "fn pb_verify_suspend_pods_parallel(", 1)
        self.assertIn("next(scope.queue)", worker)
        self.assertIn("native_workers()", dispatch)
        self.assertIn("run(count, jobs, address, entry)", dispatch)
        self.assertLess(dispatch.index("if !complete"), dispatch.index("ptr_load[PbTaskResult]"))
        self.assertNotIn("keel_os_worker_start", verifier)
        self.assertNotIn("__alloc_state", verifier)
        self.assertNotIn("__free_state", verifier)
        self.assertIn("job.pools.pods.index_get(job.suspend_indices.index_get(idx))", worker)
        self.assertIn("pb_verify_function(job.pools, pod,", worker)


class LocalReuse(CompilerTest):
    def test_worker_results_follow_pod_order(self):
        source = self.directory / "ordered.kova"
        # There are more pods than workers. A later failing pod may finish
        # first, but the diagnostic must have the serial symbol and span.
        for invalid in ((2, 7), (7,), ()):
            bodies = []
            for i in range(10):
                before = "let data: [i64; 4] = [1, 2, 3, 4]\n    let part = data[1..3]" if i in invalid else ""
                result = "part[0]" if i in invalid else str(i)
                bodies.append(f"fn pod{i}() -> i64 {{\n    {before}\n    unsafe {{ keel_coro_yield() }}\n"
                              f"    return {result}\n}}")
            calls = " + ".join(f"pod{i}()" for i in range(10))
            source.write_text('package ordered\nextern "C" fn keel_coro_yield()\n'
                              + "\n".join(bodies) + f"\nfn main() -> i64 {{ return {calls} }}\n")
            reference = None
            for jobs in (1, 2, 4, 8):
                with self.subTest(invalid=invalid, jobs=jobs):
                    report = self.command(self.compiler, "check", source, "--format=json", read=True,
                                          env=dict(self.env, KEEL_NO_CACHE="1", KOVA_PIR_VERIFY_JOBS=str(jobs)),
                                          status=1 if invalid else 0)
                    diagnostics = json.loads(report)["targets"][0]["diagnostics"]
                    if invalid:
                        self.assertEqual([d["code"] for d in diagnostics], ["E0912"])
                        self.assertIn(f"pod{invalid[0]}", diagnostics[0]["message"])
                    else:
                        self.assertEqual(diagnostics, [])
                    if jobs == 1:
                        reference = diagnostics
                    self.assertEqual(diagnostics, reference)

    def test_reuse_abi_projection_and_streamed_bytes(self):
        source = self.directory / "reuse.kova"
        source.write_text(DRIVER, encoding="utf-8")
        binary = self.directory / ("reuse.exe" if os.name == "nt" else "reuse")
        self.command(self.compiler, "build", source, "-o", binary)
        self.command(binary)
