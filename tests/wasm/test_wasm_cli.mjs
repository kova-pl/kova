import assert from "node:assert/strict"
import {spawnSync} from "node:child_process"
import {createHash} from "node:crypto"
import {existsSync} from "node:fs"
import {cp, mkdir, mkdtemp, readFile, readdir, rm, writeFile} from "node:fs/promises"
import {basename, dirname, join, resolve} from "node:path"
import test from "node:test"
import {fileURLToPath, pathToFileURL} from "node:url"
import {gzipSync} from "node:zlib"

const [target, ...compilers] = process.argv.slice(2)
const fixtures = fileURLToPath(new URL("fixtures/", import.meta.url))
const browserTarget = "wasm32-unknown-unknown"
const wasiClock = "wasi:clocks/monotonic-clock@0.2.0"
const decoder = new TextDecoder()
const hash = bytes => createHash("sha256").update(bytes).digest("hex")
const layeredGroups = {
  "layered-1": ["layered", "stage1ComptimeLoop", "genericHomes", "layeredCrypto", "projectSourceNamespace"],
  "layered-2": ["suppliedManifest", "externalCores", "externalBase", "trappedWaker", "engineTrappedWaker", "layeredBuffer", "incompleteModularRuntime"],
  "layered-3": ["nestedEagerImports", "selectiveImportedType", "entryResultLayouts"],
}
const layeredOriginalOrder = [
  "layered", "suppliedManifest", "externalCores", "externalBase", "nestedEagerImports", "stage1ComptimeLoop",
  "selectiveImportedType", "genericHomes", "entryResultLayouts", "trappedWaker", "engineTrappedWaker",
  "layeredBuffer", "layeredCrypto",
  "projectSourceNamespace", "incompleteModularRuntime",
]
const layeredUnion = Object.values(layeredGroups).flat()
const layeredSelection = target === "layered"
  ? [...layeredUnion].sort((left, right) =>
      layeredOriginalOrder.indexOf(left) - layeredOriginalOrder.indexOf(right))
  : layeredGroups[target]
if (target.startsWith("layered-") && layeredSelection === undefined) {
  console.error(`unknown layered selector: ${target}`)
  process.exit(2)
}

function cli(compiler, args, cwd, env = {}) {
  const result = spawnSync(compiler, args, {
    cwd, encoding: "utf8",
    env: {...process.env, TMPDIR: cwd, TMP: cwd, TEMP: cwd,
      KOVA_CACHE_DIR: "", KEEL_GLOBAL_CACHE_DIR: join(cwd, "cas"),
      KEEL_LOCAL_CACHE_DIR: join(cwd, "local"), ...env},
  })
  assert.ifError(result.error)
  assert.equal(result.status, 0, `${compiler} ${args.join(" ")}\n${result.stdout}${result.stderr}`)
  return result
}

function build(compiler, input, output, cwd, extra, env = {}) {
  return cli(compiler, ["build", input, "--release", "-o", output, ...extra], cwd, env)
    .stderr.replaceAll("\r\n", "\n")
}

async function simulationCapabilities(compiler, work) {
  const output = join(work, "sim_caps.wasm")
  build(compiler, join(fixtures, "sim_caps.kova"), output, work,
    [`--target=${target}`, "--wasm-chunks=single", "--wasm-bridge=full", "--verify-llvm"])
  const module = await WebAssembly.compile(await readFile(output))
  const wasi = target === "wasm32-wasip2"
  assert.deepEqual(WebAssembly.Module.imports(module),
    wasi ? [{module: wasiClock, name: "now", kind: "function"}] : [])
  let calls = 0
  const {exports} = await WebAssembly.instantiate(module, {
    [wasiClock]: {now() { calls++; return 123456789n }},
  })

  // Zero the rt.debug.sim.Chaos record including the optional event sink.
  const pointer = exports.kova_wasm_alloc_bytes(target.startsWith("wasm64-") ? 112n : 112)
  const handle = BigInt(pointer)
  assert.notEqual(handle, 0n)
  const state = new DataView(exports.memory.buffer, Number(pointer), 112)
  new Uint8Array(state.buffer, state.byteOffset, state.byteLength).fill(0)
  state.setBigUint64(0, 42n, true)
  state.setBigUint64(8, 14695981039346656037n, true)
  assert.equal(exports.read_clock(handle), 1000001000n)
  assert.equal(exports.read_clock(handle), 1000002000n)
  assert.equal(BigInt.asUintN(64, exports.read_rng(handle)), 0xbdd732262feb6e95n)
  assert.equal(BigInt.asUintN(64, exports.read_rng(handle)), 0x28efe333b266f103n)
  assert.equal(state.getBigUint64(16, true), 2n, "clock dispatch count")
  assert.equal(state.getBigUint64(8, true), 0x05479a2269fc2a02n, "four-event FNV transcript")
  assert.equal(calls, 0)
  if (wasi) {
    assert.equal(exports.read_clock(0n), 123456789n)
    assert.equal(calls, 1)
  } else {
    assert.throws(() => exports.read_clock(0n), WebAssembly.RuntimeError)
  }
}

async function standalone(compiler, work, stage1) {
  const memory64 = target.startsWith("wasm64-")
  const word = memory64 ? BigInt : Number
  const source = join(work, "standalone.kova")
  let fixture = await readFile(join(fixtures, "standalone.kova"), "utf8")
  // The frozen Stage-0 needs legacy FFI, Option fallback and string concatenation.
  if (!stage1) fixture = fixture.replaceAll('extern "C"', 'extern "c"')
    .replace("Vec[String].new_in(arena)", "Vec[String].create()")
    .replaceAll(" ?? ", " orelse ")
    .replace('"shared collection " + ', '"shared collection " ++ ')
  await writeFile(source, fixture)
  const output = join(work, "standalone.wasm")
  const flags = [`--target=${target}`, "--wasm-chunks=single", "--wasm-bridge=full"]
  build(compiler, source, output, work, flags)

  const bytes = await readFile(output)
  assert.ok(WebAssembly.validate(bytes))
  const module = await WebAssembly.compile(bytes)
  // Disabled observers cannot query the clock. A bare live call traps in the
  // runtime, while WASI resolves it through the host.
  const imports = stage1 && target === "wasm32-wasip2"
    ? [{module: wasiClock, name: "now", kind: "function"}] : []
  assert.deepEqual(WebAssembly.Module.imports(module), imports)
  const {exports} = await WebAssembly.instantiate(module, {
    [wasiClock]: {now() { assert.fail("unexpected observer clock call") }},
  })
  assert.equal(exports.kova_fn_main(), 42n)

  const pointer = exports.kova_wasm_alloc_bytes(word(48))
  exports.german_strings(pointer)
  const memory = new Uint8Array(exports.memory.buffer)
  const address = Number(pointer)
  const german = new DataView(memory.buffer, address, 48)
  assert.equal(decoder.decode(memory.subarray(address, address + 23)), "abcdefghijklmnopqrstuvw")
  assert.equal(german.getUint8(23), 23, "23-byte German value stays inline")
  assert.equal(german.getUint8(47), 0x40, "24-byte German text uses a static view")
  assert.equal(german.getUint32(40, true), 24)
  const backing = Number(german.getBigUint64(24, true))
  assert.equal(decoder.decode(memory.subarray(backing, backing + 24)), "abcdefghijklmnopqrstuvwx")

  if (stage1) {
    memory[address] = 0
    assert.throws(() => exports.trap_through_helper(pointer), WebAssembly.RuntimeError)
    assert.equal(memory[address], 43, "a callee trap drains its caller's ordinary defer")
  }
  memory[address] = 0
  assert.throws(() => exports.trap_with_cleanup(pointer), WebAssembly.RuntimeError)
  assert.equal(memory[address], 42, "errdefer writes 41 before defer increments it")
  assert.equal(exports.kova_wasm_last_trap_kind(), 8)
  const message = Number(exports.kova_wasm_last_trap_message())
  assert.equal(decoder.decode(memory.subarray(message, memory.indexOf(0, message))), "wasm cleanup fixture")
  assert.throws(() => exports.trap_with_mutable_cleanup(pointer), WebAssembly.RuntimeError)
  assert.deepEqual([...memory.subarray(address, address + 2)], [42, 37])
  exports.kova_wasm_free_bytes(pointer)

  const bufferSource = join(work, "single-buffer.kova")
  const bufferOutput = join(work, "single-buffer.wasm")
  await writeFile(bufferSource, `import std.bytes.{Bytes}
fn main() -> i64 {
    let mut bytes = Bytes.${stage1 ? "try_with_capacity" : "owned_with_capacity"}(1) catch { return 0 }
    defer bytes.drop()
    let data = bytes.as_mut_ptr()
    let value: u8 = 42
    let fallback: u8 = 0
    unsafe { *data = value }
    bytes.set_len(1)
    return (bytes.at(0) ${stage1 ? "??" : "orelse"} fallback) as i64
}
`)
  build(compiler, bufferSource, bufferOutput, work, [`--target=${target}`, "--wasm-chunks=single"])
  const bufferModule = await WebAssembly.compile(await readFile(bufferOutput))
  assert.deepEqual(WebAssembly.Module.imports(bufferModule), [])
  assert.equal((await WebAssembly.instantiate(bufferModule)).exports.kova_fn_main(), 42n)
}

async function standaloneBridge(compiler, work) {
  const source = join(work, "pure.kova")
  const output = join(work, "pure.wasm")
  await writeFile(source, "fn main() -> i64 { return 42 }")
  const flags = [`--target=${target}`]
  build(compiler, source, output, work, flags, {KOVA_WASM_BRIDGE: ""})
  const pure = await readFile(output)
  assert.deepEqual(WebAssembly.Module.exports(await WebAssembly.compile(pure)).map(e => e.name).sort(),
    ["kova_fn_main", "memory"])
  // Reuse the output path to exercise both the no-op and link caches.
  build(compiler, source, output, work, [...flags, "--wasm-bridge=full"])
  const {instance: {exports}} = await WebAssembly.instantiate(await readFile(output))
  assert.equal(exports.kova_fn_main(), 42n)
  exports.kova_wasm_wake(0)
  assert.equal(exports.kova_wasm_step(), 0)
  const size = target.startsWith("wasm64-") ? 8n : 8
  const ptr = exports.kova_wasm_alloc_bytes(size)
  assert.ok(ptr)
  exports.kova_wasm_free_bytes(ptr)
  build(compiler, source, output, work, [...flags, "--wasm-bridge=none"], {KOVA_WASM_BRIDGE: "full"})
  assert.deepEqual(await readFile(output), pure)
}

async function standalonePruning(compiler, work, t) {
  const input = join(work, "pure.kova")
  await writeFile(input, "fn main() -> i64 { return 42 }")
  const targetArg = `--target=${browserTarget}`
  const output = join(work, "min-size.wasm")
  build(compiler, input, output, work, [targetArg, "-Oz", "--wasm-bridge=full"])
  const bytes = await readFile(output)
  const gzip = gzipSync(bytes).length
  const module = await WebAssembly.compile(bytes)
  assert.equal(WebAssembly.Module.customSections(module, "name").length, 0)
  const {exports} = await WebAssembly.instantiate(module)
  assert.equal(exports.kova_fn_main(), 42n)
  for (const bridge of ["alloc_bytes", "free_bytes", "wake", "step", "register_waker",
                        "last_trap_kind", "last_trap_message"])
    assert.equal(typeof exports[`kova_wasm_${bridge}`], "function")
  assert.ok(gzip <= 2048, `minimal standalone WASM weighs ${gzip} bytes gzip`)
  const debug = join(work, "min-size-debug.wasm")
  build(compiler, input, debug, work, [targetArg, "--opt=z", "--wasm-debug"])
  assert.equal(WebAssembly.Module.customSections(await WebAssembly.compile(await readFile(debug)), "name").length, 1)
  const small = join(work, "size.wasm")
  build(compiler, input, small, work, [targetArg, "--opt=s"])
  assert.ok(WebAssembly.validate(await readFile(small)))
  const trimmed = join(work, "min-size-no-bridge.wasm")
  build(compiler, input, trimmed, work, [targetArg, "-Oz"], {KOVA_WASM_BRIDGE: ""})
  const trimmedBytes = await readFile(trimmed)
  assert.ok(trimmedBytes.length < bytes.length - 512,
    `bridge-free module is ${trimmedBytes.length} bytes; full module is ${bytes.length}`)
  const trimmedModule = await WebAssembly.compile(trimmedBytes)
  const exported = WebAssembly.Module.exports(trimmedModule).map(item => item.name)
  assert.deepEqual(exported.sort(), ["kova_fn_main", "memory"])
  assert.equal((await WebAssembly.instantiate(trimmedModule)).exports.kova_fn_main(), 42n)
  // Pull the arena member out of the archive. Its C ABI must still work
  // without exposing the manager, DMA and island wrappers to JavaScript.
  const arena = join(work, "arena.kova")
  await writeFile(arena, `extern "C" fn keel_chunk_mgr_create(budget: i64) -> usize
extern "C" fn keel_chunk_mgr_dispose(manager: usize)
@export("probe")
fn probe() -> i64 {
    let manager = unsafe { keel_chunk_mgr_create(65536) }
    if manager == 0 { return 0 }
    unsafe { keel_chunk_mgr_dispose(manager) }
    return 42
}
`)
  for (const level of ["-Os", "-Oz"]) {
    build(compiler, arena, small, work, [targetArg, level, "--wasm-bridge=none"])
    const {instance} = await WebAssembly.instantiate(await readFile(small))
    assert.deepEqual(Object.keys(instance.exports).sort(), ["memory", "probe"])
    assert.equal(instance.exports.probe(), 42n)
    const {stdout} = cli(compiler, ["check", arena, targetArg, level, "--emit-llvm"], work)
    assert.match(stdout, /\boptsize\b/)
    assert.equal(/\bminsize\b/.test(stdout), level === "-Oz")
  }
  t.diagnostic(`-Oz standalone raw/gzip bytes: ${bytes.length}/${gzip}`)
  t.diagnostic(`bridge-free -Oz raw/gzip bytes: ${trimmedBytes.length}/${gzipSync(trimmedBytes).length}`)
}

async function mutableIsland(compiler, work, stage1) {
  const source = join(work, "island.kova")
  const output = join(work, "island.wasm")
  await writeFile(source, `import std.mem.{${stage1 ? "ByteSize, ArenaMgr, " : ""}MutIsland}
struct Box { value: i64 }

fn main() -> i64 {
    ${stage1 ? "let arena = ArenaMgr.create(ByteSize.b(65536))\n    defer arena.destroy()" : ""}
    let island = ${stage1 ? "MutIsland[Box].create_with_mgr(arena" :
      "MutIsland[Box].create(65536"}, Box { value: 19 })
    let result = island.with_mut(|box: ref mut Box| -> i64 {
        box.value += 23
        box.value
    })
    assert_eq(island.with_mut(|box: ref mut Box| -> i64 { box.value }), 42)
    let frozen = island.freeze()
    assert_eq(frozen.root().value, result)
    frozen.drop()
    return result
}
`)
  build(compiler, source, output, work, [`--target=${browserTarget}`])
  const {instance} = await WebAssembly.instantiate(await readFile(output))
  assert.equal(instance.exports.kova_fn_main(), 42n)
  if (stage1) {
    const removed = join(work, "removed.kova")
    await writeFile(removed, "import std.mem.{LocalGcMgr}\nfn main() { LocalGcMgr.create(1).drop() }\n")
    const rejected = spawnSync(compiler, ["check", removed, `--target=${browserTarget}`], {cwd: work, encoding: "utf8"})
    assert.equal(rejected.status, 1)
    assert.match(rejected.stderr, /LocalGcMgr/)

    const layeredOutput = join(work, "island-layered")
    build(compiler, source, layeredOutput, work, [`--target=${browserTarget}`, "--wasm-chunks=layered"])
    const bundle = await readBundle(layeredOutput)
    const core = logicalId(bundle, "keel_rt_core")
    assert.deepEqual(Object.keys(bundle.map.imports).filter(id => id.startsWith("keel:keel_rt_")), [core])
    assert.ok(WebAssembly.Module.exports(bundle.modules[core].module).some(item => item.name === "keel_island_freeze"))
    const {createLoader} = await import(pathToFileURL(join(layeredOutput, "keel-loader.mjs")).href)
    const loader = await createLoader(bundle.map, {
      fetch: name => Promise.resolve(new Response(bundle.files[name], {headers: {"Content-Type": "application/wasm"}})),
    })
    assert.equal(await loader.run(), 42n)
  }
}

async function wasip2Stdout(compiler, work) {
  const source = join(work, "stdout.kova")
  const output = join(work, "stdout.wasm")
  await writeFile(source, 'fn main() -> i64 {\n    println("WASI stdout")\n    return 42\n}\n')
  build(compiler, source, output, work, ["--target=wasm32-wasip2"])
  const cfgSource = join(work, "cfg.kova")
  await writeFile(cfgSource, '@cfg(target_os: "wasip2")\nfn answer() -> i64 { return 42 }\nfn main() -> i64 { return answer() }\n')
  for (const triple of ["wasm32-wasip2", "wasm32-unknown-wasip2"]) {
    const checked = spawnSync(compiler, ["check", cfgSource, `--target=${triple}`, "--emit-llvm"],
      {cwd: work, encoding: "utf8"})
    assert.ifError(checked.error)
    assert.equal(checked.status, 0, checked.stderr)
    assert.match(checked.stdout, /^target triple = "wasm32-unknown-wasip2"$/m)
  }
  await verifyWasip2Stdout(await readFile(output), "WASI stdout\n")
}

async function wasip2StructuredLogs(compiler, work) {
  const source = join(work, "structured-log.kova")
  const output = join(work, "structured-log.wasm")
  await writeFile(source, String.raw`
import std.obs.{Logger, LogFields, LogLevel}

fn main() -> i64 {
    let fields = LogFields.empty().str("route", "a \"quote\"\nnext").int("offset", -9223372036854775807 - 1)
    Logger.create(LogLevel.Info).warn("request failed", fields.bool_val("retry", false))
    return 42
}
`)
  build(compiler, source, output, work, ["--target=wasm32-wasip2", "--wasm-chunks=single"])
  const line = String.raw`[W] request failed "retry"=false "offset"=-9223372036854775808 "route"="a \"quote\"\x0anext"`
  await verifyWasip2Stdout(await readFile(output), line + "\n")
}

async function verifyWasip2Stdout(bytes, expected) {
  assert.ok(WebAssembly.validate(bytes))
  const module = await WebAssembly.compile(bytes)
  const stdout = "wasi:cli/stdout@0.2.0"
  const streams = "wasi:io/streams@0.2.0"
  const error = "wasi:io/error@0.2.0"
  const write = "[method]output-stream.blocking-write-and-flush"
  const dropStream = "[resource-drop]output-stream"
  const dropError = "[resource-drop]error"
  assert.deepEqual(WebAssembly.Module.imports(module).map(({module, name}) => `${module}/${name}`).sort(),
    [`${stdout}/get-stdout`, `${streams}/${write}`, `${streams}/${dropStream}`, `${error}/${dropError}`].sort())

  let memory, text = "", fail = false
  const closed = [], droppedErrors = []
  const {exports} = await WebAssembly.instantiate(module, {
    [stdout]: {"get-stdout": () => 7},
    [streams]: {
      [write](handle, address, length, result) {
        assert.equal(handle, 7)
        const view = new DataView(memory.buffer, result, 12)
        view.setUint8(0, Number(fail))
        if (fail) {
          view.setUint8(4, 0)
          view.setUint32(8, 19, true)
        } else {
          text += decoder.decode(new Uint8Array(memory.buffer, address, length))
        }
      },
      [dropStream]: handle => closed.push(handle),
    },
    [error]: {[dropError]: handle => droppedErrors.push(handle)},
  })
  memory = exports.memory
  assert.equal(exports.kova_fn_main(), 42n)
  assert.equal(text, expected)
  assert.deepEqual(closed, [7])
  fail = true
  assert.throws(exports.kova_fn_main, WebAssembly.RuntimeError)
  assert.deepEqual(closed, [7, 7])
  assert.deepEqual(droppedErrors, [19])
}

async function readBundle(dir) {
  const map = JSON.parse(await readFile(join(dir, "importmap.json")))
  const modules = {}
  const files = {}
  for (const [id, file] of Object.entries(map.imports)) {
    const bytes = await readFile(join(dir, file))
    assert.ok(WebAssembly.validate(bytes), file)
    const module = await WebAssembly.compile(bytes)
    assert.equal(WebAssembly.Module.customSections(module, "dylink.0").length, 1, file)
    assert.ok(WebAssembly.Module.imports(module).some(item => item.kind === "memory"), file)
    modules[id] = {file, bytes, sha256: hash(bytes), module}
    files[file] = bytes
  }
  return {dir, map, modules, files}
}

function logicalId(bundle, pkg) {
  const id = Object.keys(bundle.modules).find(name => name.startsWith(`keel:${pkg}@`))
  assert.ok(id, pkg)
  return id
}

async function runBundle(bundle, expected, t) {
  const {createLoader} = await import(pathToFileURL(join(bundle.dir, "keel-loader.mjs")).href)
  const requests = []
  let active = 0, peak = 0, waves = 0, failOnce
  const loader = await createLoader("https://keel.test/importmap.json", {
    async fetch(url) {
      const name = new URL(url).pathname.slice(1)
      if (name === "importmap.json") return Response.json(bundle.map)
      assert.ok(bundle.files[name], name)
      if (name === failOnce) {
        failOnce = undefined
        return new Response(null, {status: 503})
      }
      const bytes = bundle.files[name]
      const headers = {"Content-Type": "application/wasm"}
      requests.push(name)
      if (active++ === 0) ++waves
      peak = Math.max(peak, active)
      const body = new ReadableStream({
        start(controller) {
          controller.enqueue(bytes.subarray(0, 8))
          setTimeout(() => {
            --active
            controller.enqueue(bytes.subarray(8))
            controller.close()
          }, 20)
        },
      })
      return new Response(body, {headers})
    },
  })
  const route = logicalId(bundle, "route")
  const eager = [...bundle.map.preload[bundle.map.entry], bundle.map.entry]
  assert.ok(eager.includes(route), "the entry preloads its eager route")
  assert.ok(WebAssembly.Module.imports(bundle.modules[bundle.map.entry].module)
    .some(item => item.module === route && item.kind === "function"))
  const batch = eager.map(id => bundle.map.imports[id])

  if (t) {
    assert.deepEqual(await Promise.all([loader.run(), loader.run()]), [expected, expected])
    const runtime = await loader.ensureLoaded(logicalId(bundle, "keel_rt_core"))
    for (const name of ["wake", "step", "alloc_bytes", "free_bytes", "register_waker",
      "last_trap_kind", "last_trap_message"])
      assert.equal(typeof runtime["kova_wasm_" + name], "function", name)
    await loader.loadChunk(route, 0)
    assert.equal(runtime.kova_wasm_step(), 0)
    assert.deepEqual(requests, batch)
    assert.equal(peak, batch.length)
    assert.equal(waves - 1, 0, "every eager dependency fetch starts in the first batch")
    const count = requests.length
    assert.equal(await loader.run(), expected)
    assert.equal(requests.length, count, "warm call uses already installed chunks")
    t.diagnostic(`eager prefetch: ${count} distinct requests, peak concurrency ${peak}, ${waves - 1} waterfall rounds`)
  } else {
    failOnce = bundle.map.imports[route]
    await assert.rejects(loader.run())
    assert.equal(await loader.run(), expected, "a failed eager fetch permits retry")
  }
}

async function fileSizes(path) {
  const bytes = await readFile(path)
  return [bytes.length, gzipSync(bytes).length]
}

async function layered(compiler, work, t) {
  const app = join(work, "app")
  await cp(join(fixtures, "layered"), app, {recursive: true})
  const args = [`--target=${browserTarget}`, "--wasm-chunks=layered"]
  const env = {KOVA_DEBUG_WASM_CACHE: "1"}
  const out = join(app, "out")
  const firstLog = build(compiler, app, out, work, args, env)
  assert.match(firstLog, /\[wasm-cache\] miss std\.json/)
  const before = await readBundle(out)

  const coreBytes = before.modules[logicalId(before, "keel_rt_core")].bytes
  const stdBytes = before.modules[logicalId(before, "std_core")].bytes
  const coreGzip = gzipSync(coreBytes).length
  const stdGzip = gzipSync(stdBytes).length
  const totalGzip = coreGzip + stdGzip
  const budget = 8192
  const sizeReport = `L0 raw/gzip bytes: runtime ${coreBytes.length}/${coreGzip}, std_core ${stdBytes.length}/${stdGzip}, total ${coreBytes.length + stdBytes.length}/${totalGzip} (gzip limit ${budget})`
  t.diagnostic(sizeReport)
  await runBundle(before, 42n, t)
  const loader = await fileSizes(join(out, "keel-loader.mjs"))
  const host = await fileSizes(join(out, "keel-wasm-host.mjs"))
  assert.ok(loader[1] + host[1] < 3000, "combined loader transfer budget")
  t.diagnostic(`loader raw/gzip bytes: entry ${loader.join("/")}, host ${host.join("/")}, total ${loader[0] + host[0]}/${loader[1] + host[1]}`)

  const scores = join(app, "src", "scores.kova")
  await writeFile(scores, (await readFile(scores, "utf8")).replace("return 20", "return 21"))
  const editLog = build(compiler, app, out, work, args, env)
  assert.deepEqual(editLog.match(/\[wasm-cache\] miss [^\n]+/g), ["[wasm-cache] miss scores"])
  const edited = await readBundle(out)
  assert.deepEqual(Object.keys(edited.modules), Object.keys(before.modules))
  const changed = Object.keys(edited.modules).filter(id => before.modules[id].sha256 !== edited.modules[id].sha256)
  assert.deepEqual(changed, [logicalId(edited, "scores")])
  const renamed = Object.keys(edited.modules).filter(id => before.modules[id].file !== edited.modules[id].file)
  assert.deepEqual(renamed, changed)
  await runBundle(edited, 44n)

  const coldOutput = join(app, "cold-output")
  build(compiler, app, coldOutput, work, args, {
    KEEL_GLOBAL_CACHE_DIR: join(work, "empty-cas"), KEEL_LOCAL_CACHE_DIR: join(work, "empty-local"),
  })
  const rebuilt = await readBundle(coldOutput)
  for (const [id, chunk] of Object.entries(edited.modules))
    assert.equal(rebuilt.modules[id].sha256, chunk.sha256, `cold rebuild of ${id}`)

  const other = join(work, "other")
  await cp(join(fixtures, "layered"), other, {recursive: true})
  const otherManifest = join(other, "mod.kova")
  await writeFile(otherManifest, (await readFile(otherManifest, "utf8")).replace('"app"', '"other"'))
  const otherMain = join(other, "src", "main.kova")
  await writeFile(otherMain, (await readFile(otherMain, "utf8")).replace("package app", "package other"))
  await cp(scores, join(other, "src", "scores.kova"))
  const otherOut = join(other, "out")
  const otherLog = build(compiler, other, otherOut, work, args, {...env, KEEL_LOCAL_CACHE_DIR: join(other, "cache")})
  const secondProject = await readBundle(otherOut)
  assert.notEqual(secondProject.map.entry, edited.map.entry)
  for (const pkg of ["std.internal.opaque", "std.json", "scores"]) {
    const id = logicalId(edited, pkg)
    assert.ok(otherLog.includes(`[wasm-cache] hit ${pkg}\n`), otherLog)
    assert.equal(secondProject.modules[id].sha256, edited.modules[id].sha256)
  }
  t.diagnostic(`private edit changed 1 of ${Object.keys(edited.modules).length} chunks, cross-project CAS reused 3 L1 chunks`)
  assert.ok(totalGzip <= budget, sizeReport)
}

async function suppliedManifest(compiler, work) {
  const app = join(work, "manifest-app")
  await cp(join(fixtures, "layered"), app, {recursive: true})
  const args = [`--target=${browserTarget}`, "--wasm-chunks=layered"]
  const local = join(work, "local-base")
  build(compiler, app, local, work, args)
  const bundle = await readBundle(local)
  const packages = {}
  const baseURL = "https://static.example/base"
  for (const name of ["keel_rt_core", "std_core", "std.json"]) {
    const id = logicalId(bundle, name)
    const {file, sha256, bytes} = bundle.modules[id]
    assert.ok(file.endsWith(`.${sha256.slice(0, 16)}.wasm`))
    packages[name] = {
      logical_id: name === "std.json" ? "keel:std.json@pinned" : id,
      url: file, sha256, preload: bundle.map.preload[id],
      integrity: "sha256-" + createHash("sha256").update(bytes).digest("base64"),
    }
  }
  const manifest = join(work, "supplied.json")
  await writeFile(manifest, JSON.stringify({
    schema: "keel.wasm-static-manifest.v1", target: browserTarget, base_url: baseURL, packages,
  }))
  const out = join(work, "external-output")
  args.push(`--wasm-static-manifest=${manifest}`)
  const log = build(compiler, app, out, work, args, {
    KOVA_DEBUG_WASM_CACHE: "1", KEEL_GLOBAL_CACHE_DIR: join(work, "external-cas"),
  })
  assert.doesNotMatch(log, /\[wasm-cache\] (?:hit|miss) (?:keel_rt_core|std_core|std\.json)\n/)
  const map = JSON.parse(await readFile(join(out, "importmap.json")))
  const files = Object.values(map.imports).filter(file => !file.startsWith(baseURL))
  assert.deepEqual((await readdir(out)).sort(), [...files, "importmap.json"].sort())
  for (const pack of Object.values(packages)) {
    assert.equal(map.imports[pack.logical_id], `${baseURL}/${pack.url}`)
    assert.equal(map.integrity[pack.logical_id], pack.integrity)
  }
  const {createLoader} = await import(pathToFileURL(join(local, "keel-loader.mjs")).href)
  const loader = await createLoader(map, {
    async fetch(url, {integrity}) {
      const external = url.startsWith(baseURL)
      const bytes = external ? bundle.files[basename(url)] : await readFile(join(out, url))
      assert.equal(integrity, external ? "sha256-" + createHash("sha256").update(bytes).digest("base64") : undefined)
      return new Response(bytes, {headers: {"Content-Type": "application/wasm"}})
    },
  })
  assert.equal(await loader.run(), 42n)
  const mirror = "https://mirror.example/"
  const check = JSON.parse(cli(compiler, ["check", app, ...args, `--wasm-base-url=${mirror}`], work).stdout)
  assert.deepEqual(check.integrity, map.integrity)
  for (const pack of Object.values(packages)) assert.equal(check.imports[pack.logical_id], mirror + pack.url)
  for (const id of [bundle.map.entry, logicalId(bundle, "std_core"), packages.keel_rt_core.logical_id]) {
    const collision = join(work, "collision")
    const conflicting = {keel_rt_core: packages.keel_rt_core,
      "std.json": {...packages["std.json"], logical_id: id, preload: []}}
    await writeFile(manifest, JSON.stringify({
      schema: "keel.wasm-static-manifest.v1", target: browserTarget, packages: conflicting,
    }))
    const result = spawnSync(compiler, ["build", app, "--release", "-o", collision, ...args], {
      cwd: work, encoding: "utf8", env: {...process.env, KOVA_DEBUG_WASM_CACHE: "1"},
    })
    assert.ifError(result.error)
    assert.notEqual(result.status, 0)
    assert.ok(result.stderr.includes("duplicate Wasm logical ID " + id), result.stderr)
    assert.doesNotMatch(result.stderr, /\[wasm-cache\]/)
    assert.ok(!existsSync(collision))
  }
}

async function externalCores(compiler, work) {
  const input = join(work, "consumer.kova")
  await writeFile(input, `package consumer
extern "C" fn keel_bytes_create(capacity: i64) -> i64
extern "C" fn keel_bytes_destroy(handle: i64)
fn main() -> i64 {
    let handle = unsafe { keel_bytes_create(1) }
    if handle == 0 { return 0 }
    unsafe { keel_bytes_destroy(handle) }
    return 42
}
`)
  const flags = [`--target=${browserTarget}`, "--wasm-chunks=layered"]
  const local = join(work, "cores")
  build(compiler, input, local, work, flags)
  const bundle = await readBundle(local)
  const packages = {}
  for (const name of ["keel_rt_core", "std_core"]) {
    const id = logicalId(bundle, name)
    const {file, bytes} = bundle.modules[id]
    packages[name] = {
      logical_id: name === "std_core" ? "custom:std@2" : id,
      url: file, preload: bundle.map.preload[id],
      integrity: "sha256-" + createHash("sha256").update(bytes).digest("base64"),
    }
  }
  const manifest = join(work, "cores.json")
  await writeFile(manifest, JSON.stringify({
    schema: "keel.wasm-static-manifest.v1", target: browserTarget, packages,
  }))
  const out = join(work, "consumer")
  build(compiler, input, out, work, [...flags, `--wasm-static-manifest=${manifest}`])
  const map = JSON.parse(await readFile(join(out, "importmap.json")))
  const {createLoader} = await import(pathToFileURL(join(local, "keel-loader.mjs")).href)
  const loader = await createLoader(map, {
    fetch: async file => new Response(file === map.imports[map.entry]
      ? await readFile(join(out, file)) : bundle.files[file], {headers: {"Content-Type": "application/wasm"}}),
  })
  assert.equal(await loader.run(), 42n)
}

async function externalBase(compiler, work, t, stage1) {
  const base = join(work, "base")
  const baseURL = "https://static.example/keel/v1"
  const targetArg = `--target=${browserTarget}`
  const buildEnv = {KOVA_DEBUG_WASM_CACHE: "1"}
  const invalid = spawnSync(compiler, ["wasm", "pack-base", targetArg, "--out", base, "--include=gc"],
    {cwd: work, encoding: "utf8"})
  assert.equal(invalid.status, 1)
  assert.match(invalid.stderr, /unknown or unavailable WASM base package .gc./)
  cli(compiler, ["wasm", "pack-base", targetArg, "--out", base, `--base-url=${baseURL}`], work, buildEnv)
  const manifestPath = join(base, "keel-base-manifest.json")
  const manifest = JSON.parse(await readFile(manifestPath))
  assert.equal(manifest.schema, "keel.wasm-static-manifest.v1")
  assert.equal(manifest.target, browserTarget)
  assert.equal(manifest.base_url, baseURL)
  assert.match(manifest.abi_fingerprint, /^[0-9a-f]{64}$/)
  for (const name of ["keel_rt_core", "std_core", ...[
    "alloc", "mem", "mem.buffer", "bytes", "collections", "json", "err", "fmt", "iter", "encoding", "regex", "url",
    "text", "compress",
  ].map(name => `std.${name}`), "x.cache"]) assert.ok(manifest.packages[name], name)
  const baseFiles = new Map()
  const packages = Object.values(manifest.packages)
  const sri = bytes => "sha256-" + createHash("sha256").update(bytes).digest("base64")
  for (const pack of packages) {
    assert.match(pack.url, /\.[0-9a-f]{16}\.wasm$/)
    const bytes = await readFile(join(base, pack.url))
    assert.ok(WebAssembly.validate(bytes), pack.url)
    assert.equal(pack.sha256, hash(bytes))
    assert.equal(pack.integrity, sri(bytes))
    baseFiles.set(pack.url, bytes)
  }
  assert.deepEqual((await readdir(base)).sort(), [
    ...baseFiles.keys(), "keel-base-manifest.json", "keel-loader.mjs", "keel-wasm-host.mjs",
  ].sort())
  const selective = join(work, "core-only")
  cli(compiler, ["wasm", "pack-base", targetArg, "--out", selective, "--include=core"], work)
  assert.deepEqual(Object.keys(JSON.parse(await readFile(join(selective, "keel-base-manifest.json"))).packages),
    ["keel_rt_core", "std_core"])
  const {createLoader} = await import(pathToFileURL(join(base, "keel-loader.mjs")).href)
  const mapForBase = {
    imports: Object.fromEntries(packages.map(pack => [pack.logical_id, pack.url])),
    preload: Object.fromEntries(packages.map(pack => [pack.logical_id, pack.preload])),
  }
  // Simulation providers require host imports at instantiation.
  const simulationEnv = {
    keel_sim_cap_clock_now_ns: () => assert.fail("unexpected simulation clock call"),
    keel_sim_cap_rng_next_u64: () => assert.fail("unexpected simulation RNG call"),
    keel_sim_cap_invariant_fatal: () => assert.fail("unexpected simulation invariant call"),
  }
  const baseLoader = await createLoader(mapForBase, {
    fetch: async file => new Response(baseFiles.get(file), {headers: {"Content-Type": "application/wasm"}}),
    env: simulationEnv,
  })
  for (const pack of packages) await baseLoader.loadChunk(pack.logical_id)
  const app = join(work, "external-app")
  await cp(join(fixtures, "layered"), app, {recursive: true})
  const flags = [targetArg, "--wasm-chunks=layered", `--wasm-static-manifest=${manifestPath}`]
  const run = async (version, optimization, expected, input = app, standard = "std.json") => {
    const out = join(work, version)
    // Deliberately use an empty CAS so a cache hit cannot disguise a recompile.
    const stderr = build(compiler, input, out, work, [...flags, optimization], {
      ...buildEnv, KEEL_GLOBAL_CACHE_DIR: join(work, `app-cas-${version}`),
    })
    const outputFiles = await readdir(out)
    assert.ok(outputFiles.includes("importmap.json"))
    assert.ok(outputFiles.filter(file => file.endsWith(".wasm")).length >= 2)
    assert.ok(outputFiles.every(file => file === "importmap.json" ||
      (file.endsWith(".wasm") && !baseFiles.has(file))), outputFiles.join(", "))
    for (const [, name] of stderr.matchAll(/^\[wasm-cache\] (?:hit|miss) (.+)$/gm)) {
      assert.ok(!Object.hasOwn(manifest.packages, name), stderr)
    }
    const map = JSON.parse(await readFile(join(out, "importmap.json")))
    const external = Object.fromEntries(Object.entries(map.imports).filter(([, url]) => url.startsWith(baseURL)))
    for (const pkg of ["keel_rt_core", "std_core", standard])
      assert.ok(external[manifest.packages[pkg].logical_id], pkg)
    assert.deepEqual(Object.keys(external), Object.keys(map.integrity))
    const requested = new Set()
    const loader = await createLoader(map, {
      baseURL: `https://app.example/${version}/importmap.json`,
      env: simulationEnv,
      async fetch(url, {integrity}) {
        const file = url.pathname.split("/").at(-1)
        const isStatic = url.origin === new URL(baseURL).origin
        const bytes = isStatic ? baseFiles.get(file) : await readFile(join(out, file))
        assert.ok(bytes, url.href)
        assert.equal(integrity, isStatic ? sri(bytes) : undefined)
        if (isStatic) requested.add(url.href)
        return new Response(bytes, {headers: {"Content-Type": "application/wasm"}})
      },
    })
    assert.equal(await loader.run(), expected)
    assert.deepEqual([...requested].sort(), Object.values(external).sort())
    return {external, integrity: map.integrity}
  }
  const v1 = await run("v1", "-Os", 42n)
  const scores = join(app, "src", "scores.kova")
  await writeFile(scores, (await readFile(scores, "utf8")).replace("return 20", "return 21"))
  assert.deepEqual(await run("v2", "-Oz", 44n), v1)

  // Modern std packages require the Stage-1 ABI used by the base packer.
  if (stage1) {
    const modernApp = join(work, "modern.kova")
    await writeFile(modernApp, `package modern
import std.text.{split_once}
import std.bytes.{Bytes}
import modern_route

fn main() -> i64 {
    let bytes = match Bytes.from_str("a=b") {
        Ok(value) => value,
        Err(_) => { return 0 },
    }
    defer bytes.drop()
    let text = match bytes.to_str() {
        Ok(value) => value,
        Err(_) => { return 0 },
    }
    let pair = split_once(text, "=")
    return if pair.is_some() && text == "a=b" { modern_route.left() + modern_route.right() } else { 0 }
}
`)
    await writeFile(join(work, "modern_route.kova"),
      "package modern_route\npub\tfn left() -> i64 { return 19 }\npub\nfn right() -> i64 { return 23 }\n")
    const modern = await run("modern", "-Oz", 42n, modernApp, "std.text")
    assert.ok(modern.external[manifest.packages["std.bytes"].logical_id])
    const modernMap = JSON.parse(await readFile(join(work, "modern", "importmap.json")))
    const routeId = Object.keys(modernMap.imports).find(id => id.startsWith("keel:modern_route@"))
    assert.ok(routeId)
    assert.ok(modernMap.preload[modernMap.entry].includes(routeId))
  }

  const mirror = "https://mirror.example/base/"
  const check = JSON.parse(cli(compiler, ["check", app, ...flags, `--wasm-base-url=${mirror}`], work).stdout)
  assert.deepEqual(check.integrity, v1.integrity)
  assert.ok(Object.keys(check.integrity).every(id => check.imports[id].startsWith(mirror)))
  t.diagnostic(`immutable base: ${packages.length} packs, ${Object.keys(v1.external).length} external app imports, 0 base bytes emitted per version`)
}

async function nestedEagerImports(compiler, work, stage1) {
  const input = join(work, "main.kova")
  await writeFile(input, [
    "package nested_app",
    `import std.mem.{${stage1 ? "ByteSize, ArenaMgr, " : ""}MutIsland}`,
    "import first",
    "struct Box { value: i64 }",
    "fn main() -> i64 {",
    ...(stage1 ? [
      "    let arena = ArenaMgr.create(ByteSize.b(65536))",
      "    defer arena.destroy()",
      "    let island = MutIsland[Box].create_with_mgr(arena, Box { value: 1 })",
    ] : ["    let island = MutIsland[Box].create(65536, Box { value: 1 })"]),
    "    island.drop()",
    "    return first.mount() + 1",
    "}",
  ].join("\n"))
  const first = join(work, "first.kova")
  const routeSource = [
    "package first",
    "import second",
    "fn value() -> i64 { return 41 }",
    ...(stage1 ? ["@io"] : []),
    "pub fn mount() -> i64 { return value() }",
  ].join("\n")
  await writeFile(first, routeSource)
  await writeFile(join(work, "second.kova"), "package second\npub fn resolve() -> i64 { return 40 }\n")

  const output = join(work, "nested-output")
  const flags = [`--target=${browserTarget}`, "--wasm-chunks=layered", "-Oz"]
  const env = {KOVA_DEBUG_WASM_CACHE: "1"}
  build(compiler, input, output, work, flags, env)
  const before = await readBundle(output)
  const routeId = logicalId(before, "first")
  assert.ok(WebAssembly.Module.imports(before.modules[before.map.entry].module)
    .some(({module, name}) => module === routeId && name === "kova_fn_mount"))

  await writeFile(first, routeSource.replace("return 41", "return second.resolve() + 1"))
  build(compiler, input, output, work, flags, env)
  const bundle = await readBundle(output)
  const provider = logicalId(bundle, "first")
  assert.equal(provider, routeId)
  assert.equal(bundle.map.entry, before.map.entry)
  assert.notEqual(bundle.map.imports[provider], before.map.imports[routeId])
  assert.deepEqual(JSON.parse(cli(compiler, ["check", input, "--release", ...flags], work).stdout), bundle.map)
  assert.ok(WebAssembly.Module.imports(bundle.modules[provider].module)
    .some(({module, name}) => module === logicalId(bundle, "second") && name === "kova_fn_resolve"))
  const {createLoader} = await import(pathToFileURL(join(output, "keel-loader.mjs")).href)
  const loader = await createLoader("https://keel.test/importmap.json", {
    async fetch(url) {
      const name = new URL(url).pathname.slice(1)
      if (name === "importmap.json") return Response.json(bundle.map)
      return new Response(bundle.files[name], {headers: {"Content-Type": "application/wasm"}})
    },
  })
  assert.equal(await loader.run(), 42n)
  assert.equal(await loader.run(), 42n, "repeated calls use the same eager providers")
}

async function stage1ComptimeLoop(compiler, work) {
  const input = join(work, "stage1-loop.kova")
  await writeFile(input, `package stage1_loop
fn main() -> i64 {
    let mut total = 39
    comptime for i in 0..3 { total += i }
    return total
}
`)
  const output = join(work, "stage1-loop")
  build(compiler, input, output, work, [`--target=${browserTarget}`, "--wasm-chunks=layered"])
  const bundle = await readBundle(output)
  const {createLoader} = await import(pathToFileURL(join(output, "keel-loader.mjs")).href)
  const loader = await createLoader(bundle.map, {
    fetch: async name => new Response(bundle.files[name], {headers: {"Content-Type": "application/wasm"}}),
  })
  assert.equal(await loader.run(), 42n)
}

async function projectSourceNamespace(compiler, work) {
  const project = join(work, "source-namespace")
  const directory = join(project, "@std", "json")
  await mkdir(directory, {recursive: true})
  await writeFile(join(project, "mod.kova"), 'Mod {name: "source_namespace", version: "0.1.0"}\n')
  const input = join(directory, "json.kova")
  await writeFile(input, `package source_namespace
import std.json.{JsonBuilder}
fn main() -> i64 {
    let mut builder = JsonBuilder.create()
    defer builder.close()
    builder.begin_array()
    builder.elem_i64(42)
    builder.end_array()
    return if builder.finish() == "[42]" { 42 } else { 0 }
}
`)
  const output = join(project, "out")
  build(compiler, input, output, work, [`--target=${browserTarget}`, "--wasm-chunks=layered"])
  const bundle = await readBundle(output)
  assert.ok(logicalId(bundle, "std.json"))
  assert.ok(WebAssembly.Module.exports(bundle.modules[bundle.map.entry].module)
    .some(({name}) => name === "kova_fn_main"), "the entry chunk exports the project main")
  const {createLoader} = await import(pathToFileURL(join(output, "keel-loader.mjs")).href)
  const loader = await createLoader(bundle.map, {
    fetch: async name => new Response(bundle.files[name], {headers: {"Content-Type": "application/wasm"}}),
  })
  assert.equal(await loader.run(), 42n)
}

async function incompleteModularRuntime(compiler, work) {
  const compilerDir = dirname(compiler)
  const coreArchive = "libkova_rt_core_wasm32.a"
  const archives = [coreArchive, ...["micro", "collections", "bytes", "err", "json", "debug", "task"]
    .map(pack => `libkova_rt_${pack}_wasm32_pic.a`)]
  const runtimeDir = [compilerDir, join(compilerDir, "..", "lib"), dirname(compilerDir)]
    .find(dir => existsSync(join(dir, "libkova_rt_math_wasm32_pic.a")))
  assert.ok(runtimeDir, "the source toolchain has a PIC math archive to omit")
  const isolated = join(work, "incomplete-runtime")
  const bin = join(isolated, "bin")
  await mkdir(bin, {recursive: true})
  const checkout = fileURLToPath(new URL("../../", import.meta.url))
  for (const tree of ["std", "core", "runtime"])
    await cp(join(checkout, tree), join(isolated, tree), {recursive: true})
  const executable = join(bin, basename(compiler))
  await cp(compiler, executable, {dereference: true})
  for (const name of archives) await cp(join(runtimeDir, name), join(bin, name))
  for (const dir of new Set([compilerDir, runtimeDir])) {
    for (const name of await readdir(dir)) {
      if (/^(?:lib)?(?:kova|keel)_llvm_bridge\.(?:dll|dylib|so(?:\..+)?)$/.test(name))
        await cp(join(dir, name), join(bin, name), {dereference: true})
    }
  }

  const input = join(work, "checked-multiply.kova")
  await writeFile(input, `package checked_multiply
extern "C" fn wasm_test_factor(index: i32) -> i64
fn main() -> i64 {
    let left = unsafe { wasm_test_factor(0) }
    let right = unsafe { wasm_test_factor(1) }
    return left * right
}
`)
  const output = join(work, "compat-output")
  build(executable, input, output, work, [`--target=${browserTarget}`, "--wasm-chunks=layered"], {
    KEEL_SOURCE_ROOT: isolated, KEEL_INSTALLED_ROOT: isolated,
    KEEL_STD_DIR: join(isolated, "std"), KOVA_STD_DIR: join(isolated, "std"),
    KEEL_BACKEND_RSP: "", KEEL_RT_LIB: "", KEEL_WASM_RUNTIME_DIR: "",
  })
  const bundle = await readBundle(output)
  const core = bundle.modules[logicalId(bundle, "keel_rt_core")].module
  assert.ok(WebAssembly.Module.imports(bundle.modules[bundle.map.entry].module)
    .some(({module, name}) => module === "env" && name === "__multi3"), "checked i64 multiply needs __multi3")
  assert.ok(WebAssembly.Module.exports(core).some(({name}) => name === "__multi3"), "the compatibility core supplies __multi3")
  const {createLoader} = await import(pathToFileURL(join(output, "keel-loader.mjs")).href)
  const loader = await createLoader(bundle.map, {
    env: {wasm_test_factor: index => [6n, 7n][index]},
    fetch: async name => new Response(bundle.files[name], {headers: {"Content-Type": "application/wasm"}}),
  })
  assert.equal(await loader.run(), 42n)
}

async function selectiveImportedType(compiler, work) {
  const input = join(work, "selective.kova")
  await writeFile(join(work, "widgets.kova"), `package widgets
pub struct Widget { pub value: i64 }
impl Widget {
    @no_suspend
    pub fn make() -> Widget { return Widget { value: 42 } }
    @no_suspend
    pub fn draw(self) -> i64 { return self.value }
}
`)
  for (const [method, body] of [
    ["make", "let _widget = Widget.make()\n    return 42"],
    ["draw", "let widget = Widget { value: 42 }\n    return widget.draw()"],
  ]) {
    const output = join(work, `selective-${method}`)
    await writeFile(input, `package selective
import widgets.{Widget}
fn main() -> i64 {
    ${body}
}
`)
    build(compiler, input, output, work, [`--target=${browserTarget}`, "--wasm-chunks=layered"])
    const bundle = await readBundle(output)
    const provider = logicalId(bundle, "widgets")
    assert.ok(WebAssembly.Module.imports(bundle.modules[bundle.map.entry].module)
      .some(({module, name}) => module === provider &&
        (name.endsWith(`__${method}`) || name.endsWith(`.${method}`))))
    const {createLoader} = await import(pathToFileURL(join(output, "keel-loader.mjs")).href)
    const requests = []
    const loader = await createLoader(bundle.map, {
      fetch(name) {
        requests.push(name)
        return Promise.resolve(new Response(bundle.files[name], {headers: {"Content-Type": "application/wasm"}}))
      },
    })
    await loader.loadChunk(bundle.map.entry)
    const route = bundle.map.imports[provider]
    assert.ok(requests.includes(route), "the widget provider is preloaded")
    assert.equal(await loader.run(), 42n)
    assert.equal(requests.filter(name => name === route).length, 1)
  }
}

async function genericHomes(compiler, work, stage1) {
  const input = join(work, "homes.kova")
  await writeFile(join(work, "generic.kova"), `package generic
pub fn identity[T](value: T) -> T { return value }
`)
  await writeFile(join(work, "orders.kova"), `package orders
import generic.{identity}
pub struct Order { pub value: i64 }
pub fn make() -> Order { return identity[Order](Order { value: 23 }) }
`)
  await writeFile(input, `package homes
import generic.{identity}
import orders.{Order, make}
fn main() -> i64 {
    let order = identity[Order](make())
    return identity[i64](19) + order.value
}
`)
  const output = join(work, "homes-output")
  build(compiler, input, output, work, [`--target=${browserTarget}`, "--wasm-chunks=layered"])
  const bundle = await readBundle(output)
  const entryImports = WebAssembly.Module.imports(bundle.modules[bundle.map.entry].module)
  const specializations = stage1
    ? [["generic", "kova_fn_identity$i64$"], ["generic", "kova_fn_identity$N5$Order"]]
    : [["generic", "kova_fn_identity__i64"], ["orders", "kova_fn_identity__Order"]]
  for (const [owner, symbol] of specializations) {
    const id = logicalId(bundle, owner)
    const exports = WebAssembly.Module.exports(bundle.modules[id].module)
    assert.ok(exports.some(({name}) => name === symbol), `expected ${symbol} in ${owner}`)
    assert.ok(entryImports.some(({module, name}) => module === id && name === symbol))
  }
  const {createLoader} = await import(pathToFileURL(join(output, "keel-loader.mjs")).href)
  const loader = await createLoader(bundle.map, {
    fetch: name => Promise.resolve(new Response(bundle.files[name], {headers: {"Content-Type": "application/wasm"}})),
  })
  assert.equal(await loader.run(), 42n)
}

async function entryResultLayouts(compiler, work, stage1) {
  const source = join(work, "layout.kova")
  await writeFile(join(work, "layout_dep.kova"),
    "package layout_dep\npub fn value() -> i64 { return 42 }\n")
  const cases = [
    ["void", "let _value = layout_dep.value()", undefined],
    ["bool", "return layout_dep.value() == 42", stage1 ? 1 : true],
    ["i32", stage1 ? "return builtin.truncate[i32](0 - layout_dep.value())" :
      "return (0 - layout_dep.value()) as i32", -42],
    ["Big", "return Big { a: layout_dep.value(), b: -7, c: 85 }", [42n, -7n, 85n]],
  ]
  for (const [type, body, expected] of cases) {
    await writeFile(source, `package layout_app
${stage1 ? "import" : "lazy import"} layout_dep
struct Big { a: i64, b: i64, c: i64 }
fn main() -> ${type} { ${body} }
`)
    const output = join(work, `layout-${type}`)
    build(compiler, source, output, work, [`--target=${browserTarget}`, "--wasm-chunks=layered"])
    const bundle = await readBundle(output)
    const {createLoader} = await import(pathToFileURL(join(output, "keel-loader.mjs")).href)
    const loader = await createLoader(bundle.map, {
      fetch: name => Promise.resolve(new Response(bundle.files[name], {headers: {"Content-Type": "application/wasm"}})),
    })
    const entry = await loader.loadChunk(bundle.map.entry)
    if (stage1) {
      if (type === "Big") {
        // The eager entry takes the address of the aggregate return value.
        const output = loader.memory.grow(1) * 65536
        new Uint8Array(loader.memory.buffer, output, 32).fill(0x5a)
        assert.equal(entry.kova_fn_main.length, 1)
        assert.equal(entry.kova_fn_main(output), undefined)
        const view = new DataView(loader.memory.buffer, output, 32)
        assert.deepEqual([0, 8, 16].map(offset => view.getBigInt64(offset, true)), expected)
        assert.equal(view.getBigUint64(24, true), 0x5a5a5a5a5a5a5a5an)
      } else {
        assert.equal(await loader.run(), expected)
      }
      continue
    }
    const runtime = loader.ensureLoaded(logicalId(bundle, "keel_rt_core"))
    let guard, snapshot
    if (type === "Big") {
      guard = runtime.kova_wasm_alloc_bytes(16) >>> 0
      new Uint8Array(loader.memory.buffer, guard, 16).fill(0x5a)
      snapshot = new Uint8Array(loader.memory.buffer, guard, 16).slice()
    }
    const result = await loader.run()
    if (type === "Big") {
      assert.equal(entry.keel_wasm_result_offset(), 8)
      assert.equal(result.byteLength, 24)
      const view = new DataView(result.buffer, result.byteOffset, result.byteLength)
      assert.deepEqual([0, 8, 16].map(offset => view.getBigInt64(offset, true)), expected)
      assert.deepEqual(new Uint8Array(loader.memory.buffer, guard, 16), snapshot)
      runtime.kova_wasm_free_bytes(guard)
    } else {
      assert.equal(result, expected)
    }
  }
}

async function trappedWaker(compiler, work, stage1) {
  const source = join(work, "waker.kova")
  const output = join(work, "waker-output")
  await writeFile(source, `package waker_app
import waker_dep
extern "${stage1 ? "C" : "c"}" fn keel_async_test_first_run() -> bool
extern "${stage1 ? "C" : "c"}" fn keel_async_test_push_frame()

fn main() -> i64 {
    let first = unsafe { keel_async_test_first_run() }
    let value = waker_dep.value()
    if first {
        unsafe { keel_async_test_push_frame() }
        assert_msg(false, "first waker trapped")
    }
    return value
}
`)
  await writeFile(join(work, "waker_dep.kova"),
    "package waker_dep\npub fn value() -> i64 { return 42 }\n")
  build(compiler, source, output, work, [`--target=${browserTarget}`, "--wasm-chunks=layered", "--wasm-debug"])
  const bundle = await readBundle(output)
  const {createLoader} = await import(pathToFileURL(join(output, "keel-loader.mjs")).href)
  let calls = 0, rt, frame, name
  const loader = await createLoader(bundle.map, {
    env: {
      keel_async_test_first_run: () => Number(calls++ === 0),
      keel_async_test_push_frame() {
        // The root's normal frame destructor cannot pop this host frame.
        rt.keel_async_frame_push(frame, name, 16)
      },
    },
    fetch: name => Promise.resolve(new Response(bundle.files[name], {headers: {"Content-Type": "application/wasm"}})),
  })
  await loader.loadChunk(bundle.map.entry)
  rt = loader.ensureLoaded(logicalId(bundle, "keel_rt_core"))
  frame = rt.kova_wasm_alloc_bytes(16)
  name = rt.kova_wasm_alloc_bytes(8)
  new Uint8Array(loader.memory.buffer, name >>> 0, 8).set(new TextEncoder().encode("orphan\0"))
  const [first, second] = await Promise.allSettled([loader.run(), loader.run()])
  assert.equal(calls, 2)
  assert.equal(first.status, "rejected", `first=${first.status}, second=${second.status}`)
  assert.ok(first.reason instanceof WebAssembly.RuntimeError, first.reason)
  assert.deepEqual(second, {status: "fulfilled", value: 42n})
  const message = rt.kova_wasm_last_trap_message() >>> 0
  const bytes = new Uint8Array(loader.memory.buffer)
  assert.equal(decoder.decode(bytes.subarray(message, bytes.indexOf(0, message))), "first waker trapped")
  const backtrace = rt.kova_wasm_alloc_bytes(128)
  const debugId = Object.keys(bundle.modules).find(id => id.startsWith("keel:keel_rt_debug@"))
  const debug = debugId ? loader.ensureLoaded(debugId) : rt
  assert.equal(debug.keel_async_backtrace_format(backtrace, 128), 0)
  rt.kova_wasm_free_bytes(backtrace)
  rt.kova_wasm_free_bytes(name)
  rt.kova_wasm_free_bytes(frame)
  assert.equal(rt.kova_wasm_step(), 0, "no ready wakers are stranded after the trap")
}

function makeEngineTrapChunk(depId, trapMessage) {
  const uleb = number => {
    const out = []
    do {
      const digit = number & 0x7f
      number >>>= 7
      out.push(digit | (number ? 0x80 : 0))
    } while (number)
    return out
  }
  const sleb = number => {
    const out = []
    let more = true
    while (more) {
      let byte = number & 0x7f
      number >>= 7
      if ((number === 0 && (byte & 0x40) === 0) || (number === -1 && (byte & 0x40) !== 0)) more = false
      else byte |= 0x80
      out.push(byte)
    }
    return out
  }
  const vec = entries => [...uleb(entries.length), ...entries.flat()]
  const bytes = data => [...uleb(data.length), ...data]
  const str = text => bytes([...new TextEncoder().encode(text)])
  const sec = (kind, payload) => [kind, ...bytes(payload)]
  const depBytes = [...new TextEncoder().encode(depId), 0]
  const msgBytes = [...new TextEncoder().encode(trapMessage), 0]
  const msgOffset = depBytes.length
  const dataBytes = [...depBytes, ...msgBytes]
  const memInfo = [Math.max(dataBytes.length, 64), 2, 1, 0].flatMap(uleb)
  const types = [
    [0x60, 1, 0x7f, 1, 0x7f],             // 0: (i32) -> i32
    [0x60, 2, 0x7f, 0x7f, 0],             // 1: (i32, i32) -> ()
    [0x60, 0, 1, 0x7f],                   // 2: () -> i32
    [0x60, 1, 0x7f, 0],                   // 3: (i32) -> ()
    [0x60, 3, 0x7f, 0x7f, 0x7f, 1, 0x7f], // 4: (i32, i32, i32) -> i32
  ]
  const imports = [
    [...str("env"), ...str("memory"), 2, 0, 1],
    [...str("env"), ...str("__indirect_function_table"), 1, 0x70, 0, 1],
    [...str("env"), ...str("__memory_base"), 3, 0x7f, 0],
    [...str("env"), ...str("__table_base"), 3, 0x7f, 0],
    [...str("env"), ...str("kova_wasm_alloc_bytes"), 0, 0],   // func 0
    [...str("env"), ...str("keel_wasm_run"), 0, 1],           // func 1
    [...str("env"), ...str("keel_wasm_request_chunk"), 0, 0], // func 2
    [...str("env"), ...str("keel_trap_with_kind"), 0, 1],     // func 3
    [...str("env"), ...str("keel_async_test_decide"), 0, 0],  // func 4
  ]
  const bodies = [
    // func 5: keel_wasm_slot_alloc() -> i32
    [1, 1, 0x7f, 0x41, ...sleb(16), 0x10, 0, 0x22, 0, 0x45, 0x04, 0x40, 0x41, 0, 0x0f, 0x0b,
     0x20, 0, 0x41, 0, 0x36, 2, 0, 0x20, 0, 0x0b],
    // func 6: keel_wasm_result_kind() -> i32 (32 = i32)
    [0, 0x41, ...sleb(32), 0x0b],
    // func 7: keel_wasm_result_offset() -> i32 (8)
    [0, 0x41, ...sleb(8), 0x0b],
    // func 8: keel_wasm_result_size() -> i32 (4)
    [0, 0x41, ...sleb(4), 0x0b],
    // func 9: keel_wasm_start(slot)
    [0, 0x23, 1, 0x20, 0, 0x10, 1, 0x0b],
    // func 10: poll(slab, ctx, slot) -> i32
    [1, 1, 0x7f,
     0x23, 0, 0x10, 2, 0x04, 0x40, 0x41, 1, 0x0f, 0x0b,
     0x20, 2, 0x10, 4, 0x21, 3,
     0x20, 3, 0x41, 1, 0x46, 0x04, 0x40, 0x00, 0x0b,
     0x20, 3, 0x41, 2, 0x46, 0x04, 0x40,
     0x41, 8, 0x23, 0, 0x41, ...sleb(msgOffset), 0x6a, 0x10, 3, 0x00, 0x0b,
     0x20, 2, 0x41, ...sleb(42), 0x36, 2, 8, 0x41, 0, 0x0b],
  ]
  return Uint8Array.of(
    0, 97, 115, 109, 1, 0, 0, 0,
    ...sec(0, [...str("dylink.0"), 2, 1, 0, 1, ...bytes(memInfo)]),
    ...sec(1, vec(types)),
    ...sec(2, vec(imports)),
    ...sec(3, vec([[2], [2], [2], [2], [3], [4]])),
    ...sec(7, vec([
      [...str("keel_wasm_slot_alloc"), 0, 5],
      [...str("keel_wasm_result_kind"), 0, 6],
      [...str("keel_wasm_result_offset"), 0, 7],
      [...str("keel_wasm_result_size"), 0, 8],
      [...str("keel_wasm_start"), 0, 9],
    ])),
    ...sec(9, vec([[0, 0x23, 1, 0x0b, 1, 10]])),
    ...sec(10, vec(bodies.map(bytes))),
    ...sec(11, vec([[0, 0x23, 0, 0x0b, ...bytes(dataBytes)]])),
  )
}

function makeEmptyDylinkChunk() {
  const bytes = data => [data.length, ...data]
  const str = text => bytes([...new TextEncoder().encode(text)])
  const sec = (kind, payload) => [kind, ...bytes(payload)]
  return Uint8Array.of(
    0, 97, 115, 109, 1, 0, 0, 0,
    ...sec(0, [...str("dylink.0"), 2, 1, 0, 1, ...bytes([0, 0, 0, 0])]),
    ...sec(2, [4,
      ...str("env"), ...str("memory"), 2, 0, 1,
      ...str("env"), ...str("__indirect_function_table"), 1, 0x70, 0, 1,
      ...str("env"), ...str("__memory_base"), 3, 0x7f, 0,
      ...str("env"), ...str("__table_base"), 3, 0x7f, 0,
    ]),
  )
}

async function engineTrappedWaker(compiler, work) {
  const source = join(work, "engine-waker.kova")
  const output = join(work, "engine-waker-output")
  await writeFile(source, "package engine_waker_app\nfn main() -> i64 { return 42 }\n")
  build(compiler, source, output, work, [`--target=${browserTarget}`, "--wasm-chunks=layered", "--wasm-debug"])
  const bundle = await readBundle(output)
  const coreId = logicalId(bundle, "keel_rt_core")
  const debugId = Object.keys(bundle.modules).find(id => id.startsWith("keel:keel_rt_debug@"))
  const entryId = "keel:engine_trap_entry@00"
  const depId = "keel:engine_trap_dep@00"
  const runtimeTrapMsg = "runtime trap after engine trap"
  const entryBytes = makeEngineTrapChunk(depId, runtimeTrapMsg)
  const depBytes = makeEmptyDylinkChunk()
  assert.ok(WebAssembly.validate(entryBytes), "synthetic engine-trap entry chunk validates")
  assert.ok(WebAssembly.validate(depBytes), "synthetic lazy dep chunk validates")

  const map = {
    entry: entryId,
    imports: {...bundle.map.imports, [entryId]: "engine-entry.wasm", [depId]: "engine-dep.wasm"},
    preload: {
      ...bundle.map.preload,
      [entryId]: [coreId, ...(debugId ? [debugId] : [])],
      [depId]: [coreId],
    },
  }
  const files = {...bundle.files, "engine-entry.wasm": entryBytes, "engine-dep.wasm": depBytes}

  let releaseDep
  const depGate = new Promise(resolve => { releaseDep = resolve })
  const modes = [1, 0, 0, 1, 0, 2, 0]
  let decideCalls = 0, rt, frame, name
  const {createLoader} = await import(pathToFileURL(join(output, "keel-loader.mjs")).href)
  const loader = await createLoader(map, {
    env: {
      keel_async_test_decide() {
        const mode = modes[decideCalls++] ?? 0
        if (mode === 1) rt.keel_async_frame_push(frame, name, 16)
        return mode
      },
    },
    async fetch(file) {
      if (file === "engine-dep.wasm") await depGate
      return new Response(files[file], {headers: {"Content-Type": "application/wasm"}})
    },
  })

  await loader.loadChunk(entryId)
  rt = loader.ensureLoaded(coreId)
  const debug = debugId ? loader.ensureLoaded(debugId) : rt
  frame = rt.kova_wasm_alloc_bytes(16)
  name = rt.kova_wasm_alloc_bytes(8)
  const backtrace = rt.kova_wasm_alloc_bytes(128)
  new Uint8Array(loader.memory.buffer, name >>> 0, 8).set(new TextEncoder().encode("orphan\0"))

  // Two concurrent calls suspend on depId and wake in the same step batch:
  // the first hits a native Wasm unreachable trap, the second succeeds.
  const firstRun = loader.run(entryId)
  const secondRun = loader.run(entryId)
  await new Promise(resolve => setImmediate(resolve))
  releaseDep()
  const [first, second] = await Promise.allSettled([firstRun, secondRun])
  assert.equal(decideCalls, 2)
  assert.equal(first.status, "rejected", `first=${first.status}, second=${second.status}`)
  assert.ok(first.reason instanceof WebAssembly.RuntimeError, first.reason)
  assert.deepEqual(second, {status: "fulfilled", value: 42})
  assert.equal(rt.kova_wasm_last_trap_kind(), -1, "native engine trap bypasses Kova wasm_trap")
  assert.equal(rt.kova_wasm_last_trap_message(), 0, "native engine trap leaves no Kova trap message")
  assert.equal(debug.keel_async_backtrace_format(backtrace, 128), 0, "async frame head recovered after engine trap")
  assert.equal(rt.keel_wasm_ready_count(), 0)
  assert.equal(rt.kova_wasm_step(), 0)

  // Fresh call on the same instance after the waker engine trap succeeds.
  assert.equal(await loader.run(entryId), 42)
  assert.equal(decideCalls, 3)

  // Synchronous native engine trap during keel_wasm_start also recovers cleanly.
  await assert.rejects(loader.run(entryId), WebAssembly.RuntimeError)
  assert.equal(decideCalls, 4)
  assert.equal(rt.kova_wasm_last_trap_kind(), -1)
  assert.equal(debug.keel_async_backtrace_format(backtrace, 128), 0)
  assert.equal(await loader.run(entryId), 42)
  assert.equal(decideCalls, 5)

  // Subsequent ordinary Kova runtime trap preserves trap kind, message, and recovery.
  await assert.rejects(loader.run(entryId), WebAssembly.RuntimeError)
  assert.equal(decideCalls, 6)
  assert.equal(rt.kova_wasm_last_trap_kind(), 8)
  const message = rt.kova_wasm_last_trap_message() >>> 0
  const bytes = new Uint8Array(loader.memory.buffer)
  assert.equal(decoder.decode(bytes.subarray(message, bytes.indexOf(0, message))), runtimeTrapMsg)
  assert.equal(debug.keel_async_backtrace_format(backtrace, 128), 0)
  assert.equal(await loader.run(entryId), 42)
  assert.equal(decideCalls, 7)

  rt.kova_wasm_free_bytes(backtrace)
  rt.kova_wasm_free_bytes(name)
  rt.kova_wasm_free_bytes(frame)
}

async function layeredBuffer(compiler, work, stage1) {
  const source = join(work, "buffer-app.kova")
  const output = join(work, "buffer-bundle")
  await writeFile(source, `package buffer_app
import buffer_route

fn main() -> i64 { return buffer_route.read() }
`)
  await writeFile(join(work, "buffer_route.kova"), `package buffer_route
import std.bytes.{Bytes}

${stage1 ? "@io" : ""}
pub fn read() -> i64 {
    let mut bytes = Bytes.${stage1 ? "try_with_capacity" : "owned_with_capacity"}(1) catch { return 0 }
    defer bytes.drop()
    let data = bytes.as_mut_ptr()
    let value: u8 = 42
    let fallback: u8 = 0
    unsafe { *data = value }
    bytes.set_len(1)
    return (bytes.at(0) ${stage1 ? "??" : "orelse"} fallback) as i64
}
`)
  build(compiler, source, output, work, [`--target=${browserTarget}`, "--wasm-chunks=layered"])
  const bundle = await readBundle(output)
  const core = bundle.modules[logicalId(bundle, "keel_rt_core")].module
  assert.ok(WebAssembly.Module.exports(core).every(item => !item.name.startsWith("keel_bytes_")))
  const route = logicalId(bundle, "buffer_route")
  const bytes = logicalId(bundle, "std.bytes")
  assert.ok(bundle.map.preload[bundle.map.entry].includes(route))
  assert.ok(bundle.map.preload[bundle.map.entry].includes(bytes))
  assert.ok(WebAssembly.Module.imports(bundle.modules[route].module)
    .some(item => item.module === bytes))
  const {createLoader} = await import(pathToFileURL(join(output, "keel-loader.mjs")).href)
  const loader = await createLoader(bundle.map, {
    fetch: async file => new Response(bundle.files[file], {headers: {"Content-Type": "application/wasm"}}),
  })
  assert.equal(await loader.run(), 42n)
}

async function layeredCrypto(compiler, work) {
  const source = join(work, "crypto_app.kova")
  const output = join(work, "crypto-bundle")
  await writeFile(source, `import std.bytes.{Bytes}
import std.crypto.{CryptoErr, aes256_gcm_open, aes256_gcm_seal, random_bytes, sha512, zeroize}
import std.encoding.{ByteString, hex_encode_bytes}

@io
pub fn entropy_status() -> i64 {
    let bytes = random_bytes(1) catch error {
        return if error == CryptoErr.BackendUnavailable { 1 } else { 2 }
    }
    defer bytes.drop()
    return 0
}

fn main() -> i64 {
    let input = Bytes.from_str("abc") catch { return 1 }
    defer input.drop()
    let digest = sha512(input.as_slice()) catch { return 2 }
    defer digest.drop()
    if hex_encode_bytes(ByteString.from_slice(digest.as_slice())) !=
        "ddaf35a193617abacc417349ae20413112e6fa4e89a97ea20a9eeee64b55d39a" +
        "2192992a274fc1a836ba3c23a3feebbd454d4423643ce80e2a9ac94fa54ca49f" { return 3 }

    let data: []mut u8 = [3, 5, 7]
    zeroize(data[1..2])
    if data[0] != 3 || data[1] != 0 || data[2] != 7 { return 4 }

    let mut key = Bytes.with_capacity(32)
    defer key.drop()
    key.set_len(32)
    let mut nonce = Bytes.with_capacity(12)
    defer nonce.drop()
    nonce.set_len(12)
    let aad = Bytes.new()
    defer aad.drop()
    let sealed = aes256_gcm_seal(key.as_slice(), nonce.as_slice(), aad.as_slice(), input.as_slice()) catch { return 8 }
    defer sealed.drop()
    let opened = aes256_gcm_open(key.as_slice(), nonce.as_slice(), aad.as_slice(), sealed.as_slice()) catch { return 9 }
    defer opened.drop()
    return if opened.eq(input.as_slice()) { 42 } else { 10 }
}
`)
  build(compiler, source, output, work, [`--target=${browserTarget}`, "--wasm-chunks=layered"])
  const bundle = await readBundle(output)
  for (const name of ["keel_rt_core", "std_core"]) {
    const {module} = bundle.modules[logicalId(bundle, name)]
    assert.ok(WebAssembly.Module.exports(module).every(item => !item.name.startsWith("keel_rt_crypto_")))
  }
  const {module: crypto} = bundle.modules[logicalId(bundle, "std.crypto")]
  assert.ok(WebAssembly.Module.imports(crypto).every(item => !item.name.startsWith("keel_rt_crypto_")),
    "the crypto chunk resolves its portable runtime operators at link time")
  const {createLoader} = await import(pathToFileURL(join(output, "keel-loader.mjs")).href)
  const fetch = async file => new Response(bundle.files[file], {headers: {"Content-Type": "application/wasm"}})
  const loader = await createLoader(bundle.map, {fetch})
  assert.equal(await loader.run(), 42n)
  assert.equal((await loader.loadChunk(bundle.map.entry)).kova_fn_entropy_status(), 1n)

  let called = false
  const withHostEntropy = await createLoader(bundle.map, {fetch, env: {
    keel_crypto_random_buffer: () => { called = true; return -2 },
  }})
  assert.equal((await withHostEntropy.loadChunk(bundle.map.entry)).kova_fn_entropy_status(), 2n)
  assert.ok(called)
}

const LAYERED_SCENARIO_GROUPS = {
  layered: {
    run: (compiler, work, t, stage1) => layered(compiler, work, t),
  },
  suppliedManifest: {run: suppliedManifest},
  externalCores: {run: externalCores},
  externalBase: {
    run: (compiler, work, t, stage1) => externalBase(compiler, work, t, stage1),
    title: "immutable base across live application revisions",
  },
  nestedEagerImports: {
    run: (compiler, work, t, stage1) => nestedEagerImports(compiler, work, stage1),
  },
  stage1ComptimeLoop: {
    run: (compiler, work, t, stage1) => stage1ComptimeLoop(compiler, work),
    title: "Stage-1 compile-time loop in a layered app",
    requiresStage1: true,
  },
  selectiveImportedType: {
    run: (compiler, work, t, stage1) => selectiveImportedType(compiler, work),
  },
  genericHomes: {
    run: (compiler, work, t, stage1) => genericHomes(compiler, work, stage1),
  },
  entryResultLayouts: {
    run: (compiler, work, t, stage1) => entryResultLayouts(compiler, work, stage1),
  },
  trappedWaker: {
    run: (compiler, work, t, stage1) => trappedWaker(compiler, work, stage1),
  },
  engineTrappedWaker: {
    run: (compiler, work, t, stage1) => engineTrappedWaker(compiler, work, stage1),
  },
  layeredBuffer: {
    run: (compiler, work, t, stage1) => layeredBuffer(compiler, work, stage1),
    title: "byte buffer runtime links through a separate chunk",
  },
  layeredCrypto: {
    run: (compiler, work) => layeredCrypto(compiler, work),
    title: "layered SHA-512, zeroize, and AES-GCM",
    requiresStage1: true,
  },
  projectSourceNamespace: {
    run: projectSourceNamespace,
    title: "project source paths cannot shadow bundled KIR source identities",
    requiresStage1: true,
  },
  incompleteModularRuntime: {
    run: incompleteModularRuntime,
    title: "missing PIC math falls back to the compatibility core for checked i64 multiplication",
    requiresStage1: true,
  },
}

async function runLayeredSelection(compiler, work, t, stage1) {
  for (const name of layeredSelection) {
    const scenario = LAYERED_SCENARIO_GROUPS[name]
    assert.ok(scenario, name)
    if (scenario.requiresStage1 && !stage1) continue
    await t.test(scenario.title ?? name, subtest => scenario.run(compiler, work, subtest, stage1))
  }
}

for (const compilerPath of compilers) {
  const compiler = basename(compilerPath) === compilerPath ? compilerPath : resolve(compilerPath)
  if (target === browserTarget) {
    test(`${basename(compiler)} switches between standalone and layered Wasm in one cache`, async () => {
      const work = await mkdtemp(join(process.cwd(), "wasm-chunks-"))
      try {
        const input = fileURLToPath(new URL("../../benchmarks/b11_wasm_runtime/kova/compute.kova", import.meta.url))
        const flags = [`--target=${browserTarget}`, "-Oz", "--wasm-bridge=none"]
        const single = join(work, "compute.wasm")
        build(compiler, input, single, work, flags)
        const bytes = await readFile(single)
        const standalone = await WebAssembly.compile(bytes)
        assert.deepEqual(WebAssembly.Module.imports(standalone), [])
        const {exports} = await WebAssembly.instantiate(standalone)

        const output = join(work, "bundle")
        const layered = [...flags, "--wasm-chunks=layered"]
        build(compiler, input, output, work, layered)
        const bundle = await readBundle(output)
        const runtime = logicalId(bundle, "keel_rt_core")
        assert.ok(bundle.map.preload[bundle.map.entry].includes(runtime))
        const {createLoader} = await import(pathToFileURL(join(output, "keel-loader.mjs")).href)
        const loader = await createLoader(bundle.map, {
          fetch: async file => new Response(bundle.files[file], {headers: {"Content-Type": "application/wasm"}}),
        })
        const entry = await loader.loadChunk(bundle.map.entry)
        assert.equal(entry.compute(3n), exports.compute(3n))
        assert.equal(entry.math_kernel(3n), exports.math_kernel(3n))

        await rm(join(output, bundle.map.imports[runtime]))
        build(compiler, input, output, work, layered)
        await readBundle(output)
        build(compiler, input, single, work, [...flags, "--wasm-chunks=single"])
        assert.deepEqual(await readFile(single), bytes)
      } finally {
        await rm(work, {recursive: true, force: true, maxRetries: 3})
      }
    })
    test(`${basename(compiler)} size optimization and standalone bridge`, async t => {
      const work = await mkdtemp(join(process.cwd(), "wasm-size-"))
      try {
        await standalonePruning(compiler, work, t)
      } finally {
        await rm(work, {recursive: true, force: true, maxRetries: 3})
      }
    })
  }
  test(`${basename(compiler)} ${target}`, async t => {
    const wasm64Probe = Uint8Array.of(
      0, 97, 115, 109, 1, 0, 0, 0,
      4, 4, 1, 0x70, 0x04, 0, // One 64-bit funcref table.
      5, 3, 1, 0x04, 1,       // One 64-bit memory.
    )
    if (target.startsWith("wasm64-") && !WebAssembly.validate(wasm64Probe)) {
      t.skip("Node lacks memory64 or table64 support")
      return
    }
    const work = await mkdtemp(join(process.cwd(), "wasm-cli-"))
    try {
      if (target === "wasip2-structured-logs") {
        await wasip2StructuredLogs(compiler, work)
        return
      }
      const version = spawnSync(compiler, ["--version"], {cwd: work, encoding: "utf8"})
      assert.ifError(version.error)
      const stage1 = version.status === 0 && version.stdout.includes("(stage1 self-hosted)")
      if (layeredSelection !== undefined)
        await runLayeredSelection(compiler, work, t, stage1)
      else {
        await standaloneBridge(compiler, work)
        if (stage1) await t.test("standalone simulation capabilities", () => simulationCapabilities(compiler, work))
        await standalone(compiler, work, stage1)
        if (target === browserTarget) {
          await mutableIsland(compiler, work, stage1)
          const input = join(work, "pure.kova")
          const targetArg = `--target=${browserTarget}`
          const layered = join(work, "min-size-layered")
          build(compiler, input, layered, work, [targetArg, "-Oz", "--wasm-bridge=none", "--wasm-chunks=layered"])
          const mapping = JSON.parse(await readFile(join(layered, "importmap.json")))
          assert.ok(WebAssembly.validate(await readFile(join(layered, mapping.imports[mapping.entry]))))
        }
        if (target === "wasm32-wasip2") await wasip2Stdout(compiler, work)
      }
    } finally {
      await rm(work, {recursive: true, force: true, maxRetries: 3})
    }
  })
}
