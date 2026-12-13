import assert from "node:assert/strict"
import {spawnSync} from "node:child_process"
import {mkdtemp, readFile, rm, writeFile} from "node:fs/promises"
import {tmpdir} from "node:os"
import {join} from "node:path"
import test from "node:test"
import {fileURLToPath} from "node:url"

import {createTraceRecorder} from "../../runtime/wasm/loader/keel-trace-recorder.mjs"

const root = fileURLToPath(new URL("../../", import.meta.url))
const noCaller = 0xffffffff

function run(binary, args) {
  const result = spawnSync(binary, args, {encoding: "utf8"})
  assert.ifError(result.error)
  assert.equal(result.status, 0, [binary, ...args, result.stdout, result.stderr].join(" "))
}

function wasmClang() {
  if (process.env.CLANG) return process.env.CLANG
  const candidates = ["clang", "clang-23"]
  if (process.env.LLVM_ROOT) candidates.push(join(process.env.LLVM_ROOT, "bin", "clang"))
  if (process.platform === "darwin") {
    candidates.push("/opt/homebrew/opt/llvm/bin/clang", "/usr/local/opt/llvm/bin/clang")
  }
  for (const compiler of candidates) {
    const targets = spawnSync(compiler, ["--print-targets"], {encoding: "utf8"})
    if (targets.status === 0 && /\bwasm32\b/.test(targets.stdout)) return compiler
  }
  assert.fail("set CLANG to a compiler with the wasm32 target")
}

function wasmLinker() {
  if (process.env.WASM_LD) return process.env.WASM_LD
  const candidates = ["wasm-ld", "wasm-ld-23", "wasm-ld-22",
    "/usr/lib/llvm-23/bin/wasm-ld", "/usr/lib/llvm-22/bin/wasm-ld",
    "/opt/homebrew/opt/lld/bin/wasm-ld", "/usr/local/opt/lld/bin/wasm-ld"]
  if (process.env.LLVM_ROOT) candidates.unshift(join(process.env.LLVM_ROOT, "bin", "wasm-ld"))
  for (const linker of candidates) {
    if (spawnSync(linker, ["--version"]).status === 0) return linker
  }
  assert.fail("set WASM_LD to an executable wasm-ld")
}

test("live WASM reports one first touch with its active caller across interaction phases", async () => {
  const work = await mkdtemp(join(tmpdir(), "keel-trace-"))
  try {
    const harness = join(work, "harness.c")
    const binary = join(work, "trace.wasm")
    await writeFile(harness, `
#include "keel/runtime/rt_wasm_trace.h"
#define EXPORT __attribute__((visibility("default")))
static void paint(void) { keel_wasm_trace_leave(keel_wasm_trace_enter(1)); }
static void pdf(void) { keel_wasm_trace_leave(keel_wasm_trace_enter(65535)); }
EXPORT void boot(void) {
    uint32_t caller = keel_wasm_trace_enter(0);
    paint();
    paint();
    keel_wasm_trace_leave(caller);
}
EXPORT void open_editor(void) {
    uint32_t caller = keel_wasm_trace_enter(32);
    paint();
    keel_wasm_trace_leave(caller);
}
EXPORT void export_pdf(void) {
    uint32_t caller = keel_wasm_trace_enter(33);
    pdf();
    pdf();
    keel_wasm_trace_leave(caller);
}
EXPORT void cold_one(void) { keel_wasm_trace_leave(keel_wasm_trace_enter(4)); }
EXPORT void cold_two(void) { keel_wasm_trace_leave(keel_wasm_trace_enter(5)); }
EXPORT void overflow(void) {
    uint32_t caller = keel_wasm_trace_enter(65536);
    paint();
    keel_wasm_trace_leave(caller);
}
`)
    const args = ["--target=wasm32-unknown-unknown", "-std=c11", "-ffreestanding", "-fno-builtin",
      "-Oz", "-Wall", "-Wextra", "-Werror", "-I" + join(root, "runtime/abi/include")]
    const clang = wasmClang()
    const sources = [harness, join(root, "runtime/native/rt_wasm_trace.c")]
    const objects = sources.map((source, index) => {
      const object = join(work, `trace-${index}.o`)
      run(clang, [...args, "-c", source, "-o", object])
      return object
    })
    run(wasmLinker(), ["--no-entry", "--export-dynamic", ...objects, "-o", binary])

    let tick = 100
    const recorder = createTraceRecorder({symbols: {build_id: "fixture"}, now: () => tick})
    const imports = recorder.imports()
    const recordHit = imports["keel:trace"].hit
    const hostCalls = []
    imports["keel:trace"].hit = (fnId, callerId) => {
      hostCalls.push([fnId >>> 0, callerId >>> 0])
      recordHit(fnId, callerId)
    }
    const {instance: {exports}} = await WebAssembly.instantiate(await readFile(binary), imports)
    tick = 101
    exports.boot()
    exports.boot()
    tick = 110
    recorder.markPhase("open_editor")
    tick = 111
    exports.open_editor()
    tick = 120
    recorder.markPhase("export_pdf")
    tick = 122
    exports.export_pdf()
    exports.export_pdf()
    tick = 130

    assert.deepEqual(hostCalls, [[0, noCaller], [1, 0], [32, noCaller], [33, noCaller], [65535, 33]])
    const trace = JSON.parse(recorder.exportTrace())
    assert.deepEqual(trace, {schema: "keel.wasm-trace.v1", build_id: "fixture",
      phases: [{name: "boot", start_ms: 0, end_ms: 10},
        {name: "open_editor", start_ms: 10, end_ms: 20},
        {name: "export_pdf", start_ms: 20, end_ms: 30}],
      hits: hostCalls.map(([fn_id, caller_fn_id], first_call_order) => ({fn_id, caller_fn_id,
        first_call_order, first_call_ms: [1, 1, 11, 22, 22][first_call_order],
        phase: ["boot", "boot", "open_editor", "export_pdf", "export_pdf"][first_call_order],
        phase_index: [0, 0, 1, 2, 2][first_call_order],
        hit_count: 1})),
      total_unique_functions: 5})

    exports.overflow()
    assert.equal(exports.keel_wasm_trace_overflowed(), 1)
    assert.equal(hostCalls.length, 5)
    exports.keel_wasm_trace_reset()
    assert.equal(exports.keel_wasm_trace_overflowed(), 0)
    exports.overflow()
    assert.deepEqual(hostCalls.at(-1), [1, 65536])
    exports.boot()
    assert.deepEqual(hostCalls.at(-1), [0, noCaller])
  } finally {
    await rm(work, {recursive: true, force: true})
  }
})

test("recorder preserves the first event when hosts repeat hits", () => {
  let tick = 20
  const recorder = createTraceRecorder({buildId: "fixture", now: () => tick})
  const {hit} = recorder.imports()["keel:trace"]
  hit(-2, -1)
  tick += 5
  const target = {}
  const api = recorder.installBrowserGlobal(target)
  assert.equal(api, target.__keelTrace)
  api.markPhase("settings")
  hit(-2, 42)
  assert.deepEqual(JSON.parse(api.downloadTrace()).hits, [{
    fn_id: 0xfffffffe, caller_fn_id: noCaller, first_call_order: 0,
    first_call_ms: 0, phase: "boot", phase_index: 0, hit_count: 2,
  }])
})
