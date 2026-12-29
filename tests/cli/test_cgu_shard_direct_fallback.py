"""Regression tests ensuring CGU shard fallback does not invoke lil_try_direct twice."""

from __future__ import annotations

from collections import Counter
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()
FALLBACK_RE = re.compile(r"^kova [^\s]+ fallback cgu=([^:\s]+):", re.MULTILINE)
AARCH64_REMAINDER_FALLBACK_RE = re.compile(
    r"fallback cgu=[^:\s]+: direct_aarch64_fallback: "
    r"(?:float remainder|floating-point remainder \(frem\))(?: in [^\r\n]+)?",
    re.MULTILINE,
)
X86_64_PENDING_FALLBACK_RE = re.compile(
    r"fallback cgu=[^:\s]+: direct_x86_64_fallback: "
    r"direct_x86_64: CBPIR body lowering pending on target host",
    re.MULTILINE,
)
X86_64_REMAINDER_FALLBACK_RE = re.compile(
    r"fallback cgu=[^:\s]+: direct_x86_64_fallback: "
    r"(?:float remainder|floating-point remainder \(frem\))(?: in [^\r\n]+)?",
    re.MULTILINE,
)

PROBE_PROGRAM = """package main

import stage1.llvm_ir_lower.{
    LilBlobInput, lil_backend_build_cbpir, lil_backend_create, lil_backend_destroy,
}
import stage1.llvm_lower_cgu.{LilBackendOptions, LilHooks, LilRoots}
import stage1.pir.cbpir_format.{
    CBPIR_BLKF_ENTRY, CBPIR_CONST_F64, CBPIR_NONE, CBPIR_OP_CONST, CBPIR_OP_REM, CBPIR_OP_RETURN,
    CBPIR_TY_F64, CBPIR_TY_VOID, CbpirBlock, CbpirFuncDecl, CbpirInst, CbpirInternPool, CbpirPod,
    CbpirType,
}
import stage1.storage.vec.{DomainVec}
import std.fmt.{fmt_i64}
import std.io.{eprintln}
import std.os.{env_get}

fn prim_type(kind: u8) -> CbpirType {
    return CbpirType {
        kind: kind, flags: 0, tag_bits: 0, align: 0, name_sym: CBPIR_NONE,
        pkg_fp_sym: CBPIR_NONE, first: CBPIR_NONE, second: CBPIR_NONE,
        extra_start: 0, extra_len: 0,
    }
}

fn build_multi_fn_fallback_cbpir() -> Result[stage1.storage.bytes.DomainBytes, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()

    let t_void = pool.intern_type("void", prim_type(CBPIR_TY_VOID))?
    let t_f64 = pool.intern_type("f64", prim_type(CBPIR_TY_F64))?
    // 5.5 and 2.0 in IEEE-754 f64 bit patterns.
    let c_lhs = pool.intern_const_scalar(4617878467915022336, CBPIR_CONST_F64, t_f64)?
    let c_rhs = pool.intern_const_scalar(4611686018427387904, CBPIR_CONST_F64, t_f64)?

    // Emit 8 independent functions so consistent-hash with 2 CGUs populates both shards.
    for idx in 0..8 {
        let name = "shard_fallback_fn_" + fmt_i64(idx)
        let sym = pool.intern_sym(name)?
        let insts_start = builtin.truncate[u32](pool.insts.len())
        pool.insts.push(CbpirInst {
            opcode: CBPIR_OP_CONST, flags: 0, result_id: 0, type_id: t_f64,
            op0: c_lhs, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
        })
        pool.insts.push(CbpirInst {
            opcode: CBPIR_OP_CONST, flags: 0, result_id: 1, type_id: t_f64,
            op0: c_rhs, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
        })
        pool.insts.push(CbpirInst {
            opcode: CBPIR_OP_REM, flags: 0, result_id: 2, type_id: t_f64,
            op0: 0, op1: 1, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
        })
        pool.insts.push(CbpirInst {
            opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
            op0: 2, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
        })

        let b_insts = pool.push_extra(0)?
        let _ = pool.push_extra(1)?
        let _ = pool.push_extra(2)?
        let _ = pool.push_extra(3)?

        let blocks_start = builtin.truncate[u32](pool.blocks.len())
        pool.blocks.push(CbpirBlock {
            insts_start: b_insts, insts_len: 4, tail_inst: CBPIR_NONE,
            cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY,
        })

        let fn_id = builtin.truncate[u32](pool.funcs.len())
        let pod_id = builtin.truncate[u32](pool.pods.len())
        pool.funcs.push(CbpirFuncDecl {
            name_sym: sym, link_sym: sym, export_sym: CBPIR_NONE, ret_type: t_f64,
            params_start: 0, params_len: 0, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
            flags: 0, pod_index: pod_id, effect_mask: 0,
        })
        pool.pods.push(CbpirPod {
            fn_id: fn_id, blocks_start: blocks_start, blocks_len: 1,
            insts_start: insts_start, insts_len: 4,
            spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0,
            decl_span_id: CBPIR_NONE, entry_block: 0, reserved: 0,
        })
    }

    return pool.serialize(0, CBPIR_NONE, CBPIR_NONE, false)
}

extern "C" fn keel_argc() -> i64

fn main() -> i64 {
    let argc = unsafe { keel_argc() }
    if argc > 1 { return 1 }
    let out_path = env_get("KOVA_TEST_ARCHIVE_OUT") ?? ""
    if out_path == "" {
        eprintln("missing KOVA_TEST_ARCHIVE_OUT")
        return 2
    }
    let blob = build_multi_fn_fallback_cbpir() catch err {
        eprintln("cbpir build failed: " + err)
        return 3
    }
    defer blob.drop()

    let fn_keys = DomainVec[String].new()
    let fn_inv = DomainVec[bool].new()
    defer { fn_keys.drop(); fn_inv.drop() }

    let mut backend = lil_backend_create(LilRoots {}, LilHooks {})
    defer lil_backend_destroy(backend)

    // Kind 0 emits a native static archive through lil_link_shards -> lil_compile_shard.
    let res = lil_backend_build_cbpir(backend, LilBlobInput {
        blob: blob,
        fn_cache_keys: fn_keys,
        fn_invalidated: fn_inv,
        thread_local: false,
    }, out_path, LilBackendOptions {
        opt_level: 0,
        obs_mode: "off",
    }, 0)
    if res.status != 0 {
        eprintln("lil_backend_build_cbpir failed: " + res.diagnostic)
        return 4
    }
    return 0
}
"""


def _stage_shared_bridge(compiler: Path, executable: Path) -> None:
    name = {
        "darwin": "libkova_llvm_bridge.dylib",
        "win32": "kova_llvm_bridge.dll",
    }.get(sys.platform, "libkova_llvm_bridge.so")
    bridge = compiler.with_name(name)
    if bridge.is_file():
        dst = executable.with_name(name)
        if bridge.resolve() != dst.resolve():
            shutil.copy2(bridge, dst)


class CguShardDirectFallbackTests(unittest.TestCase):
    def test_lil_compile_shard_bypasses_duplicate_lil_try_direct(self) -> None:
        source = (ROOT / "compiler/llvm_lower_cgu.kova").read_text(encoding="utf-8")

        fn_llvm = re.search(r"fn lil_emit_pir_object_llvm\(", source)
        self.assertIsNotNone(fn_llvm, "lil_emit_pir_object_llvm helper must exist")

        emit_match = re.search(
            r"pub fn lil_emit_pir_object\(.*?\n\}",
            source,
            re.DOTALL,
        )
        self.assertIsNotNone(emit_match, "pub fn lil_emit_pir_object must remain intact")
        emit_body = emit_match.group(0)
        self.assertEqual(emit_body.count("lil_try_direct("), 1)
        self.assertIn("lil_emit_pir_object_llvm(", emit_body)

        shard_match = re.search(
            r"fn lil_compile_shard\(.*?\n\}",
            source,
            re.DOTALL,
        )
        self.assertIsNotNone(shard_match, "fn lil_compile_shard must exist")
        shard_body = shard_match.group(0)
        self.assertEqual(shard_body.count("lil_try_direct("), 1)
        self.assertIn("lil_emit_pir_object_llvm(", shard_body)
        self.assertNotIn("lil_emit_pir_object(", shard_body)

    def test_multi_shard_direct_fallback_logs_at_most_once_per_cgu(self) -> None:
        if not COMPILER.is_file():
            self.skipTest(f"Stage-1 compiler not present at {COMPILER}")

        with tempfile.TemporaryDirectory(prefix="kova-cgu-fallback-") as td:
            work = Path(td).resolve()
            probe_src = work / "probe.kova"
            probe_bin = work / f"probe{EXE}"
            out_archive = work / "shards.a"
            probe_src.write_text(PROBE_PROGRAM, encoding="utf-8")

            build_env = dict(
                os.environ,
                KOVA_SOURCE_ROOT=str(ROOT),
                KOVA_STD_DIR=str(ROOT / "std"),
            )
            default_count = str(max(1, min(os.cpu_count() or 2, 4)))
            default_jobs = str(max(1, min(os.cpu_count() or 2, 2)))
            build_env.setdefault("KOVA_CGU_COUNT", default_count)
            build_env.setdefault("KOVA_CGU_JOBS", default_jobs)
            build = subprocess.run(
                [
                    str(COMPILER),
                    "build",
                    str(probe_src),
                    "--self-link",
                    "-O0",
                    "-o",
                    str(probe_bin),
                ],
                cwd=ROOT,
                env=build_env,
                capture_output=True,
                text=True,
                timeout=720,
                check=False,
            )
            self.assertEqual(
                build.returncode,
                0,
                f"probe build failed:\nstdout:\n{build.stdout}\nstderr:\n{build.stderr}",
            )
            _stage_shared_bridge(COMPILER, probe_bin)

            run_env = dict(
                os.environ,
                KOVA_NO_CACHE="1",
                KEEL_NO_CACHE="1",
                KEEL_CGU_CACHE="0",
                KEEL_GLOBAL_CACHE_DIR=str(work / "keel-cache"),
                KOVA_DEBUG_BACKEND="direct",
                KOVA_DIRECT_TRACE="1",
                KOVA_CGU_MODE="consistent-hash",
                KOVA_CGU_COUNT="2",
                KOVA_LLVM_BRIDGE_WORKER_EXE=str(COMPILER),
                KOVA_TEST_ARCHIVE_OUT=str(out_archive),
            )
            run = subprocess.run(
                [str(probe_bin)],
                cwd=work,
                env=run_env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            self.assertEqual(
                run.returncode,
                0,
                f"multi-shard probe failed:\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}",
            )
            self.assertTrue(
                out_archive.is_file() and out_archive.stat().st_size > 0,
                f"expected non-empty archive at {out_archive}",
            )
            if "direct_aarch64_fallback:" in run.stderr:
                self.assertRegex(
                    run.stderr,
                    AARCH64_REMAINDER_FALLBACK_RE,
                    f"expected direct AArch64 floating-point remainder fallback:\n{run.stderr}",
                )
            elif sys.platform.startswith("linux"):
                self.assertRegex(
                    run.stderr,
                    X86_64_PENDING_FALLBACK_RE,
                    f"expected direct x86_64 pending-lowering fallback:\n{run.stderr}",
                )
            else:
                self.assertTrue(
                    X86_64_PENDING_FALLBACK_RE.search(run.stderr) or
                    X86_64_REMAINDER_FALLBACK_RE.search(run.stderr),
                    f"expected direct x86_64 fallback diagnostic:\n{run.stderr}",
                )

            counts = Counter(FALLBACK_RE.findall(run.stderr))
            self.assertGreaterEqual(
                len(counts),
                2,
                f"expected >= 2 CGU shard direct-fallback logs, got {counts}:\n{run.stderr}",
            )
            for cgu_id, count in counts.items():
                self.assertEqual(
                    count,
                    1,
                    f"CGU {cgu_id} logged fallback {count} times (expected 1):\n{run.stderr}",
                )


if __name__ == "__main__":
    unittest.main()
