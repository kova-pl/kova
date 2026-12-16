"""Check M2/M4 declarations against a published, detached PIR module."""

import os

from test_direct_x86_64_pir_diff import CompilerTest


SEMANTIC_DRIVER = r"""
package pir_semantic_probe

import stage1.llvm_kir_module.{LkpBodySource, lkp_with_body_source}
import stage1.pir.lkp_to_pir.{lkp_pir_build_source}
import stage1.pir.pir_verify_scc.{PirEffectContract}
import stage1.pir.pir_semantic.{PirSemanticInputs, PirCapabilityInput, PirOriginInput, pir_verify_semantic, PIR_CAP_COPY, PIR_CAP_SEND}
import stage1.storage.map.{DomainSet}
import stage1.storage.vec.{DomainVec}

fn main() -> i64 {
    let text = "KIR 2\nFN echo i64 x:i64 flag:bool\nRET (var x)\nENDFN\n"
    let views = DomainSet[String].create()
    defer views.drop()
    let contracts = DomainVec[PirEffectContract].new()
    defer contracts.drop()
    return lkp_with_body_source[i64](text, None, |source: LkpBodySource| -> Result[i64, String] {
        let (pir, _verification) = try lkp_pir_build_source(source, "echo", views, contracts, None)
        defer pir.destroy()
        let caps = DomainVec[PirCapabilityInput].new()
        let origins = DomainVec[PirOriginInput].new()
        defer { caps.drop(); origins.drop() }
        let inputs = PirSemanticInputs { capabilities: caps, origins: origins }
        let slot = source.declarations().functions.index_get(0).signature.result
        let mut cap = PirCapabilityInput { type_slot: slot, kind: "i64", identity: "i64", known: PIR_CAP_COPY, flags: PIR_CAP_COPY, required: PIR_CAP_COPY }
        let mut origin = PirOriginInput { symbol: "echo", result_type: "i64", arg_type: "i64", arity: 2, result: "", input: -1, projection: "", opaque: false }
        caps.push(cap)
        origins.push(origin)
        let pools = pir.read_pools()
        pir_verify_semantic(pools, inputs) catch { return Ok(1) }
        cap.required = PIR_CAP_SEND
        let _missing = caps.set(0, cap)
        if let Ok(_) = pir_verify_semantic(pools, inputs) { return Ok(2) }
        cap.flags |= PIR_CAP_SEND
        let _unknown = caps.set(0, cap)
        if let Ok(_) = pir_verify_semantic(pools, inputs) { return Ok(3) }
        cap.known |= PIR_CAP_SEND
        cap.identity = "bool"
        let _wrong_type = caps.set(0, cap)
        if let Ok(_) = pir_verify_semantic(pools, inputs) { return Ok(4) }
        caps.clear()
        origin.input = -2
        let _swap = origins.set(0, origin)
        if let Ok(_) = pir_verify_semantic(pools, inputs) { return Ok(5) }
        origin.input = -3
        let _range = origins.set(0, origin)
        if let Ok(_) = pir_verify_semantic(pools, inputs) { return Ok(6) }
        origin.input = -1
        origin.result = "first.."
        let _path = origins.set(0, origin)
        if let Ok(_) = pir_verify_semantic(pools, inputs) { return Ok(7) }
        origin.result = ""
        origin.symbol = "absent"
        let _symbol = origins.set(0, origin)
        if let Ok(_) = pir_verify_semantic(pools, inputs) { return Ok(8) }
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
