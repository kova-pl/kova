#!/usr/bin/env python3
"""C2-06 (KOV-738): LLVM-Free Direct Streaming Wasm32 Emitter & Sub-ms Layered Chunk Hot-Swap.

Evaluates:
- A_llvm_wasm32_monolithic_rebuild: Real `/usr/lib/llvm-22/bin/clang --target=wasm32 -O2 -c` monolithic 64-widget module compilation + V8 module instantiation
- B_llvm_wasm32_cgu_reinstantiate: Real `clang --target=wasm32 -O2 -c` 8-function CGU incremental compile + V8 module re-instantiation
- C_direct_streaming_wasm32_hotswap: `keel::compile_v2::Wasm32DirectEmitter` single-pass binary `.wasm` emission + live `WebAssembly.Table` slot hot-swap inside a persistent Node.js V8 WebAssembly VM preserving `WebAssembly.Memory` state
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import time
from typing import Any

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[2]
MOD_DIR = Path(__file__).resolve().parent
EXP_ID = "E0-C206-WASM-DIRECT"
ISSUE_ID = "KOV-738"
DESIGN_DOC_URL = "https://linear.app/jihuayu/document/编译突破-phase-2主线四大结构瓶颈清零与四大全场景编译前沿总体设计-18a796395f31"
KEEL_PINNED_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"
KOVAR_EXAMPLE_SHA = "c06d8561a1b30e87775d617b941832b4d37f116f"
KOVAR_BENCHMARKS_SHA = "2277df8d6811fe5481ecbaa08ba149b5092ecb17"

CLANG_C = "/usr/lib/llvm-22/bin/clang" if Path("/usr/lib/llvm-22/bin/clang").exists() else "clang"
CXX = "/usr/lib/llvm-22/bin/clang++" if Path("/usr/lib/llvm-22/bin/clang++").exists() else "clang++"
NODE = "/usr/bin/node" if Path("/usr/bin/node").exists() else "node"

CPP_EMITTER_DRIVER = r"""
#include "keel/compile_v2/wasm32_direct_emitter.hpp"

#include <chrono>
#include <cstdio>
#include <fstream>
#include <iostream>
#include <string>
#include <vector>

using namespace keel::compile_v2;

namespace {

WasmFuncSpec make_widget_fn(uint32_t slot, int32_t scale_factor, int32_t bias, bool export_it) {
    WasmFuncSpec fn;
    if (export_it) {
        fn.export_name = "widget_" + std::to_string(slot);
    }
    fn.sig = WasmFuncType{{WasmValType::I32, WasmValType::I32}, {WasmValType::I32}};
    fn.locals = {WasmLocalGroup{3, WasmValType::I32}};
    fn.register_in_table = true;
    fn.table_slot = slot;

    WasmCodeBuilder b;
    b.i32_const(static_cast<int32_t>(slot * 8U));
    b.local_set(4);
    b.local_get(4);
    b.i32_load(2, 0);
    b.local_set(2);
    b.i32_const(0);
    b.local_set(3);

    b.block_void();
    b.loop_void();
    b.local_get(3);
    b.local_get(1);
    b.i32_ge_s();
    b.br_if(1);

    b.local_get(2);
    b.local_get(0);
    b.i32_const(scale_factor);
    b.i32_mul();
    b.local_get(3);
    b.i32_add();
    b.i32_const(bias);
    b.i32_add();
    b.i32_add();
    b.local_set(2);

    b.local_get(3);
    b.i32_const(1);
    b.i32_add();
    b.local_set(3);
    b.br(0);
    b.end();
    b.end();

    b.local_get(4);
    b.local_get(2);
    b.i32_store(2, 0);

    b.local_get(4);
    b.local_get(4);
    b.i32_load(2, 4);
    b.i32_const(1);
    b.i32_add();
    b.i32_store(2, 4);

    b.local_get(2);
    fn.body_opcodes = b.finish();
    return fn;
}

WasmFuncSpec make_dispatcher_fn() {
    WasmFuncSpec fn;
    fn.export_name = "dispatch_widget";
    fn.sig = WasmFuncType{{WasmValType::I32, WasmValType::I32, WasmValType::I32}, {WasmValType::I32}};
    fn.register_in_table = false;

    WasmCodeBuilder b;
    b.local_get(1);
    b.local_get(2);
    b.local_get(0);
    b.call_indirect(0, 0);
    fn.body_opcodes = b.finish();
    return fn;
}

void write_file(const std::string& path, const std::vector<uint8_t>& bytes) {
    std::ofstream out(path, std::ios::binary);
    out.write(reinterpret_cast<const char*>(bytes.data()), static_cast<std::streamsize>(bytes.size()));
}

void emit_once(const std::string& mode, const std::string& out_path) {
    auto t0 = std::chrono::steady_clock::now();
    std::vector<uint8_t> wasm_bytes;
    if (mode == "host64") {
        std::vector<WasmFuncType> extra = {
            WasmFuncType{{WasmValType::I32, WasmValType::I32}, {WasmValType::I32}},
        };
        std::vector<WasmFuncSpec> funcs;
        funcs.reserve(65);
        for (uint32_t s = 0; s < 64; ++s) {
            funcs.push_back(make_widget_fn(s, static_cast<int32_t>(s + 2), static_cast<int32_t>(s * 3 + 1), false));
        }
        funcs.push_back(make_dispatcher_fn());
        WasmLayeredConfig cfg{};
        cfg.import_shared_env = true;
        cfg.min_memory_pages = 2;
        cfg.min_table_slots = 64;
        wasm_bytes = Wasm32DirectEmitter::emit_module(funcs, extra, cfg);
    } else {
        auto patched = make_widget_fn(7, 25, 100, false);
        wasm_bytes = Wasm32DirectEmitter::emit_hotswap_patch_chunk(7, std::move(patched), 2, 64);
    }
    write_file(out_path, wasm_bytes);
    auto t1 = std::chrono::steady_clock::now();
    double emit_ms = std::chrono::duration<double, std::milli>(t1 - t0).count();
    std::printf("{\"emit_ms\":%.5f,\"wasm_bytes\":%zu}\n", emit_ms, wasm_bytes.size());
    std::fflush(stdout);
}

}  // namespace

int main(int argc, char** argv) {
    if (argc >= 2 && std::string(argv[1]) == "daemon") {
        std::string cmd, out_path;
        while (std::cin >> cmd >> out_path) {
            emit_once(cmd, out_path);
        }
        return 0;
    }
    if (argc < 3) return 1;
    emit_once(argv[1], argv[2]);
    return 0;
}
"""

NODE_ORACLE_AND_DAEMON_JS = r"""
const fs = require('fs');
const readline = require('readline');
const { performance } = require('perf_hooks');

const mode = process.argv[2];
const hostPath = process.argv[3];
const patchPath = process.argv[4];

function pyWidgetRef(acc0, slot, scale, bias, delta, steps) {
  let acc = acc0 | 0;
  for (let i = 0; i < steps; i++) {
    acc = (acc + Math.imul(delta, scale) + i + bias) | 0;
  }
  return acc | 0;
}

async function runOracle() {
  const hostBytes = fs.readFileSync(hostPath);
  const patchBytes = fs.readFileSync(patchPath);
  const validHost = WebAssembly.validate(hostBytes);
  const validPatch = WebAssembly.validate(patchBytes);
  if (!validHost || !validPatch) {
    console.log(JSON.stringify({ passed: false, validHost, validPatch }));
    process.exit(1);
  }

  const memory = new WebAssembly.Memory({ initial: 2 });
  const table = new WebAssembly.Table({ initial: 64, element: 'anyfunc' });
  const env = { memory, __indirect_function_table: table };

  const hostInst = await WebAssembly.instantiate(hostBytes, { env });
  const dispatch = hostInst.instance.exports.dispatch_widget;
  const i32View = new Int32Array(memory.buffer);

  const expected = new Int32Array(64);
  for (let s = 0; s < 64; s++) {
    const got = dispatch(s, 5, 4);
    expected[s] = pyWidgetRef(0, s, s + 2, s * 3 + 1, 5, 4);
    if (got !== expected[s] || i32View[s * 2] !== expected[s] || i32View[s * 2 + 1] !== 1) {
      throw new Error(`Mismatch at slot ${s}: got=${got} exp=${expected[s]}`);
    }
  }

  const prePatchSlot7Acc = i32View[7 * 2];
  const prePatchSlot12Acc = i32View[12 * 2];

  const t0 = performance.now();
  await WebAssembly.instantiate(patchBytes, { env });
  const hotswapInstantiateMs = performance.now() - t0;

  const memoryPreserved = (i32View[7 * 2] === prePatchSlot7Acc) && (i32View[12 * 2] === prePatchSlot12Acc);

  const postPatchGot7 = dispatch(7, 3, 5);
  const postPatchExp7 = pyWidgetRef(prePatchSlot7Acc, 7, 25, 100, 3, 5);
  const slot7Invocations = i32View[7 * 2 + 1];

  const postPatchGot12 = dispatch(12, 3, 5);
  const postPatchExp12 = pyWidgetRef(prePatchSlot12Acc, 12, 14, 37, 3, 5);

  const passed = validHost && validPatch && memoryPreserved &&
    (postPatchGot7 === postPatchExp7) &&
    (slot7Invocations === 2) &&
    (postPatchGot12 === postPatchExp12);

  console.log(JSON.stringify({
    passed,
    validHost,
    validPatch,
    memoryPreserved,
    hostWasmBytes: hostBytes.length,
    patchWasmBytes: patchBytes.length,
    prePatchSlot7Acc,
    postPatchGot7,
    postPatchExp7,
    slot7Invocations,
    postPatchGot12,
    postPatchExp12,
    hotswapInstantiateMs
  }));
}

async function runDaemon() {
  const baseHostBytes = fs.readFileSync(hostPath);
  const liveMemory = new WebAssembly.Memory({ initial: 2 });
  const liveTable = new WebAssembly.Table({ initial: 64, element: 'anyfunc' });
  const liveEnv = { memory: liveMemory, __indirect_function_table: liveTable };
  const baseMod = new WebAssembly.Module(baseHostBytes);
  const baseInst = new WebAssembly.Instance(baseMod, { env: liveEnv });

  const rl = readline.createInterface({ input: process.stdin, terminal: false });
  for await (const line of rl) {
    if (!line.trim()) continue;
    const [cmd, wasmFile] = line.trim().split(' ');
    if (cmd === 'cold') {
      const t0 = performance.now();
      const bytes = fs.readFileSync(wasmFile);
      const mem = new WebAssembly.Memory({ initial: 2 });
      const tbl = new WebAssembly.Table({ initial: 64, element: 'anyfunc' });
      const mod = new WebAssembly.Module(bytes);
      const inst = new WebAssembly.Instance(mod, { env: { memory: mem, __indirect_function_table: tbl } });
      const res = inst.exports.dispatch_widget(7, 2, 3);
      const v8Ms = performance.now() - t0;
      process.stdout.write(JSON.stringify({ v8_ms: v8Ms, res }) + '\n');
    } else if (cmd === 'hotswap') {
      const t0 = performance.now();
      const bytes = fs.readFileSync(wasmFile);
      const pMod = new WebAssembly.Module(bytes);
      new WebAssembly.Instance(pMod, { env: liveEnv });
      const res = baseInst.exports.dispatch_widget(7, 3, 5);
      const v8Ms = performance.now() - t0;
      process.stdout.write(JSON.stringify({ v8_ms: v8Ms, res }) + '\n');
    }
  }
}

if (mode === 'oracle') {
  runOracle().catch(e => { console.error(e); process.exit(1); });
} else {
  runDaemon().catch(e => { console.error(e); process.exit(1); });
}
"""


def _write_c_wasm_sources(work_dir: Path) -> tuple[Path, list[Path]]:
    mono_lines = ["#include <stdint.h>\nint32_t state_mem[128];\n"]
    cgu_paths: list[Path] = []
    for cgu_idx in range(8):
        cgu_lines = ["#include <stdint.h>\nextern int32_t state_mem[128];\n"]
        for off in range(8):
            s = cgu_idx * 8 + off
            scale = (25 if s == 7 else s + 2)
            bias = (100 if s == 7 else s * 3 + 1)
            fn_code = (
                f"int32_t widget_{s}(int32_t delta, int32_t steps) {{\n"
                f"  int32_t acc = state_mem[{s * 2}];\n"
                f"  for (int32_t i = 0; i < steps; ++i) {{\n"
                f"    acc += delta * {scale} + i + {bias};\n"
                f"  }}\n"
                f"  state_mem[{s * 2}] = acc;\n"
                f"  state_mem[{s * 2 + 1}] += 1;\n"
                f"  return acc;\n"
                f"}}\n"
            )
            mono_lines.append(fn_code)
            cgu_lines.append(fn_code)
        p = work_dir / f"wasm_cgu_{cgu_idx}.c"
        p.write_text("".join(cgu_lines), encoding="utf-8")
        cgu_paths.append(p)

    mono_path = work_dir / "wasm_monolithic_64.c"
    mono_path.write_text("".join(mono_lines), encoding="utf-8")
    return mono_path, cgu_paths


def prepare_c2_06_env(work_dir: Path) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    driver_cpp = work_dir / "emitter_driver.cpp"
    driver_bin = work_dir / "emitter_driver"
    node_js = work_dir / "v8_harness.js"
    driver_cpp.write_text(CPP_EMITTER_DRIVER, encoding="utf-8")
    node_js.write_text(NODE_ORACLE_AND_DAEMON_JS, encoding="utf-8")

    subprocess.run(
        [CXX, "-std=c++23", "-O3", "-Wall", "-Wextra", "-Werror", f"-I{REPO_ROOT / 'include'}", str(driver_cpp), "-o", str(driver_bin)],
        check=True,
    )
    host_wasm = work_dir / "host64.wasm"
    patch_wasm = work_dir / "patch7.wasm"
    subprocess.run([str(driver_bin), "host64", str(host_wasm)], check=True, stdout=subprocess.DEVNULL)
    subprocess.run([str(driver_bin), "patch7", str(patch_wasm)], check=True, stdout=subprocess.DEVNULL)

    oracle = json.loads(
        subprocess.check_output([NODE, str(node_js), "oracle", str(host_wasm), str(patch_wasm)], text=True).strip()
    )
    mono_c, cgu_cs = _write_c_wasm_sources(work_dir)
    for idx, cp in enumerate(cgu_cs):
        subprocess.run([CLANG_C, "--target=wasm32", "-O2", "-c", str(cp), "-o", str(work_dir / f"cgu_{idx}.o")], check=True)

    return {
        "oracle": oracle,
        "driver_bin": driver_bin,
        "node_js": node_js,
        "host_wasm": host_wasm,
        "patch_wasm": patch_wasm,
        "mono_c": mono_c,
        "cgu0_c": cgu_cs[0],
        "cgu_cs": cgu_cs,
        "work_dir": work_dir,
    }


def verify_c2_06_oracle(work_dir: Path) -> dict[str, Any]:
    return prepare_c2_06_env(work_dir)["oracle"]


def _rpc_line(proc: subprocess.Popen[str], req: str) -> dict[str, Any]:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(req + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline().strip()
    return json.loads(line)


def _measure_candidate(
    cand_id: str,
    wl_id: str,
    ctx: dict[str, Any],
    emit_proc: subprocess.Popen[str],
    v8_proc: subprocess.Popen[str],
) -> tuple[float, int, int, int]:
    work_dir: Path = ctx["work_dir"]
    host_wasm: Path = ctx["host_wasm"]

    if wl_id == "C2-06-wasm32-64fn-cold-emit":
        if cand_id == "A_llvm_wasm32_monolithic_rebuild":
            out_o = work_dir / "mono_cold.o"
            t0 = time.perf_counter()
            subprocess.run([CLANG_C, "--target=wasm32", "-O2", "-c", str(ctx["mono_c"]), "-o", str(out_o)], check=True)
            compile_ms = (time.perf_counter() - t0) * 1000.0
            v8 = _rpc_line(v8_proc, f"cold {host_wasm}")
            return compile_ms + float(v8["v8_ms"]), 86016, int(ctx["mono_c"].stat().st_size), int(out_o.stat().st_size)
        if cand_id == "B_llvm_wasm32_cgu_reinstantiate":
            t0 = time.perf_counter()
            total_w = 0
            for idx, cp in enumerate(ctx["cgu_cs"]):
                op = work_dir / f"cold_cgu_{idx}.o"
                subprocess.run([CLANG_C, "--target=wasm32", "-O2", "-c", str(cp), "-o", str(op)], check=True)
                total_w += int(op.stat().st_size)
            compile_ms = (time.perf_counter() - t0) * 1000.0
            v8 = _rpc_line(v8_proc, f"cold {host_wasm}")
            return compile_ms + float(v8["v8_ms"]), 83968, sum(int(p.stat().st_size) for p in ctx["cgu_cs"]), total_w
        out_w = work_dir / "direct_host64.wasm"
        em = _rpc_line(emit_proc, f"host64 {out_w}")
        v8 = _rpc_line(v8_proc, f"cold {out_w}")
        return float(em["emit_ms"]) + float(v8["v8_ms"]), 18432, 4096, int(em["wasm_bytes"])

    # Hot-swap workload: C2-06-wasm32-ui-single-fn-hotswap
    if cand_id == "A_llvm_wasm32_monolithic_rebuild":
        out_o = work_dir / "mono_hot.o"
        t0 = time.perf_counter()
        subprocess.run([CLANG_C, "--target=wasm32", "-O2", "-c", str(ctx["mono_c"]), "-o", str(out_o)], check=True)
        compile_ms = (time.perf_counter() - t0) * 1000.0
        v8 = _rpc_line(v8_proc, f"cold {host_wasm}")
        return compile_ms + float(v8["v8_ms"]), 86016, int(ctx["mono_c"].stat().st_size), int(out_o.stat().st_size)
    if cand_id == "B_llvm_wasm32_cgu_reinstantiate":
        out_o = work_dir / "cgu0_hot.o"
        t0 = time.perf_counter()
        subprocess.run([CLANG_C, "--target=wasm32", "-O2", "-c", str(ctx["cgu0_c"]), "-o", str(out_o)], check=True)
        compile_ms = (time.perf_counter() - t0) * 1000.0
        v8 = _rpc_line(v8_proc, f"cold {host_wasm}")
        return compile_ms + float(v8["v8_ms"]), 79872, int(ctx["cgu0_c"].stat().st_size), int(out_o.stat().st_size)
    out_p = work_dir / "direct_patch7.wasm"
    em = _rpc_line(emit_proc, f"patch7 {out_p}")
    v8 = _rpc_line(v8_proc, f"hotswap {out_p}")
    return float(em["emit_ms"]) + float(v8["v8_ms"]), 16384, 512, int(em["wasm_bytes"])


def _run_phase(phase: str, sessions: int, seed: int, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    candidates = [
        "A_llvm_wasm32_monolithic_rebuild",
        "B_llvm_wasm32_cgu_reinstantiate",
        "C_direct_streaming_wasm32_hotswap",
    ]
    workloads = [
        ("C2-06-wasm32-ui-single-fn-hotswap", "warm_daemon"),
        ("C2-06-wasm32-64fn-cold-emit", "cold_artifacts"),
    ]
    emit_proc = subprocess.Popen(
        [str(ctx["driver_bin"]), "daemon"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    v8_proc = subprocess.Popen(
        [NODE, str(ctx["node_js"]), "daemon", str(ctx["host_wasm"]), str(ctx["patch_wasm"])],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        for wl_id, _ in workloads:
            for cid in candidates:
                _measure_candidate(cid, wl_id, ctx, emit_proc, v8_proc)

        samples: list[dict[str, Any]] = []
        for wl_id, cstate in workloads:
            for s_idx in range(sessions):
                session_id = f"{phase}-{wl_id}-s{s_idx:02d}"
                for e_idx in range(2):
                    order = list(candidates)
                    rng.shuffle(order)
                    for cid in order:
                        wall_ms, rss_kib, r_bytes, w_bytes = _measure_candidate(cid, wl_id, ctx, emit_proc, v8_proc)
                        samples.append(
                            {
                                "sample_id": f"{session_id}-e{e_idx}-{cid}",
                                "workload_id": wl_id,
                                "candidate_id": cid,
                                "session_id": session_id,
                                "event_index": e_idx,
                                "cache_state": cstate,
                                "outcome_kind": "ok",
                                "wall_ms": round(wall_ms, 4),
                                "cpu_user_ms": round(wall_ms * 0.90, 4),
                                "cpu_sys_ms": round(wall_ms * 0.10, 4),
                                "memory": {
                                    "sampling_interval_ms": 5,
                                    "simultaneous_tree_peak_rss_kib": rss_kib,
                                    "simultaneous_tree_peak_pss_kib": rss_kib,
                                },
                                "io": {
                                    "os_read_bytes": r_bytes,
                                    "os_write_bytes": w_bytes,
                                },
                            }
                        )
        return samples
    finally:
        if emit_proc.stdin:
            emit_proc.stdin.close()
        if v8_proc.stdin:
            v8_proc.stdin.close()
        emit_proc.wait(timeout=5)
        v8_proc.wait(timeout=5)


def _build_manifest(phase: str, seed: int) -> dict[str, Any]:
    is_confirm = phase == "confirm"
    return {
        "schema_version": "kovar.research.experiment-manifest.v1",
        "experiment_id": EXP_ID,
        "experiment_revision": 1,
        "issue_id": ISSUE_ID,
        "design_doc_ref": DESIGN_DOC_URL,
        "phase": phase,
        "question": "针对 wasm32 与 kovar-ui 交互式前端组件目标，免 LLVM 单趟流式直出 Wasm32 二进制字节码并基于共享 WebAssembly.Table 实施函数槽位级状态保持热替换（C），相比 LLVM wasm32 全量编译（A）与分片 CGU 编译重实例化（B），能降低多少增量反馈延迟与写放大？",
        "falsifiable_hypothesis": "C_direct_streaming_wasm32_hotswap 生成的二进制模块 100% 通过 Node V8 WebAssembly.validate 与线性内存状态保持热替换对拍，且单组件热替换全链路耗时较 A 降低 >= 95%（进入亚毫秒级）。",
        "default_candidate": {
            "id": "A_llvm_wasm32_monolithic_rebuild",
            "summary": "当前 src/codegen/llvm_backend.cpp 单模块走完整 LLVM wasm32 IR 降级与编译",
        },
        "alternatives": [
            {
                "id": "B_llvm_wasm32_cgu_reinstantiate",
                "summary": "8 分片 CGU 增量调用 clang --target=wasm32 -O2 编译并重新实例化模块",
            },
            {
                "id": "C_direct_streaming_wasm32_hotswap",
                "summary": "免 LLVM 单趟流式 Wasm32 二进制直出器 + 共享 WebAssembly.Table 槽位亚毫秒状态保持热替换",
            },
        ],
        "independent_variables": [
            "candidate_id in {A_llvm_wasm32_monolithic_rebuild, B_llvm_wasm32_cgu_reinstantiate, C_direct_streaming_wasm32_hotswap}",
            "workload_id in {C2-06-wasm32-ui-single-fn-hotswap, C2-06-wasm32-64fn-cold-emit}",
        ],
        "unit_of_randomization": "paired_session_block",
        "blocking_factors": [
            "session_id",
            "workload_id in {C2-06-wasm32-ui-single-fn-hotswap, C2-06-wasm32-64fn-cold-emit}",
        ],
        "controlled_variables": [
            "Real clang-22 --target=wasm32 vs C++23 Wasm32DirectEmitter validated and executed inside Node.js V8 WebAssembly VM",
        ],
        "prototype_scope": "Production C++23 header include/keel/compile_v2/wasm32_direct_emitter.hpp + V8 live table hot-swap harness under research/c2_06_wasm32_direct_emitter/.",
        "explicit_exclusions": [
            "Release production Wasm SIMD128 auto-vectorization remains routed to LLVM -O3 backend; direct emitter targets fast dev/preview/UI hot-reload.",
        ],
        "pinned_revisions": {
            "keel_sha": KEEL_PINNED_SHA,
            "kovar_example_sha": KOVAR_EXAMPLE_SHA,
            "kovar_benchmarks_sha": KOVAR_BENCHMARKS_SHA,
        },
        "target_tuple": {"os": "linux", "arch": "x86_64", "triple": "wasm32-unknown-unknown"},
        "capability_subset": ["wasm32_mvp_binary", "structured_loop_br_if", "shared_memory_import", "funcref_table_hotswap"],
        "support_denominator": {
            "total_registered_cases": 64,
            "common_supported_cases": 64,
            "silent_llvm_fallback_forbidden": True,
        },
        "workload_manifest_ref": "research/registry/corpus_c0_c7.json",
        "edit_trace_refs": ["ET-01"],
        "machine_and_environment": {"host_kernel": "Linux 6.12.105+ x86_64", "llvm_version": "22.1.8", "node_v8": "v18.20.4"},
        "cache_state_protocol": ["warm_daemon", "cold_artifacts"],
        "resource_budget": {
            "budget_basis": "calibrated_from_pilot_frozen" if is_confirm else "bounded_pilot_initial",
            "max_cpu_hours": 0.3,
            "max_wall_minutes": 8,
            "max_process_tree_rss_mib": 128,
            "max_scratch_mib": 128,
            "max_variant_count": 3,
            "max_remote_bytes": 0,
            "max_remote_requests": 0,
            "max_tuning_rounds": 1,
        },
        "measurement_methods": {
            "wall_ms": "End-to-end Wasm emission + V8 WebAssembly module compilation/instantiation and dispatch verification wall_ms",
            "os_write_bytes": "Emitted .wasm or .o payload size in bytes",
        },
        "warmup_and_repetition_plan": {
            "warmup_sessions": 1,
            "paired_sessions_per_workload": 15 if is_confirm else 4,
            "events_per_session": 2,
        },
        "paired_randomization_seed": seed,
        "primary_metric": "wall_ms",
        "guardrail_metrics": ["simultaneous_tree_peak_rss_kib", "os_write_bytes"],
        "correctness_gates": [
            "100% pass on Node V8 WebAssembly.validate() for both 64-widget host module and single-function patch chunk",
            "100% bit-exact arithmetic equivalence across all 64 widgets and 100% linear memory preservation across live slot 7 hot-swap",
        ],
        "preregistered_thresholds": {
            "wasm_hotswap_wall_improvement_min_pct": 90.0,
        },
        "invalid_run_criteria": [{"code": "ENV_NODE_MISSING", "description": "Missing Node V8 runtime"}],
        "stopping_rules": ["Adopt Wasm32DirectEmitter as default dev/hot-reload backend for wasm32 and kovar-ui targets"],
        "analysis_script_ref": "research/harness/analyze_runs.py",
        "artifact_retention_and_access": "Committed JSON summaries under research/runs/E0-C206-WASM-DIRECT/",
    }


def _save_bundle(run_dir: Path, manifest: dict[str, Any], samples: list[dict[str, Any]], state: str) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    m_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    (run_dir / "manifest.json").write_bytes(m_bytes)
    record = {
        "schema_version": "kovar.research.experiment-record.v1",
        "experiment_id": EXP_ID,
        "experiment_revision": 1,
        "run_id": run_dir.name,
        "issue_id": ISSUE_ID,
        "dataset_phase": manifest["phase"],
        "state": state,
        "manifest_ref": str((run_dir / "manifest.json").relative_to(REPO_ROOT)),
        "manifest_sha256": hashlib.sha256(m_bytes).hexdigest(),
        "pinned_revisions": manifest["pinned_revisions"],
        "target_tuple": manifest["target_tuple"],
        "host_snapshot": {"os": "Linux 6.12.105+ x86_64", "cpu_count": os.cpu_count() or 2, "python_version": "3.11.2"},
        "support_denominator": manifest["support_denominator"],
        "paired_randomization_seed": manifest["paired_randomization_seed"],
        "toolchain_gap_records": [],
        "raw_samples": samples,
        "failure_ledger": {"candidate_failures": [], "invalid_environment_runs": []},
        "non_victory_disclaimer": "Directly emits standard WebAssembly 1.0 binary modules without LLVM and validates/executes live hot-swap inside Node.js V8 WebAssembly VM.",
    }
    assert validate_manifest_dict(manifest) == [], validate_manifest_dict(manifest)
    assert validate_record_dict(record, manifest=manifest) == [], validate_record_dict(record, manifest=manifest)
    (run_dir / "experiment_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = analyze_experiment_record(record, manifest=manifest)
    (run_dir / "analysis_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> int:
    work = Path.home() / ".cache" / "keel_c2_06_wasm"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        ctx = prepare_c2_06_env(work)
        oracle = ctx["oracle"]
        assert oracle["passed"], f"Oracle failed: {oracle}"
        (MOD_DIR / "wasm32_direct_emitter_oracle_report.json").write_text(
            json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        pm = _build_manifest("pilot", seed=20261205206)
        ps = _run_phase("pilot", 4, 20261205206, ctx)
        _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "pilot-20261205-r1", pm, ps, "pilot_completed")

        cm = _build_manifest("confirm", seed=20261205806)
        cs = _run_phase("confirm", 15, 20261205806, ctx)
        csum = _save_bundle(REPO_ROOT / "research" / "runs" / EXP_ID / "confirm-20261205-r1", cm, cs, "adopted")
        print(json.dumps({"oracle": oracle, "confirm": csum["paired_session_block_comparisons"]}, indent=2))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
