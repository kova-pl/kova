"""Regression tests for .exports sidecar table bounds validation and leak-free error returns under --sanitize=mem."""

from __future__ import annotations

import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BIN = ROOT / "build" / ("kova.exe" if os.name == "nt" else "kova")
KOVA = Path(os.environ.get("KOVA_BIN", DEFAULT_BIN)).resolve()


def fnv1a_64(data: bytes) -> int:
    h = 0xCBF29CE484222325
    for b in data:
        h = ((h ^ b) * 0x00000100000001B3) & 0xFFFFFFFFFFFFFFFF
    return h


KOVA_HARNESS = r'''
import stage1.kova_hir_pool.{
    PkgExports,
    ExportedType,
    ExportedVariant,
    ExportedFunc,
}
import stage1.kova_query_cache.{
    encode_pkg_exports_sidecar,
    decode_pkg_exports_sidecar,
    hydrate_pkg_from_cache,
}
import stage1.kova_query_graph.{CguObjectHandle}
import stage1.kova_query_model.{QueryDb}
import stage1.storage.bytes.{DomainBytes}
import stage1.storage.vec.{DomainVec}

fn fnv1a_prefix(bytes: DomainBytes, count: i64) -> u64 {
    let mut h: u64 = 0xcbf29ce484222325
    let mut i: i64 = 0
    while i < count {
        let b = bytes.at(i) ?? 0
        h = (h ^ builtin.to[u64](b)).wrapping_mul(0x00000100000001b3)
        i += 1
    }
    return h
}

fn push_u64_le(buf: DomainBytes, v: u64) -> Result[void, String] {
    let mut i: i64 = 0
    while i < 8 {
        let b = builtin.truncate[u8]((v >> builtin.truncate[u64](i * 8)) & 0xff)
        buf.push_byte(b) catch { return Err("oom") }
        i += 1
    }
    return Ok(void)
}

fn resign_truncated_payload(src: DomainBytes, keep_payload_bytes: i64) -> Result[DomainBytes, String] {
    let out = DomainBytes.owned_with_capacity(keep_payload_bytes + 8) catch { return Err("oom") }
    let mut ok = false
    defer { if !ok { out.drop() } }
    let mut i: i64 = 0
    while i < keep_payload_bytes {
        let b = src.at(i) ?? 0
        out.push_byte(b) catch { return Err("oom") }
        i += 1
    }
    let csum = fnv1a_prefix(out, out.len())
    push_u64_le(out, csum)?
    ok = true
    return Ok(out)
}

fn expect_decode_err(bytes: DomainBytes, expected: String, label: String) -> Result[void, String] {
    match decode_pkg_exports_sidecar(bytes) {
        Ok(sc) => {
            sc.destroy()
            return Err(label + ": expected Err, got Ok")
        },
        Err(msg) => {
            if msg != expected {
                return Err(label + ": expected '" + expected + "', got '" + msg + "'")
            }
            return Ok(void)
        },
    }
}

fn check_oob_case(exp: PkgExports, expected_err: String, label: String) -> Result[void, String] {
    let cgus = DomainVec[CguObjectHandle].new()
    defer cgus.destroy()
    let encoded = encode_pkg_exports_sidecar(exp, 1, 2, 3, cgus)?
    defer encoded.drop()
    return expect_decode_err(encoded, expected_err, label)
}

fn run_checks(cache_dir: String) -> Result[void, String] {
    // 1. ExportedType.field_start + field_len > fields.len()
    let exp1 = PkgExports.new("w24.oob.type_field")
    defer exp1.destroy()
    exp1.types.push(ExportedType {
        pkg_name: "w24.oob.type_field", name: "BadFields", kind: 0, cbpir_flags: 0,
        align: 8, sema_flags: 0, type_param_count: 0,
        field_start: 0, field_len: 1, variant_start: 0, variant_len: 0,
        checked_head_start: 0, checked_head_len: 0,
    })
    check_oob_case(exp1, "cache: invalid type field range", "type_field_oob")?

    // 2. ExportedType.variant_start + variant_len > variants.len()
    let exp2 = PkgExports.new("w24.oob.type_variant")
    defer exp2.destroy()
    exp2.types.push(ExportedType {
        pkg_name: "w24.oob.type_variant", name: "BadVariants", kind: 1, cbpir_flags: 0,
        align: 8, sema_flags: 0, type_param_count: 0,
        field_start: 0, field_len: 0, variant_start: 0, variant_len: 1,
        checked_head_start: 0, checked_head_len: 0,
    })
    check_oob_case(exp2, "cache: invalid type variant range", "type_variant_oob")?

    // 3. ExportedType.checked_head_start + checked_head_len > str_pool.len()
    let exp3 = PkgExports.new("w24.oob.checked_head")
    defer exp3.destroy()
    exp3.types.push(ExportedType {
        pkg_name: "w24.oob.checked_head", name: "BadChecked", kind: 0, cbpir_flags: 0,
        align: 8, sema_flags: 0, type_param_count: 0,
        field_start: 0, field_len: 0, variant_start: 0, variant_len: 0,
        checked_head_start: 0, checked_head_len: 1,
    })
    check_oob_case(exp3, "cache: invalid type checked_head range", "type_checked_head_oob")?

    // 4. ExportedVariant with is_struct_payload == true:
    //    payload_start + payload_len <= sp_len < payload_start + payload_len * 2
    //    Here sp_len == 3, payload_start == 1, payload_len == 2 -> 1+2=3 <= 3, but 1+2*2=5 > 3.
    let exp4 = PkgExports.new("w24.oob.struct_variant")
    defer exp4.destroy()
    exp4.str_pool.push("a")
    exp4.str_pool.push("b")
    exp4.str_pool.push("c")
    exp4.variants.push(ExportedVariant {
        name: "StructVar",
        tag: 0,
        payload_start: 1,
        payload_len: 2,
        is_struct_payload: true,
    })
    check_oob_case(exp4, "cache: invalid variant payload range", "variant_struct_payload_x2_oob")?

    // 5. ExportedFunc:
    //    param_start + param_len <= sp_len < param_start + param_len + type_param_count
    //    Here sp_len == 2, param_start == 1, param_len == 1, type_param_count == 1 -> 1+1=2 <= 2, but 1+1+1=3 > 2.
    let exp5 = PkgExports.new("w24.oob.func_param_tp")
    defer exp5.destroy()
    exp5.str_pool.push("i64")
    exp5.str_pool.push("T")
    exp5.funcs.push(ExportedFunc {
        pkg_name: "w24.oob.func_param_tp", name: "gen_fn", owner_type: "",
        param_start: 1, param_len: 1, ret_key: "i64",
        cbpir_flags: 0, effect_flags: 0, effects_of_mask: 0, type_param_count: 1,
        bound_start: 0, bound_len: 0,
        template_off: 0, template_len: 0,
    })
    check_oob_case(exp5, "cache: invalid func param range", "func_param_plus_tp_oob")?

    // 6. ExportedFunc.bound_start + bound_len > sp_len
    let exp6 = PkgExports.new("w24.oob.func_bound")
    defer exp6.destroy()
    exp6.funcs.push(ExportedFunc {
        pkg_name: "w24.oob.func_bound", name: "bounded_fn", owner_type: "",
        param_start: 0, param_len: 0, ret_key: "i64",
        cbpir_flags: 0, effect_flags: 0, effects_of_mask: 0, type_param_count: 0,
        bound_start: 0, bound_len: 1,
        template_off: 0, template_len: 0,
    })
    check_oob_case(exp6, "cache: invalid func bound range", "func_bound_oob")?

    // 7. Truncated .exports identity tail (with recomputed valid FNV-1a checksum) -> Err + zero leak
    let mut exp7 = PkgExports.new("w24.trunc.sidecar")
    defer exp7.destroy()
    exp7.exports_digest = exp7.compute_digest()
    let cgus7 = DomainVec[CguObjectHandle].new()
    defer cgus7.destroy()
    let valid_sc = encode_pkg_exports_sidecar(exp7, 10, 20, 30, cgus7)?
    defer valid_sc.drop()
    let trunc_sc = resign_truncated_payload(valid_sc, valid_sc.len() - 12)?
    defer trunc_sc.drop()
    match decode_pkg_exports_sidecar(trunc_sc) {
        Ok(sc) => {
            sc.destroy()
            return Err("trunc_sidecar_identity: expected Err, got Ok")
        },
        Err(_) => {},
    }

    // 8. Truncated .identity file (written with valid FNV-1a checksum) -> Err inside hydrate_pkg_from_cache + zero leak
    let id_pkg = "w24.trunc.identity"
    let db = QueryDb.new()
    defer db.destroy()
    let fid = db.register_file(cache_dir + "/id_pkg.kova", "package w24.trunc.identity\n", 1, 0)
    let fids = DomainVec[u32].with_capacity(1)
    defer fids.destroy()
    fids.push(fid)
    let deps = DomainVec[u32].new()
    defer deps.destroy()
    let pid = db.register_package(id_pkg, fids, deps)
    let _hydrated = hydrate_pkg_from_cache(cache_dir, db, pid)

    return Ok(void)
}

fn main() -> i64 {
    let cache_dir = "__CACHE_DIR__"
    run_checks(cache_dir) catch err {
        println(err)
        return 1
    }
    println("w24_exports_sidecar_bounds_ok")
    return 0
}
'''


class W24ExportsSidecarBoundsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kova-w24-sidecar-bounds-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_exports_sidecar_bounds_and_sanitized_error_returns(self):
        case_dir = Path(tempfile.mkdtemp(prefix="sidecar-bounds-", dir=self.root))
        id_cache = Path(tempfile.mkdtemp(prefix="id-cache-", dir=case_dir))

        # Write a truncated .identity file with a valid recomputed FNV-1a checksum:
        # KQEX_MAGIC (0x5845514b), decl_index_digest, body_count=2, truncated str len=99.
        id_payload = struct.pack("<IQII", 0x5845514B, 0x123456789ABCDEF0, 2, 99)
        id_blob = id_payload + struct.pack("<Q", fnv1a_64(id_payload))
        (id_cache / "w24_trunc_identity-0000000000000000.identity").write_bytes(id_blob)

        src = case_dir / "main.kova"
        src.write_text(
            KOVA_HARNESS.replace("__CACHE_DIR__", id_cache.as_posix()),
            encoding="utf-8",
        )
        exe_name = "sidecar_bounds.exe" if os.name == "nt" else "sidecar_bounds"
        exe = case_dir / exe_name
        build_cache = os.environ.get("KOVA_GLOBAL_CACHE_DIR") or tempfile.mkdtemp(
            prefix="build-cache-", dir=case_dir
        )
        env = dict(os.environ)
        env.pop("Z3_BIN", None)
        env.update(
            KOVA_SOURCE_ROOT=str(ROOT),
            KOVA_GLOBAL_CACHE_DIR=build_cache,
            KOVA_LOCAL_CACHE_DIR=build_cache,
        )
        build = subprocess.run(
            [
                str(KOVA),
                "build",
                "--opt=0",
                "--sanitize=mem",
                str(src),
                "-o",
                str(exe),
                f"--global-cache-dir={build_cache}",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=600,
        )
        self.assertEqual(
            build.returncode,
            0,
            f"build with --sanitize=mem failed:\nstdout:\n{build.stdout}\nstderr:\n{build.stderr}",
        )
        run = subprocess.run([str(exe)], capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(
            run.returncode,
            0,
            f"sanitized harness failed:\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}",
        )
        self.assertEqual(run.stdout.replace("\r\n", "\n").strip(), "w24_exports_sidecar_bounds_ok")


if __name__ == "__main__":
    unittest.main()
