import assert from "node:assert/strict"
import {spawnSync} from "node:child_process"
import {createHash} from "node:crypto"
import {cp, mkdtemp, readFile, rm, writeFile} from "node:fs/promises"
import {basename, join} from "node:path"
import test from "node:test"
import {fileURLToPath, pathToFileURL} from "node:url"
import {gzipSync} from "node:zlib"

const [target, ...compilers] = process.argv.slice(2)
const fixtures = fileURLToPath(new URL("fixtures/", import.meta.url))
const browserTarget = "wasm32-unknown-unknown"
const decoder = new TextDecoder()
const hash = bytes => createHash("sha256").update(bytes).digest("hex")

function build(compiler, input, output, cwd, extra, env = {}) {
  const args = ["build", input, "--release", "-o", output, ...extra]
  const result = spawnSync(compiler, args, {
    cwd, encoding: "utf8",
    env: {...process.env, TMPDIR: cwd, TMP: cwd, TEMP: cwd,
      KEEL_GLOBAL_CACHE_DIR: join(cwd, "cas"), KEEL_LOCAL_CACHE_DIR: join(cwd, "local"), ...env},
  })
  assert.ifError(result.error)
  assert.equal(result.status, 0, `${compiler} ${args.join(" ")}\n${result.stdout}${result.stderr}`)
  return result.stderr
}

async function standalone(compiler, work) {
  const memory64 = target.startsWith("wasm64-")
  const word = memory64 ? BigInt : Number
  const source = join(work, "standalone.keel")
  await cp(join(fixtures, "standalone.keel"), source)
  const output = join(work, "standalone.wasm")
  build(compiler, source, output, work, [`--target=${target}`, "--wasm-chunks=single"])

  const bytes = await readFile(output)
  assert.ok(WebAssembly.validate(bytes))
  const module = await WebAssembly.compile(bytes)
  assert.deepEqual(WebAssembly.Module.imports(module), [])
  const {exports} = await WebAssembly.instantiate(module)
  assert.equal(exports.keel_fn_main(), 42n)

  const pointer = exports.keel_wasm_alloc_bytes(word(48))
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

  memory[address] = 0
  assert.throws(() => exports.trap_with_cleanup(pointer), WebAssembly.RuntimeError)
  assert.equal(memory[address], 42, "errdefer writes 41 before defer increments it")
  assert.equal(exports.keel_wasm_last_trap_kind(), 8)
  const message = Number(exports.keel_wasm_last_trap_message())
  assert.equal(decoder.decode(memory.subarray(message, memory.indexOf(0, message))), "wasm cleanup fixture")
  assert.throws(() => exports.trap_with_mutable_cleanup(pointer), WebAssembly.RuntimeError)
  assert.deepEqual([...memory.subarray(address, address + 2)], [42, 37])
  exports.keel_wasm_free_bytes(pointer)
}

async function standaloneBridge(compiler, work) {
  const source = join(work, "pure.keel")
  const output = join(work, "pure.wasm")
  await writeFile(source, "fn main() -> i64 { return 42 }")
  build(compiler, source, output, work, [`--target=${target}`])
  const {instance: {exports}} = await WebAssembly.instantiate(await readFile(output))
  assert.equal(exports.keel_fn_main(), 42n)
  exports.keel_wasm_wake(0)
  assert.equal(exports.keel_wasm_step(), 0)
  const size = target.startsWith("wasm64-") ? 8n : 8
  const ptr = exports.keel_wasm_alloc_bytes(size)
  assert.ok(ptr)
  exports.keel_wasm_free_bytes(ptr)
}

async function mutableIsland(compiler, work) {
  const source = join(work, "island.keel")
  const output = join(work, "island.wasm")
  await writeFile(source, `import std.mem.{MutIsland}
struct Box { value: i64 }

fn main() -> i64 {
    let island = MutIsland[Box].create(65536, Box { value: 19 })
    let result = island.with_mut(|box: ref mut Box| -> i64 {
        box.value += 23
        box.value
    })
    assert_eq(island.with_mut(|box: ref mut Box| -> i64 { box.value }), 42)
    island.destroy()
    return result
}
`)
  build(compiler, source, output, work, [`--target=${browserTarget}`])
  const {instance} = await WebAssembly.instantiate(await readFile(output))
  assert.equal(instance.exports.keel_fn_main(), 42n)
}

async function wasip2Stdout(compiler, work) {
  const source = join(work, "stdout.keel")
  const output = join(work, "stdout.wasm")
  await writeFile(source, 'fn main() -> i64 {\n    println("WASI stdout")\n    return 42\n}\n')
  build(compiler, source, output, work, ["--target=wasm32-wasip2"])
  const cfgSource = join(work, "cfg.keel")
  await writeFile(cfgSource, '@cfg(target_os: "wasip2")\nfn answer() -> i64 { return 42 }\nfn main() -> i64 { return answer() }\n')
  for (const triple of ["wasm32-wasip2", "wasm32-unknown-wasip2"]) {
    const checked = spawnSync(compiler, ["check", cfgSource, `--target=${triple}`, "--emit-llvm"],
      {cwd: work, encoding: "utf8"})
    assert.ifError(checked.error)
    assert.equal(checked.status, 0, checked.stderr)
    assert.match(checked.stdout, /^target triple = "wasm32-unknown-wasip2"$/m)
  }
  const bytes = await readFile(output)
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
  assert.equal(exports.keel_fn_main(), 42n)
  assert.equal(text, "WASI stdout\n")
  assert.deepEqual(closed, [7])
  fail = true
  assert.throws(exports.keel_fn_main, WebAssembly.RuntimeError)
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
  let routePhase = false, active = 0, peak = 0, waves = 0, failOnce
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
      if (!routePhase) return new Response(bytes, {headers})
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
  const eager = new Set([bundle.map.entry, ...bundle.map.preload[bundle.map.entry]])
  const lazyBatch = [...bundle.map.preload[route], route]
    .filter(id => !eager.has(id))
    .map(id => bundle.map.imports[id])

  const entry = await loader.loadChunk(bundle.map.entry)
  assert.equal(typeof entry.keel_wasm_start, "function", "entry publishes a stackless root")
  assert.ok(WebAssembly.Module.imports(bundle.modules[bundle.map.entry].module)
    .some(item => item.name === "__indirect_function_table"))

  if (t) {
    routePhase = true
    assert.deepEqual(await Promise.all([loader.run(), loader.run()]), [expected, expected])
    assert.deepEqual(requests, lazyBatch)
    assert.equal(peak, lazyBatch.length)
    assert.equal(waves - 1, 0, "every lazy dependency fetch starts in the first batch")
    const count = requests.length
    assert.equal(await loader.run(), expected)
    assert.equal(requests.length, count, "warm call uses already installed chunks")
    t.diagnostic(`lazy prefetch: ${count} distinct requests, peak concurrency ${peak}, ${waves - 1} waterfall rounds`)
  } else {
    failOnce = bundle.map.imports[route]
    await assert.rejects(loader.run())
    assert.equal(await loader.run(), expected, "a failed fetch releases the suspended call and permits retry")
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
  const env = {KEEL_DEBUG_WASM_CACHE: "1"}
  const out = join(app, "out")
  const firstLog = build(compiler, app, out, work, args, env)
  assert.match(firstLog, /\[wasm-cache\] miss std\.json/)
  const before = await readBundle(out)
  await runBundle(before, 42n, t)

  const l0 = ["keel_rt_core", "std_core"].map(pkg => before.modules[logicalId(before, pkg)])
  const sizes = l0.map(({bytes}) => [bytes.length, gzipSync(bytes).length])
  const combined = sizes.reduce(([raw, gzip], [r, g]) => [raw + r, gzip + g], [0, 0])
  assert.ok(combined[1] <= 35000, `L0 gzip: ${combined[1]}`)
  t.diagnostic(`L0 raw/gzip bytes: runtime ${sizes[0].join("/")}, std_core ${sizes[1].join("/")}, total ${combined.join("/")}`)
  const loader = await fileSizes(join(out, "keel-loader.mjs"))
  const host = await fileSizes(join(out, "keel-wasm-host.mjs"))
  assert.ok(loader[1] + host[1] < 3000, "combined loader transfer budget")
  t.diagnostic(`loader raw/gzip bytes: entry ${loader.join("/")}, host ${host.join("/")}, total ${loader[0] + host[0]}/${loader[1] + host[1]}`)

  const scores = join(app, "src", "scores.keel")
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
  const otherManifest = join(other, "keel.mod")
  await writeFile(otherManifest, (await readFile(otherManifest, "utf8")).replace('"app"', '"other"'))
  const otherMain = join(other, "src", "main.keel")
  await writeFile(otherMain, (await readFile(otherMain, "utf8")).replace("package app", "package other"))
  await cp(scores, join(other, "src", "scores.keel"))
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
}

async function nestedSuspension(compiler, work) {
  const input = join(work, "main.keel")
  await writeFile(input, [
    "package nested_app",
    "lazy import first",
    "fn main() -> i64 { return first.mount() + 1 }",
  ].join("\n"))
  await writeFile(join(work, "first.keel"), [
    "package first",
    "lazy import second",
    "pub fn mount() -> i64 { return second.resolve() + 1 }",
  ].join("\n"))
  await writeFile(join(work, "second.keel"), "package second\npub fn resolve() -> i64 { return 40 }\n")

  const output = join(work, "nested-output")
  build(compiler, input, output, work, [`--target=${browserTarget}`, "--wasm-chunks=layered"])
  const bundle = await readBundle(output)
  const provider = logicalId(bundle, "first")
  assert.ok(WebAssembly.Module.imports(bundle.modules[bundle.map.entry].module)
    .some(({module, name}) => module === `keel:lazy/${provider}` && name === "keel_sl_fn_mount"))
  assert.ok(WebAssembly.Module.exports(bundle.modules[provider].module)
    .some(({name}) => name === "keel_sl_fn_mount"))
  const {createLoader} = await import(pathToFileURL(join(output, "keel-loader.mjs")).href)
  const loader = await createLoader("https://keel.test/importmap.json", {
    async fetch(url) {
      const name = new URL(url).pathname.slice(1)
      if (name === "importmap.json") return Response.json(bundle.map)
      return new Response(bundle.files[name], {headers: {"Content-Type": "application/wasm"}})
    },
  })
  assert.equal(await loader.run(), 42n)
  const runtime = loader.ensureLoaded(logicalId(bundle, "keel_rt_core"))
  const poll = loader.ensureLoaded(provider).keel_sl_fn_mount
  const slot = runtime.keel_wasm_alloc_bytes(16) >>> 0
  new Uint8Array(loader.memory.buffer, slot, 16).fill(0)
  assert.equal(poll(0, 0, slot), 0)
  const view = new DataView(loader.memory.buffer, slot, 16)
  assert.equal(view.getUint32(0, true), 1)
  assert.equal(view.getBigInt64(8, true), 41n)
  view.setBigInt64(8, 99n, true)
  assert.equal(poll(0, 0, slot), 0)
  assert.equal(view.getBigInt64(8, true), 99n, "re-poll preserves the completed result")
  runtime.keel_wasm_free_bytes(slot)
}

async function selectiveLazyType(compiler, work) {
  const input = join(work, "selective.keel")
  await writeFile(join(work, "widgets.keel"), `package widgets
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
lazy import widgets.{Widget}
fn main() -> i64 {
    ${body}
}
`)
    build(compiler, input, output, work, [`--target=${browserTarget}`, "--wasm-chunks=layered"])
    const bundle = await readBundle(output)
    const provider = logicalId(bundle, "widgets")
    assert.ok(WebAssembly.Module.imports(bundle.modules[bundle.map.entry].module)
      .some(({module, name}) => module === `keel:lazy/${provider}` && name.endsWith(`__${method}`)))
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
    assert.ok(!requests.includes(route), "the widget chunk is deferred until its method is called")
    assert.equal(await loader.run(), 42n)
    assert.equal(requests.filter(name => name === route).length, 1)
  }
}

async function genericHomes(compiler, work) {
  const input = join(work, "homes.keel")
  await writeFile(join(work, "generic.keel"), `package generic
pub fn identity[T](value: T) -> T { return value }
`)
  await writeFile(join(work, "orders.keel"), `package orders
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
  for (const [owner, suffix] of [["generic", "i64"], ["orders", "Order"]]) {
    const id = logicalId(bundle, owner)
    const exports = WebAssembly.Module.exports(bundle.modules[id].module)
    const symbol = exports.find(({name}) => name.startsWith("keel_fn_identity__") && name.endsWith(suffix))
    assert.ok(symbol, `expected identity[${suffix}] in ${owner}`)
    assert.ok(entryImports.some(({module, name}) => module === id && name === symbol.name))
  }
  const {createLoader} = await import(pathToFileURL(join(output, "keel-loader.mjs")).href)
  const loader = await createLoader(bundle.map, {
    fetch: name => Promise.resolve(new Response(bundle.files[name], {headers: {"Content-Type": "application/wasm"}})),
  })
  assert.equal(await loader.run(), 42n)
}

async function entryResultLayouts(compiler, work) {
  const source = join(work, "layout.keel")
  await writeFile(join(work, "layout_dep.keel"),
    "package layout_dep\npub fn value() -> i64 { return 42 }\n")
  const cases = [
    ["void", "let _value = layout_dep.value()", undefined],
    ["bool", "return layout_dep.value() == 42", true],
    ["i32", "return (0 - layout_dep.value()) as i32", -42],
    ["Big", "return Big { a: layout_dep.value(), b: -7, c: 85 }", [42n, -7n, 85n]],
  ]
  for (const [type, body, expected] of cases) {
    await writeFile(source, `package layout_app
lazy import layout_dep
struct Big { a: i64, b: i64, c: i64 }
fn main() -> ${type} { ${body} }
`)
    const output = join(work, `layout-${type}`)
    build(compiler, source, output, work, [`--target=${browserTarget}`, "--wasm-chunks=layered"])
    const bundle = await readBundle(output)
    const dep = bundle.map.imports[logicalId(bundle, "layout_dep")]
    const {createLoader} = await import(pathToFileURL(join(output, "keel-loader.mjs")).href)
    let runtime, guard, snapshot
    const loader = await createLoader(bundle.map, {
      fetch(name) {
        if (name === dep && type === "Big") {
          // Create a neighbouring allocation while the entry slot is live.
          guard = runtime.keel_wasm_alloc_bytes(16) >>> 0
          new Uint8Array(loader.memory.buffer, guard, 16).fill(0x5a)
          snapshot = new Uint8Array(loader.memory.buffer, guard - 16, 32).slice()
        }
        return Promise.resolve(new Response(bundle.files[name], {headers: {"Content-Type": "application/wasm"}}))
      },
    })
    const entry = await loader.loadChunk(bundle.map.entry)
    runtime = loader.ensureLoaded(logicalId(bundle, "keel_rt_core"))
    const result = await loader.run()
    if (type === "Big") {
      assert.equal(entry.keel_wasm_result_offset(), 8)
      assert.equal(result.byteLength, 24)
      const view = new DataView(result.buffer, result.byteOffset, result.byteLength)
      assert.deepEqual([0, 8, 16].map(offset => view.getBigInt64(offset, true)), expected)
      assert.deepEqual(new Uint8Array(loader.memory.buffer, guard - 16, 32), snapshot)
      runtime.keel_wasm_free_bytes(guard)
    } else {
      assert.equal(result, expected)
    }
  }
}

async function trappedWaker(compiler, work) {
  const source = join(work, "waker.keel")
  const output = join(work, "waker-output")
  await writeFile(source, `package waker_app
lazy import waker_dep
extern "c" fn keel_async_test_first_run() -> bool
extern "c" fn keel_async_test_push_frame()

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
  await writeFile(join(work, "waker_dep.keel"),
    "package waker_dep\npub fn value() -> i64 { return 42 }\n")
  build(compiler, source, output, work, [`--target=${browserTarget}`, "--wasm-chunks=layered"])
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
  frame = rt.keel_wasm_alloc_bytes(16)
  name = rt.keel_wasm_alloc_bytes(8)
  new Uint8Array(loader.memory.buffer, name >>> 0, 8).set(new TextEncoder().encode("orphan\0"))
  const [first, second] = await Promise.allSettled([loader.run(), loader.run()])
  assert.equal(calls, 2)
  assert.equal(first.status, "rejected", `first=${first.status}, second=${second.status}`)
  assert.ok(first.reason instanceof WebAssembly.RuntimeError, first.reason)
  assert.deepEqual(second, {status: "fulfilled", value: 42n})
  const message = rt.keel_wasm_last_trap_message() >>> 0
  const bytes = new Uint8Array(loader.memory.buffer)
  assert.equal(decoder.decode(bytes.subarray(message, bytes.indexOf(0, message))), "first waker trapped")
  const backtrace = rt.keel_wasm_alloc_bytes(128)
  assert.equal(rt.keel_async_backtrace_format(backtrace, 128), 0)
  rt.keel_wasm_free_bytes(backtrace)
  rt.keel_wasm_free_bytes(name)
  rt.keel_wasm_free_bytes(frame)
  assert.equal(rt.keel_wasm_step(), 0, "no ready wakers are stranded after the trap")
}

for (const compiler of compilers) {
  test(`${basename(compiler)} ${target}`, async t => {
    const memory64 = Uint8Array.of(0, 97, 115, 109, 1, 0, 0, 0, 5, 3, 1, 4, 1)
    if (target.startsWith("wasm64-") && !WebAssembly.validate(memory64)) {
      t.skip("Node does not support Memory64")
      return
    }
    const work = await mkdtemp(join(process.cwd(), "wasm-cli-"))
    try {
      if (target === "layered") {
        await layered(compiler, work, t)
        await nestedSuspension(compiler, work)
        await selectiveLazyType(compiler, work)
        await genericHomes(compiler, work)
        await entryResultLayouts(compiler, work)
        await trappedWaker(compiler, work)
      } else {
        await standaloneBridge(compiler, work)
        await standalone(compiler, work)
        if (target === browserTarget) await mutableIsland(compiler, work)
        if (target === "wasm32-wasip2") await wasip2Stdout(compiler, work)
      }
    } finally {
      await rm(work, {recursive: true, force: true})
    }
  })
}
