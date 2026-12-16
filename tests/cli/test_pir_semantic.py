"""Check M2/M4 declarations against a published, detached PIR module."""

import os

from test_direct_x86_64_pir_diff import CompilerTest


SEMANTIC_DRIVER = r"""
package pir_semantic_probe

import stage1.llvm_kir_module.{LkpBodySource, lkp_with_body_source}
import stage1.pir.lkp_to_pir.{lkp_pir_build_source_checked, PirBuildMode}
import stage1.pir.pir_verify_scc.{PirEffectContract}
import stage1.pir.pir_semantic.{PirCheckCapability, PirCheckOrigin, pir_freeze_semantic, PirSemanticInputs, PirCapabilityInput, PirOriginInput, pir_verify_semantic, PIR_CAP_COPY, PIR_CAP_SEND}
import stage1.storage.map.{DomainSet}
import stage1.storage.vec.{DomainVec}

fn main() -> i64 {
    let text = "KIR 2\nSTRUCT Inner data:i64\nSTRUCT Pair first:struct:Inner second:i64\nFN whole struct:Pair pair:struct:Pair\nRET (var pair)\nENDFN\nFN echo i64 x:i64 other:i64\nRET (var x)\nENDFN\n" +
        "STRUCT Twins left:i64 right:i64\nFN twins struct:Twins a:i64 b:i64\nRET (struct Twins left=(var a) right=(var b))\nENDFN\n" +
        "FN choose i64 t:struct:Twins\nRET (field (var t) right 1)\nENDFN\n"
    let views = DomainSet[String].create()
    defer views.drop()
    let contracts = DomainVec[PirEffectContract].new()
    defer contracts.drop()
    return lkp_with_body_source[i64](text, None, |source: LkpBodySource| -> Result[i64, String] {
        let grants = DomainVec[PirCheckCapability].new()
        let rows = DomainVec[PirCheckOrigin].new()
        defer { grants.drop(); rows.drop() }
        grants.push(PirCheckCapability { spelling: "i64", mask: PIR_CAP_COPY, required: PIR_CAP_COPY })
        grants.push(PirCheckCapability { spelling: "slice:i16", mask: PIR_CAP_COPY, required: PIR_CAP_COPY })
        let mut echo = PirCheckOrigin { symbol: "echo", result_type: "i64", arg_type: "i64", mutable_arg: false, arity: 2, result: "", input: -1, projection: "", opaque: false }
        let mut field = PirCheckOrigin { symbol: "whole", result_type: "struct:Pair", arg_type: "struct:Pair", mutable_arg: false, arity: 1, result: "first.data.", input: -1, projection: "first.data.", opaque: false }
        rows.push(echo)
        let echo_only = pir_freeze_semantic(grants, rows)
        defer echo_only.destroy()
        rows.push(field)
        let facts = pir_freeze_semantic(grants, rows)
        defer facts.destroy()
        let count = source.declarations().types.len()
        let (pir, _verification) = try lkp_pir_build_source_checked(source, "echo", views, contracts, None, PirBuildMode.Publishable, facts)
        if source.declarations().types.len() != count { return Ok(10) }
        defer pir.destroy()
        let caps = DomainVec[PirCapabilityInput].new()
        let origins = DomainVec[PirOriginInput].new()
        defer { caps.drop(); origins.drop() }
        let slots = DomainVec[i64].new()
        defer slots.drop()
        let fields = DomainVec[i64].new()
        defer fields.drop()
        let inputs = PirSemanticInputs { field_slots: fields, type_slots: slots, capabilities: caps, origins: origins }
        let slot = source.declarations().functions.index_get(1).signature.result
        slots.push(slot)
        slots.push(-1)
        let mut cap = PirCapabilityInput { declaration: 0, type_slot: slot, kind: "i64", identity: "i64", known: PIR_CAP_COPY, flags: PIR_CAP_COPY, required: PIR_CAP_COPY }
        let mut origin = PirOriginInput { declaration: 0, symbol: "echo", result_type: "i64", arg_type: "i64", arity: 2, result: "", input: -1, projection: "", opaque: false }
        caps.push(cap)
        origins.push(origin)
        let pools = pir.read_pools()
        pir_verify_semantic(pools, echo_only, inputs) catch { return Ok(1) }
        if let Ok(_) = pir_verify_semantic(pools, facts, inputs) { return Ok(17) }
        caps.clear()
        if let Ok(_) = pir_verify_semantic(pools, echo_only, inputs) { return Ok(18) }
        caps.push(cap)
        let _retarget = slots.set(0, slot + 1)
        if let Ok(_) = pir_verify_semantic(pools, echo_only, inputs) { return Ok(19) }
        let _recover = slots.set(0, slot)
        cap.required = PIR_CAP_SEND
        let _missing = caps.set(0, cap)
        if let Ok(_) = pir_verify_semantic(pools, echo_only, inputs) { return Ok(2) }
        cap.flags |= PIR_CAP_SEND
        let _unknown = caps.set(0, cap)
        if let Ok(_) = pir_verify_semantic(pools, echo_only, inputs) { return Ok(3) }
        cap.known |= PIR_CAP_SEND
        cap.required = cap.flags
        let _change = grants.set(0, PirCheckCapability { spelling: "i64", mask: cap.flags, required: cap.flags })
        let _forge = caps.set(0, cap)
        if let Ok(_) = pir_verify_semantic(pools, echo_only, inputs) { return Ok(13) }
        cap.known = PIR_CAP_COPY
        cap.flags = PIR_CAP_COPY
        cap.required = PIR_CAP_COPY
        cap.identity = "bool"
        let _wrong_type = caps.set(0, cap)
        if let Ok(_) = pir_verify_semantic(pools, echo_only, inputs) { return Ok(4) }
        cap.identity = "i64"
        let _reset_type = caps.set(0, cap)
        pir_verify_semantic(pools, echo_only, inputs) catch { return Ok(20) }
        origin.input = -2
        let _swap = origins.set(0, origin)
        if let Ok(_) = pir_verify_semantic(pools, echo_only, inputs) { return Ok(5) }
        origin.input = -3
        let _range = origins.set(0, origin)
        if let Ok(_) = pir_verify_semantic(pools, echo_only, inputs) { return Ok(6) }
        origin.input = -1
        origin.result = "first.."
        let _path = origins.set(0, origin)
        if let Ok(_) = pir_verify_semantic(pools, echo_only, inputs) { return Ok(7) }
        origin.result = ""
        origin.symbol = "absent"
        let _symbol = origins.set(0, origin)
        if let Ok(_) = pir_verify_semantic(pools, echo_only, inputs) { return Ok(8) }
        let _escalate = grants.set(0, PirCheckCapability { spelling: "i64", mask: PIR_CAP_COPY, required: PIR_CAP_SEND })
        let forged = pir_freeze_semantic(grants, rows)
        defer forged.destroy()
        if let Ok((bad, _v)) = lkp_pir_build_source_checked(source, "echo", views, contracts, None, PirBuildMode.Publishable, forged) {
            bad.destroy()
            return Ok(15)
        }
        let _restore = grants.set(0, PirCheckCapability { spelling: "i64", mask: PIR_CAP_COPY, required: PIR_CAP_COPY })
        // Even if the frontend supplies a bad summary, the direct PIR
        // variable binding distinguishes two arguments of the same type.
        echo.input = -2
        let _bad_arg = rows.set(0, echo)
        let wrong = pir_freeze_semantic(grants, rows)
        defer wrong.destroy()
        if let Ok((bad, _v)) = lkp_pir_build_source_checked(source, "echo", views, contracts, None, PirBuildMode.Publishable, wrong) {
            bad.destroy()
            return Ok(14)
        }
        echo.input = -1
        let _reset = rows.set(0, echo)
        field.projection = "first.missing."
        let _missing_field = rows.set(1, field)
        let missing = pir_freeze_semantic(grants, rows)
        defer missing.destroy()
        if let Ok((bad, _v)) = lkp_pir_build_source_checked(source, "echo", views, contracts, None, PirBuildMode.VerifyOnly, missing) {
            bad.destroy()
            return Ok(11)
        }
        field.projection = "first.data."
        field.result = "first.missing."
        let _missing_result = rows.set(1, field)
        let missing_result = pir_freeze_semantic(grants, rows)
        defer missing_result.destroy()
        if let Ok((bad, _v)) = lkp_pir_build_source_checked(source, "echo", views, contracts, None, PirBuildMode.Publishable, missing_result) {
            bad.destroy()
            return Ok(12)
        }
        rows.clear()
        let mut twins = PirCheckOrigin { symbol: "twins", result_type: "struct:Twins", arg_type: "i64", mutable_arg: false, arity: 2, result: "left.", input: -1, projection: "", opaque: false }
        let mut choose = PirCheckOrigin { symbol: "choose", result_type: "i64", arg_type: "struct:Twins", mutable_arg: false, arity: 1, result: "", input: -1, projection: "right.", opaque: false }
        rows.push(twins)
        rows.push(choose)
        let good = pir_freeze_semantic(grants, rows)
        defer good.destroy()
        let (pair, _ok) = try lkp_pir_build_source_checked(source, "pair", views, contracts, None, PirBuildMode.Publishable, good)
        pair.destroy()
        twins.input = -2
        let _bad = rows.set(0, twins)
        let swapped = pir_freeze_semantic(grants, rows)
        defer swapped.destroy()
        if let Ok((bad, _v)) = lkp_pir_build_source_checked(source, "pair", views, contracts, None, PirBuildMode.Publishable, swapped) {
            bad.destroy()
            return Ok(21)
        }
        twins.input = -1
        let _fixed = rows.set(0, twins)
        choose.projection = "left."
        let _bad_projection = rows.set(1, choose)
        let shifted = pir_freeze_semantic(grants, rows)
        defer shifted.destroy()
        if let Ok((bad, _v)) = lkp_pir_build_source_checked(source, "pair", views, contracts, None, PirBuildMode.Publishable, shifted) {
            bad.destroy()
            return Ok(22)
        }
        // Ensure previous failures did not poison subsequent verification.
        let (again, _verified) = try lkp_pir_build_source_checked(source, "echo", views, contracts, None, PirBuildMode.VerifyOnly, facts)
        defer again.destroy()
        if again.is_publishable() { return Ok(16) }
        return Ok(0)
    }) catch { return 9 }
}
"""


class PirSemanticEvidence(CompilerTest):
    def test_grants_signature_and_origins(self):
        source = self.directory / "semantic.kova"
        source.write_text(SEMANTIC_DRIVER, encoding="utf-8")
        binary = self.directory / ("semantic.exe" if os.name == "nt" else "semantic")
        self.command(self.compiler, "build", source, "-o", binary)
        self.command(binary)

    def test_dyn_erasure_preserves_both_domains(self):
        code = """import std.mem.{ArenaMgr, ByteSize}
trait Counter {
    fn total(self) -> i64
}
struct Worker { first: ArenaMgr, second: ArenaMgr }
impl Counter for Worker {
    fn total(self) -> i64 {
        return self.first.limit_bytes() + self.second.limit_bytes()
    }
}
fn bind(a: ArenaMgr, b: ArenaMgr) -> dyn Counter {
    Worker { first: a, second: b }
}
fn main() -> i64 {
    let a = ArenaMgr.create(ByteSize.b(25))
    let b = ArenaMgr.create(ByteSize.b(17))
    let task = bind(a, b)
    let total = task.total()
    a.destroy()
    b.destroy()
    return total
}
"""
        binary = self.directory / ("dyn.exe" if os.name == "nt" else "dyn")
        for form in ("tail", "return"):
            program = code if form == "tail" else code.replace("    Worker {", "    return Worker {")
            source = self.directory / f"{form}.kova"
            source.write_text(program, encoding="utf-8")
            self.command(self.compiler, "build", source, "--verify-llvm", "-o", binary)
            self.command(binary, status=42)
            for arena in ("a", "b"):
                with self.subTest(form=form, retired=arena):
                    close = f"    {arena}.destroy()\n"
                    early = program.replace(close, "").replace("    let total", close + "    let total")
                    source.write_text(early, encoding="utf-8")
                    diagnostic = self.command(self.compiler, "check", source, read=True, status=1)
                    self.assertIn("E0707", diagnostic)
                    self.assertNotIn("E0916", diagnostic)
