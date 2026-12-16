"""Regression coverage for KOV-1549's verify-only PIR path."""

import hashlib
import json
import os
import subprocess

from test_direct_x86_64_pir_diff import CompilerTest
from test_pir_scc_e0912_and_sema_json import BORROW_SOURCE, PIR_ONLY_ALLOC_SOURCE


PIR_SCC_ALLOC_SOURCE = """package pir_scc_allocation

@no_alloc
@no_suspend
extern "C" fn malloc(size: i64) -> i64

@no_alloc
fn first(depth: i64) -> i64 {
    if depth == 0 { return 0 }
    return second(depth - 1)
}

fn second(depth: i64) -> i64 {
    if depth == 0 { return unsafe { malloc(8) } }
    return first(depth - 1)
}

fn main() -> i64 { return first(2) }
"""

PIR_DRIVER = r"""
package pir_verify_only_fixture

import stage1.llvm_kir_module.{LkpBodySource, lkp_with_body_source}
import stage1.pir.kpir_codec.{kpir_decode, kpir_encode}
import stage1.pir.lkp_to_pir.{
    PirBuildMode, PirVerification, lkp_pir_build_source, lkp_pir_build_source_with_mode,
}
import stage1.pir.pir_model.{PirError, pir_digest_eq, pir_empty_digest}
import stage1.pir.pir_printer.{pir_print}
import stage1.pir.lkp_from_pir.{lkp_from_pir, lkp_from_pir_destroy}
import stage1.pir.pir_verify_scc.{PIR_EFFECT_ALLOC, PirEffectContract}
import stage1.storage.bytes.{domain_byte_string}
import stage1.storage.map.{DomainSet}
import stage1.storage.vec.{DomainVec}
import std.fs.{OsFs}

fn main() -> i64 {
    let source = "KIR 2\nFN caller i64\nRET (call callee)\nENDFN\nFN callee i64\nRET (int 42)\nENDFN\n"
    let views = DomainSet[String].create()
    defer views.drop()
    let contracts = DomainVec[PirEffectContract].new()
    defer contracts.drop()
    contracts.push(PirEffectContract { symbol: "callee", roots: PIR_EFFECT_ALLOC })
    return lkp_with_body_source[i64](source, None, |bodies: LkpBodySource| -> Result[i64, String] {
        let (verified, checked) = try lkp_pir_build_source_with_mode(
            bodies, "publish.kova", views, contracts, None, PirBuildMode.VerifyOnly,
        )
        defer verified.destroy()
        match checked { PirVerification.Verified => {}, _ => { return Ok(1) }, }
        if verified.is_publishable() { return Ok(2) }
        let pods = verified.read_pools().pods
        if pods.len() != 2 { return Ok(3) }
        for pod in pods {
            if pod.effect_mask != PIR_EFFECT_ALLOC { return Ok(4) }
            if !pir_digest_eq(pod.body_blake3, pir_empty_digest()) { return Ok(5) }
        }
        match pir_print(verified) {
            Err(PirError.UnverifiedModule) => {},
            _ => { return Ok(18) },
        }
        if let Ok(projected) = lkp_from_pir(bodies.declarations(), verified) {
            lkp_from_pir_destroy(projected)
            return Ok(19)
        }
        match kpir_encode(verified) {
            Err(PirError.UnverifiedModule) => {},
            Err(_) => { return Ok(6) },
            Ok(bytes) => { bytes.drop(); return Ok(7) },
        }

        let (published, verification) = try lkp_pir_build_source(bodies, "publish.kova", views, contracts, None)
        defer published.destroy()
        match verification { PirVerification.Published => {}, _ => { return Ok(8) }, }
        // The ABI profile slot retains its name but omits the 32-byte graph digest.
        let check_abi = verified.read_pools().operands.index_get(4)
        let publish_abi = published.read_pools().operands.index_get(4)
        if check_abi.hi != 7 || publish_abi.hi != check_abi.hi + 32 { return Ok(16) }
        if verified.read_pools().content.len() + 32 != published.read_pools().content.len() { return Ok(17) }
        let encoded = kpir_encode(published) catch { return Ok(9) }
        defer encoded.drop()
        let decoded = kpir_decode(encoded) catch { return Ok(10) }
        defer decoded.destroy()
        let published_pods = published.read_pools().pods
        let decoded_pods = decoded.read_pools().pods
        if published_pods.len() != 2 || decoded_pods.len() != 2 { return Ok(11) }
        for i in 0..published_pods.len() {
            let digest = published_pods.index_get(i).body_blake3
            if pir_digest_eq(digest, pir_empty_digest()) ||
                !pir_digest_eq(digest, decoded_pods.index_get(i).body_blake3) { return Ok(12) }
        }
        let fs = OsFs.open(".") catch { return Ok(13) }
        defer fs.destroy()
        let mut file_encoded = domain_byte_string(encoded).to_bytes() catch { return Ok(14) }
        defer file_encoded.drop()
        fs.write_bytes_atomic("published.kpir", mut file_encoded) catch { return Ok(14) }
        return Ok(0)
    }) catch message { println(message); 15 }
}
"""

OVERSIZED_DRIVER = r"""
package pir_oversized_fixture

import stage1.llvm_kir_module.{LkpBodySource, lkp_with_body_source}
import stage1.llvm_kir_parse.{lkp_free_module, lkp_parse_kir}
import stage1.pir.lkp_to_pir.{PirBuildMode, lkp_pir_build_source_with_mode, lkp_to_pir_lowered}
import stage1.pir.pir_hash.{PIR_MAX_HASH_BYTES, pir_body_size}
import stage1.pir.pir_model.{PirError}
import stage1.pir.pir_verify_scc.{PirEffectContract}
import stage1.storage.map.{DomainSet}
import stage1.storage.vec.{DomainVec}
import std.bytes.bytesize.{ByteSize}
import std.fs.{OsFs}

fn rejected(bodies: LkpBodySource, views: DomainSet[String], contracts: DomainVec[PirEffectContract],
            mode: PirBuildMode) -> bool {
    match lkp_pir_build_source_with_mode(bodies, "oversized.kova", views, contracts, None, mode) {
        Err(message) => { return message == "PIR module publication failed" },
        Ok((pir, _)) => { pir.destroy(); return false },
    }
}

fn main() -> i64 {
    let fs = OsFs.open(".") catch { return 1 }
    defer fs.destroy()
    let source = fs.read_to_string("oversized.kir", ByteSize.b(1048576)) catch { return 2 }
    let parsed = lkp_parse_kir(source) catch message { println(message); return 6 }
    defer lkp_free_module(parsed)
    let lowered = lkp_to_pir_lowered(parsed, "oversized.kova") catch { return 7 }
    defer lowered.destroy()
    let pools = lowered.read_pools()
    if PIR_MAX_HASH_BYTES != 67108864 || pools.pods.len() != 2 { return 8 }
    match pir_body_size(pools, pools.pods.index_get(0), PIR_MAX_HASH_BYTES) {
        Err(PirError.TooLarge) => {},
        _ => { return 9 },
    }
    let views = DomainSet[String].create()
    defer views.drop()
    let contracts = DomainVec[PirEffectContract].new()
    defer contracts.drop()
    return lkp_with_body_source[i64](source, None, |bodies: LkpBodySource| -> Result[i64, String] {
        if !rejected(bodies, views, contracts, PirBuildMode.VerifyOnly) { return Ok(3) }
        if !rejected(bodies, views, contracts, PirBuildMode.Publishable) { return Ok(4) }
        return Ok(0)
    }) catch message { println(message); 5 }
}
"""


class PirVerifyOnlyFastpath(CompilerTest):
    def test_oversized_body_rejected_in_both_modes(self):
        # Each call expands the callee signature, including its parameter name.
        name = "x" * 32768
        kir = ("KIR 2\nFN oversized i64\n" +
               "LET y i64 (call callee (int 0))\n" * 3000 +
               f"RET (int 0)\nENDFN\nFN callee i64 {name}:i64\nRET (int 0)\nENDFN\n")
        (self.directory / "oversized.kir").write_text(kir, encoding="utf-8")
        source = self.directory / "oversized.kova"
        source.write_text(OVERSIZED_DRIVER, encoding="utf-8")
        binary = self.directory / ("oversized.exe" if os.name == "nt" else "oversized")
        self.command(self.compiler, "build", source, "-o", binary)
        self.command(binary)

    def test_cold_check_diagnostics_match_publication_baseline(self):
        cases = (
            (
                "borrow.kova", BORROW_SOURCE,
                {
                    "code": "E0912",
                    "message": "short-lived borrow or Arena view is live across a suspension point in main",
                    "offset": 314, "length": 1, "line": 17, "col": 5, "end_line": 17, "end_col": 6,
                },
            ),
            (
                "effect.kova", PIR_ONLY_ALLOC_SOURCE,
                {
                    "code": "E0219", "message": "effect contract violated in allocate",
                    "offset": 99, "length": 1, "line": 8, "col": 4, "end_line": 8, "end_col": 5,
                },
            ),
            (
                "scc.kova", PIR_SCC_ALLOC_SOURCE,
                {
                    "code": "E0219", "message": "effect contract violated in first",
                    "offset": 103, "length": 1, "line": 8, "col": 4, "end_line": 8, "end_col": 5,
                },
            ),
            (
                "valid.kova", BORROW_SOURCE.replace(
                    "    left(1)\n    return view[0]",
                    "    let value = view[0]\n    left(1)\n    return value",
                ),
                None,
            ),
        )
        env = dict(self.env, KEEL_NO_CACHE="1", KEEL_FRONTEND_CACHE="0")
        for name, text, diagnostic in cases:
            with self.subTest(name=name):
                source = self.directory / name
                source.write_text(text, encoding="utf-8")
                log = source.with_suffix(".log")
                with log.open("wb") as output:
                    result = subprocess.run(
                        [self.compiler, "check", name, "--format=json"], cwd=self.directory,
                        env=env, stdout=output, stderr=subprocess.STDOUT, timeout=240, check=False,
                    )
                status = int(diagnostic is not None)
                actual = log.read_text(encoding="utf-8")
                self.assertEqual(result.returncode, status, "\n".join(actual.splitlines()[-80:]))
                # A report can contain both verification diagnostics and
                # pre-verification lints after the frontend arena retires.
                path = str(source)
                diagnostics = [
                    {"file": path, "severity": "error", "hint": "", **diagnostic}
                ] if diagnostic else []
                lints = [{
                    "rule": "prefix_array_type", "code": "W0115", "severity": "warning",
                    "message": "migrate prefix array type `[N]T` to `[T; N]`",
                    "file": path, "offset": 263, "length": 1,
                    "line": 15, "col": 17, "end_line": 15, "end_col": 18,
                    "fix_title": "", "fix_start": 0, "fix_end": 0, "fix_replacement": "",
                }] if name in ("borrow.kova", "valid.kova") else []
                self.assertEqual(json.loads(actual), {
                    "schema_version": 1, "command": "check", "checked": 1,
                    "passed": 1 - status, "failed": status,
                    "targets": [{
                        "path": path, "status": "fail" if diagnostic else "pass",
                        "diagnostics": diagnostics, "lints": lints,
                    }],
                })

    def test_verify_only_is_unhashed_and_published_bytes_match_baseline(self):
        source = self.directory / "publish.kova"
        source.write_text(PIR_DRIVER, encoding="utf-8")
        binary = self.directory / ("publish.exe" if os.name == "nt" else "publish")
        self.command(self.compiler, "build", source, "-o", binary)
        self.command(binary)
        # Captured independently from fbb141900, after dependency digests and removal of injected SQL types.
        digest = hashlib.sha256((self.directory / "published.kpir").read_bytes()).hexdigest()
        self.assertEqual(digest, "4e0a8aae53b1db57a2d716b6abea10428d5a771ae8c762a551e1fb89139075ba")
